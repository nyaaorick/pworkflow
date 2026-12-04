"""The decision function: facts in, Actions out. Pure: no I/O, no clock (`snap.now`), no randomness.

Order of the output: stop_all / stop, manager events (manager, attention, notify), the actions that need no worker
slot in plan order, then slot candidates (every repair, every review, every start_impl) while slots remain.
Only markers written by `snap.operator` count. Repair limits count the PR's current attempt; the failure budget
(budget.py) counts every attempt and the PRs it replaces, and stops the PR for the user.

Intake (intake.py): a plan PR whose Issues are not all claimed starts only while the root is not paused and every
open blocker of those Issues is delivered by the same PR; its start_impl carries the Issues to claim. `pwf/pause`
freezes new claims only: claimed work keeps starting, being reviewed, repaired and merged, and the manager runs.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from . import budget, intake, markers
from .model import Action, Issue, LocalFacts, PlanPR, Policy, PullRequest, Session, Snapshot, failure_key


class _Ctx:
    def __init__(self, snap: Snapshot, running: Dict[str, Session], local: LocalFacts, policy: Policy) -> None:
        self.snap, self.running, self.local, self.policy = snap, running, local, policy
        self.plan = snap.plan
        self.paused = snap.root.has("pwf/pause")
        self.plain: List[Action] = []                   # actions that need no worker slot
        self.cands: List[Tuple[int, Action]] = []       # (0 repair | 1 review, action)
        self.starts: List[Tuple[PlanPR, List[int]]] = []  # start candidates and the Issues they must claim first
        self.triage: List[PlanPR] = []                  # plan PRs over their limits
        self.oversize: List[PlanPR] = []                # far larger than planned, to be judged before the first review
        self.held: List[Tuple[PlanPR, List[int]]] = []  # start candidates that wait for the rest of the plan
        repo = snap.root.repo
        self.chain_refs = {f"{repo}#{n}".lower() for n in snap.children}
        self.skipped = [f"{repo}#{n}" for n, i in snap.children.items() if i.has("pwf/skip")]   # blockers met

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
        files = self.local.files.get(p.id) or p.files
        # A parked PR keeps its declared scope. Incidental files on its old
        # branch must not prevent independent work that would unblock it.
        if p.files and not self.busy(p.id) and any(
                i and i.has("pwf/attention") for i in self.issues(p) if not self.finished(i)):
            return p.files
        return files

    def marks(self, pr: PullRequest, kind: str, /, **match: object):
        return markers.find(pr.comments, kind, author=self.snap.operator, **match)

    def claim_state(self, i: Issue) -> str:
        return intake.state(i, self.snap.root.number, self.snap.operator)

    def to_claim(self, p: PlanPR) -> List[int]:
        return [i.number for i in self.issues(p) if not self.finished(i) and self.claim_state(i) in intake.NEEDS_CLAIM]

    def spent(self, p: PlanPR, reviews: List[Dict[str, str]]) -> int:
        return budget.spent(p, reviews, budget.granted(self.snap.root.comments, self.snap.operator, p.id))

    def over_budget(self, p: PlanPR, reviews: List[Dict[str, str]]) -> bool:
        return 0 < self.policy.max_failed_reviews <= self.spent(p, reviews)

    def stop_for_user(self, p: PlanPR, reason: str, text: str) -> None:
        issue = next((i.number for i in self.issues(p) if not self.finished(i)), p.issues[0])
        self.plain.append(Action("attention", p.id, reason, {"issue": issue, "text": text}))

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
        elif any(not c.finished(i) and c.claim_state(i) in intake.BLOCKED for i in c.issues(p)):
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
    if "manager" in c.running:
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
    ev += [f"oversize:{p.id}" for p in c.oversize]
    ev += [f"question:{pid}" for pid in c.local.questions]
    fixing = any(q.main_fix and not c.done(q) for q in c.plan.prs) if c.plan else False
    if c.snap.main_red_after_ours and c.policy.require_ci and not fixing:   # quiet while a fix is in flight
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
                text = f"Plan PR {p.id} exceeded its retry limit after {n} failed triage attempts. Your input is needed."
                extra.append(Action("attention", p.id, "manager failed to triage",
                                    {"issue": p.issues[0], "text": text}))
        else:
            text = f"The manager stopped retrying event {e} after {n} failed attempts. Please investigate."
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
    open_issues = [i for i in issues if not c.finished(i)]
    elsewhere = [i.number for i in open_issues if c.claim_state(i) == intake.ELSEWHERE]
    if elsewhere and not c.busy(p.id):
        refs = ", ".join(f"#{n}" for n in elsewhere)
        c.plain.append(Action("notify", p.id, "Issue claimed by another chain", {
            "key": f"claimed-elsewhere:{p.id}:{refs}",
            "text": f"Another chain claimed Issues {refs}. Update the plan before starting PR {p.id}."}))
    if (any(i.has("pwf/attention") or c.claim_state(i) in intake.BLOCKED for i in open_issues)
            or c.busy(p.id) or p.id in c.local.questions):    # a worker question waits for the manager
        return

    closed = pr is not None and pr.state != "open"      # unmerged: merged PRs were handled as done
    if closed and c.marks(pr, "refire", sha=pr.head_sha):   # our own close of a CI refire: reopen, never hand back
        c.plain.append(Action("refire_ci", p.id, "reopen after an interrupted refire",
                              {"sha": pr.head_sha, "reopen": True}))
    elif closed or c.local.foreign_push.get(p.id):
        if not any(i.has("pwf/managed") for i in open_issues):
            return                              # already handed back: nothing left to hand back or announce
        why = "pr-closed" if closed else "foreign-push"
        text = (f"pworkflow handed back plan PR {p.id} because "
                + ("the PR was closed without merging." if closed else "someone else pushed to its branch."))
        c.plain.append(Action("handback", p.id, why, {"issues": list(p.issues), "why": why}))
        c.plain.append(Action("notify", p.id, why, {"key": f"handback:{p.id}", "text": text}))
    elif pr is None:
        if c.local.delivered.get(p.id) and c.local.ahead.get(p.id, 0) > 0:
            c.plain.append(Action("push_open_pr", p.id, "delivered commits, no PR yet"))
        elif c.failed(p, ("implementer",)):
            c.triage.append(p)
        elif all(c.after_done(d) for d in p.after):
            claim = c.to_claim(p)
            if c.over_budget(p, []):
                _stop_over_budget(c, p, None, [])
            elif _claims_ready(c, p, claim):
                (c.held if p.hold else c.starts).append((p, claim))
    else:
        claim = c.to_claim(p) if c.policy.local_ci else []
        if claim:
            # An adopted GitHub PR can already be open when its Issue enters the chain.
            if all(c.after_done(d) for d in p.after) and _claims_ready(c, p, claim):
                c.plain.append(Action("claim", p.id, "pin the Spec for an existing PR", {"claim": claim}))
            return
        _open_pr(c, p, pr)


def _claims_ready(c: _Ctx, p: PlanPR, claim: List[int]) -> bool:
    if claim and c.paused:
        return False
    unmet = sorted({ref for n in claim for ref in intake.unmet_blockers(
        c.snap.children[n], p.issues, p.repo, c.skipped)})
    outside = [r for r in unmet if r.lower() not in c.chain_refs]
    if outside:
        refs = ", ".join(outside)
        c.plain.append(Action("notify", p.id, "waiting for a blocker outside the chain", {
            "key": f"blocked-outside:{p.id}:{refs}",
            "text": f"Plan PR {p.id} is waiting for external dependencies {refs} to close."}))
    return not unmet


def _stop_over_budget(c: _Ctx, p: PlanPR, pr: Optional[PullRequest], reviews: List[Dict[str, str]]) -> None:
    n = c.spent(p, reviews)
    c.stop_for_user(p, "failure budget used up", (
        f"Plan PR {p.id} has used its {c.policy.max_failed_reviews} failed reviews ({n}, counting earlier attempts and "
        "the PRs it replaces), so pworkflow stopped working on it. "
        + (f"PR #{pr.number} stays open. " if pr else "")
        + f"To allow two more, run `python3 -m pwf grant {c.snap.root.repo}#{c.snap.root.number} {p.id} 2`."))


def _open_pr(c: _Ctx, p: PlanPR, pr: PullRequest) -> None:
    if c.local.unpushed.get(p.id):
        c.plain.append(Action("push_open_pr", p.id, "local head not on the remote"))
        return
    head, a, limit, pol = pr.head_sha, p.attempt, c.policy.max_repairs, c.policy
    every = budget.reviews(pr.comments, c.snap.operator, p.id)
    if (0 < pol.pr_lines_oversize < c.local.lines.get(p.id, 0) and not every and not p.main_fix
            and not c.marks(pr, "sized", pr=p.id)
            and c.local.manager_failures.get(f"oversize:{p.id}", 0) < pol.max_manager_failures):
        c.oversize.append(p)                # an unanswered question never blocks it: after two tries it is reviewed
        return
    valid, spec = every, intake.pr_spec(c.snap, p) if pol.local_ci else ""
    if spec:
        valid = [f for f in every if f.get("spec", spec) == spec]
    reviews = [f for f in valid if f.get("attempt") == str(a)]
    fails = sum(1 for f in reviews if f["verdict"] == "FAIL")
    last = reviews[-1] if reviews else _standing_fail(c, p, valid, head)

    def candidate(rank: int, kind: str, reason: str, data: dict, over: bool = False) -> None:
        if over or c.failed(p, ("implementer", "reviewer")):
            c.triage.append(p)
        else:
            c.cands.append((rank, Action(kind, p.id, reason, data)))

    def repair(kind: str, **extra) -> None:
        n = len(c.marks(pr, "repair", pr=p.id, attempt=a, kind=kind))
        candidate(0, "repair", f"repair {kind}", {"kind": kind, "sha": head, **extra}, over=n >= limit)

    if last is not None and last["verdict"] == "FAIL" and last.get("sha") == head:
        step = budget.action(last) if reviews else "fix"      # an earlier attempt's next step was the manager's to take
        if c.over_budget(p, every):
            _stop_over_budget(c, p, pr, every)
            return
        if step == "environment" and budget.blocked_rounds(every) >= pol.max_repairs:
            c.stop_for_user(p, "review blocked by the environment", (
                f"Reviews of plan PR {p.id} (PR #{pr.number}) keep stopping on the environment, not on the change. "
                "The latest review names what is missing."))
            return
        if step in ("redesign", "environment"):               # a repair of this approach would be wasted
            c.triage.append(p)
            return

    if pol.local_ci and pr.mergeable is False:
        repair("conflict")
        return

    # one_review (company, user 2026-12-03): after a FAIL the repaired head needs green CI, not a second review
    repaired = last is not None and last["verdict"] == "FAIL" and last.get("sha") != head
    if last is None or (repaired and not pol.one_review and fails <= limit):
        candidate(1, "review", "no decision for this head", {"sha": head})
        return
    elif last["verdict"] == "FAIL" and not (repaired and pol.one_review):
        candidate(0, "repair", "repair review", {"kind": "review", "sha": head}, over=fails > limit)
        return
    if pr.mergeable is False:
        repair("conflict")
    elif pr.mergeable is None:
        return
    elif pol.local_ci and c.local.local_ci.get(p.id) == "failure":
        repair("ci", local=True)
    elif pol.local_ci and c.local.local_ci.get(p.id) != "success":
        c.plain.append(Action("check_ci", p.id, "local CI required for this merge candidate"))
    elif pol.require_ci and pr.ci_state in ("failure", "error"):
        if c.snap.main_ci in ("failure", "error") and not p.main_fix:
            return                      # a red main fails every PR's CI: only its fix repairs; the rest wait for green
        repair("ci")
    elif pol.require_ci and pr.ci_state in ("pending", ""):
        if c.snap.now - pr.ci_since > c.policy.ci_stuck_minutes * 60:
            if not c.marks(pr, "refire", sha=head):
                c.plain.append(Action("refire_ci", p.id, "CI pending too long", {"sha": head}))
            else:
                text = f"CI for plan PR {p.id} is still stuck after a rerun. Check the runner."
                c.plain.append(Action("notify", p.id, "CI still stuck after refire",
                                      {"key": f"ci-stuck:{p.id}:{head[:12]}", "text": text}))
    elif not pol.require_ci or pr.ci_state == "success":
        _merge_gate(c, p, pr)


def _standing_fail(c: _Ctx, p: PlanPR, reviews: List[Dict[str, str]], head: str) -> Optional[Dict[str, str]]:
    """The FAIL an earlier attempt got on this very commit, when nothing it was judged against has changed since: the
    commit goes straight to repair. A changed Issue, a review the environment stopped or a later pass asks for a review."""
    last = reviews[-1] if reviews else None
    if (last is None or last["verdict"] != "FAIL" or last.get("sha") != head or budget.action(last) == "environment"
            or not last.get("scope") or last["scope"] != budget.scope(c.issues(p), budget.partial_issues(c.snap, p))):
        return None
    return last


def _merge_gate(c: _Ctx, p: PlanPR, pr: PullRequest) -> None:
    """A passing decision holds and CI is green or not required: the platform's own rules have the last word."""
    head, short = pr.head_sha, pr.head_sha[:12]
    if c.policy.require_ci and c.snap.main_ci in ("failure", "error") and not p.main_fix:
        text = f"CI is failing on the default branch of {p.repo}. The merge for plan PR {p.id} is on hold."
        c.plain.append(Action("notify", p.id, "main is red, merge held", {"key": f"main-red:{p.repo}", "text": text}))
    elif pr.merge_state == "behind":    # the rules want the branch up to date with its base: merge it in and check CI
        n = len(c.marks(pr, "repair", pr=p.id, attempt=p.attempt, kind="conflict"))
        if n >= c.policy.max_repairs or c.failed(p, ("implementer", "reviewer")):
            c.triage.append(p)
        else:
            c.cands.append((0, Action("repair", p.id, "repair conflict (behind base)",
                                      {"kind": "conflict", "sha": head})))
    elif pr.merge_state == "unknown":
        return                          # GitHub is still computing the merge state
    elif pr.needs_approval:
        text = (f"Plan PR {p.id} (PR #{pr.number}) passed review. The repository requires approval "
                "from an eligible account before merging.")
        c.plain.append(Action("notify", p.id, "waiting for an approving review",
                              {"key": f"approval:{p.id}:{short}", "text": text}))
    elif pr.merge_state and pr.merge_state not in ("clean", "unstable", "has_hooks"):
        text = (f"Plan PR {p.id} (PR #{pr.number}) passed review. Repository rules ({pr.merge_state}) "
                "are holding the merge.")
        c.plain.append(Action("notify", p.id, "repository rules not satisfied",
                              {"key": f"rules:{p.id}:{short}:{pr.merge_state}", "text": text}))
    elif not c.policy.auto_merge:
        text = (f"Plan PR {p.id} (PR #{pr.number}) passed review. Automatic merging is disabled for {p.repo}. "
                "Merge it manually.")
        c.plain.append(Action("notify", p.id, "auto-merge not allowed for the repository",
                              {"key": f"manual-merge:{p.id}:{short}", "text": text}))
    elif p.id not in c.local.merge_held:
        c.plain.append(Action("merge", p.id, "decision holds, CI green", {"sha": head}))


# ---- slots ----------------------------------------------------------------------------------------------------

def _released(c: _Ctx) -> List[Tuple[PlanPR, List[int]]]:
    """Held PRs that start now: the ones other work waits for, or all of them when nothing else is moving."""
    if not c.held:
        return []
    starting = {p.id for p, _ in c.starts}

    def moving(q: PlanPR) -> bool:
        pr = c.snap.prs.get(q.id)
        waits = any(i is not None and not c.finished(i) and i.has("pwf/attention") for i in c.issues(q))
        return q.id in starting or c.busy(q.id) or (not waits and c.in_flight(q) and (pr is None or pr.state == "open"))

    needed = {d for q in c.plan.prs if not q.hold and not c.done(q) for d in q.after}
    if any(moving(q) for q in c.plan.prs if not q.hold and not c.done(q)):
        return [(p, claim) for p, claim in c.held if p.id in needed]
    return c.held


def _slots(c: _Ctx) -> List[Action]:
    if c.plan is None:
        return []
    slots = c.plan.parallel - sum(1 for k in c.running if k.startswith(("impl:", "review:")))
    out = [a for _, a in sorted(c.cands, key=lambda t: t[0])][:max(slots, 0)]
    slots -= len(out)
    flying = [q for q in c.plan.prs if not c.done(q) and c.in_flight(q)]
    for p, claim in c.starts + _released(c):
        if slots <= 0:
            break
        if p.branch in c.local.peer_branches or _overlap(c.files(p), c.local.peer_files):
            continue
        if any(q.id != p.id and ((p.group and q.group == p.group) or _overlap(c.files(p), c.files(q)))
               for q in flying):
            continue
        out.append(Action("start_impl", p.id, "ready: dependencies done, group and files free",
                          {"claim": claim} if claim else {}))
        flying.append(p)
        slots -= 1
    return out
