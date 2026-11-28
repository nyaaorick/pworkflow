"""Read one chain (root Issue, children, plan, plan PRs, CI) from Gitea into a `model.Snapshot`."""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from . import markers
from .forge import Forge, repo_of
from .model import Comment, Issue, Plan, PullRequest, Snapshot

_REF = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)")
_ACTION_RUN = re.compile(r"/actions/runs/(\d+)(?:/|$)")
_RELEASE_TAG = re.compile(r"/releases/tag/")
_RED = ("failure", "error")
_IGNORED_LABEL = "pwf/attention"

Cache = Dict[Tuple[str, str, int], Any]


def parse_ref(ref: str) -> Tuple[str, int]:
    m = _REF.fullmatch(ref) if isinstance(ref, str) else None
    if not m:
        raise ValueError(f"not an Issue reference (Owner/Repo#N): {ref!r}")
    return m.group(1), int(m.group(2))


def iso_epoch(s: Optional[str]) -> float:
    """ISO 8601 -> epoch seconds. Empty -> 0.0; no zone means UTC; malformed raises ValueError."""
    if not s:
        return 0.0
    s = s.strip()
    t = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)   # 3.9 rejects "Z"
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.timestamp()


def comment_from(d: Dict[str, Any]) -> Comment:
    return Comment(id=int(d["id"]), user=(d.get("user") or {}).get("login") or "", body=d.get("body") or "",
                   created_at=d.get("created_at") or "")


def issue_from(d: Dict[str, Any], repo: str) -> Issue:
    return Issue(repo=repo, number=int(d["number"]), title=d.get("title") or "", body=d.get("body") or "",
                 state=d.get("state") or "open", labels=[lab["name"] for lab in d.get("labels") or []],
                 updated_at=d.get("updated_at") or "")


def fingerprint(root: Issue, children: Union[Dict[int, Issue], Iterable[Issue]]) -> str:
    kids = sorted(children.values() if isinstance(children, dict) else children, key=lambda c: c.number)
    payload = [root.title, root.body,
               [[c.number, c.state, sorted(set(c.labels) - {_IGNORED_LABEL}),
                 hashlib.sha256((c.title + "\n" + c.body).encode("utf-8")).hexdigest()] for c in kids]]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def latest_plan(comments: Iterable[Comment], operator: str) -> Optional[Plan]:
    """The newest valid plan written by `operator`; a malformed or foreign plan comment is skipped."""
    for c in sorted(comments, key=lambda c: c.id, reverse=True):
        if c.user != operator:
            continue
        plan = markers.plan_from_comment(c.body)
        if plan is not None:
            plan.comment_id = c.id
            return plan
    return None


def _comments(forge: Forge, cache: Cache, kind: str, repo: str, raw: Dict[str, Any]) -> List[Comment]:
    """Comments of an Issue or PR, reused while its updated_at (and comment count, when given) is unchanged."""
    key = (kind, repo, int(raw["number"]))
    sig = (raw.get("updated_at") or "", raw.get("comments"))
    hit = cache.get(key)
    if hit is not None and sig[0] and hit[0] == sig:
        return list(hit[1])
    got = [comment_from(c) for c in forge.comments(repo, key[2])]
    cache[key] = (sig, got)
    return list(got)


def _is_tag_status(forge: Forge, repo: str, status_item: Dict[str, Any], cache: Cache) -> bool:
    """True when a commit status comes from a release tag rather than a branch push."""
    url = str(status_item.get("target_url") or "")
    if _RELEASE_TAG.search(url):
        return True
    m = _ACTION_RUN.search(url)
    if not m:
        return False
    run_id = int(m.group(1))
    key = ("run_tag", repo, run_id)
    if key in cache:
        return bool(cache[key])
    actions_run = getattr(forge, "actions_run", None)
    if not callable(actions_run):
        return False
    try:
        run = actions_run(repo, run_id) or {}
    except Exception:
        return False
    path = str(run.get("path") or "")
    ref = str(run.get("ref") or "")
    is_tag = "@refs/tags/" in path or ref.startswith("refs/tags/")
    cache[key] = is_tag
    return is_tag


def _combine_states(statuses: Iterable[Dict[str, Any]]) -> str:
    states = [str(s.get("status") or "") for s in statuses]
    if not states:
        return ""
    if "failure" in states:
        return "failure"
    if "error" in states:
        return "error"
    if "pending" in states:
        return "pending"
    if "success" in states:
        return "success"
    return states[0]


def _ci(forge: Forge, repo: str, sha: str, *, ignore_tags: bool = False,
        cache: Optional[Cache] = None) -> Tuple[str, List[float]]:
    """(combined state, status update times); state is "" when the commit has no status yet."""
    status = (forge.combined_status(repo, sha) if sha else None) or {}
    statuses = status.get("statuses") or []
    if not statuses:
        return "", []
    state = status.get("state") or ""
    if ignore_tags and state not in ("success", ""):
        seen = {} if cache is None else cache
        kept = [s for s in statuses if not _is_tag_status(forge, repo, s, seen)]
        if kept and len(kept) < len(statuses):
            statuses = kept
            state = _combine_states(kept)
    return state, [t for t in (iso_epoch(s.get("updated_at")) for s in statuses) if t]


def _pull_request(forge: Forge, cache: Cache, raw: Dict[str, Any], repo: str, branch: str) -> PullRequest:
    sha = (raw.get("head") or {}).get("sha") or ""
    base = raw.get("base") or {}
    state, times = _ci(forge, repo, sha)
    mergeable = raw.get("mergeable")
    return PullRequest(
        repo=repo, number=int(raw["number"]), title=raw.get("title") or "", state=raw.get("state") or "open",
        merged=bool(raw.get("merged")), head_branch=branch, head_sha=sha,
        base_branch=base.get("ref") or "", base_sha=base.get("sha") or "",
        mergeable=mergeable if isinstance(mergeable, bool) else None, ci_state=state,
        ci_since=max(times) if times else iso_epoch(raw.get("updated_at")),
        author=(raw.get("user") or {}).get("login") or "",
        comments=_comments(forge, cache, "pr", repo, raw), merged_at=raw.get("merged_at") or "")


def read_snapshot(forge: Forge, root_ref: str, operator: str, now: Optional[float] = None,
                  cache: Optional[Cache] = None) -> Snapshot:
    repo, number = parse_ref(root_ref)
    cache = {} if cache is None else cache
    now = time.time() if now is None else now

    raw_root = forge.issue(repo, number)
    root = issue_from(raw_root, repo)
    root.comments = _comments(forge, cache, "root", repo, raw_root)

    children: Dict[int, Issue] = {}
    for raw in forge.dependencies(repo, number):
        if raw.get("pull_request") or repo_of(raw, repo).lower() != repo.lower():
            continue
        child = issue_from(raw, repo)
        if child.state == "open":
            child.comments = _comments(forge, cache, "issue", repo, raw)
        children[child.number] = child
    children = dict(sorted(children.items()))

    plan = latest_plan(root.comments, operator)
    defaults: Dict[str, str] = {}

    def default(r: str) -> str:
        if r not in defaults:
            defaults[r] = forge.default_branch(r)
        return defaults[r]

    prs: Dict[str, PullRequest] = {}
    merge_shas = set()
    for p in plan.prs if plan else []:
        raw = forge.pr_by_branch(p.repo, default(p.repo), p.branch)
        if not raw:
            continue
        prs[p.id] = _pull_request(forge, cache, raw, p.repo, p.branch)
        if prs[p.id].merged and raw.get("merge_commit_sha"):
            merge_shas.add(raw["merge_commit_sha"])

    main_sha = forge.branch_head(repo, default(repo))
    main_ci = _ci(forge, repo, main_sha, ignore_tags=True, cache=cache)[0]
    return Snapshot(root=root, children=children, plan=plan, prs=prs, fingerprint=fingerprint(root, children),
                    main_ci=main_ci, main_red_after_ours=main_ci in _RED and main_sha in merge_shas,
                    operator=operator, now=now, main_sha=main_sha)
