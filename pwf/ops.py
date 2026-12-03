"""Configuration, and the commands the manager and the user run (plan D7). Every Gitea write here is ordinary;
privileged writes live in act.py."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import List, Optional

from . import chain, markers, memory
from .forge import Forge, ForgeError
from .model import LABELS, Plan
from .notify import Notifier
from .sessions import is_chain_locked
from .work import Work

HOME = Path(__file__).resolve().parent.parent

PLAN_SCHEMA = """{"v": 1, "parallel": 3, "prs": [
  {"id": "P1", "repo": "Owner/Repo", "issues": [1124], "branch": "feat/short-kebab-name",
   "title": "PR 标题（中文）", "after": [], "group": "", "files": ["src/area/"], "cli": "", "model": "",
   "attempt": 1, "notes": "implementation brief for the worker"}]}
- id: P1, P2 … stable across re-plans; keep ids of PRs already started or merged.
- issues: chain Issue numbers this PR delivers (one PR may deliver several; an Issue may span several PRs).
- after: ids that must MERGE before this PR starts (no stacking). group: one in-flight PR per group.
- files: predicted paths or directory prefixes; used to keep overlapping PRs apart.
- attempt: bump it to restart a PR after a triage (resets its repair and review counts).
- main_fix: true only for a PR that repairs a red main (forward fix or revert); it may merge while main is red.
- parallel: worker sessions at once. basis is stamped by plan-put."""


@dataclass
class Ctx:
    cfg: dict
    config_path: Path
    forge: Forge
    work: Work
    chain: str = ""
    shadow: bool = False
    home: Path = HOME                    # run/ lives here; tests pass a temp dir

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
        path = self.home / "run" / self.chain.replace("/", "__").replace("#", "__")
        path.mkdir(parents=True, exist_ok=True)
        return path


def chain_namespace(chain_ref: str) -> str:
    return f"chain-{chain.parse_ref(chain_ref)[1]}" if chain_ref else ""


def load(config: Optional[str] = None, chain_ref: Optional[str] = None, shadow: bool = False) -> Ctx:
    path = Path(config or os.environ.get("PWF_CONFIG") or HOME / "config.json").resolve()
    cfg = json.loads(path.read_text())
    token = json.loads(Path(cfg["secrets_file"]).read_text())["gitea"]["token"]
    ref = chain_ref or os.environ.get("PWF_CHAIN", "")
    ns = chain_namespace(ref)
    return Ctx(cfg, path, Forge(cfg["gitea_url"], token), Work(HOME / "work", cfg["gitea_url"], namespace=ns),
               ref, shadow)


def need_chain(ctx: Ctx) -> None:
    if not ctx.chain:
        raise SystemExit("no chain: pass --chain Owner/Repo#N or set PWF_CHAIN")


def label_names(issue: dict) -> List[str]:
    return [lab["name"] for lab in issue.get("labels") or []]


def take_over(ctx: Ctx, n: int) -> None:
    """Label pwf/managed, assign the operator, comment 「由 pwf 接管」 once (design §5). Safe to repeat."""
    repo = ctx.repo
    issue = ctx.forge.issue(repo, n)
    if "pwf/managed" not in label_names(issue):
        ctx.forge.add_labels(repo, n, ["pwf/managed"])
    assignees = [a["login"] for a in issue.get("assignees") or []]
    if ctx.operator not in assignees:
        ctx.forge.edit_issue(repo, n, assignees=assignees + [ctx.operator])
    comments = [chain.comment_from(d) for d in ctx.forge.comments(repo, n)]
    if not markers.find(comments, "taken", author=ctx.operator):
        ctx.forge.comment(repo, n, f"{markers.fmt('taken', root=ctx.root)}\n由 pwf 接管。所属链: #{ctx.root}\n")


def _children(ctx: Ctx) -> List[int]:
    return [d["number"] for d in ctx.forge.dependencies(ctx.repo, ctx.root) if not d.get("pull_request")]


def child_add(ctx: Ctx, n: int) -> None:
    if n not in _children(ctx):
        ctx.forge.add_dependency(ctx.repo, ctx.root, ctx.repo, n)
    take_over(ctx, n)


def child_new(ctx: Ctx, title: str, body: str) -> int:
    n = ctx.forge.create_issue(ctx.repo, title, body, labels=["pwf/managed"])["number"]
    child_add(ctx, n)
    return n


def plan_put(ctx: Ctx, text: str, summary: str, basis: str = "") -> Plan:
    """Validate, stamp the basis (explicit, $PWF_SNAPSHOT_BASIS, or current), post the plan comment on the root."""
    plan = Plan.from_json(text)
    snap = chain.read_snapshot(ctx.forge, ctx.chain, ctx.operator)
    errors = plan.validate(set(snap.children))
    errors += [f"plan PR {p.id!r}: phase 1 PRs stay in {ctx.repo}" for p in plan.prs if p.repo != ctx.repo]
    if errors:
        raise SystemExit("plan rejected:\n  " + "\n  ".join(errors))
    plan.basis = (basis or "").strip() or os.environ.get("PWF_SNAPSHOT_BASIS", "").strip() or snap.fingerprint
    plan.v = (snap.plan.v + 1) if snap.plan else 1
    ctx.forge.comment(ctx.repo, ctx.root, markers.plan_comment(plan, summary or "pworkflow 计划更新。"))
    prune_plans(ctx, snap)
    return plan


def prune_plans(ctx: Ctx, snap: Snapshot) -> int:
    """Strip the JSON of plans older than the one just replaced, so reading the root stays fast. The new plan is already
    posted, so a failed edit only leaves an old comment long; the next plan-put tries again."""
    plans = sorted((c for c in snap.root.comments
                    if c.user == ctx.operator and markers.plan_from_comment(c.body) is not None), key=lambda c: c.id)
    done = 0
    for c in plans[:-1]:                    # the newest of them is the plan just replaced: kept whole
        try:
            ctx.forge.edit_comment(ctx.repo, c.id, markers.superseded_plan(c.body))
            done += 1
        except ForgeError as exc:
            print(f"warning: old plan comment {c.id} not shortened: {exc}")
    return done


def ack(ctx: Ctx, comment_id: int, note: str = "") -> None:
    ctx.forge.comment(ctx.repo, ctx.root, f"{markers.fmt('ack', id=comment_id)}\n{note or '已处理。'}\n")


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
        ctx.forge.comment(ctx.repo, n, f"需要你决定: {markers.inert(text)}\n\n回复一条以 `/pwf answer` 开头的评论即可。\n")
    key = f"attention:{ctx.chain}:{n}:" + hashlib.sha256(text.encode()).hexdigest()[:8]
    (notifier or Notifier(ctx.cfg, ctx.rundir, ctx.shadow)).send(key, f"{ctx.repo} 工单 #{n} 需要你决定: {text}")


def memory_issue(ctx: Ctx) -> int:
    return memory.ensure(ctx.forge, ctx.cfg["memory_repo"])


def retro_done(ctx: Ctx, pr_id: str, note: str = "") -> None:
    snap = chain.read_snapshot(ctx.forge, ctx.chain, ctx.operator)
    pr = snap.prs.get(pr_id)
    if not pr:
        raise SystemExit(f"no PR for plan id {pr_id}")
    ctx.forge.comment(pr.repo, pr.number, f"{markers.fmt('retro', pr=pr_id)}\n{note or '复盘完成。'}\n")


def say(ctx: Ctx, text: str) -> None:
    ctx.forge.comment(ctx.repo, ctx.root, f"/pwf {text.strip()}\n{markers.fmt('operator')}\n")


def adopt(ctx: Ctx, repo: str, title: str, issues: List[int], body: str = "") -> str:
    """Create a chain root (pwf/chain) blocked by the given Issues. The user adds pwf/go to start it."""
    body = body or ("## 目标\n\n（由链上各工单共同交付）\n\n## 不做\n\n## 验收\n\n链上所有工单关闭。\n\n## 约束\n\n"
                    f"仓库: {repo}\n")
    root = ctx.forge.create_issue(repo, title, body, labels=["pwf/chain"])["number"]
    for n in issues:
        ctx.forge.add_dependency(repo, root, repo, n)
    return f"{repo}#{root}"


def launchd_plist(ctx: Ctx) -> bytes:
    """One LaunchAgent per chain instance: restarted after a crash or reboot, not after a clean exit (root closed)."""
    import plistlib
    label = "com.pworkflow." + ctx.chain.replace("/", ".").replace("#", ".").lower()
    log = str(ctx.rundir / "launchd.log")
    return plistlib.dumps({
        "Label": label,
        "ProgramArguments": [sys.executable, "-m", "pwf", "--config", str(ctx.config_path), "run", ctx.chain],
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
    run_root = ctx.home / "run"
    try:
        if not run_root.is_dir():
            return []
        entries = sorted(run_root.iterdir())
    except OSError:
        return []
    own = exclude if exclude is not None else (run_root / ctx.chain.replace("/", "__").replace("#", "__"))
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

    check("gitea reachable", lambda: "version " + ctx.forge.version())

    def token_user() -> str:
        who = ctx.forge.me()
        if who != ctx.operator:
            raise ValueError(f"token belongs to {who}, operator is {ctx.operator}")
        return who

    check("token user", token_user)
    for key in ("gitea_py", "workspace", "secrets_file"):
        check(key, lambda key=key: str(Path(ctx.cfg[key]).resolve(strict=True)))
    for name, spec in ctx.cfg["clis"].items():
        check(f"cli {name}", lambda spec=spec: shutil.which(spec["argv"][0]) or _missing(spec["argv"][0]))
    check("memory issue", lambda: ", ".join(f"#{i['number']} {i['state']}" for i in ctx.forge.search_issues(
        ctx.cfg["memory_repo"], ["pwf/memory"])) or "missing (created on first run)")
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
