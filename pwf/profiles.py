"""Two fixed profiles: `company` runs on Gitea, `personal` on GitHub.

Configuration. The top level of config.json holds the settings both profiles share (`clis`, `roles`, `timeouts`,
`policy`, `tick_seconds`) and, for backward compatibility, the company profile's own keys (`gitea_url`,
`secrets_file`, `operator`, ...). `profiles.company` may override them; `profiles.personal` holds the personal
profile and never inherits a company key, so one profile can never use the other's credentials, Spec or operator.

State. Each profile has its own state directory holding `run/` (sessions, logs, locks, claims) and `work/` (clones,
worktrees, Spec trees): company keeps the legacy `<pworkflow>/run` and `<pworkflow>/work`, personal defaults to
`<pworkflow>/profiles/personal`. `profiles/active.json` names the profile new commands use; a chain that has run is
bound to its profile by `run/<chain>/profile.json` and keeps it whatever the active profile is later.

Spec. Company always uses its own Spec. A personal Spec is (repository, branch, directory): `spec_repo` @
`spec_branch`, the whole repository; or, with `spec_dir` and no `spec_repo`, that directory of the chain's own root
repository. With neither set it is `spec/` (SPEC_DIR): one place for every project. Both can be set per repository in `repos[<repo>]`; a chain
takes the Spec of its root's repository. A personal chain's binding records the Spec it started with, and the chain
keeps it whatever the configuration says later, since every SHA it has recorded is a commit of that repository.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLATFORMS = {"company": "gitea", "personal": "github"}
SHARED_KEYS = ("clis", "roles", "timeouts", "policy", "tick_seconds")
# What loading a profile needs; the rest (company: workspace, gitea_py, spec_repo, memory_repo) is checked by doctor
# and read where it is used, as before profiles existed.
_REQUIRED = {"gitea": ("gitea_url", "secrets_file", "operator"),
             "github": ("operator", "spec_repo")}
SPEC_DIR = "spec"                    # where a personal project keeps its Spec unless the configuration says otherwise
_GITHUB_DEFAULTS = {"api_url": "https://api.github.com", "git_url": "https://github.com", "spec_branch": "main",
                    "merge_method": "squash", "repos": {}}
MERGE_METHODS = ("squash", "merge", "rebase")
_REPO_KEYS = {"auto_merge", "ci", "merge_method", "verify", "spec_repo", "spec_branch", "spec_dir", "review_guide"}
_SPEC_KEYS = ("spec_repo", "spec_branch", "spec_dir")
_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_DIR_PART = re.compile(r"^[A-Za-z0-9_.-]+$")
_PLACEHOLDER = re.compile(r"^<.*>$")
_ASKPASS = """#!/bin/sh
# pworkflow: answers Git's credential prompts from the profile's token only (credential helpers are disabled).
case "$1" in
  Username*) printf '%s\\n' "${PWF_GIT_USERNAME:-x-access-token}" ;;
  *) printf '%s\\n' "$PWF_GIT_TOKEN" ;;
esac
"""


class ProfileError(ValueError):
    """The profile is unknown, not configured, incomplete, or the chain's binding is ambiguous."""


def platform(name: str) -> str:
    if name not in PLATFORMS:
        raise ProfileError(f"unknown profile {name!r}; expected one of {', '.join(PLATFORMS)}")
    return PLATFORMS[name]


def configured(cfg: Dict[str, Any]) -> List[str]:
    """Profiles this configuration defines (company also through the legacy top-level keys)."""
    extra = cfg.get("profiles") or {}
    out = []
    if "company" in extra or "gitea_url" in cfg:
        out.append("company")
    if "personal" in extra:
        out.append("personal")
    return out


def _unfilled(value: Any) -> bool:
    return value in (None, "") or (isinstance(value, str) and bool(_PLACEHOLDER.match(value.strip())))


def effective(cfg: Dict[str, Any], name: str) -> Dict[str, Any]:
    """The configuration one profile runs with; raises ProfileError when it is missing or incomplete."""
    kind = platform(name)
    extra = cfg.get("profiles") or {}
    if name not in configured(cfg):
        raise ProfileError(f"profile {name!r} is not configured (add profiles.{name} to the config)")
    own = dict(extra.get(name) or {})
    if own.get("platform", kind) != kind:
        raise ProfileError(f"profile {name!r} always runs on {kind}, not {own['platform']!r}")
    if name == "company":
        base = {k: v for k, v in cfg.items() if k not in ("profiles", "profile")}
        if "spec_dir" in {**base, **own}:
            raise ProfileError("spec_dir is personal only (profiles.personal): company always uses its own Spec")
    else:
        base = {k: cfg[k] for k in SHARED_KEYS if k in cfg}
        base.update(_GITHUB_DEFAULTS, repos={})
    out = {**base, **own, "profile": name, "platform": kind}
    if kind == "github":
        if "spec_dir" not in out and _unfilled(out.get("spec_repo")) and not out.get("spec_repo"):
            out["spec_dir"] = SPEC_DIR
        if "spec_dir" in out:
            out["spec_dir"] = _check_dir(f"profile {name!r}: spec_dir", out["spec_dir"])
            if _unfilled(out.get("spec_repo")):
                out["spec_repo"] = ""                 # in-repository Spec: each chain's root repository
        if _unfilled(out.get("memory_repo")):
            out["memory_repo"] = ""                       # each chain's lessons: an Issue of its root's repository
        if not out.get("token_env") and _unfilled(out.get("secrets_file")):
            raise ProfileError(f"profile {name!r} needs token_env or secrets_file (a JSON file with github.token)")
        if out.get("merge_method") not in MERGE_METHODS:
            raise ProfileError(f"profile {name!r}: merge_method must be one of {', '.join(MERGE_METHODS)}")
    missing = [k for k in _REQUIRED[kind] if _unfilled(out.get(k))
               and not (k == "spec_repo" and kind == "github" and out.get("spec_dir"))]
    if missing:
        raise ProfileError(f"profile {name!r} is missing: {', '.join(missing)} (fill them in the config)")
    _check_repos(name, out.get("repos"), kind)
    return out


def _check_dir(where: str, value: Any) -> str:
    """A Spec directory: relative, inside the repository, no `.`/`..`/`.git` part; returned without slashes at
    either end."""
    parts = value.strip().strip("/").split("/") if isinstance(value, str) and not _unfilled(value) else []
    if not parts or not all(_DIR_PART.match(x) and x not in (".", "..", ".git") for x in parts) \
            or value.strip().startswith("/"):
        raise ProfileError(f"{where} must be a directory inside the repository, such as \"spec\"")
    return "/".join(parts)


def _check_repos(name: str, repos: Any, kind: str = "github") -> None:
    """`repos` is {"owner/repo": {"auto_merge": bool, "ci": bool, "merge_method": str, "verify": [str],
    "spec_repo": "owner/repo", "spec_branch": str, "spec_dir": str, "review_guide": str}};
    the Spec keys and local review guide are personal only."""
    if repos in (None, {}):
        return
    if not isinstance(repos, dict):
        raise ProfileError(f"profile {name!r}: repos must be an object keyed by owner/repo")
    for repo, rs in repos.items():
        where = f"profile {name!r}: repos[{repo!r}]"
        if not isinstance(rs, dict):
            raise ProfileError(f"{where} must be an object")
        unknown = set(rs) - _REPO_KEYS
        if unknown:
            raise ProfileError(f"{where}: unknown keys {sorted(unknown)}")
        spec_keys = [k for k in _SPEC_KEYS if k in rs]
        if spec_keys and kind != "github":
            raise ProfileError(f"{where}: {', '.join(spec_keys)}: profile {name!r} always uses its own Spec")
        if "spec_repo" in rs and (not isinstance(rs["spec_repo"], str) or _unfilled(rs["spec_repo"])
                                  or not _REPO_NAME.match(rs["spec_repo"])):
            raise ProfileError(f"{where}.spec_repo must be owner/repo (fill it in or remove it)")
        if "spec_branch" in rs and (not isinstance(rs["spec_branch"], str) or not rs["spec_branch"].strip()
                                    or _unfilled(rs["spec_branch"])):
            raise ProfileError(f"{where}.spec_branch must be a branch name")
        if "spec_dir" in rs:
            _check_dir(f"{where}.spec_dir", rs["spec_dir"])           # validated here, normalised by spec_of
        for key in ("auto_merge", "ci"):
            if key in rs and not isinstance(rs[key], bool):
                raise ProfileError(f"{where}.{key} must be true or false")
        if "merge_method" in rs and rs["merge_method"] not in MERGE_METHODS:
            raise ProfileError(f"{where}.merge_method must be one of {', '.join(MERGE_METHODS)}")
        verify = rs.get("verify", [])
        if not isinstance(verify, list) or not all(isinstance(c, str) for c in verify):
            raise ProfileError(f"{where}.verify must be a list of commands")
        if "review_guide" in rs:
            guide = rs["review_guide"]
            if kind != "github" or not isinstance(guide, str) or not Path(guide).expanduser().is_absolute():
                raise ProfileError(f"{where}.review_guide must be an absolute local path on a personal profile")


# ---- state directories, the active profile and chain bindings --------------------------------------------------

def state_dir(home: Path, eff: Dict[str, Any]) -> Path:
    raw = eff.get("state_dir")
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else Path(home) / path
    return Path(home) if eff.get("profile", "company") == "company" else Path(home) / "profiles" / eff["profile"]


def chain_dirname(ref: str) -> str:
    return ref.replace("/", "__").replace("#", "__")


def _active_path(home: Path) -> Path:
    return Path(home) / "profiles" / "active.json"


def active(home: Path, cfg: Dict[str, Any]) -> str:
    """The profile new commands use: profiles/active.json, else the config's `profile`, else company."""
    try:
        name = json.loads(_active_path(home).read_text(encoding="utf-8")).get("profile")
    except (OSError, ValueError, AttributeError):
        name = None
    if name in PLATFORMS:
        return name
    name = cfg.get("profile")
    return name if name in PLATFORMS else "company"


def set_active(home: Path, name: str, cfg: Optional[Dict[str, Any]] = None) -> str:
    """Switch the profile new commands use. Chains already started keep their own profile."""
    platform(name)
    if cfg is not None:
        effective(cfg, name)                          # refuse to switch to a profile that cannot run
    path = _active_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"profile": name}) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return name


def _binding(rundir: Path) -> Optional[Dict[str, Any]]:
    try:
        rec = json.loads((Path(rundir) / "profile.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def bind(rundir: Path, eff: Dict[str, Any], chain_ref: str) -> None:
    """Record once which profile (and platform) a chain runs under; a personal chain also records its Spec (a
    binding written before Specs were recorded gets it added once)."""
    path = Path(rundir) / "profile.json"
    rec = _binding(rundir) if path.exists() else None
    if path.exists() and (eff["platform"] != "github" or rec is None or rec.get("spec_repo")):
        return
    if rec is None:
        url = eff.get("gitea_url") if eff["platform"] == "gitea" else eff.get("api_url")
        rec = {"profile": eff["profile"], "platform": eff["platform"], "url": url,
               "operator": eff.get("operator"), "chain": chain_ref}
    if eff["platform"] == "github":
        rec.update(spec_repo=eff.get("spec_repo"), spec_branch=eff.get("spec_branch") or "main",
                   spec_dir=eff.get("spec_dir") or "")
    tmp = path.with_name(f"profile.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def spec_of(eff: Dict[str, Any], repo: str) -> Tuple[str, str, str]:
    """The Spec (repository, branch, directory) configured for chains whose root is in `repo`; directory "" is the
    whole repository. Personal, first match: `repos[<repo>].spec_repo` (its `spec_branch` there, else main; its
    `spec_dir` there, else the whole repository); `repos[<repo>].spec_dir`: that directory of `repo` itself; else the
    profile's `spec_repo`, or with `spec_dir` and no `spec_repo` that directory of `repo`, on `spec_branch`
    (`repos[<repo>].spec_branch` alone replaces it). Company: always its own, whole."""
    if eff.get("platform") != "github":
        return eff.get("spec_repo") or "", eff.get("spec_branch") or "main", ""
    rs = repo_settings(eff, repo) if repo else {}
    own_dir = str(rs.get("spec_dir") or "").strip().strip("/")
    if rs.get("spec_repo"):
        return rs["spec_repo"], rs.get("spec_branch") or "main", own_dir
    if own_dir:
        return repo, rs.get("spec_branch") or "main", own_dir
    branch = rs.get("spec_branch") or eff.get("spec_branch") or "main"
    return eff.get("spec_repo") or repo, branch, eff.get("spec_dir") or ""


def spec_label(spec: Tuple[str, str, str]) -> str:
    """`owner/repo@branch`, with ` dir/` for a Spec directory; a repository of "" reads as each chain's own."""
    repo, branch, folder = spec
    return f"{repo or '<each repository>'}@{branch}" + (f" {folder}/" if folder else "")


def for_chain(eff: Dict[str, Any], state: Path, chain_ref: str) -> Dict[str, Any]:
    """`eff` with the Spec a personal chain runs with: the one its binding recorded (a started chain keeps it), else
    the one configured for its root's repository (`spec_of`). Where the two differ, `spec_config` holds what the
    configuration says now, so status and logs can show it. Company: `eff` as it is."""
    if eff.get("platform") != "github" or not chain_ref:
        return eff
    configured_spec = spec_of(eff, chain_ref.rsplit("#", 1)[0])
    rec = _binding(Path(state) / "run" / chain_dirname(chain_ref))
    if rec and rec.get("profile") == eff.get("profile") and rec.get("spec_repo"):
        spec = (str(rec["spec_repo"]), str(rec.get("spec_branch") or "main"), str(rec.get("spec_dir") or ""))
    else:
        spec = configured_spec
    out = {**eff, "spec_repo": spec[0], "spec_branch": spec[1], "spec_dir": spec[2],
           "memory_repo": eff.get("memory_repo") or chain_ref.rsplit("#", 1)[0]}
    if spec != configured_spec:
        out["spec_config"] = list(configured_spec)
    return out


def bound(cfg: Dict[str, Any], home: Path, chain_ref: str) -> List[str]:
    """Profiles that have run this chain: a `profile.json` in its run directory (company chains started before
    profiles existed: their run lock)."""
    out = []
    for name in configured(cfg):
        try:
            eff = effective(cfg, name)
        except ProfileError:
            continue
        d = state_dir(home, eff) / "run" / chain_dirname(chain_ref)
        if (d / "profile.json").exists() or (name == "company" and (d / "lock").exists()):
            out.append(name)
    return out


def resolve(cfg: Dict[str, Any], home: Path, chain_ref: str = "", explicit: str = "") -> str:
    """Explicit choice (--profile, $PWF_PROFILE) > the chain's binding > the active profile."""
    if explicit:
        platform(explicit)
        return explicit
    if chain_ref:
        names = bound(cfg, home, chain_ref)
        if len(names) > 1:
            raise ProfileError(f"{chain_ref} has run under {' and '.join(names)}; pass --profile")
        if names:
            return names[0]
    return active(home, cfg)


def local_chains(cfg: Dict[str, Any], home: Path, name: str) -> List[Dict[str, Any]]:
    """Chains bound to a profile on this machine, with whether an instance holds their lock (read-only)."""
    from .sessions import is_chain_locked
    try:
        root = state_dir(home, effective(cfg, name)) / "run"
        entries = sorted(root.iterdir()) if root.is_dir() else []
    except (ProfileError, OSError):
        return []
    out = []
    for d in entries:
        try:
            info = json.loads((d / "profile.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {"profile": "company"} if name == "company" and (d / "lock").exists() else None
        if isinstance(info, dict) and info.get("profile") == name:
            ref = str(info.get("chain") or "") or "#".join(d.name.rsplit("__", 1)).replace("__", "/", 1)
            out.append({"ref": ref, "running": is_chain_locked(d)})
    return out


# ---- credentials -----------------------------------------------------------------------------------------------

def _secret(path: str, key: str, name: str) -> str:
    try:
        value = json.loads(Path(path).expanduser().read_text())[key]["token"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ProfileError(f"profile {name!r}: no {key}.token in {path} ({type(exc).__name__})") from None
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(f"profile {name!r}: {key}.token in {path} is empty")
    return value.strip()


def token(eff: Dict[str, Any]) -> str:
    """The profile's own API token: Gitea `secrets_file` → gitea.token; GitHub `token_env` or `secrets_file` →
    github.token. Never another profile's."""
    name = eff.get("profile", "company")
    if eff["platform"] == "gitea":
        return _secret(eff["secrets_file"], "gitea", name)
    env = eff.get("token_env")
    if env:
        value = os.environ.get(env, "").strip()
        if value:
            return value
        if _unfilled(eff.get("secrets_file")):
            raise ProfileError(f"profile {name!r}: ${env} is empty")
    return _secret(eff["secrets_file"], "github", name)


def git_env(eff: Dict[str, Any], state: Path, secret: str) -> Dict[str, str]:
    """Environment for Git over HTTPS. GitHub: the profile's token through an askpass script with every credential
    helper disabled, so the system keychain's account is never used. Gitea keeps its existing setup."""
    if eff["platform"] != "github":
        return {}
    script = Path(state) / "askpass.sh"
    if not script.exists() or script.read_text() != _ASKPASS:
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(_ASKPASS)
    os.chmod(script, 0o700)
    return {"GIT_ASKPASS": str(script), "PWF_GIT_USERNAME": "x-access-token", "PWF_GIT_TOKEN": secret,
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": ""}


# ---- per-repository rules --------------------------------------------------------------------------------------

def repo_settings(eff: Dict[str, Any], repo: str) -> Dict[str, Any]:
    repos = eff.get("repos") or {}
    hit = repos.get(repo)
    if hit is None:
        hit = next((v for k, v in repos.items() if k.lower() == (repo or "").lower()), None)
    return dict(hit or {})


def merge_method(eff: Dict[str, Any], repo: str) -> str:
    method = repo_settings(eff, repo).get("merge_method") or eff.get("merge_method") or "squash"
    if method not in MERGE_METHODS:
        raise ProfileError(f"{repo}: merge_method must be one of {', '.join(MERGE_METHODS)}")
    return method


def verify_commands(eff: Dict[str, Any], repo: str) -> List[str]:
    cmds = repo_settings(eff, repo).get("verify") or []
    return [c for c in cmds if isinstance(c, str) and c.strip()]


def policy(eff: Dict[str, Any], repo: str) -> Dict[str, Any]:
    """The Policy fields a profile sets for one repository. Company: CI required, merge allowed, one review per PR
    carried to later heads (Spec v2.18i), and after a FAIL the repaired head merges on green CI without a second review
    (user 2026-12-03). Personal: CI only where `repos[<repo>].ci` is true, merge only where `repos[<repo>].auto_merge`
    is true, local CI must pass on the current merge candidate, and every repaired head is reviewed again."""
    if eff.get("platform", "gitea") != "github":
        return {"require_ci": True, "auto_merge": True, "local_ci": False, "one_review": True}
    rs = repo_settings(eff, repo)
    return {"require_ci": rs.get("ci") is True, "auto_merge": rs.get("auto_merge") is True,
            "local_ci": True, "one_review": False}
