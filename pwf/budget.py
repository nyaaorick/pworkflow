"""The failure budget of a plan PR: failed reviews counted across its attempts and across the PRs it replaces.

One failed review is one PR head with a FAIL whose next step is not `environment` (the review or a check could not run
for a reason outside the change). The same head failing twice counts once. `plan-put` stamps `PlanPR.carried` with
what the PRs named in `replaces` had already spent, so a new PR, a new Issue or a bumped attempt never resets it. Only
a person adds to it (`pwf grant`).
"""
from __future__ import annotations

import hashlib
import json
from typing import Dict, Iterable, List, Optional, Set

from . import markers
from .model import Comment, Issue, PlanPR, Snapshot

VERDICTS = ("PASS", "CONDITIONAL", "FAIL")
ACTIONS = ("fix", "redesign", "environment")


def reviews(comments: Iterable[Comment], operator: str, pr_id: str) -> List[Dict[str, str]]:
    """The fields of every review decision of plan PR `pr_id`, oldest first, at any attempt."""
    return [f for _, f in markers.find(comments, "review", author=operator, pr=pr_id) if f.get("verdict") in VERDICTS]


def action(review: Dict[str, str]) -> str:
    return review.get("action") if review.get("action") in ACTIONS else "fix"


def failed_heads(found: Iterable[Dict[str, str]]) -> int:
    return len({f.get("sha") for f in found if f["verdict"] == "FAIL" and action(f) != "environment"})


def blocked_rounds(found: Iterable[Dict[str, str]]) -> int:
    """Reviews the environment stopped, one per head and attempt."""
    return len({(f.get("sha"), f.get("attempt")) for f in found
                if f["verdict"] == "FAIL" and action(f) == "environment"})


def granted(root_comments: Iterable[Comment], operator: str, pr_id: str) -> int:
    return sum(int(f["n"]) for _, f in markers.find(root_comments, "grant", author=operator, pr=pr_id)
               if f.get("n", "").isdigit())


def spent(p: PlanPR, found: Iterable[Dict[str, str]], grants: int) -> int:
    return max(0, p.carried + failed_heads(found) - grants)


def partial_issues(snap: Optional[Snapshot], p: PlanPR) -> Set[int]:
    """Issues shared by `p` and at least one other unmerged PR in the plan (must not carry `Closes #n`)."""
    if not snap or not snap.plan:
        return set()
    out: Set[int] = set()
    for n in p.issues:
        others = [q for q in snap.plan.prs if q.id != p.id and n in q.issues]
        if any(not (snap.prs.get(q.id) and snap.prs[q.id].merged) for q in others):
            out.add(n)
    return out


def scope(issues: Iterable[Optional[Issue]], partial: Iterable[int] = ()) -> str:
    """A hash of what a review judged the PR against: the title and body of each Issue it delivers, and whether the
    plan splits that Issue across PRs."""
    shared = set(partial)
    texts = sorted([i.number, i.title, i.body, i.number in shared] for i in issues if i is not None)
    return hashlib.sha256(json.dumps(texts, ensure_ascii=False).encode("utf-8")).hexdigest()[:12] if texts else ""
