"""The deterministic reconciler (design §6, §8). Each tick: read Gitea, collect finished sessions, derive local
facts from Git, let state.decide choose, execute. Nothing here decides scheduling; the manager plans."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import chain, markers, memory, ops, prompts, reviewflow, state
from .act import Privileged
from .forge import ForgeError
from .model import LABELS, Action, LocalFacts, PlanPR, Policy, PullRequest, Snapshot, failure_key
from .notify import Notifier
from .sessions import Sessions, chain_lock
from .work import WorkError

_LOG_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_LOG_FAIL = re.compile(r"^\s*not ok\b|##\[error\]|npm ERR!|Traceback \(most recent|^\s*(Error|FAIL)\b|"
                       r"Process completed with exit code [1-9]")
_RUN_JOB = re.compile(r"/actions/runs/(\d+)/jobs/(\d+)/?$")
_CTX_EVENT = re.compile(r"\s+\([^()]*\)$")
_INFRA_LOG = re.compile(
    r"all predefined address pools have been fully subnetted"
    r"|Error response from daemon:"
    r"|failed to create network",
    re.I,
)
_JOB_TEARDOWN = re.compile(r"Job (?:'.*?' )?failed|Cleaning up container")
_CODE_FAIL = re.compile(
    r"(?m)(?:^\s*not ok\b|not ok |^\s*FAIL\b|FAIL |AssertionError|error TS|"
    r"Process completed with exit code|Traceback \(most recent|"
    r"##\[error\]|npm ERR!|^\s*Error\b|exitcode '[1-9])"
)


def _match_job_name(job_name: str, context: str) -> bool:
    name = (job_name or "").strip()
    ctx = (context or "").strip()
    if not name or not ctx:
        return False
    if name == ctx:
        return True
    seg = ctx.rsplit(" / ", 1)[-1]
    if name == seg:
        return True
    return name == _CTX_EVENT.sub("", seg).strip()


def is_infra_ci_failure(log: str, steps: Sequence[dict] = ()) -> bool:
    """Whether a failing CI job looks like a runner/Docker infrastructure failure rather than a code failure."""
    clean = "\n".join(_LOG_STAMP.sub("", line) for line in (log or "").splitlines())
    if _INFRA_LOG.search(clean):
        return True
    conclusions = [str(s.get("conclusion") or "").lower() for s in steps] if steps else []
    if conclusions and all(c in ("cancelled", "skipped") for c in conclusions):
        return True
    if any(c == "failure" for c in conclusions):
        return False
    if clean.strip() and not _JOB_TEARDOWN.search(clean) and not _CODE_FAIL.search(clean):
        return True
    return False


def _inspect_ci_failures(forge, repo: str, sha: str) -> Tuple[bool, List[int], List[int], str]:
    """Inspect failing statuses for `sha`. Returns `(all_infra, unique_run_ids, sorted_job_ids, details_text)`."""
    st = (forge.combined_status(repo, sha) if sha else None) or {}
    failing = [s for s in st.get("statuses") or [] if s.get("status") in ("failure", "error")]
    details = "\n".join(f"- {s.get('context')}: {s.get('status')} {s.get('target_url')}" for s in failing)
    if not failing:
        return False, [], [], details
    run_jobs_fn = getattr(forge, "run_jobs", None)
    jobs_cache: Dict[int, List[dict]] = {}
    run_ids: List[int] = []
    job_ids: List[int] = []
    all_infra = True
    for s in failing:
        m = _RUN_JOB.search(s.get("target_url") or "")
        if not m:
            all_infra = False
            continue
        run_id, job_id = int(m.group(1)), int(m.group(2))
        if run_id not in run_ids:
            run_ids.append(run_id)
        if job_id not in job_ids:
            job_ids.append(job_id)
        if run_id not in jobs_cache:
            if callable(run_jobs_fn):
                try:
                    raw_jobs = run_jobs_fn(repo, run_id)
                    jobs_cache[run_id] = (list(raw_jobs.get("jobs") or []) if isinstance(raw_jobs, dict)
                                          else list(raw_jobs or []))
                except (ForgeError, OSError):
                    jobs_cache[run_id] = []
            else:
                jobs_cache[run_id] = []
        job = next((j for j in jobs_cache[run_id] if str(j.get("id")) == str(job_id)), None)
        if job is None:
            ctx = s.get("context") or ""
            job = next((j for j in jobs_cache[run_id] if _match_job_name(j.get("name") or "", ctx)), None)
        steps = (job.get("steps") or ()) if isinstance(job, dict) else ()
        try:
            raw_log = forge.job_log(repo, job_id)
            excerpt = ci_excerpt(raw_log)
        except (ForgeError, OSError) as exc:
            raw_log = ""
            excerpt = f"(log unavailable: {exc})"
        details += f"\n\nLog excerpt of {s.get('context')} (job {job_id}):\n{excerpt}"
        if not is_infra_ci_failure(raw_log, steps):
            all_infra = False
    return all_infra and bool(run_ids), run_ids, sorted(job_ids), details


def ci_excerpt(log: str, budget: int = 12000) -> str:
    """The failure blocks of a CI job log (each marker line and the lines after it) and its last lines."""
    lines = [_LOG_STAMP.sub("", line) for line in log.splitlines()]
    keep = set(range(max(0, len(lines) - 25), len(lines)))
    for i, line in enumerate(lines):
        if _LOG_FAIL.search(line):
            keep.update(range(max(0, i - 2), min(len(lines), i + 30)))
    out, prev = [], -2
    for i in sorted(keep):
        if i != prev + 1:
            out.append("…")
        out.append(lines[i])
        prev = i
    text = "\n".join(out)
    return text if len(text) <= budget else text[:budget // 2] + "\n…\n" + text[-budget // 2:]


REPAIR_CN = {"review": "审查意见", "ci": "CI 失败", "conflict": "与 main 冲突"}
WHY_CN = {"pr-closed": "PR 被关闭", "foreign-push": "分支上有他人的提交"}
TICK_ERRORS = (ForgeError, WorkError, reviewflow.ReviewInvalid, OSError, ValueError, KeyError)


def _partial_issues(snap: Optional[Snapshot], p: PlanPR) -> Set[int]:
    """Issues shared by `p` and at least one other unmerged PR in the plan (must not carry `Closes #n`)."""
    if not snap or not snap.plan:
        return set()
    out: Set[int] = set()
    for n in p.issues:
        others = [q for q in snap.plan.prs if q.id != p.id and n in q.issues]
        if any(not (snap.prs.get(q.id) and snap.prs[q.id].merged) for q in others):
            out.add(n)
    return out


class Loop:
    def __init__(self, ctx: ops.Ctx, clock=time.time, sessions: Optional[Sessions] = None,
                 notifier: Optional[Notifier] = None, priv: Optional[Privileged] = None,
                 disk_free: Optional[Callable[[Path], int]] = None):
        self.ctx, self.cfg, self.clock = ctx, ctx.cfg, clock
        self.rundir = ctx.rundir
        self.policy = Policy(**self.cfg.get("policy", {}))
        self.sessions = sessions or Sessions(self.rundir, self.cfg["clis"], self.cfg["roles"], clock=clock)
        self.notifier = notifier or Notifier(self.cfg, self.rundir, ctx.shadow)
        self.priv = priv or Privileged(ctx.forge, self.cfg, self.rundir, ctx.shadow)
        self._disk_free = disk_free
        self.cache: dict = {}
        self.down_since = 0.0
        self.labels_ok = False
        self.spec_sha, self.spec_tree = "", Path()
        self.spec_checked, self.spec_pending_since, self.draining = 0.0, 0.0, False
        self.memory_no = 0
        self.merge_backoff: Dict[Tuple[str, str], float] = {}
        self.infra_rerun_at: Dict[Tuple[str, str], float] = {}
        self.main_rerun_backoff: Dict[str, float] = {}
        self.low_disk_since = 0.0
        self.default_branches: Dict[str, str] = {}
        self._tick_local: Optional[LocalFacts] = None
        self._started_this_tick: Set[str] = set()
        self._ended_this_tick: Set[str] = set()
        self.done = False

    # ---- tick -------------------------------------------------------------------------------------------------
    def tick(self) -> List[Action]:
        now = self.clock()
        self._tick_local = None
        self._started_this_tick = set()
        self._ended_this_tick = set()
        try:
            self.ctx.forge.version()
        except ForgeError as exc:
            self.down_since = self.down_since or now
            self.log(f"gitea unreachable: {exc}")
            if now - self.down_since > 600:
                self.notifier.send(f"gitea-down:{int(self.down_since)}", f"Gitea 无法访问 ({exc.status}), pworkflow 暂停写入。")
            return []
        self.down_since = 0.0
        if not self.labels_ok:
            self.ctx.forge.ensure_labels(self.ctx.repo, LABELS)
            self.labels_ok = True
        ended = self.sessions.poll()
        try:
            snap = self.snapshot(now)
        except (ForgeError, ValueError) as exc:   # a reviewer's report stays on disk and is published later
            self.log(f"reading the chain failed: {exc}")
            return []
        active = snap.root.state == "open" and snap.root.has("pwf/go")
        if active:
            self.take_over(snap)
        for session, code, _tail in ended:
            try:
                self.finished(session, code, snap)
            except TICK_ERRORS as exc:
                self.log(f"handling the end of {session.key} failed: {exc}")
        if ended:  # their Gitea writes (review conclusion, plan) must be seen before deciding
            snap = self.snapshot(now)
        if active:
            self.refresh_spec(now)
            if snap.main_ci in ("failure", "error") and snap.main_sha:
                try:
                    if self.maybe_rerun_main_infra(snap):
                        snap = self.snapshot(now)
                except TICK_ERRORS as exc:
                    self.log(f"main infra rerun failed: {exc}")
        local = self.local_facts(snap)
        self._tick_local = local
        if active:
            self._write_inflight(snap, local)
        else:
            self._clear_inflight()
        actions = state.decide(snap, self.sessions.running(), local, self.policy)
        self.prune_manager_runs(snap, actions)
        low_disk = False
        if active and self.policy.min_free_gb > 0:
            try:
                free = self.free_bytes()
            except OSError as exc:
                self.log(f"disk usage check failed: {exc}")
                free = None
            if free is not None and free < self.policy.min_free_gb * (1024 ** 3):
                low_disk = True
                self.low_disk_since = self.low_disk_since or now
                free_gb = free / (1024 ** 3)
                self.log(f"low disk: {free_gb:.2f} GB free (< {self.policy.min_free_gb} GB); suppressing start_impl")
                try:
                    self.notifier.send(
                        f"low-disk:{int(self.low_disk_since)}",
                        f"磁盘剩余空间不足 ({free_gb:.1f} GB < {self.policy.min_free_gb} GB), "
                        "pworkflow 暂停启动新实现任务, 合入与清理继续。",
                    )
                except OSError as exc:
                    self.log(f"low-disk notify failed: {exc}")
            elif free is not None:
                self.low_disk_since = 0.0
        if self.draining or low_disk:
            actions = [a for a in actions if a.kind != "start_impl"]
        if any(a.kind == "manager" for a in actions) and any(a.kind == "close_issues" for a in actions):
            closed_any = False
            for action in actions:
                if action.kind == "close_issues":
                    try:
                        self.execute(action, snap)
                        closed_any = True
                    except TICK_ERRORS as exc:
                        self.log(f"{action.kind} {action.pr} failed: {exc}")
            if closed_any:
                try:
                    snap = self.snapshot(now)
                except (ForgeError, ValueError) as exc:
                    self.log(f"refreshing snapshot after close_issues failed: {exc}")
            actions_to_run = [a for a in actions if a.kind != "close_issues"]
        else:
            actions_to_run = actions
        for action in actions_to_run:
            try:
                self.execute(action, snap)
            except TICK_ERRORS as exc:
                self.log(f"{action.kind} {action.pr} failed: {exc}")
        if snap.root.state != "open" and not self.sessions.running():
            self.done = True                      # root closed: a clean exit, so launchd does not restart it
        if active and snap.plan and snap.children and not self.sessions.running() \
                and all(i.state == "closed" for i in snap.children.values()):
            self.priv.close_issue(self.ctx.repo, self.ctx.root, "链上所有工单均已关闭, pworkflow 收尾。\n")
            self.done = True
        if self.done or not active:
            self._clear_inflight()
        else:
            self._write_inflight(snap, local)
        self._tick_local = None
        return actions

    def snapshot(self, now: float) -> Snapshot:
        return chain.read_snapshot(self.ctx.forge, self.ctx.chain, self.ctx.operator, now, self.cache)

    def run_forever(self) -> None:
        with chain_lock(self.rundir):
            try:
                if shutil.which("caffeinate"):
                    subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
                self.log(f"pwf run {self.ctx.chain}{' (shadow)' if self.ctx.shadow else ''}")
                while not self.done:
                    try:
                        self.tick()
                    except Exception:  # zero-touch: one bad tick must never end the instance
                        self.log("tick crashed:\n" + traceback.format_exc())
                    time.sleep(int(self.cfg.get("tick_seconds", 60)))
            finally:
                self._clear_inflight()

    def preview(self) -> Tuple[Snapshot, LocalFacts, List[Action]]:
        """Read-only: the snapshot, local facts and the actions a tick would take now."""
        snap = self.snapshot(self.clock())
        local = self.local_facts(snap)
        return snap, local, state.decide(snap, self.sessions.running(), local, self.policy)

    # ---- facts ------------------------------------------------------------------------------------------------
    def peer_chains(self) -> List[dict]:
        """In-flight summaries of live sibling chains running on the same repository."""
        return ops.peer_chains(self.ctx, exclude=self.rundir)

    def _clear_inflight(self) -> None:
        try:
            (self.rundir / "inflight.json").unlink(missing_ok=True)
        except OSError:
            pass

    def _write_inflight(self, snap: Snapshot, local: LocalFacts) -> None:
        branches: List[str] = []
        files: List[str] = []
        running = self.sessions.running()
        if snap.plan:
            for p in snap.plan.prs:
                if p.id in self._ended_this_tick or p.repo != self.ctx.repo:
                    continue
                pr = snap.prs.get(p.id)
                if pr and pr.merged:
                    continue
                issues = [snap.children.get(n) for n in p.issues]
                if all(i is None or i.state == "closed" or i.has("pwf/skip") for i in issues):
                    continue
                busy = (f"impl:{p.id}" in running or f"review:{p.id}" in running
                        or p.id in self._started_this_tick)
                open_pr = bool(pr and pr.state == "open" and not pr.merged)
                ahead = local.ahead.get(p.id, 0) > 0
                if not (open_pr or busy or ahead):
                    continue
                if p.branch and p.branch not in branches:
                    branches.append(p.branch)
                for f in (local.files.get(p.id) or p.files):
                    if f and f not in files:
                        files.append(f)
        self._write_json_atomic(self.rundir / "inflight.json", {
            "chain": self.ctx.chain,
            "repo": self.ctx.repo,
            "pid": os.getpid(),
            "updated": self.clock(),
            "branches": branches,
            "files": files,
        })

    def local_facts(self, snap: Snapshot) -> LocalFacts:
        lf = LocalFacts(manager_failures=self.manager_failures(snap))
        for peer in self.peer_chains():
            lf.peer_branches.update(peer["branches"])
            for f in peer["files"]:
                if f not in lf.peer_files:
                    lf.peer_files.append(f)
        if not snap.plan:
            return lf
        running = self.sessions.running()
        now = self.clock()
        fetched = set()
        for p in snap.plan.prs:
            for role in ("implementer", "reviewer"):
                lf.failures[failure_key(role, p.id, p.attempt)] = (
                    self.sessions.failures(role, p.id, p.attempt) + self.local_fails(p.id, role, p.attempt))
            question = self.prdir(p.id) / "question.md"
            if question.exists():
                lf.questions[p.id] = question.read_text()
            pr = snap.prs.get(p.id)
            if pr is not None and pr.state == "open" and not pr.merged:
                at = self.merge_backoff.get((p.id, pr.head_sha), 0.0)
                if at and (now - at) < 1800:
                    lf.merge_held.add(p.id)
            try:                                  # one PR's Git trouble must not stop the tick
                path = self.ctx.work.worktree_path(p.repo, p.branch)
                if (pr and pr.merged) or not path.exists():
                    continue
                if p.repo not in fetched:
                    self.ctx.work.fetch(p.repo)
                    fetched.add(p.repo)
                base = f"origin/{self.default_branch(p.repo)}"
                lf.ahead[p.id] = self.ctx.work.ahead(path, base)
                lf.files[p.id] = self.ctx.work.changed_files(path, base)
                lf.delivered[p.id] = (self.prdir(p.id) / "pr.md").exists()
                lf.unpushed[p.id] = self.ctx.work.unpushed(path, p.branch)
                if pr is not None and pr.state == "open":
                    lf.foreign_push[p.id] = self.ctx.work.foreign(path, p.branch)
                    if lf.unpushed[p.id] and self.ctx.work.dirty(path):
                        lf.unpushed[p.id] = False
                        if f"impl:{p.id}" not in running:
                            self.log(f"warning: worktree of {p.id} is dirty; holding push of unpushed commits")
            except TICK_ERRORS as exc:
                self.log(f"local facts of {p.id} failed: {exc}")
        return lf

    def take_over(self, snap: Snapshot) -> None:
        """Take over open children never taken; a child handed back (taken marker, label removed) stays out."""
        for n, issue in snap.children.items():
            if issue.state == "open" and not markers.find(issue.comments, "taken", author=self.ctx.operator):
                try:
                    ops.take_over(self.ctx, n)
                except ForgeError as exc:
                    self.log(f"take over #{n} failed: {exc}")

    # ---- sessions ---------------------------------------------------------------------------------------------
    def finished(self, s, code: int, snap: Snapshot) -> None:
        self.log(f"session {s.key} ({s.cli}) exited {code}")
        if code != 0:
            return
        if s.role == "implementer" and not self.progressed(s):
            self.log(f"{s.key} exited 0 without progress")
            self.bump_fail(s.pr, "implementer", s.attempt)
        elif s.role == "reviewer":
            p = snap.plan.get(s.pr) if snap.plan else None
            pr = snap.prs.get(s.pr)
            if p and pr:
                self.conclude_review(p, pr, s.kind, s.attempt, snap)
        elif s.role == "manager":
            if any(e.startswith("insertion:") for e in s.kind.split(",")):
                self.save_manager_runs({})        # the user stepped in: every event gets fresh manager runs
            for event in s.kind.split(","):
                if event.startswith("question:"):
                    q = self.prdir(event.split(":", 1)[1]) / "question.md"
                    if q.exists():
                        q.rename(q.with_name(f"question.{int(self.clock())}.done"))

    def progressed(self, s) -> bool:
        """A worker that exits 0 must have delivered (new: commits + pr.md), moved the head (repair) or asked."""
        d = self.prdir(s.pr)
        if (d / "question.md").exists():
            return True
        try:
            head = self.ctx.work.head(Path(s.cwd))
            if s.kind == "new":
                base = f"origin/{self.default_branch(self.ctx.repo)}"
                return (d / "pr.md").exists() and self.ctx.work.ahead(Path(s.cwd), base) > 0
            return head != (d / "start-head").read_text().strip()
        except TICK_ERRORS:
            return False

    def conclude_review(self, p: PlanPR, pr: PullRequest, sha: str, attempt: int, snap: Snapshot) -> bool:
        """Validate the reviewer's files on disk and publish the decision. False when there is nothing valid."""
        d = self.review_dir(p.id, sha)
        req, rep, cond = d / "request.json", d / "report.json", d / "conditions.json"
        if not rep.exists():
            return False
        try:
            spec_tree = self.ctx.work.spec_tree(self.cfg["spec_repo"], json.loads(req.read_text())["SPEC_SHA"])
            envelope = reviewflow.conclude(spec_tree, req, rep)
            conditions = reviewflow.load_conditions(cond)
            conclusion = reviewflow.markdown(spec_tree, req, rep)
        except (reviewflow.ReviewInvalid, OSError, ValueError, KeyError) as exc:
            self.log(f"review report of {p.id} invalid: {exc}")
            self.bump_fail(p.id, "reviewer", attempt)
            rep.rename(rep.with_name(f"report.invalid.{int(self.clock())}.json"))
            return False
        verdict = reviewflow.verdict(envelope["report"], conditions)
        (d / "conclusion.md").write_text(conclusion)
        if verdict == "CONDITIONAL":
            self.open_conditions(snap, pr, conditions)
        self.priv.publish_review(p.repo, pr.number, p.issues, p.id, sha, verdict, attempt, conclusion)
        return True

    def open_conditions(self, snap: Snapshot, pr: PullRequest, conditions: List[dict]) -> None:
        """One Issue per condition, deduplicated by its marker, joined to the chain (design §10)."""
        have = {(f.get("pr"), f.get("n")): d["number"] for d in self.ctx.forge.search_issues(self.ctx.repo, ["pwf/managed"])
                for k, f in markers.parse(d.get("body") or "") if k == "condition"}
        cid = re.match(r"【([^】]+)】", snap.root.title)
        used = [int(x) for i in snap.children.values()
                for x in re.findall(rf"【{re.escape(cid.group(1))}-(\d+)】", i.title)] if cid else []
        seq = max(used, default=0)
        for i, c in enumerate(conditions, 1):
            n = have.get((str(pr.number), str(i)))
            if n:                                  # opened before a crash: make sure it joined the chain
                if n not in snap.children:
                    ops.child_add(self.ctx, n)
                continue
            seq += 1
            title = f"【{cid.group(1)}-{seq:02d}】{c['title']}" if cid else c["title"]
            body = (f"{markers.inert(c['body']).strip()}\n\n来源: PR #{pr.number} 的审查条件 {i}, 所属链 #{self.ctx.root}\n"
                    f"{markers.fmt('condition', pr=pr.number, n=i)}\n")
            ops.child_new(self.ctx, markers.inert(title), body)

    # ---- actions ----------------------------------------------------------------------------------------------
    def execute(self, a: Action, snap: Snapshot) -> None:
        p = snap.plan.get(a.pr) if snap.plan and a.pr else None
        pr = snap.prs.get(a.pr) if a.pr else None
        k = a.kind
        self.log(f"action {k} {a.pr} {a.reason}")
        if k == "stop_all":
            self.sessions.stop_all()
            self._clear_inflight()
        elif k == "stop":
            self.sessions.stop(a.data["key"])
        elif k == "manager":
            self.start_manager(snap, a.data["events"])
        elif k == "start_impl":
            if self.start_worker(snap, p, "new", ""):
                self._started_this_tick.add(p.id)
                if self._tick_local is not None:
                    self._write_inflight(snap, self._tick_local)
        elif k == "repair":
            self.start_repair(snap, p, pr, a.data["kind"])
        elif k == "push_open_pr":
            self.push_open(snap, p, pr)
        elif k == "review":
            self.start_review(snap, p, pr)
        elif k == "merge":
            self.merge(p, pr, a.data["sha"])
        elif k == "close_issues":
            for n in a.data["issues"]:
                self.priv.close_issue(p.repo, n, f"已由 PR #{pr.number} 合入交付, pworkflow 关单。\n")
        elif k == "refire_ci":
            if not a.data.get("reopen"):          # the marker first: a crash after the close is reopened next tick
                self.ctx.forge.comment(p.repo, pr.number, f"{markers.fmt('refire', sha=a.data['sha'])}\n"
                                       "CI 长时间没有结果, pworkflow 关闭并重开 PR 以重新触发 CI。\n")
                self.ctx.forge.set_pr_state(p.repo, pr.number, "closed")
            self.ctx.forge.set_pr_state(p.repo, pr.number, "open")
        elif k == "handback":
            self.handback(snap, p, a.data)
        elif k == "attention":
            ops.attention(self.ctx, a.data["issue"], a.data["text"], self.notifier)
        elif k == "notify":
            self.notifier.send(a.data["key"], a.data["text"])

    def start_manager(self, snap: Snapshot, events: List[str]) -> None:
        snap_path = self.rundir / "snapshot.json"
        dump = asdict(snap)
        dump["questions"] = {e.split(":", 1)[1]: (self.prdir(e.split(":", 1)[1]) / "question.md").read_text()
                             for e in events if e.startswith("question:")
                             and (self.prdir(e.split(":", 1)[1]) / "question.md").exists()}
        dump["peer_chains"] = self.peer_chains()
        snap_path.write_text(json.dumps(dump, ensure_ascii=False, indent=1))
        ctx = {"chain": self.ctx.chain, "snapshot_path": str(snap_path), "memory": self.memory_text(),
               "language": markers.root_flag(snap.root.body, "language", "lang"),
               "no_attention": markers.no_attention(snap.root.body),
               "pwf": f"{sys.executable} -m pwf", "skills_dir": str(ops.HOME / "skills"),
               "spec_tree": str(self.spec_tree), "plan_schema": ops.PLAN_SCHEMA}
        env = {"PWF_CHAIN": self.ctx.chain, "PWF_CONFIG": str(self.ctx.config_path),
               "PYTHONPATH": str(ops.HOME), "PWF_SNAPSHOT_BASIS": snap.fingerprint}
        if self.ctx.shadow:
            env["PWF_SHADOW"] = "1"
        started = self.sessions.spawn("manager", "manager", "", 0, str(ops.HOME), prompts.manager(ctx, events),
                                      self.timeout("manager"), kind=",".join(events), env=env)
        if started:
            runs = self.manager_runs()
            keys = [self.run_key(e, snap) for e in events]
            self.save_manager_runs({**runs, **{k: runs.get(k, 0) + 1 for k in keys}})
        else:
            self.notifier.send("no-cli:manager", "没有可用的 CLI 运行调度器 (全部缺失或额度用尽)。")

    def worker_ctx(self, snap: Snapshot, p: PlanPR) -> dict:
        self.ctx.work.fetch(p.repo)
        path = self.ctx.work.worktree(p.repo, p.branch, self.default_branch(p.repo))
        issues = [{"ref": f"{p.repo}#{n}", "title": snap.children[n].title, "body": snap.children[n].body}
                  for n in p.issues if n in snap.children]
        others = [f"- {q.id} {q.title} (issues {q.issues}, after {q.after}): "
                  f"{'merged' if snap.prs.get(q.id) and snap.prs[q.id].merged else 'open PR' if snap.prs.get(q.id) else 'not started'}"
                  for q in snap.plan.prs if q.id != p.id]
        self.prdir(p.id).mkdir(parents=True, exist_ok=True)
        return {"chain": self.ctx.chain, "root_title": snap.root.title, "pr": asdict(p), "issues": issues,
                "partial_issues": sorted(_partial_issues(snap, p)),
                "worktree": str(path), "branch": p.branch, "base": self.default_branch(p.repo),
                "language": markers.root_flag(snap.root.body, "language", "lang"),
                "rundir": str(self.prdir(p.id)), "spec_tree": str(self.spec_tree), "memory": self.memory_text(),
                "plan_summary": "\n".join(others) or "(no other PRs)"}

    def start_worker(self, snap: Snapshot, p: PlanPR, kind: str, details: str) -> bool:
        ctx = self.worker_ctx(snap, p)
        prompt = prompts.implementer(ctx) if kind == "new" else prompts.repair(ctx, kind, details)
        (self.prdir(p.id) / "start-head").write_text(self.ctx.work.head(Path(ctx["worktree"])))
        started = self.sessions.spawn(f"impl:{p.id}", "implementer", p.id, p.attempt, ctx["worktree"], prompt,
                                      self.timeout("implementer"), cli=p.cli, model=p.model, kind=kind,
                                      env={"PWF_PRDIR": ctx["rundir"]})
        if not started:
            self.notifier.send("no-cli:implementer", "没有可用的 CLI 运行实现者 (全部缺失或额度用尽)。")
        return bool(started)

    def start_repair(self, snap: Snapshot, p: PlanPR, pr: PullRequest, kind: str) -> None:
        details = ""
        if kind == "review":
            hit = markers.last(pr.comments, "review", author=self.ctx.operator, pr=p.id, attempt=p.attempt)
            details = hit[0].body if hit else ""
        elif kind == "ci":
            all_infra, run_ids, job_ids, details = _inspect_ci_failures(self.ctx.forge, p.repo, pr.head_sha)
            policy = getattr(self, "policy", None) or Policy()
            operator = getattr(self.ctx, "operator", None)
            attempt = getattr(p, "attempt", 1)
            comments = getattr(pr, "comments", ())
            clock = getattr(self, "clock", time.time)
            now = clock()
            reruns = markers.find(comments, "rerun", author=operator, pr=p.id, sha=pr.head_sha, attempt=attempt)
            if all_infra and run_ids:
                cur_jobs_str = ",".join(str(j) for j in job_ids)
                last_comment, last_fields = reruns[-1] if reruns else (None, {})
                mem_at = getattr(self, "infra_rerun_at", {}).get((p.id, pr.head_sha), 0.0)
                try:
                    comment_at = chain.iso_epoch(getattr(last_comment, "created_at", "")) if last_comment else 0.0
                except ValueError:
                    comment_at = 0.0
                last_at = max(mem_at, comment_at)
                pr_ci_since = float(getattr(pr, "ci_since", 0.0) or 0.0)
                last_jobs_str = last_fields.get("jobs", "")
                new_job = bool(last_jobs_str) and cur_jobs_str != last_jobs_str
                if (last_at > 0 and (now - last_at) < policy.infra_rerun_cooldown_seconds
                        and not new_job and pr_ci_since <= last_at):
                    if hasattr(self, "log"):
                        self.log(f"infra rerun cooldown active for {p.id} #{pr.number} @ {pr.head_sha[:10]}; "
                                 "waiting for fresh CI status")
                    return
                if len(reruns) < policy.max_infra_reruns and callable(getattr(self.ctx.forge, "rerun_run", None)):
                    reran_ids: List[int] = []
                    for run_id in run_ids:
                        try:
                            self.ctx.forge.rerun_run(p.repo, run_id)
                            reran_ids.append(run_id)
                        except ForgeError as exc:
                            if hasattr(self, "log"):
                                self.log(f"rerun_run failed for {p.id} #{pr.number} run {run_id}: {exc}")
                    if reran_ids:
                        if hasattr(self, "infra_rerun_at"):
                            self.infra_rerun_at[(p.id, pr.head_sha)] = now
                        run_str = ",".join(str(r) for r in reran_ids)
                        self.ctx.forge.comment(
                            p.repo, pr.number,
                            f"{markers.fmt('rerun', pr=p.id, sha=pr.head_sha, run=run_str, jobs=cur_jobs_str, attempt=attempt)}\n"
                            f"CI 失败判定为基础设施/runner 故障, pworkflow 自动重跑 run {run_str} "
                            f"(第 {len(reruns) + 1}/{policy.max_infra_reruns} 次)。\n",
                        )
                        if hasattr(self, "log"):
                            self.log(f"reran infra CI for {p.id} #{pr.number} @ {pr.head_sha[:10]} "
                                     f"runs={reran_ids} ({len(reruns) + 1}/{policy.max_infra_reruns})")
                        return
                    if hasattr(self, "log"):
                        self.log(f"all rerun_run calls failed for {p.id} #{pr.number}; falling back to AI repair")
        else:
            self.ctx.work.fetch(p.repo)
        if self.start_worker(snap, p, kind, details):
            self.ctx.forge.comment(p.repo, pr.number, f"{markers.fmt('repair', pr=p.id, kind=kind, sha=pr.head_sha, attempt=p.attempt)}\n"
                                   f"pworkflow 开始修复 ({REPAIR_CN[kind]})。\n")

    def push_open(self, snap: Snapshot, p: PlanPR, pr: Optional[PullRequest]) -> None:
        path = self.ctx.work.worktree(p.repo, p.branch, self.default_branch(p.repo))
        self.ctx.work.push(path, p.branch)
        if pr is not None:
            return
        title, body = self.pr_text(p, snap)
        self.ctx.forge.create_pr(p.repo, p.branch, self.default_branch(p.repo), title, body)

    def pr_text(self, p: PlanPR, snap: Optional[Snapshot] = None) -> Tuple[str, str]:
        lines = (self.prdir(p.id) / "pr.md").read_text().strip().splitlines()
        title = lines[0].lstrip("# ").strip() if lines else ""
        body = "\n".join(lines[1:]).strip()
        partial = _partial_issues(snap, p)
        for n in sorted(partial):
            body = re.sub(rf"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#{n}\b", f"Part of #{n}", body)
            if not re.search(rf"(?i)\bpart of\s+#{n}\b", body):
                body += f"\nPart of #{n}"
        missing = [n for n in p.issues if n not in partial and not re.search(rf"(?i)\bcloses\s+#{n}\b", body)]
        body += "".join(f"\nCloses #{n}" for n in missing)
        return title or p.title, body.strip() + "\n"

    def start_review(self, snap: Snapshot, p: PlanPR, pr: PullRequest) -> None:
        if self.conclude_review(p, pr, pr.head_sha, p.attempt, snap):   # a finished reviewer's result on disk
            return
        ctx = self.worker_ctx(snap, p)
        d = self.review_dir(p.id, pr.head_sha)
        (d / "conditions.json").unlink(missing_ok=True)
        refs = [f"{p.repo}#{n}" for n in p.issues]
        acceptance = "\n\n".join(f"{i['ref']} {i['title']}\n{i['body']}" for i in ctx["issues"])
        versions = [{"repository": p.repo, "number": pr.number, "base_sha": pr.base_sha, "head_sha": pr.head_sha}]
        request = reviewflow.build_request(", ".join(refs), self.spec_sha, acceptance, versions)
        (d / "request.json").write_text(json.dumps(request, ensure_ascii=False, indent=1))
        instructions = reviewflow.prepare(self.spec_tree, d / "request.json")
        ctx.update(versions=versions, head_sha=pr.head_sha, base_sha=pr.base_sha)
        prompt = prompts.reviewer(ctx, instructions, str(d / "report.json"), str(d / "conditions.json"))
        started = self.sessions.spawn(f"review:{p.id}", "reviewer", p.id, p.attempt, ctx["worktree"], prompt,
                                      self.timeout("reviewer"), kind=pr.head_sha, env={"PWF_REVIEW_DIR": str(d)})
        if not started:
            self.notifier.send("no-cli:reviewer", "没有可用的 CLI 运行审查者 (全部缺失或额度用尽)。")

    def merge(self, p: PlanPR, pr: PullRequest, sha: str) -> None:
        key = (p.id, sha)
        at = self.merge_backoff.get(key, 0.0)
        if at and self.clock() - at < 1800:
            return
        hit = markers.last(pr.comments, "review", author=self.ctx.operator, pr=p.id, attempt=p.attempt)
        conclusion = self.review_dir(p.id, hit[1]["sha"]) / "conclusion.md" if hit else None
        ok, out = self.priv.merge(p.repo, pr.number, sha, str(conclusion) if conclusion and conclusion.exists() else "")
        if ok:
            self.log(f"merged {p.id} #{pr.number} @ {sha[:10]}")
            if self.ctx.shadow:
                return
            self._ended_this_tick.add(p.id)
            try:
                self.ctx.work.remove_worktree(p.repo, p.branch)
            except WorkError as exc:
                self.log(f"worktree cleanup of {p.id} failed: {exc}")
            return
        self.merge_backoff[key] = self.clock()
        self.log(f"merge of {p.id} #{pr.number} refused: {' '.join(out.split())[-300:]}")
        self.notifier.send(f"merge-failed:{p.id}:{sha[:12]}", f"{p.repo} PR #{pr.number} 合入被拒: {out[-300:]}")

    def handback(self, snap: Snapshot, p: PlanPR, data: dict) -> None:
        self._ended_this_tick.add(p.id)
        for key in (f"impl:{p.id}", f"review:{p.id}"):
            self.sessions.stop(key)
        why = WHY_CN.get(data.get("why", ""), data.get("why", ""))
        for n in data["issues"]:
            issue = snap.children.get(n)
            if issue and issue.has("pwf/managed"):
                self.ctx.forge.remove_label(p.repo, n, "pwf/managed")
                self.ctx.forge.comment(p.repo, n, f"pworkflow 已交还本工单 ({why}), 不再处理。\n")

    # ---- helpers ----------------------------------------------------------------------------------------------
    def refresh_spec(self, now: float) -> None:
        """Latest Spec main when idle; while busy, drain new starts once Spec moved more than spec_drain_hours ago."""
        idle = not self.sessions.running()
        due = now - self.spec_checked > (600 if idle else 3600)
        if self.spec_sha and not due:
            return
        self.spec_checked = now
        sha = self.ctx.work.spec_main(self.cfg["spec_repo"])
        if not self.spec_sha or (idle and sha != self.spec_sha):
            self.spec_sha, self.spec_tree = sha, self.ctx.work.spec_tree(self.cfg["spec_repo"], sha)
            self.spec_pending_since, self.draining = 0.0, False
        elif sha != self.spec_sha:
            self.spec_pending_since = self.spec_pending_since or now
            self.draining = now - self.spec_pending_since > float(self.cfg.get("spec_drain_hours", 24)) * 3600

    def memory_text(self) -> str:
        repo = self.cfg["memory_repo"]
        try:
            self.memory_no = self.memory_no or memory.ensure(self.ctx.forge, repo)
            return memory.text(memory.lessons(self.ctx.forge, repo, self.memory_no, self.ctx.operator))
        except ForgeError as exc:
            self.log(f"memory unavailable: {exc}")
            return "(memory unavailable)"

    def default_branch(self, repo: str) -> str:
        if repo not in self.default_branches:
            self.default_branches[repo] = self.ctx.forge.default_branch(repo)
        return self.default_branches[repo]

    def prdir(self, pr_id: str) -> Path:
        return self.rundir / "prs" / pr_id

    def review_dir(self, pr_id: str, sha: str) -> Path:
        d = self.prdir(pr_id) / f"review-{sha[:12]}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _json(self, path: Path) -> dict:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    def local_fails(self, pr_id: str, role: str, attempt: int) -> int:
        """Failures the session table cannot see: exit 0 without progress, an invalid review report."""
        return int(self._json(self.prdir(pr_id) / "fails.json").get(f"{role}:{attempt}", 0))

    def bump_fail(self, pr_id: str, role: str, attempt: int) -> None:
        path = self.prdir(pr_id) / "fails.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        fails = self._json(path)
        fails[f"{role}:{attempt}"] = fails.get(f"{role}:{attempt}", 0) + 1
        path.write_text(json.dumps(fails))

    def manager_runs(self) -> Dict[str, int]:
        """Manager sessions spent on each still-open event; state.decide stops waking the manager at the limit."""
        return {k: int(v) for k, v in self._json(self.rundir / "manager-runs.json").items()}

    def save_manager_runs(self, runs: Dict[str, int]) -> None:
        (self.rundir / "manager-runs.json").write_text(json.dumps(runs))

    def _write_json_atomic(self, path: Path, data: dict) -> bool:
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            return True
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            self.log(f"warning: failed to write {path.name}: {exc}")
            return False

    def maybe_rerun_main_infra(self, snap: Snapshot) -> bool:
        """If main is red solely from infra/runner failures and below the rerun cap for this SHA, rerun it."""
        if snap.main_ci not in ("failure", "error") or not snap.main_sha:
            return False
        if not callable(getattr(self.ctx.forge, "rerun_run", None)):
            return False
        path = self.rundir / "main-reruns.json"
        raw = self._json(path)
        if raw.get("sha") == snap.main_sha:
            count = int(raw.get("count", 0))
            last_at = float(raw.get("at", 0.0))
            last_jobs = [int(j) for j in (raw.get("jobs") or [])]
            backoff_at = float(raw.get("backoff_at", 0.0))
        else:
            count, last_at, last_jobs, backoff_at = 0, 0.0, [], 0.0
        now = self.clock()
        cooldown = self.policy.infra_rerun_cooldown_seconds
        last_backoff = max(backoff_at, self.main_rerun_backoff.get(snap.main_sha, 0.0))
        if last_backoff > 0 and (now - last_backoff) < cooldown:
            return False
        if count >= self.policy.max_infra_reruns:
            return False
        all_infra, run_ids, job_ids, _details = _inspect_ci_failures(self.ctx.forge, self.ctx.repo, snap.main_sha)
        if not all_infra or not run_ids:
            return False
        if last_at > 0 and (now - last_at) < cooldown and (not last_jobs or job_ids == last_jobs):
            return False
        reran_ids: List[int] = []
        for run_id in run_ids:
            try:
                self.ctx.forge.rerun_run(self.ctx.repo, run_id)
                reran_ids.append(run_id)
            except ForgeError as exc:
                self.log(f"rerun_run failed for {self.ctx.repo} main run {run_id}: {exc}")
        if not reran_ids:
            self.main_rerun_backoff[snap.main_sha] = now
            self._write_json_atomic(path, {"sha": snap.main_sha, "count": count, "at": last_at,
                                           "jobs": last_jobs, "backoff_at": now})
            return False
        self._write_json_atomic(path, {"sha": snap.main_sha, "count": count + 1, "at": now, "jobs": job_ids})
        self.log(f"reran main infra CI for {self.ctx.repo}@{snap.main_sha[:10]} "
                 f"runs={reran_ids} ({count + 1}/{self.policy.max_infra_reruns})")
        return True

    @staticmethod
    def run_key(event: str, snap: Snapshot) -> str:
        """`issues-changed` counts per chain fingerprint and `main-red` per `main_sha`, so only runs that
        left the same state unresolved add up."""
        if event == "issues-changed":
            return f"{event}@{snap.fingerprint}"
        if event == "main-red":
            main_sha = getattr(snap, "main_sha", "") or ""
            return f"{event}@{main_sha}" if main_sha else event
        return event

    def manager_failures(self, snap: Snapshot) -> Dict[str, int]:
        runs = self.manager_runs()
        out = {e: n for e, n in runs.items()
               if not e.startswith("issues-changed") and e != "main-red" and not e.startswith("main-red@")}
        current_ic = runs.get(self.run_key("issues-changed", snap))
        if current_ic:
            out["issues-changed"] = current_ic
        main_ci = getattr(snap, "main_ci", None)
        if main_ci is None or main_ci in ("failure", "error"):
            current_mr = runs.get(self.run_key("main-red", snap))
            if current_mr:
                out["main-red"] = current_mr
        return out

    def prune_manager_runs(self, snap: Snapshot, actions: List[Action]) -> None:
        """An event the manager resolved is forgotten; one at the limit stays until the user steps in. Counts of
        `issues-changed` for an older chain state and `main-red` for an older/green main are dropped."""
        runs = self.manager_runs()
        current_ic = self.run_key("issues-changed", snap)
        main_ci = getattr(snap, "main_ci", None)
        main_is_red = main_ci is None or main_ci in ("failure", "error")
        current_mr = self.run_key("main-red", snap) if main_is_red else None
        stale = {e for e in runs
                 if (e.startswith("issues-changed") and e != current_ic)
                 or ((e == "main-red" or e.startswith("main-red@")) and e != current_mr)}
        if "manager" in self.sessions.running() or snap.root.has("pwf/pause"):
            if stale:
                self.save_manager_runs({e: n for e, n in runs.items() if e not in stale})
            return
        present = {self.run_key(e, snap) for a in actions if a.kind == "manager" for e in a.data["events"]}
        kept = {e: n for e, n in runs.items()
                if e not in stale and (e in present or n >= self.policy.max_manager_failures)}
        if kept != runs:
            self.save_manager_runs(kept)

    def free_bytes(self) -> int:
        if self._disk_free is not None:
            return int(self._disk_free(self.rundir))
        return shutil.disk_usage(self.rundir).free

    def timeout(self, role: str) -> float:
        return float(self.cfg.get("timeouts", {}).get(role, 3600))

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        try:
            print(line, flush=True)
        except OSError:
            pass
        try:
            with open(self.rundir / "loop.log", "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            try:
                print(f"warning: failed to append loop.log: {exc}", file=sys.stderr, flush=True)
            except OSError:
                pass
