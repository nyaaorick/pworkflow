"""Shared data contracts. Every module imports these; nothing here does I/O.

All facts come from Gitea (Snapshot) or from Git and the session table (LocalFacts). `state.decide` turns them into
Actions; the loop executes Actions.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Set

LABELS = ("pwf/chain", "pwf/go", "pwf/pause", "pwf/managed", "pwf/skip", "pwf/attention", "pwf/memory")
LABEL_COLORS = {"pwf/chain": "#1d76db", "pwf/go": "#0e8a16", "pwf/pause": "#fbca04", "pwf/managed": "#5319e7",
                "pwf/skip": "#cccccc", "pwf/attention": "#d93f0b", "pwf/memory": "#006b75"}

ROLES = ("manager", "implementer", "reviewer")
REPAIR_KINDS = ("review", "ci", "conflict")
VERDICTS = ("PASS", "CONDITIONAL", "FAIL")

# Action kinds and their `data`:
#   stop_all      {}                                   stop every session; root closed or pwf/go removed
#   stop          {"key": session key}                 a session whose PR left the plan / Issue was closed or handed back
#   manager       {"events": [event keys]}             wake the manager (see state.py for event keys)
#   claim         {"claim": [numbers]}                 claim the Issues of an existing PR before review
#   start_impl    {"claim": [numbers]} (optional)      new implementer session for a plan PR; the loop claims the
#                                                      listed Issues first (intake.py) and starts nothing if it cannot
#   push_open_pr  {}                                   push the local branch, open the PR if none
#   check_ci      {}                                   run local CI for the current merge candidate
#   review        {"sha": head}                        reviewer session for the PR head
#   repair        {"kind": review|ci|conflict, "sha": head}   implementer session repairing the PR
#   merge         {"sha": head}                        privileged: bot approval + merge
#   close_issues  {"issues": [numbers]}                privileged: close Issues whose every plan PR merged
#   refire_ci     {"sha": head}                        close and reopen the PR once so CI runs again
#   handback      {"issues": [numbers], "why": text}   remove pwf/managed, stop work on that PR
#   attention     {"issue": number, "text": text}      add pwf/attention and notify the user
#   notify        {"key": dedupe key, "text": text}    one local alert log entry per key
ACTION_KINDS = ("stop_all", "stop", "manager", "claim", "start_impl", "push_open_pr", "check_ci", "review", "repair", "merge",
                "close_issues", "refire_ci", "handback", "attention", "notify")

_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH = re.compile(r"^(?![/-])(?!.*//)(?!.*\.\.)(?!.*@\{)[A-Za-z0-9._/-]{1,120}(?<![/.])$")


@dataclass
class Comment:
    id: int
    user: str
    body: str
    created_at: str = ""


@dataclass
class Issue:
    repo: str                     # "Owner/Repo"
    number: int
    title: str
    body: str
    state: str                    # "open" | "closed"
    labels: List[str] = field(default_factory=list)
    updated_at: str = ""
    comments: List[Comment] = field(default_factory=list)   # loaded for the root and for open children
    blocked_by: List[str] = field(default_factory=list)      # open native blockers ("Owner/Repo#n"); read only for
                                                             # open children not yet claimed (intake.py)

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.number}"

    def has(self, label: str) -> bool:
        return label in self.labels


@dataclass
class PullRequest:
    repo: str
    number: int
    title: str
    state: str                    # "open" | "closed"
    merged: bool
    head_branch: str
    head_sha: str
    base_branch: str
    base_sha: str
    mergeable: Optional[bool]     # None while Gitea is still computing
    ci_state: str                 # combined status: success | pending | failure | error | "" (no status yet)
    ci_since: float               # epoch seconds of the newest status, else of the PR's last update
    author: str
    comments: List[Comment] = field(default_factory=list)
    merged_at: str = ""
    merge_state: str = ""         # GitHub mergeable_state (clean, unstable, blocked, behind, dirty, ...); "" on Gitea
    needs_approval: bool = False  # the platform's rules want an approving review the PR does not have yet
    body: str = ""


@dataclass
class PlanPR:
    id: str                       # "P1"
    repo: str
    issues: List[int]
    branch: str
    title: str
    after: List[str] = field(default_factory=list)   # plan PR ids that must merge first (no stacking, plan D4)
    group: str = ""               # conflict group: one in-flight PR per group
    files: List[str] = field(default_factory=list)   # predicted files or directories (prefix match)
    cli: str = ""                 # preferred implementer CLI; "" = role default
    model: str = ""
    attempt: int = 1              # bumped by the manager after a triage; resets the per-attempt repair limits only
    notes: str = ""               # implementation brief from the manager
    main_fix: bool = False        # repairs a red main (forward fix or revert): may merge while main is red
    replaces: List[str] = field(default_factory=list)   # ids of earlier PRs whose work this one takes over
    carried: int = 0              # failed reviews those PRs had spent; stamped by plan-put (budget.py)
    lines: int = 0                # the manager's estimate of its size (size.py); 0 = none given
    hold: bool = False            # collecting work (review follow-ups): starts once nothing else is moving


@dataclass
class Plan:
    prs: List[PlanPR]
    parallel: int = 3             # worker sessions (implementer + reviewer) at once, set by the manager
    basis: str = ""               # chain fingerprint the plan was made on
    v: int = 1
    comment_id: int = 0           # the root comment holding it; not serialized
    retired: List[str] = field(default_factory=list)    # ids dropped on purpose, with no PR taking over

    def get(self, pr_id: str) -> Optional[PlanPR]:
        return next((p for p in self.prs if p.id == pr_id), None)

    def to_dict(self) -> Dict[str, Any]:
        prs = [asdict(p) for p in self.prs]
        for raw in prs:                       # left out when empty: a runner without these fields still reads the plan
            for key in ("replaces", "carried", "lines", "hold"):
                if not raw[key]:
                    del raw[key]
        out = {"v": self.v, "parallel": self.parallel, "basis": self.basis, "prs": prs}
        return {**out, "retired": list(self.retired)} if self.retired else out

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=1)

    @classmethod
    def from_json(cls, data: Any) -> "Plan":
        """Accept a JSON string or a dict. Raises ValueError on a malformed plan (unknown fields included)."""
        if isinstance(data, (str, bytes)):
            try:
                data = json.loads(data)
            except json.JSONDecodeError as exc:
                raise ValueError(f"plan is not JSON: {exc}") from None
        if not isinstance(data, dict) or not isinstance(data.get("prs"), list):
            raise ValueError("plan needs a 'prs' list")
        known = set(PlanPR.__dataclass_fields__)
        prs = []
        for raw in data["prs"]:
            if not isinstance(raw, dict):
                raise ValueError("each plan PR must be an object")
            extra = set(raw) - known
            if extra:
                raise ValueError(f"unknown plan PR fields: {sorted(extra)}")
            try:
                prs.append(PlanPR(**raw))
            except TypeError as exc:
                raise ValueError(f"plan PR {raw.get('id')!r}: {exc}") from None
        return cls(prs=prs, parallel=int(data.get("parallel", 3)), basis=str(data.get("basis", "")),
                   v=int(data.get("v", 1)), retired=data.get("retired") or [])

    def validate(self, children: Optional[set] = None) -> List[str]:
        """Return every problem found (empty list = valid). `children`: Issue numbers of the chain."""
        errors: List[str] = []
        if self.parallel < 1:
            errors.append("parallel must be at least 1")
        ids = [p.id for p in self.prs]
        if len(set(ids)) != len(ids):
            errors.append("plan PR ids must be unique")
        branches = [p.branch for p in self.prs]
        if len(set(branches)) != len(branches):
            errors.append("plan PR branches must be unique")
        for p in self.prs:
            where = f"plan PR {p.id!r}"
            if not isinstance(p.id, str) or not _ID.match(p.id):
                errors.append(f"{where}: id must match {_ID.pattern}")
            if not isinstance(p.repo, str) or not _REPO.match(p.repo):
                errors.append(f"{where}: repo must be Owner/Repo")
            if not isinstance(p.branch, str) or not _BRANCH.match(p.branch) or p.branch in ("main", "master"):
                errors.append(f"{where}: invalid branch {p.branch!r}")
            if not p.title or not isinstance(p.title, str):
                errors.append(f"{where}: title required")
            if not p.issues or not all(isinstance(n, int) and n > 0 for n in p.issues):
                errors.append(f"{where}: issues must be a non-empty list of Issue numbers")
            elif children is not None and not set(p.issues) <= set(children):
                errors.append(f"{where}: issues outside the chain: {sorted(set(p.issues) - set(children))}")
            if not isinstance(p.main_fix, bool):
                errors.append(f"{where}: main_fix must be true or false")
            if not isinstance(p.attempt, int) or p.attempt < 1:
                errors.append(f"{where}: attempt must be a positive integer")
            for dep in p.after:
                if dep not in ids:
                    errors.append(f"{where}: after names unknown PR {dep!r}")
            if not all(isinstance(f, str) for f in p.files) or not all(isinstance(a, str) for a in p.after):
                errors.append(f"{where}: files and after must be lists of strings")
            if type(p.lines) is not int or p.lines < 0:
                errors.append(f"{where}: lines must be a number of changed lines")
            if not isinstance(p.hold, bool):
                errors.append(f"{where}: hold must be true or false")
            if not isinstance(p.replaces, list) or not all(isinstance(r, str) for r in p.replaces):
                errors.append(f"{where}: replaces must be a list of PR ids")
            elif p.id in p.replaces:
                errors.append(f"{where}: a PR cannot replace itself")
        if not isinstance(self.retired, list) or not all(isinstance(r, str) for r in self.retired):
            errors.append("retired must be a list of PR ids")
        if not errors and _has_cycle({p.id: list(p.after) for p in self.prs}):
            errors.append("plan PR 'after' dependencies form a cycle")
        return errors


def _has_cycle(graph: Dict[str, List[str]]) -> bool:
    state: Dict[str, int] = {}

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        if any(visit(n) for n in graph.get(node, [])):
            return True
        state[node] = 2
        return False

    return any(visit(n) for n in graph)


@dataclass
class Snapshot:
    root: Issue                           # with comments
    children: Dict[int, Issue]            # the root's native dependencies, same repository (phase 1)
    plan: Optional[Plan]
    prs: Dict[str, PullRequest]           # plan PR id -> its PR, found by head branch; absent when none exists
    fingerprint: str
    main_ci: str                          # combined status of the root repository's default branch head
    main_red_after_ours: bool             # main is red and its head commit merged one of our plan PRs
    operator: str                         # login whose "/pwf" comments are user insertions
    now: float
    main_sha: str = ""                    # commit SHA of the root repository's default branch head


@dataclass
class Session:
    key: str                              # "impl:P1" | "review:P1" | "manager"
    role: str                             # manager | implementer | reviewer
    pr: str                               # plan PR id; "" for the manager
    attempt: int
    cli: str
    model: str
    pid: int
    started: float
    timeout: float                        # seconds
    log: str                              # path of the combined stdout/stderr log
    exitfile: str                         # path the wrapper writes the exit code to
    cwd: str
    kind: str = ""                        # implementer: new|review|ci|conflict; manager: comma-joined events


@dataclass
class LocalFacts:
    ahead: Dict[str, int] = field(default_factory=dict)          # PR id -> local commits not on origin/main
    delivered: Dict[str, bool] = field(default_factory=dict)     # PR id -> the worker wrote pr.md (title + body)
    unpushed: Dict[str, bool] = field(default_factory=dict)      # PR id -> local head not on the remote branch
    local_ci: Dict[str, str] = field(default_factory=dict)       # PR id -> local result for the current base and head
    lines: Dict[str, int] = field(default_factory=dict)          # PR id -> real size of its branch (size.py)
    files: Dict[str, List[str]] = field(default_factory=dict)    # PR id -> real changed files of its branch
    foreign_push: Dict[str, bool] = field(default_factory=dict)  # PR id -> remote head not from our local branch
    failures: Dict[str, int] = field(default_factory=dict)       # "role:prid:attempt" -> failed sessions
    manager_failures: Dict[str, int] = field(default_factory=dict)   # event key -> failed manager sessions
    questions: Dict[str, str] = field(default_factory=dict)      # PR id -> worker question awaiting the manager
    merge_held: Set[str] = field(default_factory=set)            # PR ids currently in merge_backoff for their head
    peer_files: List[str] = field(default_factory=list)          # files touched by live sibling chains on the repo
    peer_branches: Set[str] = field(default_factory=set)         # branches claimed by live sibling chains on the repo


@dataclass
class Policy:
    max_repairs: int = 2                  # per repair kind and per review FAIL, at one attempt
    max_failed_reviews: int = 4           # per PR across attempts and the PRs it replaces (budget.py); 0 = no limit
    pr_lines_min: int = 800               # the size a plan aims for (size.py): advice to the manager, never a gate
    pr_lines_max: int = 1200
    pr_lines_oversize: int = 2400         # above it the manager judges the PR before its first review; 0 = never
    max_session_failures: int = 2
    ci_stuck_minutes: int = 60
    max_manager_failures: int = 2
    max_infra_reruns: int = 2             # per PR head (and per main SHA) before falling back to AI / giving up
    infra_rerun_cooldown_seconds: float = 300.0  # minimum wait on stale status after a rerun before acting again
    min_free_gb: float = 5.0              # suppress start_impl when free disk on rundir drops below this
    max_merges_per_tick: int = 0          # 0 = unlimited; when > 0, cap merges per tick
    # Set by the profile (profiles.policy), not by config "policy": company keeps the Spec v2.18i flow.
    require_ci: bool = True               # CI must be green before a merge (personal: per repository, default off)
    auto_merge: bool = True               # pworkflow may merge (personal: only repositories allowed in config)
    local_ci: bool = False                # personal: run local CI for the current merge candidate
    one_review: bool = True               # a repaired head after a FAIL merges on green CI, no second review (personal: off)


@dataclass
class Action:
    kind: str
    pr: str = ""                          # plan PR id
    reason: str = ""                      # short English reason, for the log
    data: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in ACTION_KINDS:
            raise ValueError(f"unknown action kind {self.kind!r}")


def failure_key(role: str, pr: str, attempt: int) -> str:
    return f"{role}:{pr}:{attempt}"
