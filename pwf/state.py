"""The decision function: facts in, Actions out. Pure: no I/O, no clock (`snap.now`), no randomness.

Order of the output: stop_all / stop, manager events (manager, attention, notify), the actions that need no worker
slot in plan order, then slot candidates (every repair, every review, every start_impl) while slots remain.
Only markers written by `snap.operator` count; only markers of the PR's current attempt count toward limits.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from . import markers
from .model import Action, Issue, LocalFacts, PlanPR, Policy, PullRequest, Session, Snapshot, failure_key


class _Ctx:
    def __init__(self, snap: Snapshot, running: Dict[str, Session], local: LocalFacts, policy: Policy) -> None:
        self.snap, self.running, self.local, self.policy = snap, running, local, policy
        self.plan = snap.plan
        self.paused = snap.root.has("pwf/pause")
        self.plain: List[Action] = []                   # actions that need no worker slot
        self.cands: List[Tuple[int, Action]] = []       # (0 repair | 1 review, action)
        self.starts: List[PlanPR] = []                  # start candidates; group and files are checked last
        self.triage: List[PlanPR] = []                  # plan PRs over their limits

    def issues(self, p: PlanPR) -> List[Optional[Issue]]:
        return [self.snap.children.get(n) for n in p.issues]

    @staticmethod
    def finished(i: Optional[Issue]) -> bool:           # a missing Issue counts as closed
        return i is None or i.state == "closed" or i.has("pwf/skip")

    def merged(self, p: PlanPR) -> bool:
        pr = self.snap.prs.get(p.id)
        return bool(pr and pr.merged)

    def done(self, p: PlanPR) -> bool:
        return self.merged(p) or all(self.finished(i) for i in self.issues(p))

    def after_done(self, pid: str) -> bool:
        q = self.plan.get(pid)
        return q is not None and self.done(q)

    def busy(self, pid: str) -> bool:
        return f"impl:{pid}" in self.running or f"review:{pid}" in self.running

    def in_flight(self, p: PlanPR) -> bool:
        pr = self.snap.prs.get(p.id)
        return bool((pr and pr.state == "open" and not pr.merged) or self.busy(p.id)
                    or self.local.ahead.get(p.id, 0) > 0)

    def files(self, p: PlanPR) -> List[str]:
        # real files once the branch has commits; until then (empty diff) the prediction
        return self.local.files.get(p.id) or p.files

    def marks(self, pr: PullRequest, kind: str, /, **match: object):
        return markers.find(pr.comments, kind, author=self.snap.operator, **match)

    def failed(self, p: PlanPR, roles: Tuple[str, ...]) -> bool:
        return any(self.local.failures.get(failure_key(r, p.id, p.attempt), 0) >= self.policy.max_session_failures
                   for r in roles)


def _overlap(a: List[str], b: List[str]) -> bool:
    xs = [x.strip("/") for x in a if x.strip("/")]
    ys = [y.strip("/") for y in b if y.strip("/")]
    return any(x == y or x.startswith(y + "/") or y.startswith(x + "/") for x in xs for y in ys)


def decide(snap: Snapshot, running: Dict[str, Session], local: LocalFacts, policy: Policy) -> List[Action]:
    if snap.root.state != "open" or not snap.root.has("pwf/go"):
        return [Action("stop_all", reason="root closed or pwf/go missing")] if running else []
    c = _Ctx(snap, running, local, policy)
    out: List[Action] = []
    if c.plan is not None:
        out += _stops(c)
        for p in c.plan.prs:
            _per_pr(c, p)
    if policy.max_merges_per_tick > 0:
        kept, merges = [], 0
        for a in c.plain:
            if a.kind == "merge":
                if merges >= policy.max_merges_per_tick:
                    continue
                merges += 1
            kept.append(a)
        c.plain = kept
    out += _manager(c)
    out += c.plain
    out += _slots(c)
    return out


def _stops(c: _Ctx) -> List[Action]:
    out = []
    for key in c.running:
        if not key.startswith(("impl:", "review:")):
            continue
        pid = key.partition(":")[2]
        p = c.plan.get(pid)
        if p is None:
            why = "PR left the plan"
        elif all(c.finished(i) for i in c.issues(p)):
            why = "every Issue closed or skipped"
        elif any(i is not None and not i.has("pwf/managed") for i in c.issues(p)):
            why = "an Issue was handed back"
        else:
            continue
        out.append(Action("stop", pid, why, {"key": key}))
    return out


# ---- manager events -------------------------------------------------------------------------------------------

def _insertions(c: _Ctx) -> List[str]:
    root, op = c.snap.root, c.snap.operator
    acked = {f.get("id") for _, f in markers.find(root.comments, "ack", author=op)}
    issues = [root] + [c.snap.children[n] for n in sorted(c.snap.children)]
    return [str(m.id) for i in issues for m in i.comments
            if m.user == op and m.body.lstrip().startswith("/pwf") and str(m.id) not in acked]


def _manager(c: _Ctx) -> List[Action]:
    if "manager" in c.running or c.paused:
        return []
    ev: List[str] = []
    if c.plan is None:
        ev.append("start")
    elif c.plan.basis != c.snap.fingerprint:
        ev.append("issues-changed")
    for p in c.plan.prs if c.plan else []:
        pr = c.snap.prs.get(p.id)
        if pr is not None and pr.merged and not c.marks(pr, "retro", pr=p.id):
            ev.append(f"retro:{p.id}")
    ev += [f"insertion:{cid}" for cid in _insertions(c)]
    ev += [f"triage:{p.id}" for p in c.triage]
    ev += [f"question:{pid}" for pid in c.local.questions]
    fixing = any(q.main_fix and not c.done(q) for q in c.plan.prs) if c.plan else False
    if c.snap.main_red_after_ours and not fixing:   # quiet while a fix is in flight; again if main is red after it
        ev.append("main-red")

    sent: List[str] = []
    extra: List[Action] = []
    by_id = {p.id: p for p in c.triage}
    for e in ev:
        n = c.local.manager_failures.get(e, 0)
        if n < c.policy.max_manager_failures:
            sent.append(e)
        elif e.startswith("triage:"):
            p = by_id[e[len("triage:"):]]
            first = c.snap.children.get(p.issues[0])
            if first is None or not first.has("pwf/attention"):
                text = f"计划 PR {p.id} 超出重试上限，管理者连续 {n} 次分诊失败，需要你来判断。"
                extra.append(Action("attention", p.id, "manager failed to triage",
                                    {"issue": p.issues[0], "text": text}))
        else:
            text = f"管理者处理事件 {e} 已连续失败 {n} 次，已不再重试，请检查。"
            extra.append(Action("notify", "", "manager event keeps failing",
                                {"key": "manager-failed:" + e, "text": text}))
    return ([Action("manager", reason="events: " + ", ".join(sent), data={"events": sent})] if sent else []) + extra


# ---- per plan PR ----------------------------------------------------------------------------------------------

def _per_pr(c: _Ctx, p: PlanPR) -> None:
    pr = c.snap.prs.get(p.id)
    issues = c.issues(p)
    if c.done(p):
        if pr is not None and pr.merged:
            nums = [i.number for i in issues
                    if i is not None and i.state == "open" and not i.has("pwf/skip")
                    and all(c.merged(q) for q in c.plan.prs if i.number in q.issues)]
            if nums:
                c.plain.append(Action("close_issues", p.id, "merged; every PR naming these Issues merged",
                                      {"issues": nums}))
        return
    if (any(i is not None and (i.has("pwf/attention") or not i.has("pwf/managed")) for i in issues)
            or c.busy(p.id) or p.id in c.local.questions):    # a worker question waits for the manager
        return

    closed = pr is not None and pr.state != "open"      # unmerged: merged PRs were handled as done
    if closed and c.marks(pr, "refire", sha=pr.head_sha):   # our own close of a CI refire: reopen, never hand back
        c.plain.append(Action("refire_ci", p.id, "reopen after an interrupted refire",
                              {"sha": pr.head_sha, "reopen": True}))
    elif closed or c.local.foreign_push.get(p.id):
        why = "pr-closed" if closed else "foreign-push"
        text = f"计划 PR {p.id} " + ("的 PR 被关闭且未合并" if closed else "的分支被他人推送") + "，已交还给你。"
        c.plain.append(Action("handback", p.id, why, {"issues": list(p.issues), "why": why}))
        c.plain.append(Action("notify", p.id, why, {"key": f"handback:{p.id}", "text": text}))
    elif pr is None:
        if c.local.delivered.get(p.id) and c.local.ahead.get(p.id, 0) > 0:
            c.plain.append(Action("push_open_pr", p.id, "delivered commits, no PR yet"))
        elif c.failed(p, ("implementer",)):
            c.triage.append(p)
        elif all(c.after_done(d) for d in p.after):
            c.starts.append(p)
    else:
        _open_pr(c, p, pr)


def _open_pr(c: _Ctx, p: PlanPR, pr: PullRequest) -> None:
    if c.local.unpushed.get(p.id):
        c.plain.append(Action("push_open_pr", p.id, "local head not on the remote"))
        return
    head, a, limit = pr.head_sha, p.attempt, c.policy.max_repairs
    reviews = [f for _, f in c.marks(pr, "review", pr=p.id, attempt=a)
               if f.get("verdict") in ("PASS", "CONDITIONAL", "FAIL")]
    fails = sum(1 for f in reviews if f["verdict"] == "FAIL")
    last = reviews[-1] if reviews else None

    def candidate(rank: int, kind: str, reason: str, data: dict, over: bool = False) -> None:
        if over or c.failed(p, ("implementer", "reviewer")):
            c.triage.append(p)
        else:
            c.cands.append((rank, Action(kind, p.id, reason, data)))

    def repair(kind: str) -> None:
        n = len(c.marks(pr, "repair", pr=p.id, attempt=a, kind=kind))
        candidate(0, "repair", f"repair {kind}", {"kind": kind, "sha": head}, over=n >= limit)

    # One review per PR (user 2026-12-03): after a FAIL the repair's new head only needs green CI, not a second review.
    if last is None:
        candidate(1, "review", "no review of this PR yet", {"sha": head})
    elif last["verdict"] == "FAIL" and last.get("sha") == head:
        candidate(0, "repair", "repair review", {"kind": "review", "sha": head}, over=fails > limit)
    elif pr.mergeable is False:
        repair("conflict")
    elif pr.mergeable is None:
        return
    elif pr.ci_state in ("failure", "error"):
        if c.snap.main_ci in ("failure", "error") and not p.main_fix:
            return                      # a red main fails every PR's CI: only its fix repairs; the rest wait for green
        repair("ci")
    elif pr.ci_state in ("pending", ""):
        if c.snap.now - pr.ci_since > c.policy.ci_stuck_minutes * 60:
            if not c.marks(pr, "refire", sha=head):
                c.plain.append(Action("refire_ci", p.id, "CI pending too long", {"sha": head}))
            else:
                text = f"计划 PR {p.id} 的 CI 重触发后仍然卡住，请检查 runner。"
                c.plain.append(Action("notify", p.id, "CI still stuck after refire",
                                      {"key": f"ci-stuck:{p.id}:{head[:12]}", "text": text}))
    elif pr.ci_state == "success":
        if c.snap.main_ci in ("failure", "error") and not p.main_fix:
            text = f"{p.repo} 的主干 CI 为红色，计划 PR {p.id} 暂缓合并。"
            c.plain.append(Action("notify", p.id, "main is red, merge held",
                                  {"key": f"main-red:{p.repo}", "text": text}))
        elif p.id not in c.local.merge_held:
            c.plain.append(Action("merge", p.id, "decision holds, CI green", {"sha": head}))


# ---- slots ----------------------------------------------------------------------------------------------------

def _slots(c: _Ctx) -> List[Action]:
    if c.plan is None or c.paused:
        return []
    slots = c.plan.parallel - sum(1 for k in c.running if k.startswith(("impl:", "review:")))
    out = [a for _, a in sorted(c.cands, key=lambda t: t[0])][:max(slots, 0)]
    slots -= len(out)
    flying = [q for q in c.plan.prs if not c.done(q) and c.in_flight(q)]
    for p in c.starts:
        if slots <= 0:
            break
        if p.branch in c.local.peer_branches or _overlap(c.files(p), c.local.peer_files):
            continue
        if any(q.id != p.id and ((p.group and q.group == p.group) or _overlap(c.files(p), c.files(q)))
               for q in flying):
            continue
        out.append(Action("start_impl", p.id, "ready: dependencies done, group and files free"))
        flying.append(p)
        slots -= 1
    return out
