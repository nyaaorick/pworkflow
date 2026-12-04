"""Hidden markers that carry facts Gitea has no field for: `<!-- pwf:KIND k=v k=v -->`.

Kinds (plan.md, "Gitea conventions"): plan, taken, review, repair, rerun, refire, retro, ack, condition, operator,
grant (on the root: a person adds failed reviews to a PR's budget), sized (on the PR: the manager accepts its size).
In the chain root's body: language (`lang=en`, `zh` or `en+zh`; prompts.chain_language) and attention (`mode=off`: the
manager may not hand decisions to the user; no_attention).
Only comments written by the operator login count; others may forge markers (state/chain filter by author).
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Tuple

from .model import Comment, Plan, PlanPR

_MARK = re.compile(r"<!--\s*pwf:([a-z][a-z-]*)((?:\s+[A-Za-z_]+=[^\s<>]*)*)\s*-->")
_FIELD = re.compile(r"([A-Za-z_]+)=([^\s<>]*)")
_PLAN_BLOCK = re.compile(r"```json\s*\n(.*?)\n```", re.S)
def fmt(kind: str, /, **fields: object) -> str:
    if not re.fullmatch(r"[a-z][a-z-]*", kind):
        raise ValueError(f"bad marker kind {kind!r}")
    parts = [f"pwf:{kind}"]
    for key, value in fields.items():
        text = str(value)
        if not re.fullmatch(r"[A-Za-z_]+", key) or not re.fullmatch(r"[^\s<>]*", text):
            raise ValueError(f"bad marker field {key}={text!r}")
        parts.append(f"{key}={text}")
    return "<!-- " + " ".join(parts) + " -->"


def parse(text: str) -> List[Tuple[str, Dict[str, str]]]:
    return [(m.group(1), dict(_FIELD.findall(m.group(2) or ""))) for m in _MARK.finditer(text or "")]


def find(comments: Iterable[Comment], kind: str, /, author: Optional[str] = None,
         **match: object) -> List[Tuple[Comment, Dict[str, str]]]:
    """Every (comment, fields) whose marker has `kind` and all `match` fields equal (compared as strings),
    in comment order. With `author`, only comments by that login count."""
    want = {k: str(v) for k, v in match.items()}
    out = []
    for c in comments:
        if author is not None and c.user != author:
            continue
        for k, fields in parse(c.body):
            if k == kind and all(fields.get(f) == v for f, v in want.items()):
                out.append((c, fields))
    return out


def last(comments: Iterable[Comment], kind: str, /, author: Optional[str] = None,
         **match: object) -> Optional[Tuple[Comment, Dict[str, str]]]:
    hits = find(comments, kind, author=author, **match)
    return hits[-1] if hits else None


def inert(text: str) -> str:
    """Text from agents or other people embedded in an operator comment must not carry live markers."""
    return (text or "").replace("<!--", "&lt;!--")


_REF = re.compile(r"#\d+")
_REF_OK_BEFORE = set(" ([\"'\n\t")
_REF_OK_AFTER = set(" )]\"'\n\t:;,.?!")
_CROSS_REPO = re.compile(r"(^|[\s(\[\"'])[\w.-]+/[\w.-]+$")


def gitea_refs(text: str) -> str:
    """Rewrite every `#n` so `gitea.py`'s reference check passes and no link points at the wrong Issue.

    A reference glued to other punctuation gets spaces (`（#1490）` → `（ #1490 ）`). One glued to a word (`AI#72`,
    `PR#5`) names another repository or nothing, so its `#` becomes `＃` (no link), and so does the end of a range
    after it (`AI#71–#82`) and a reference followed by a number (`#12 2026`), which Gitea would split."""
    out, last, foreign_end = [], 0, -9
    for m in _REF.finditer(text or ""):
        s, e = m.span()
        before = text[s - 1] if s else " "
        after = text[e] if e < len(text) else " "
        if _CROSS_REPO.search(text[:s]):
            pre, foreign = "", False
        else:
            pre = "" if before in _REF_OK_BEFORE else " "
            foreign = (before.isalnum() or before in "_.-/" or (s - foreign_end <= 1 and before in "–—-~～")
                       or bool(re.match(r" \d", text[e:e + 2])))
        if foreign:
            out.append(text[last:s] + "＃" + m.group(0)[1:])
            foreign_end = e
        else:
            out.append(text[last:s] + pre + m.group(0) + ("" if after in _REF_OK_AFTER else " "))
        last = e
    out.append((text or "")[last:])
    return "".join(out)


_MENTION = re.compile(r"(?<![\w`/.@-])@(?=[A-Za-z0-9][A-Za-z0-9-]*)")


def no_mentions(text: str) -> str:
    """Agent text posted on GitHub must not ping anyone: `@name` gets a zero-width space after the `@`."""
    return _MENTION.sub("@\u200b", text or "")


def plan_comment(plan: Plan, summary: str) -> str:
    """Root comment holding a plan: marker, human summary (Chinese), JSON block."""
    return f"{fmt('plan', v=plan.v)}\n{inert(summary).strip()}\n\n```json\n{plan.to_json()}\n```\n"


_SUPERSEDED = ("_Superseded: cut to each PR's lineage to keep this Issue small; the full plan is in the edit history._ ／ "
               "_已被后续计划取代：只保留各 PR 的来历，完整计划见编辑历史。_")


def superseded_plan(body: str) -> str:
    """An old plan comment cut to what later plans still read (ops._stamp_carried): each PR's id, repository, Issues,
    branch, title, `replaces` and `carried`, and the plan's `retired`. Marker and summary stay; the forge keeps the edit
    history. Cutting a cut comment changes nothing; a comment that holds no plan comes back as it is."""
    plan = plan_from_comment(body)
    if plan is None:
        return body
    head = body.split("```json", 1)[0].rstrip().split("\n\n" + _SUPERSEDED, 1)[0]
    lineage = Plan(prs=[PlanPR(id=p.id, repo=p.repo, issues=p.issues, branch=p.branch, title=p.title,
                               replaces=p.replaces, carried=p.carried) for p in plan.prs],
                   parallel=plan.parallel, basis=plan.basis, v=plan.v, retired=plan.retired)
    return f"{head}\n\n{_SUPERSEDED}\n\n```json\n{lineage.to_json()}\n```\n"


def plan_from_comment(body: str) -> Optional[Plan]:
    """The plan in a plan comment, or None when the comment is not one or its JSON is malformed."""
    if not any(k == "plan" for k, _ in parse(body)):
        return None
    block = _PLAN_BLOCK.search(body or "")
    if not block:
        return None
    try:
        return Plan.from_json(block.group(1))
    except ValueError:
        return None


def no_attention(body: str) -> bool:
    """`<!-- pwf:attention mode=off -->` on the root: the manager may not hand a decision to the user."""
    return any(kind == "attention" and fields.get("mode") == "off" for kind, fields in parse(body))
