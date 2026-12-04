"""Configuration, and the commands the manager and the user run (plan D7). Every forge write here is ordinary;
privileged writes live in act.py. A Ctx belongs to one profile (profiles.py): its forge, Git credentials, clones,
worktrees and run records are that profile's own."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import urllib.parse
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import budget, chain, intake, markers, memory, profiles
from .forge import Forge, ForgeError
from .model import LABELS, Plan, PlanPR
from .notify import Notifier
from .sessions import is_chain_locked
from .work import Work

HOME = Path(__file__).resolve().parent.parent

PLAN_SCHEMA = """{"v": 1, "parallel": 3, "prs": [
  {"id": "P1", "repo": "Owner/Repo", "issues": [1124], "branch": "feat/short-kebab-name",
   "title": "PR title", "after": [], "group": "", "files": ["src/area/"], "cli": "", "model": "",
   "attempt": 1, "lines": 900, "notes": "implementation brief for the worker"}]}
- id: P1, P2 … stable across re-plans; keep ids of PRs already started or merged.
- issues: chain Issue numbers this PR delivers (one PR may deliver several; an Issue may span several PRs).
- after: ids that must MERGE before this PR starts (no stacking). group: one in-flight PR per group.
- files: predicted paths or directory prefixes; used to keep overlapping PRs apart.
- attempt: bump it to restart a PR after a triage (resets its per-attempt repair limits; failed reviews keep counting).
- lines: your estimate of changed lines (added plus deleted) without tests, documentation, lock and generated files.
- hold: true for a PR that still collects Issues (review follow-ups): it starts once nothing else is moving, or when you
  set it to false.
- replaces: ids of earlier PRs whose work this one takes over, also under a new Issue; their failed reviews count here.
- retired (top level, beside prs): ids of PRs with failed reviews that you drop and nothing takes over.
- main_fix: true only for a PR that repairs a red main (forward fix or revert); it may merge while main is red.
- parallel: worker sessions at once. basis is stamped by plan-put."""


@dataclass
class Ctx:
    cfg: dict                            # the profile's effective configuration (profiles.effective)
    config_path: Path
    forge: Forge                         # forge.Forge (Gitea) or github.GitHub
    work: Work
    chain: str = ""
    shadow: bool = False
    home: Path = HOME                    # the pworkflow checkout (skills, active profile); tests pass a temp dir
    profile: str = "company"
    state: Optional[Path] = None         # the profile's state directory (run/ and work/); default `home`

    @property
    def platform(self) -> str:
        return profiles.platform(self.profile)

    @property
    def state_dir(self) -> Path:
        return self.state if self.state is not None else self.home

    @property
    def repo(self) -> str:
        return chain.parse_ref(self.chain)[0]

    @property
    def root(self) -> int:
        return chain.parse_ref(self.chain)[1]

    @property
    def operator(self) -> str:
        return self.cfg["operator"]

    @property
    def rundir(self) -> Path:
        path = self.state_dir / "run" / profiles.chain_dirname(self.chain)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def forge_name(self) -> str:
        return "GitHub" if self.platform == "github" else "Gitea"


def chain_namespace(chain_ref: str) -> str:
    return f"chain-{chain.parse_ref(chain_ref)[1]}" if chain_ref else ""


def read_config(config: Optional[str] = None) -> Tuple[Path, dict]:
    path = Path(config or os.environ.get("PWF_CONFIG") or HOME / "config.json").resolve()
    return path, json.loads(path.read_text())


# ---- roles: which CLI, model and effort each session role uses ------------------------------------------------------
ROLES = ("manager", "implementer", "reviewer")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,99}$")
_EFFORT = re.compile(r"^[a-z]{1,16}$")


def check_roles(roles: dict, clis: dict) -> None:
    """Raise ValueError unless `roles` maps each role to a list of {cli, model, effort} naming CLIs in `clis`."""
    if not isinstance(clis, dict) or not all(isinstance(s, dict) and s.get("argv") for s in clis.values()):
        raise ValueError("clis: each CLI needs an argv template")
    if not isinstance(roles, dict):
        raise ValueError("roles must be an object")
    for role, entries in roles.items():
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise ValueError(f"roles.{role} must be a list of {{cli, model, effort}}")
        unknown = [e.get("cli") for e in entries if e.get("cli") not in clis]
        if unknown:
            raise ValueError(f"roles.{role} names CLIs not in clis: {', '.join(map(str, unknown))}")


def roles_summary(roles: dict) -> str:
    """`manager agy/gemini-4-neon-high/high, implementer …`: each role's first choice."""
    first = lambda es: "/".join(es[0].get(k) or "-" for k in ("cli", "model", "effort")) if es else "-"
    return ", ".join(f"{r} {first(roles.get(r) or [])}" for r in ROLES)


def _roles_holder(cfg: dict, profile: str) -> dict:
    """Where `profile` reads its roles: `profiles.<profile>` when it has its own, else the shared top level."""
    own = (cfg.get("profiles") or {}).get(profile)
    return own if isinstance(own, dict) and "roles" in own else cfg


def roles_view(cfg: dict, profile: str) -> dict:
    """The roles `profile` runs with and the CLIs it may choose, for the status panel's Roles box."""
    eff = profiles.effective(cfg, profile)
    roles, clis = eff.get("roles") or {}, eff.get("clis") or {}
    used: dict = {}
    for entries in roles.values():
        for e in entries or []:
            if e.get("model"):
                used.setdefault(e.get("cli"), []).append(e["model"])
    return {"roles": {r: roles.get(r) or [] for r in ROLES},
            "clis": [{"name": name, "installed": bool(spec.get("argv") and shutil.which(spec["argv"][0])),
                      "models": list(dict.fromkeys([*(spec.get("models") or []), *used.get(name, [])])),
                      "efforts": list(spec.get("efforts") or [])} for name, spec in clis.items()],
            "shared": _roles_holder(cfg, profile) is cfg}


def set_role(path: Path, profile: str, role: str, cli: str, model: str = "", effort: str = "") -> dict:
    """Make (cli, model, effort) the first choice of `role` where `profile` reads its roles (the shared top level
    unless that profile has its own `roles`); the fallbacks after it stay, minus another entry for the same CLI.
    The file is read again right before the atomic rewrite. A chain takes it when its `pwf run` restarts."""
    path, cfg = read_config(str(path))
    eff = profiles.effective(cfg, profile)
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}")
    spec = (eff.get("clis") or {}).get(cli)
    if not isinstance(spec, dict):
        raise ValueError(f"unknown cli {cli!r}")
    model, effort = str(model or "").strip(), str(effort or "").strip()
    if model and not _MODEL.match(model):
        raise ValueError(f"model {model!r}: letters, digits and ._:/@+- only")
    allowed = spec.get("efforts")
    if effort and not (effort in allowed if allowed else _EFFORT.match(effort)):
        raise ValueError(f"effort {effort!r} is not one of {', '.join(allowed or ['a lowercase word'])}")
    holder = _roles_holder(cfg, profile)
    roles = holder.setdefault("roles", {})
    entry = {"cli": cli, "model": model, "effort": effort}
    roles[role] = [entry] + [e for e in (roles.get(role) or [])[1:] if e.get("cli") != cli]
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    shutil.copymode(path, tmp)
    os.replace(tmp, path)
    return entry


def mcp_warning(spec: dict) -> str:
    """Why a CLI template would start the user's own MCP servers in every session, or ""."""
    argv = [str(t) for t in spec.get("argv") or []]
    name = os.path.basename(argv[0]) if argv else ""
    if name == "codex" and "--ignore-user-config" not in argv:
        return "starts your codex MCP servers and plugins in every session: add --ignore-user-config to its argv"
    if name == "claude" and "--strict-mcp-config" not in argv:
        return "loads your Claude MCP servers and connectors in every session: add --strict-mcp-config to its argv"
    return ""


def make_ctx(cfg: dict, path: Path, name: str, chain_ref: str = "", shadow: bool = False, home: Path = HOME,
             forge=None) -> Ctx:
    """A Ctx for profile `name`: its own token, forge, Git credentials and state directory, and the chain's Spec."""
    eff = profiles.effective(cfg, name)
    state = profiles.state_dir(home, eff)
    eff = profiles.for_chain(eff, state, chain_ref)
    ns = chain_namespace(chain_ref)
    if eff["platform"] == "github":
        from .github import GitHub
        secret = profiles.token(eff)
        forge = forge or GitHub(eff["api_url"], secret)
        work = Work(state / "work", eff["git_url"], namespace=ns, qualify_owner=True,
                    env=profiles.git_env(eff, state, secret), partial=False)
    else:
        forge = forge or Forge(eff["gitea_url"], profiles.token(eff))
        work = Work(state / "work", eff["gitea_url"], namespace=ns)
    return Ctx(eff, path, forge, work, chain_ref, shadow, home=home, profile=name, state=state)


def load(config: Optional[str] = None, chain_ref: Optional[str] = None, shadow: bool = False,
         profile: Optional[str] = None) -> Ctx:
    """The Ctx a command runs with. Profile: --profile, else $PWF_PROFILE (set for manager sessions), else the
    profile the chain was started under, else the active profile."""
    path, cfg = read_config(config)
    ref = chain_ref or os.environ.get("PWF_CHAIN", "")
    try:
        name = profiles.resolve(cfg, HOME, ref, profile or os.environ.get("PWF_PROFILE", ""))
        return make_ctx(cfg, path, name, ref, shadow)
    except profiles.ProfileError as exc:
        raise SystemExit(f"pwf: {exc}") from None


# On GitHub the one token can do what the loop alone may do; `pwf api` (the manager's raw access) refuses it.
_PRIVILEGED_API = re.compile(r"^/repos/[^/]+/[^/]+/(?:pulls/\d+/(?:merge|reviews|update-branch)\b|merges\b|git/|"
                             r"contents/|branches/[^?]*/protection|rulesets|collaborators|hooks|keys|actions/secrets)")


# A PR stays open until it merges or a person closes it. Only the loop's CI refire closes one, and reopens it at once.
_ITEM_API = re.compile(r"^/repos/([^/]+/[^/]+)/(pulls|issues)/(\d+)$")
_BRANCH_API = re.compile(r"^/repos/[^/]+/[^/]+/branches/.+")
_CLOSE_QUERY = re.compile(r"closePullRequest|deleteRef|updateRefs")


def check_api(ctx: Ctx, method: str, path: str, body: Any = None) -> None:
    method = method.upper()
    if method == "GET":
        return
    route = re.sub(r"/+", "/", urllib.parse.unquote(path.split("?", 1)[0])).rstrip("/")
    if ctx.platform == "github" and (_PRIVILEGED_API.match(route) or _PRIVILEGED_API.match(path.split("?", 1)[0])):
        raise SystemExit(f"pwf api: {method} {path} is a privileged write; only the loop merges, approves "
                         "or pushes")
    if ctx.platform == "github" and route.startswith("/repositories/"):
        raise SystemExit(f"pwf api: {method} {path}: name the repository as /repos/OWNER/NAME")
    item = _ITEM_API.match(route)
    closes = method == "DELETE" or (isinstance(body, dict) and str(body.get("state", "")).lower() == "closed")
    if item and closes:
        repo, kind, number = item.group(1), item.group(2), int(item.group(3))
        try:
            is_pr = kind == "pulls" or bool(ctx.forge.issue(repo, number).get("pull_request"))
        except (ForgeError, OSError, ValueError) as exc:
            raise SystemExit(f"pwf api: cannot tell whether #{number} is a PR, so it is not closed: {exc}") from None
        if is_pr:
            raise SystemExit(f"pwf api: {method} {path} would close PR #{number}. Leave it open and comment why; "
                             "only a person closes a PR")
    if (method == "DELETE" and _BRANCH_API.match(route)) or (route.endswith("/graphql") and
                                                             _CLOSE_QUERY.search(json.dumps(body))):
        raise SystemExit(f"pwf api: {method} {path} can close an open PR; only a person does that")


def worker_env_unset(ctx: Ctx) -> List[str]:
    """Variables implementer and reviewer sessions must not inherit: the profile's API token."""
    name = ctx.cfg.get("token_env") if ctx.platform == "github" else ""
    return [name] if name else []


def need_chain(ctx: Ctx) -> None:
    if not ctx.chain:
        raise SystemExit("no chain: pass --chain Owner/Repo#N or set PWF_CHAIN")


def label_names(issue: dict) -> List[str]:
    return [lab["name"] for lab in issue.get("labels") or []]


def latest_spec(ctx: Ctx, work: Optional[Work] = None) -> str:
    """The head of the chain's Spec branch right now (fetched): the profile's, or its root repository's own."""
    w = work or ctx.work
    branch = ctx.cfg.get("spec_branch") or "main"
    return w.spec_main(ctx.cfg["spec_repo"]) if branch == "main" else w.spec_main(ctx.cfg["spec_repo"], branch)


def claim(ctx: Ctx, numbers: List[int], spec_sha: str) -> Tuple[bool, str]:
    """Claim chain Issues for this chain (intake.py): label, assign, marker with the profile and Spec SHA."""
    return intake.claim(ctx.forge, ctx.repo, ctx.root, list(numbers), ctx.operator, spec_sha, ctx.profile,
                        intake.lock_path(ctx.state_dir, ctx.repo))


def _children(ctx: Ctx) -> List[int]:
    return [d["number"] for d in ctx.forge.dependencies(ctx.repo, ctx.root) if not d.get("pull_request")]


def child_add(ctx: Ctx, n: int) -> None:
    """Link an Issue into the chain (the root is blocked by it). It is claimed when a plan PR delivering it starts."""
    if n not in _children(ctx):
        ctx.forge.add_dependency(ctx.repo, ctx.root, ctx.repo, n)


def child_new(ctx: Ctx, title: str, body: str) -> int:
    """A new Issue pworkflow derived from work it already took (a re-cut, a review condition): it carries
    pwf/managed at once and gets its claim record (Spec SHA) when its PR starts."""
    n = ctx.forge.create_issue(ctx.repo, title, body, labels=["pwf/managed"])["number"]
    child_add(ctx, n)
    return n


def plan_put(ctx: Ctx, text: str, summary: str, basis: str = "") -> Plan:
    """Validate, stamp the basis (explicit, $PWF_SNAPSHOT_BASIS, or current), post the plan comment on the root."""
    plan = Plan.from_json(text)
    supplied_basis = (basis or "").strip() or os.environ.get("PWF_SNAPSHOT_BASIS", "").strip()
    root, children = chain.read_issues(ctx.forge, ctx.chain, ctx.operator,
                                       include_child_comments=not supplied_basis)
    errors = plan.validate(set(children))
    errors += [f"plan PR {p.id!r}: phase 1 PRs stay in {ctx.repo}" for p in plan.prs if p.repo != ctx.repo]
    if errors:
        raise SystemExit("plan rejected:\n  " + "\n  ".join(errors))
    plan.basis = supplied_basis or chain.fingerprint(root, children)
    current = chain.latest_plan(root.comments, ctx.operator)
    _stamp_carried(ctx, plan, current, root.comments)
    plan.v = current.v + 1 if current else 1
    ctx.forge.comment(ctx.repo, ctx.root, markers.plan_comment(plan, summary or "pworkflow plan updated."))
    prune_plans(ctx, root.comments)
    return plan


def prune_plans(ctx: Ctx, comments: List[Any]) -> int:
    """Cut plans older than the one just replaced to their lineage (markers.superseded_plan), so reading the root stays
    fast on a slow link. The new plan is already posted, so a failed edit only leaves an old comment long; the next
    plan-put tries again."""
    plans = sorted((c for c in comments
                    if c.user == ctx.operator and markers.plan_from_comment(c.body) is not None), key=lambda c: c.id)
    done = 0
    for c in plans[:-1]:                    # the newest of them is the plan just replaced: kept whole
        cut = markers.superseded_plan(c.body)
        if cut == c.body:
            continue                        # already cut
        try:
            ctx.forge.edit_comment(ctx.repo, c.id, cut)
            done += 1
        except ForgeError as exc:
            print(f"warning: old plan comment {c.id} not shortened: {exc}")
    return done


def _spent(ctx: Ctx, p: PlanPR, root_comments: List[Any]) -> int:
    """Failed reviews plan PR `p` has used so far, read from its PR on the forge (0 once it has merged)."""
    raw = ctx.forge.pr_by_branch(p.repo, ctx.forge.default_branch(p.repo), p.branch)
    if raw and raw.get("merged"):
        return 0
    comments = [chain.comment_from(c) for c in ctx.forge.comments(p.repo, int(raw["number"]))] if raw else []
    return budget.spent(p, budget.reviews(comments, ctx.operator, p.id),
                        budget.granted(root_comments, ctx.operator, p.id))


def _stamp_carried(ctx: Ctx, plan: Plan, current: Optional[Plan], root_comments: List[Any]) -> None:
    """Carry failed reviews over to the PRs that take over (budget.py). What the manager wrote in `carried` is ignored."""
    entries = {p.id: p for p in current.prs} if current else {}
    earlier = dict(entries)                                   # every id the chain ever planned, its newest entry
    for c in sorted(root_comments, key=lambda c: c.id, reverse=True):
        old = markers.plan_from_comment(c.body) if c.user == ctx.operator else None
        for p in old.prs if old else []:
            earlier.setdefault(p.id, p)
    used: Dict[str, int] = {}

    def spent(pid: str) -> int:
        if pid not in used:
            used[pid] = _spent(ctx, earlier[pid], root_comments)
        return used[pid]

    for p in plan.prs:
        unknown = [r for r in p.replaces if r not in earlier]
        if unknown:
            raise SystemExit(f"plan rejected:\n  plan PR {p.id!r}: replaces names unknown PR {unknown[0]!r}")
        was = earlier.get(p.id)
        known = set(was.replaces) if was else set()
        p.carried = (was.carried if was else 0) + sum(spent(r) for r in p.replaces if r not in known)
        if was and (was.repo, was.branch) != (p.repo, p.branch):      # the old branch's PR is no longer found by this id
            p.carried = spent(p.id) + p.carried - was.carried
        p.replaces = list(dict.fromkeys([*(was.replaces if was else []), *p.replaces]))
    named = {r for p in plan.prs for r in p.replaces} | set(plan.retired)
    for pid in entries:
        if plan.get(pid) is None and pid not in named and spent(pid):
            raise SystemExit(f"plan rejected:\n  {pid} has {spent(pid)} failed review(s) and left the plan. Name it in "
                             "`replaces` of the PR that takes over its work, or in the top-level `retired` list when "
                             "nothing does.")


def size_ok(ctx: Ctx, pr_id: str, note: str = "") -> None:
    """The manager accepts an oversized PR as it is, so its review starts."""
    plan = chain.latest_plan([chain.comment_from(c) for c in ctx.forge.comments(ctx.repo, ctx.root)], ctx.operator)
    entry = plan.get(pr_id) if plan else None
    pr = ctx.forge.pr_by_branch(entry.repo, ctx.forge.default_branch(entry.repo), entry.branch) if entry else None
    if not pr:
        raise SystemExit(f"no PR for plan id {pr_id}")
    ctx.forge.comment(entry.repo, int(pr["number"]), f"{markers.fmt('sized', pr=pr_id)}\n"
                                                     f"Reviewed as one PR: {markers.inert(note).strip() or 'it stays together.'}\n")


def grant(ctx: Ctx, pr_id: str, n: int) -> None:
    """The user, or the escort acting for them, allows plan PR `pr_id` `n` more failed reviews and clears the attention
    it raised."""
    if os.environ.get("PWF_SNAPSHOT_BASIS"):                  # set for manager sessions only
        raise SystemExit("pwf grant: only the user or the escort grants more failed reviews, never the manager")
    if n < 1:
        raise SystemExit("pwf grant: N must be at least 1")
    plan = chain.latest_plan([chain.comment_from(c) for c in ctx.forge.comments(ctx.repo, ctx.root)], ctx.operator)
    entry = plan.get(pr_id) if plan else None
    if entry is None:
        raise SystemExit(f"pwf grant: no plan PR {pr_id}")
    ctx.forge.comment(ctx.repo, ctx.root, f"{markers.fmt('grant', pr=pr_id, n=n)}\n"
                                          f"Plan PR {pr_id} may fail {n} more reviews.\n")
    for number in entry.issues:
        if "pwf/attention" in label_names(ctx.forge.issue(ctx.repo, number)):
            ctx.forge.remove_label(ctx.repo, number, "pwf/attention")


def ack(ctx: Ctx, comment_id: int, note: str = "") -> None:
    ctx.forge.comment(ctx.repo, ctx.root, f"{markers.fmt('ack', id=comment_id)}\n{note or 'Acknowledged.'}\n")


def manager_attention(ctx: Ctx, n: int, text: str) -> None:
    """The manager's command. A root with `<!-- pwf:attention mode=off -->` refuses it; the loop's own stop does not."""
    if markers.no_attention(str(ctx.forge.issue(ctx.repo, ctx.root).get("body") or "")):
        raise SystemExit("attention is off for this chain: decide, record why on the Issue and go on. If a person is "
                         "needed, write what is missing on the Issue, keep it open, put its plan PR on hold and "
                         "finish everything else.")
    attention(ctx, n, text)


def attention(ctx: Ctx, n: int, text: str, notifier: Optional[Notifier] = None) -> None:
    issue = ctx.forge.issue(ctx.repo, n)
    if "pwf/attention" not in label_names(issue):
        ctx.forge.add_labels(ctx.repo, n, ["pwf/attention"])
        ctx.forge.comment(ctx.repo, n, f"Your input is needed: {markers.inert(text)}\n\nReply with a comment starting with `/pwf answer`.\n")
    key = f"attention:{ctx.chain}:{n}:" + hashlib.sha256(text.encode()).hexdigest()[:8]
    (notifier or Notifier(ctx.cfg, ctx.rundir, ctx.shadow)).send(key, f"{ctx.repo} Issue #{n} needs your input: {text}")


def memory_issue(ctx: Ctx) -> int:
    if not ctx.cfg.get("memory_repo"):
        need_chain(ctx)                                       # personal: the chain's own repository holds its lessons
    return memory.ensure(ctx.forge, ctx.cfg["memory_repo"])


def retro_done(ctx: Ctx, pr_id: str, note: str = "") -> None:
    comments = (chain.comment_from(raw) for raw in ctx.forge.comments(ctx.repo, ctx.root))
    plan = chain.latest_plan(comments, ctx.operator)
    entry = plan.get(pr_id) if plan else None
    if entry is None:
        raise SystemExit(f"no PR for plan id {pr_id}")
    pr = ctx.forge.pr_by_branch(entry.repo, ctx.forge.default_branch(entry.repo), entry.branch)
    if not pr:
        raise SystemExit(f"no PR for plan id {pr_id}")
    ctx.forge.comment(entry.repo, int(pr["number"]), f"{markers.fmt('retro', pr=pr_id)}\n{note or 'Retrospective complete.'}\n")


def say(ctx: Ctx, text: str) -> None:
    ctx.forge.comment(ctx.repo, ctx.root, f"/pwf {text.strip()}\n{markers.fmt('operator')}\n")


def adopt(ctx: Ctx, repo: str, title: str, issues: List[int], body: str = "") -> str:
    """Create a chain root (pwf/chain) blocked by the given Issues. The user adds pwf/go to start it."""
    body = body or ("## Goal\n\nThe child Issues deliver this goal together.\n\n## Out of scope\n\n## Acceptance\n\nEvery child Issue is closed.\n\n## Constraints\n\n"
                    f"Repository: {repo}\n")
    root = ctx.forge.create_issue(repo, title, body, labels=["pwf/chain"])["number"]
    for n in issues:
        ctx.forge.add_dependency(repo, root, repo, n)
    return f"{repo}#{root}"


def launchd_plist(ctx: Ctx) -> bytes:
    """One LaunchAgent per chain instance: restarted after a crash or reboot, not after a clean exit (root closed)."""
    import plistlib
    if ctx.platform == "github" and ctx.cfg.get("token_env") and profiles._unfilled(ctx.cfg.get("secrets_file")):
        raise SystemExit(f"pwf launchd: a LaunchAgent does not see ${ctx.cfg['token_env']}; give the {ctx.profile} "
                         "profile a secrets_file with github.token")
    scope = "" if ctx.profile == "company" else f"{ctx.profile}."   # company keeps the labels it always had
    label = "com.pworkflow." + scope + ctx.chain.replace("/", ".").replace("#", ".").lower()
    log = str(ctx.rundir / "launchd.log")
    return plistlib.dumps({
        "Label": label,
        "ProgramArguments": [sys.executable, "-m", "pwf", "--config", str(ctx.config_path), "--profile", ctx.profile,
                             "run", ctx.chain],
        "WorkingDirectory": str(ctx.home),
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ctx.home)},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 60,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    })


def peer_chains(ctx: Ctx, exclude: Optional[Path] = None) -> List[dict]:
    """In-flight summaries of live sibling chains running on the same repository (read-only)."""
    if not ctx.chain:
        return []
    run_root = ctx.state_dir / "run"
    try:
        if not run_root.is_dir():
            return []
        entries = sorted(run_root.iterdir())
    except OSError:
        return []
    own = exclude if exclude is not None else (run_root / profiles.chain_dirname(ctx.chain))
    our_real = os.path.realpath(own)
    repo = ctx.repo
    peers: List[dict] = []
    for entry in entries:
        try:
            if not entry.is_dir() or os.path.realpath(entry) == our_real:
                continue
            if not is_chain_locked(entry):
                continue
            raw = json.loads((entry / "inflight.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(raw, dict) or raw.get("repo") != repo:
            continue
        raw_branches = raw.get("branches")
        raw_files = raw.get("files")
        branches = [b for b in raw_branches if isinstance(b, str) and b] if isinstance(raw_branches, list) else []
        files = [f for f in raw_files if isinstance(f, str) and f] if isinstance(raw_files, list) else []
        peers.append({
            "chain": str(raw.get("chain") or entry.name),
            "repo": repo,
            "pid": raw.get("pid"),
            "updated": raw.get("updated"),
            "branches": branches,
            "files": files,
        })
    return peers


def snapshot_json(ctx: Ctx) -> str:
    dump = asdict(chain.read_snapshot(ctx.forge, ctx.chain, ctx.operator))
    dump["peer_chains"] = peer_chains(ctx)
    return json.dumps(dump, ensure_ascii=False, indent=1)


def live_cli_checks(ctx: Ctx, timeout: float = 300) -> List[tuple]:
    """Run every configured (cli, model, effort) once with a one-line prompt through the real session layer."""
    import tempfile
    import time
    from .sessions import Sessions
    entries = {json.dumps(e, sort_keys=True): e for es in ctx.cfg["roles"].values() for e in es}
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        for n, entry in enumerate(entries.values()):
            sessions = Sessions(Path(tmp) / str(n), ctx.cfg["clis"], {"smoke": [entry]})
            name = f"cli {entry['cli']} {entry.get('model', '')} {entry.get('effort', '')}".strip()
            s = sessions.spawn("smoke", "smoke", "", 0, tmp, "Reply with exactly the word PWF-OK and nothing else.",
                               timeout)
            if not s:
                results.append((False, name, "not available"))
                continue
            done = []
            while not done:
                time.sleep(1)
                done = sessions.poll()
            _, code, tail = done[0]
            ok = code == 0 and "PWF-OK" in tail
            results.append((ok, name, f"exit {code}" + ("" if ok else f": {tail.strip()[-200:]}")))
    return results


def doctor(ctx: Ctx, live: bool = False) -> int:
    """Checks of everything a run needs; read-only except `live`, which runs each CLI once. Returns the failures."""
    checks = []

    def check(name: str, fn) -> None:
        try:
            detail = fn()
            checks.append((True, name, detail or ""))
        except (ForgeError, OSError, KeyError, ValueError) as exc:
            checks.append((False, name, str(exc)[:200]))

    print(f"profile {ctx.profile} ({ctx.forge_name}), state {ctx.state_dir}")
    check(f"{ctx.platform} reachable", lambda: "version " + ctx.forge.version())

    def token_user() -> str:
        who = ctx.forge.me()
        if who != ctx.operator:
            raise ValueError(f"token belongs to {who}, operator is {ctx.operator}")
        return who

    check("token user", token_user)
    if ctx.platform == "gitea":
        for key in ("gitea_py", "workspace", "secrets_file"):
            check(key, lambda key=key: str(Path(ctx.cfg[key]).resolve(strict=True)))
    else:
        def spec_head(spec) -> str:
            repo, branch, folder = spec
            head = ctx.forge.branch_head(repo, branch)
            if folder and not ctx.forge.request("GET", f"/repos/{repo}/contents/{folder}", params={"ref": branch},
                                                ok404=True):
                raise ValueError(f"{profiles.spec_label(spec)}: no {folder}/ on that branch")
            return f"{profiles.spec_label(spec)} {head[:12]}"

        own = (ctx.cfg["spec_repo"], ctx.cfg.get("spec_branch") or "main", ctx.cfg.get("spec_dir") or "")
        if ctx.chain:
            now = ctx.cfg.get("spec_config")
            check("spec repo (this chain)", lambda: spec_head(own) + (
                f"; kept from its start, the config now says {profiles.spec_label(tuple(now))}" if now else ""))
        else:
            check("spec repo", lambda: spec_head(own) if own[0] else
                  f"{profiles.spec_label(own)} (in each chain's root repository)")
            for repo in sorted(ctx.cfg.get("repos") or {}):
                spec = profiles.spec_of(ctx.cfg, repo)
                if spec != own:
                    check(f"spec repo for {repo}", lambda spec=spec: spec_head(spec))
        def ci_read(repo: str) -> str:
            """Every tick reads the CI of main and of each open head (Commit statuses and Checks, read), `ci` or not."""
            branch = ctx.forge.default_branch(repo)
            sha = ctx.forge.branch_head(repo, branch)
            return f"{repo}@{branch} {sha[:12]} {ctx.forge.combined_status(repo, sha)['state'] or 'no status yet'}"

        for repo in ([ctx.repo] if ctx.chain else sorted(ctx.cfg.get("repos") or {})):
            check(f"ci readable for {repo}", lambda repo=repo: ci_read(repo))
        allowed = [r for r, v in (ctx.cfg.get("repos") or {}).items() if (v or {}).get("auto_merge")]
        check("auto-merge repos", lambda: ", ".join(allowed) or "none (passing PRs wait for a manual merge)")
    for name, spec in ctx.cfg["clis"].items():
        check(f"cli {name}", lambda spec=spec: shutil.which(spec["argv"][0]) or _missing(spec["argv"][0]))
        if mcp_warning(spec):
            checks.append((False, f"cli {name} MCP", mcp_warning(spec)))
    check("memory issue", lambda: (", ".join(f"#{i['number']} {i['state']}" for i in ctx.forge.search_issues(
        ctx.cfg["memory_repo"], ["pwf/memory"])) or "missing (created on first run)") if ctx.cfg.get("memory_repo")
        else "in each chain's root repository")
    if ctx.chain:
        def labels() -> str:
            have = {lab["name"] for lab in ctx.forge.get_all(f"/repos/{ctx.repo}/labels")}
            missing = [n for n in LABELS if n not in have]
            return "all present" if not missing else f"missing (created on first run): {', '.join(missing)}"
        check("labels", labels)
        check("chain root", lambda: ctx.forge.issue(ctx.repo, ctx.root)["title"])
    if live:
        checks += live_cli_checks(ctx)
    for ok, name, detail in checks:
        print(f"{'✓' if ok else '✗'} {name}: {detail}")
    return sum(1 for ok, _, _ in checks if not ok)


def _missing(binary: str) -> str:
    raise ValueError(f"{binary} not on PATH")


def read_text_arg(value: str) -> str:
    return sys.stdin.read() if value == "-" else Path(value).read_text()
