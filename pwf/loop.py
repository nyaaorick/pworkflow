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
from typing import Dict, List, Optional, Tuple

from . import chain, markers, memory, ops, prompts, reviewflow, state
from .act import Privileged
from .forge import ForgeError
from .model import LABELS, Action, LocalFacts, PlanPR, Policy, PullRequest, Snapshot, failure_key
from .notify import Notifier
from .sessions import Sessions, chain_lock
from .work import WorkError

REPAIR_CN = {"review": "审查意见", "ci": "CI 失败", "conflict": "与 main 冲突"}
WHY_CN = {"pr-closed": "PR 被关闭", "foreign-push": "分支上有他人的提交"}
TICK_ERRORS = (ForgeError, WorkError, reviewflow.ReviewInvalid, OSError, ValueError, KeyError)


class Loop:
    def __init__(self, ctx: ops.Ctx, clock=time.time, sessions: Optional[Sessions] = None,
                 notifier: Optional[Notifier] = None, priv: Optional[Privileged] = None):
        self.ctx, self.cfg, self.clock = ctx, ctx.cfg, clock
        self.rundir = ctx.rundir
        self.policy = Policy(**self.cfg.get("policy", {}))
        self.sessions = sessions or Sessions(self.rundir, self.cfg["clis"], self.cfg["roles"], clock=clock)
        self.notifier = notifier or Notifier(self.cfg, self.rundir, ctx.shadow)
        self.priv = priv or Privileged(ctx.forge, self.cfg, self.rundir, ctx.shadow)
        self.cache: dict = {}
        self.down_since = 0.0
        self.labels_ok = False
        self.spec_sha, self.spec_tree = "", Path()
        self.spec_checked, self.spec_pending_since, self.draining = 0.0, 0.0, False
        self.memory_no = 0
        self.merge_backoff: Dict[Tuple[str, str], float] = {}
        self.default_branches: Dict[str, str] = {}
        self.done = False

    # ---- tick -------------------------------------------------------------------------------------------------
    def tick(self) -> List[Action]:
        now = self.clock()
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
        local = self.local_facts(snap)
        actions = state.decide(snap, self.sessions.running(), local, self.policy)
        self.prune_manager_runs(snap, actions)
        if self.draining:
            actions = [a for a in actions if a.kind != "start_impl"]
        for action in actions:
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
        return actions

    def snapshot(self, now: float) -> Snapshot:
        return chain.read_snapshot(self.ctx.forge, self.ctx.chain, self.ctx.operator, now, self.cache)

    def run_forever(self) -> None:
        with chain_lock(self.rundir):
            if shutil.which("caffeinate"):
                subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            self.log(f"pwf run {self.ctx.chain}{' (shadow)' if self.ctx.shadow else ''}")
            while not self.done:
                try:
                    self.tick()
                except Exception:  # zero-touch: one bad tick must never end the instance
                    self.log("tick crashed:\n" + traceback.format_exc())
                time.sleep(int(self.cfg.get("tick_seconds", 60)))

    def preview(self) -> Tuple[Snapshot, LocalFacts, List[Action]]:
        """Read-only: the snapshot, local facts and the actions a tick would take now."""
        snap = chain.read_snapshot(self.ctx.forge, self.ctx.chain, self.ctx.operator, self.clock())
        local = self.local_facts(snap)
        return snap, local, state.decide(snap, self.sessions.running(), local, self.policy)

    # ---- facts ------------------------------------------------------------------------------------------------
    def local_facts(self, snap: Snapshot) -> LocalFacts:
        lf = LocalFacts(manager_failures=self.manager_runs())
        if not snap.plan:
            return lf
        fetched = set()
        for p in snap.plan.prs:
            for role in ("implementer", "reviewer"):
                lf.failures[failure_key(role, p.id, p.attempt)] = (
                    self.sessions.failures(role, p.id, p.attempt) + self.local_fails(p.id, role, p.attempt))
            question = self.prdir(p.id) / "question.md"
            if question.exists():
                lf.questions[p.id] = question.read_text()
            pr = snap.prs.get(p.id)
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
                if pr and pr.state == "open":
                    lf.foreign_push[p.id] = self.ctx.work.foreign(path, p.branch)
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
        elif k == "stop":
            self.sessions.stop(a.data["key"])
        elif k == "manager":
            self.start_manager(snap, a.data["events"])
        elif k == "start_impl":
            self.start_worker(snap, p, "new", "")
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
        snap_path.write_text(json.dumps(dump, ensure_ascii=False, indent=1))
        ctx = {"chain": self.ctx.chain, "snapshot_path": str(snap_path), "memory": self.memory_text(),
               "pwf": f"{sys.executable} -m pwf", "skills_dir": str(ops.HOME / "skills"),
               "spec_tree": str(self.spec_tree), "plan_schema": ops.PLAN_SCHEMA}
        env = {"PWF_CHAIN": self.ctx.chain, "PWF_CONFIG": str(self.ctx.config_path), "PYTHONPATH": str(ops.HOME)}
        if self.ctx.shadow:
            env["PWF_SHADOW"] = "1"
        started = self.sessions.spawn("manager", "manager", "", 0, str(ops.HOME), prompts.manager(ctx, events),
                                      self.timeout("manager"), kind=",".join(events), env=env)
        if started:
            runs = self.manager_runs()
            self.save_manager_runs({**runs, **{e: runs.get(e, 0) + 1 for e in events}})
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
                "worktree": str(path), "branch": p.branch, "base": self.default_branch(p.repo),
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
            st = self.ctx.forge.combined_status(p.repo, pr.head_sha)
            details = "\n".join(f"- {s.get('context')}: {s.get('status')} {s.get('target_url')}"
                                for s in st.get("statuses") or [] if s.get("status") not in ("success", "pending"))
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
        title, body = self.pr_text(p)
        self.ctx.forge.create_pr(p.repo, p.branch, self.default_branch(p.repo), title, body)

    def pr_text(self, p: PlanPR) -> Tuple[str, str]:
        lines = (self.prdir(p.id) / "pr.md").read_text().strip().splitlines()
        title = lines[0].lstrip("# ").strip() if lines else ""
        body = "\n".join(lines[1:]).strip()
        missing = [n for n in p.issues if not re.search(rf"(?i)\bcloses\s+#{n}\b", body)]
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
        if self.clock() - self.merge_backoff.get(key, 0.0) < 1800:
            return
        hit = markers.last(pr.comments, "review", author=self.ctx.operator, pr=p.id, attempt=p.attempt)
        conclusion = self.review_dir(p.id, hit[1]["sha"]) / "conclusion.md" if hit else None
        ok, out = self.priv.merge(p.repo, pr.number, sha, str(conclusion) if conclusion and conclusion.exists() else "")
        if ok:
            self.log(f"merged {p.id} #{pr.number} @ {sha[:10]}")
            if self.ctx.shadow:
                return
            try:
                self.ctx.work.remove_worktree(p.repo, p.branch)
            except WorkError as exc:
                self.log(f"worktree cleanup of {p.id} failed: {exc}")
            return
        self.merge_backoff[key] = self.clock()
        self.log(f"merge of {p.id} #{pr.number} refused: {' '.join(out.split())[-300:]}")
        self.notifier.send(f"merge-failed:{p.id}:{sha[:12]}", f"{p.repo} PR #{pr.number} 合入被拒: {out[-300:]}")

    def handback(self, snap: Snapshot, p: PlanPR, data: dict) -> None:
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

    def prune_manager_runs(self, snap: Snapshot, actions: List[Action]) -> None:
        """An event the manager resolved is forgotten; one at the limit stays until the user steps in."""
        if "manager" in self.sessions.running() or snap.root.has("pwf/pause"):
            return
        present = {e for a in actions if a.kind == "manager" for e in a.data["events"]}
        runs = self.manager_runs()
        kept = {e: n for e, n in runs.items() if e in present or n >= self.policy.max_manager_failures}
        if kept != runs:
            self.save_manager_runs(kept)

    def timeout(self, role: str) -> float:
        return float(self.cfg.get("timeouts", {}).get(role, 3600))

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        print(line, flush=True)
        with open(self.rundir / "loop.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
