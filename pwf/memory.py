"""Shared memory: one Spec Issue labelled pwf/memory, one lesson per comment (design §13)."""
from __future__ import annotations

from typing import List

from .chain import comment_from
from .model import Comment

TITLE = "【pworkflow】共享记忆"
BODY = ("pworkflow 的共享经验库。每条评论是一条经验，由 pworkflow 在每次合入后的复盘中写入，"
        "所有 agent 开工前都会读取。可以变成测试或 lint 的经验会另开工单，这里只留文字经验。\n")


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
