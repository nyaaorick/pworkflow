"""Intake: one rule on both platforms.

A chain is a root Issue labelled `pwf/chain` whose native "blocked by" dependencies are its children. Once the root
carries `pwf/go`, a child is claimed when a plan PR delivering it is about to start: a worker slot is free and every
open blocker of the child is delivered by that same PR. A claim labels the child `pwf/managed`, assigns the operator
and posts a `taken` marker naming the chain root, the profile and the Spec SHA read at that moment; the work on that
child keeps that Spec SHA when it resumes. `pwf/pause` on the root stops new claims only.

An Issue is claimed once: the first `taken` marker by the operator owns it for good. Claims of one profile and
repository are serialised by a cross-process lock and re-read under it, so two chains on this machine can never both
take one Issue; across machines the first marker still decides.

Claim states (by the operator's markers and the label):
    free         no marker, no label                    claimable
    legacy       ours without a Spec SHA, or the label alone (taken before intake existed, a crash mid-claim)
                 ours, but the next start records a Spec SHA
    ours         first marker names this root, a marker carries the Spec SHA, label present
    handed-back  first marker names this root, label removed: pworkflow keeps out (situation 9)
    elsewhere    first marker names another root: another chain owns it
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from . import markers
from .model import Comment, Issue, PlanPR, Snapshot

FREE, LEGACY, OURS, HANDED_BACK, ELSEWHERE = "free", "legacy", "ours", "handed-back", "elsewhere"
NEEDS_CLAIM = (FREE, LEGACY)
BLOCKED = (HANDED_BACK, ELSEWHERE)


def _taken(issue: Issue, operator: str) -> List[Tuple[Comment, Dict[str, str]]]:
    return sorted(markers.find(issue.comments, "taken", author=operator), key=lambda hit: hit[0].id)


def state(issue: Issue, root: int, operator: str) -> str:
    hits = _taken(issue, operator)
    if not hits:
        return LEGACY if issue.has("pwf/managed") else FREE
    if hits[0][1].get("root") != str(root):
        return ELSEWHERE
    if not issue.has("pwf/managed"):
        return HANDED_BACK
    return OURS if spec_of(issue, root, operator) else LEGACY


def spec_of(issue: Issue, root: int, operator: str) -> str:
    """The Spec SHA recorded when this chain claimed the Issue ("" when none was recorded)."""
    return next((f["spec"] for _, f in _taken(issue, operator) if f.get("root") == str(root) and f.get("spec")), "")


def pr_spec(snap: Snapshot, p: PlanPR) -> str:
    """The Spec SHA a plan PR works under: the earliest claim among its Issues that recorded one."""
    best: Optional[Tuple[int, str]] = None
    for n in p.issues:
        issue = snap.children.get(n)
        if issue is None:
            continue
        for c, f in _taken(issue, snap.operator):
            if f.get("root") == str(snap.root.number) and f.get("spec"):
                if best is None or c.id < best[0]:
                    best = (c.id, f["spec"])
                break
    return best[1] if best else ""


def unmet_blockers(issue: Issue, delivered: Iterable[int], repo: str, done: Iterable[str] = ()) -> List[str]:
    """Open blockers of `issue` that are neither delivered together with it (the same plan PR) nor `done` (chain
    children the user skipped)."""
    ok = {f"{repo}#{n}".lower() for n in delivered} | {r.lower() for r in done}
    return [ref for ref in issue.blocked_by if ref.lower() not in ok]


def blockers_met(issue: Issue, delivered: Iterable[int], repo: str, done: Iterable[str] = ()) -> bool:
    return not unmet_blockers(issue, delivered, repo, done)


def lock_path(state_dir: Path, repo: str) -> Path:
    return Path(state_dir) / "run" / ".claims" / (repo.replace("/", "__") + ".lock")


def claim(forge, repo: str, root: int, numbers: List[int], operator: str, spec_sha: str, profile: str,
          lock_file: Path) -> Tuple[bool, str]:
    """Claim `numbers` for chain `repo#root` with `spec_sha`. Every Issue is re-read under the lock first and one
    that is closed, handed back or owned elsewhere refuses the whole claim before anything is written. A write that
    fails half way leaves at most the label (state legacy), which the next start completes. Safe to repeat."""
    from .chain import comment_from, issue_from
    from .work import _get_repo_lock
    if not spec_sha:
        return False, "no Spec SHA to record"
    with _get_repo_lock(Path(lock_file)):
        fresh: Dict[int, Tuple[dict, Issue]] = {}
        for n in numbers:
            raw = forge.issue(repo, n)
            issue = issue_from(raw, repo)
            issue.comments = [comment_from(d) for d in forge.comments(repo, n)]
            st = state(issue, root, operator)
            if issue.state != "open":
                return False, f"#{n} is closed"
            if st in BLOCKED:
                return False, f"#{n} is {st}"
            fresh[n] = (raw, issue)
        for n, (raw, issue) in fresh.items():
            if state(issue, root, operator) == OURS:
                continue
            if not issue.has("pwf/managed"):
                forge.add_labels(repo, n, ["pwf/managed"])
            assignees = [a.get("login") for a in raw.get("assignees") or [] if a.get("login")]
            if operator not in assignees:
                forge.edit_issue(repo, n, assignees=assignees + [operator])
            mark = markers.fmt("taken", root=root, spec=spec_sha, profile=profile)
            note = f"Claimed by pworkflow ({profile}) for chain #{root}, Spec `{spec_sha[:12]}`."
            forge.comment(repo, n, f"{mark}\n{note}\n")
            first = _taken(Issue(repo, n, "", "", "open", comments=[comment_from(d) for d in forge.comments(repo, n)]),
                           operator)
            if first and first[0][1].get("root") != str(root):
                return False, f"#{n} was claimed by chain #{first[0][1].get('root')} first"
    return True, "claimed " + ", ".join(f"#{n}" for n in numbers)
