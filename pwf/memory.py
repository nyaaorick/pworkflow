"""Shared memory: one Spec Issue labelled pwf/memory, one lesson per comment (design §13)."""
from __future__ import annotations

from typing import List

from .chain import comment_from
from .model import Comment

TITLE = "pworkflow shared lessons"
BODY = ("pworkflow records one lesson per comment after reviewing each merge. Agents read these lessons before working. "
        "Track lessons that can be enforced by tests or lint checks in their own Issues.\n")


def ensure(forge, repo: str) -> int:
    """The memory Issue number; reopened if closed, created if missing (situation 55)."""
    found = [i for i in forge.search_issues(repo, ["pwf/memory"], state="all") if not i.get("pull_request")]
    if found:
        issue = min(found, key=lambda i: i["number"])
        if issue["state"] != "open":
            forge.edit_issue(repo, issue["number"], state="open")
        return issue["number"]
    return forge.create_issue(repo, TITLE, BODY, labels=["pwf/memory"])["number"]


def lessons(forge, repo: str, number: int, operator: str) -> List[Comment]:
    return [c for c in (comment_from(d) for d in forge.comments(repo, number))
            if c.user == operator and c.body.strip()]


def text(items: List[Comment]) -> str:
    return "\n".join(f"- [{c.id}] {c.body.strip()}" for c in items) or "(no lessons yet)"


def add(forge, repo: str, number: int, lesson: str) -> int:
    return forge.comment(repo, number, lesson.strip())["id"]


def merge(forge, repo: str, number: int, ids: List[int], lesson: str) -> int:
    """Curate: write the merged lesson first, then delete the merged ones."""
    new_id = add(forge, repo, number, lesson)
    for cid in ids:
        forge.delete_comment(repo, cid)
    return new_id
