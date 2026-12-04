"""Phase 4 resilience tests: infra CI auto-rerun, main-red per-SHA lifecycle + main infra rerun,
plan-put snapshot-basis race fix, host safety guards (log ENOSPC, low disk, dirty worktree push guard),
and merge pacing."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pwf import cli, loop as loop_mod, markers, ops, prompts
from pwf.act import Privileged
from pwf.chain import read_snapshot
from pwf.forge import Forge, ForgeError
from pwf.loop import Loop, _inspect_ci_failures, is_infra_ci_failure
from pwf.model import Action, Comment, Issue, LocalFacts, Plan, PlanPR, Policy, PullRequest, Snapshot
from pwf.notify import Notifier
from pwf.state import decide
from pwf.work import Work

from .test_chain import add_pr, world as chain_world
from .test_forge import FakeTransport
from .test_state import HEAD, OLD, OP, child, go, kinds, mark, only, passed, plan_pr, pull, snap

STAMP = "2026-11-26T04:00:00.0000000Z "


def stamped(*lines: str) -> str:
    return "\n".join(STAMP + line for line in lines)


def git(*args: str, cwd=None) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


# ---------------------------------------------------------------------------
# 1. Forge Actions API & Infra CI Failure Classifier
# ---------------------------------------------------------------------------

class TestForgeActionsApi(unittest.TestCase):
    def setUp(self) -> None:
        self.t = FakeTransport()
        self.f = Forge("http://g.test", "SECRET", transport=self.t)

    def test_run_jobs_unwraps_jobs_envelope(self) -> None:
        jobs = [{"id": 101, "name": "build", "steps": [{"conclusion": "cancelled"}]}]
        self.t.on("GET", "/repos/O/R/actions/runs/55/jobs", {"total_count": 1, "jobs": jobs})
        self.assertEqual(self.f.run_jobs("O/R", 55), jobs)

    def test_run_jobs_handles_raw_list(self) -> None:
        jobs = [{"id": 102, "steps": []}]
        self.t.on("GET", "/repos/O/R/actions/runs/56/jobs", jobs)
        self.assertEqual(self.f.run_jobs("O/R", 56), jobs)

    def test_rerun_run_posts_and_accepts_empty_204(self) -> None:
        self.t.on("POST", "/repos/O/R/actions/runs/55/rerun", None, status=204)
        self.assertIsNone(self.f.rerun_run("O/R", 55))
        self.assertEqual(self.t.count("POST", "/repos/O/R/actions/runs/55/rerun"), 1)

    def test_rerun_run_error_raises_forge_error(self) -> None:
        self.t.on("POST", "/repos/O/R/actions/runs/55/rerun", {"message": "nope"}, status=500)
        with self.assertRaises(ForgeError) as cm:
            self.f.rerun_run("O/R", 55)
        self.assertEqual(cm.exception.status, 500)


class TestInfraCiClassifier(unittest.TestCase):
    def test_docker_daemon_errors_match_even_with_job_failed(self) -> None:
        for sig in (
            "all predefined address pools have been fully subnetted",
            "Error response from daemon: No such container",
            "failed to create network GITEA-ACTIONS-TASK-99_network",
        ):
            log = stamped("Starting container", sig, "Job 'build' failed")
            self.assertTrue(is_infra_ci_failure(log), msg=sig)

    def test_step_zero_all_cancelled_or_skipped_matches(self) -> None:
        steps = [
            {"name": "Set up job", "conclusion": "cancelled"},
            {"name": "Checkout", "conclusion": "skipped"},
            {"name": "Test", "conclusion": "skipped"},
        ]
        self.assertTrue(is_infra_ci_failure("", steps))
        self.assertTrue(is_infra_ci_failure(stamped("Preparing runner"), steps))

    def test_steps_with_success_or_failure_do_not_trigger_step_zero_rule(self) -> None:
        steps = [
            {"name": "Set up job", "conclusion": "success"},
            {"name": "Test", "conclusion": "failure"},
            {"name": "Cleanup", "conclusion": "skipped"},
        ]
        log = stamped("ok 1 - fine", "Job 'build' failed")
        self.assertFalse(is_infra_ci_failure(log, steps))

    def test_abrupt_mid_run_truncation_matches(self) -> None:
        log = stamped("Run npm ci", "added 900 packages in 8s", "Run npm test", "ok 1 - passes", "ok 2 - passes")
        self.assertTrue(is_infra_ci_failure(log))

    def test_empty_or_whitespace_log_without_cancelled_steps_is_false(self) -> None:
        self.assertFalse(is_infra_ci_failure(""))
        self.assertFalse(is_infra_ci_failure("   \n\t  "))
        self.assertFalse(is_infra_ci_failure(stamped("", "")))

    def test_real_test_and_build_failures_never_false_positive(self) -> None:
        cases = [
            stamped("ok 1 - a", "    not ok 2 - broken"),
            stamped("Running vitest", "FAIL src/app.test.ts", "expected 1 to be 2"),
            stamped("Running pytest", "AssertionError: boom"),
            stamped("src/index.ts(10,5): error TS2345: Type mismatch"),
            stamped("Run npm test", "##[error]Process completed with exit code 1."),
            stamped("Run npm test", "##[error]custom failure"),
            stamped("npm ERR! code ELIFECYCLE"),
            stamped("Error: Cannot find module 'foo'"),
            stamped("exitcode '1': failure"),
            stamped("Run custom check", "bad output", "Job failed"),
            stamped("Run custom check", "bad output", "Job 'lint' failed"),
            stamped("Run custom check", "bad output", "Cleaning up container"),
        ]
        for log in cases:
            self.assertFalse(is_infra_ci_failure(log), msg=log)

    def test_failed_step_conclusion_blocks_truncation_rule(self) -> None:
        steps = [
            {"name": "Set up job", "conclusion": "success"},
            {"name": "Run check", "conclusion": "failure"},
        ]
        # Log has no teardown or _CODE_FAIL line, yet step explicitly has conclusion == "failure"
        log = stamped("Run custom check", "something went wrong quietly")
        self.assertFalse(is_infra_ci_failure(log, steps))

    def test_inspect_ci_failures_filters_only_failure_or_error_and_exact_job_name(self) -> None:
        # "ui" must NOT match "CI / build (pull_request)" (substring match bug), while "build" MUST match.
        # Non-failure statuses like "cancelled"/"warning" must be ignored.
        forge = SimpleNamespace(
            combined_status=lambda repo, sha: {"state": "failure", "statuses": [
                {"context": "CI / build (pull_request)", "status": "failure",
                 "target_url": "/O/R/actions/runs/500/jobs/999"},
                {"context": "CI / note", "status": "warning",
                 "target_url": "/O/R/actions/runs/500/jobs/998"},
            ]},
            run_jobs=lambda repo, run_id: [
                {"id": 111, "name": "ui", "steps": [{"conclusion": "cancelled"}]},
                {"id": 222, "name": "build", "steps": [{"conclusion": "success"}, {"conclusion": "failure"}]},
            ],
            job_log=lambda repo, job_id: stamped("Run custom check", "quiet failure"),
        )
        all_infra, run_ids, job_ids, _details = _inspect_ci_failures(forge, "O/R", HEAD)
        self.assertFalse(all_infra)
        self.assertEqual(run_ids, [500])
        self.assertEqual(job_ids, [999])


# ---------------------------------------------------------------------------
# 2. PR Infra CI Auto-Rerun vs Code CI Repair
# ---------------------------------------------------------------------------

class TestPrInfraRerun(unittest.TestCase):
    def _make_stub(self, statuses, job_logs, run_jobs_map=None, max_infra_reruns=2,
                   rerun_fn=None, clock_ref=None, cooldown=300.0):
        reran = []
        comments = []
        workers = []
        logs = []
        now = clock_ref if clock_ref is not None else [1_000_000.0]

        def get_log(repo, job_id):
            val = job_logs[job_id]
            if isinstance(val, Exception):
                raise val
            return val

        def get_jobs(repo, run_id):
            return (run_jobs_map or {}).get(run_id, [])

        def do_rerun(repo, run_id):
            if rerun_fn is not None:
                return rerun_fn(repo, run_id)
            reran.append((repo, run_id))

        forge = SimpleNamespace(
            combined_status=lambda repo, sha: {"state": "failure", "statuses": statuses},
            job_log=get_log,
            run_jobs=get_jobs,
            rerun_run=do_rerun,
            comment=lambda repo, num, body: comments.append((repo, num, body)),
        )
        stub = SimpleNamespace(
            ctx=SimpleNamespace(forge=forge, operator=OP),
            policy=Policy(max_infra_reruns=max_infra_reruns, infra_rerun_cooldown_seconds=cooldown),
            clock=lambda: now[0],
            infra_rerun_at={},
            log=lambda msg: logs.append(msg),
            start_worker=lambda snap_, p, kind, details: (workers.append((p.id, kind, details)), True)[1],
        )
        return stub, reran, comments, workers, logs

    def test_all_infra_jobs_rerun_once_per_unique_run_and_skip_worker(self) -> None:
        statuses = [
            {"context": "CI / build", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"},
            {"context": "CI / test", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/902"},
            {"context": "CI / docs", "status": "success", "target_url": "/O/R/actions/runs/500/jobs/903"},
        ]
        job_logs = {
            901: stamped("Error response from daemon: all predefined address pools have been fully subnetted"),
            902: ForgeError(404, "no log", "GET logs"),
        }
        run_jobs = {
            500: [
                {"id": 901, "steps": []},
                {"id": 902, "steps": [{"conclusion": "cancelled"}, {"conclusion": "skipped"}]},
            ]
        }
        stub, reran, comments, workers, _ = self._make_stub(statuses, job_logs, run_jobs)
        p = plan_pr("P1", [1], attempt=1)
        pr = pull(number=42, head_sha=HEAD, comments=[])

        Loop.start_repair(stub, None, p, pr, "ci")

        self.assertEqual(reran, [("O/R", 500)])
        self.assertEqual(workers, [])
        self.assertEqual(len(comments), 1)
        repo, num, body = comments[0]
        self.assertEqual((repo, num), ("O/R", 42))
        parsed = markers.parse(body)
        self.assertEqual(parsed, [("rerun", {"pr": "P1", "sha": HEAD, "run": "500", "jobs": "901,902", "attempt": "1"})])

    def test_multiple_failing_infra_runs_each_rerun(self) -> None:
        statuses = [
            {"context": "CI / a", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"},
            {"context": "CI / b", "status": "failure", "target_url": "/O/R/actions/runs/501/jobs/902"},
        ]
        job_logs = {
            901: stamped("failed to create network net1"),
            902: stamped("Run npm ci", "added 100 packages"),  # truncated mid-stream
        }
        stub, reran, comments, workers, _ = self._make_stub(statuses, job_logs)
        Loop.start_repair(stub, None, plan_pr("P1", [1]), pull(number=42, head_sha=HEAD), "ci")
        self.assertEqual(reran, [("O/R", 500), ("O/R", 501)])
        self.assertEqual(workers, [])
        self.assertEqual(markers.parse(comments[0][2])[0][1]["run"], "500,501")

    def test_mixed_infra_and_code_failure_falls_through_to_ai_repair(self) -> None:
        statuses = [
            {"context": "CI / a", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"},
            {"context": "CI / b", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/902"},
        ]
        job_logs = {
            901: stamped("Error response from daemon: subnet full"),
            902: stamped("ok 1 - a", "not ok 2 - real bug", "Job 'b' failed"),
        }
        stub, reran, comments, workers, _ = self._make_stub(statuses, job_logs)
        Loop.start_repair(stub, None, plan_pr("P1", [1]), pull(number=42, head_sha=HEAD), "ci")
        self.assertEqual(reran, [])
        self.assertEqual(len(workers), 1)
        self.assertEqual(workers[0][1], "ci")
        self.assertEqual(markers.parse(comments[0][2])[0][0], "repair")

    def test_exhausted_infra_reruns_fall_through_to_ai_repair(self) -> None:
        statuses = [{"context": "CI / a", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"}]
        job_logs = {901: stamped("Error response from daemon: boom")}
        existing = [
            mark(1, "rerun", pr="P1", sha=HEAD, run=498, attempt=1),
            mark(2, "rerun", pr="P1", sha=HEAD, run=499, attempt=1),
        ]
        stub, reran, comments, workers, _ = self._make_stub(statuses, job_logs, max_infra_reruns=2)
        Loop.start_repair(stub, None, plan_pr("P1", [1], attempt=1), pull(number=42, head_sha=HEAD, comments=existing), "ci")
        self.assertEqual(reran, [])
        self.assertEqual(len(workers), 1)
        self.assertEqual(markers.parse(comments[0][2])[0][0], "repair")

    def test_rerun_cap_ignores_forged_old_sha_and_old_attempt_markers(self) -> None:
        statuses = [{"context": "CI / a", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"}]
        job_logs = {901: stamped("Error response from daemon: boom")}
        existing = [
            mark(1, "rerun", user="mallory", pr="P1", sha=HEAD, run=1, attempt=2),
            mark(2, "rerun", user="mallory", pr="P1", sha=HEAD, run=2, attempt=2),
            mark(3, "rerun", pr="P1", sha=OLD, run=3, attempt=2),
            mark(4, "rerun", pr="P1", sha=OLD, run=4, attempt=2),
            mark(5, "rerun", pr="P1", sha=HEAD, run=5, attempt=1),
            mark(6, "rerun", pr="P1", sha=HEAD, run=6, attempt=1),
            mark(7, "rerun", pr="P1", sha=HEAD, run=7, attempt=2),  # only 1 valid marker
        ]
        stub, reran, comments, workers, _ = self._make_stub(statuses, job_logs, max_infra_reruns=2)
        Loop.start_repair(stub, None, plan_pr("P1", [1], attempt=2), pull(number=42, head_sha=HEAD, comments=existing), "ci")
        self.assertEqual(reran, [("O/R", 500)])
        self.assertEqual(workers, [])
        self.assertEqual(markers.parse(comments[0][2])[0][0], "rerun")

    def test_rerun_markers_do_not_consume_repair_budget_in_state_decide(self) -> None:
        reruns = [
            mark(1, "rerun", pr="P1", sha=HEAD, run=10, attempt=1),
            mark(2, "rerun", pr="P1", sha=HEAD, run=11, attempt=1),
        ]
        acts = go(snap([plan_pr("P1", [1])], {"P1": passed(ci_state="failure", comments=reruns)}))
        self.assertEqual(kinds(acts), ["repair"])
        self.assertEqual(acts[0].data["kind"], "ci")

    def test_non_actions_failing_status_prevents_infra_rerun(self) -> None:
        statuses = [
            {"context": "CI / build", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"},
            {"context": "external/check", "status": "failure", "target_url": "https://ci.example/check/1"},
        ]
        job_logs = {901: stamped("Error response from daemon: boom")}
        stub, reran, comments, workers, _ = self._make_stub(statuses, job_logs)
        Loop.start_repair(stub, None, plan_pr("P1", [1]), pull(number=42, head_sha=HEAD), "ci")
        self.assertEqual(reran, [])
        self.assertEqual(len(workers), 1)

    def test_pr_rerun_cooldown_holds_stale_status_and_allows_fresh_failure(self) -> None:
        from pwf.chain import iso_epoch
        t0 = iso_epoch("2026-11-26T04:00:00Z")
        statuses = [{"context": "CI / build", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"}]
        job_logs = {901: stamped("Error response from daemon: subnet full"),
                    902: stamped("Error response from daemon: subnet full")}
        now = [t0]
        stub, reran, comments, workers, _ = self._make_stub(statuses, job_logs, max_infra_reruns=2, clock_ref=now)
        p = plan_pr("P1", [1], attempt=1)
        pr = pull(number=42, head_sha=HEAD, ci_since=t0 - 10.0, comments=[])

        # Tick 1: fires rerun 1/2
        Loop.start_repair(stub, None, p, pr, "ci")
        self.assertEqual(len(reran), 1)
        self.assertEqual(workers, [])
        pr.comments.append(Comment(1, OP, comments[-1][2], created_at="2026-11-26T04:00:00Z"))

        # Tick 2 (60s later, same stale status & job 901): MUST hold (no rerun 2/2, no AI worker)
        now[0] = t0 + 60.0
        Loop.start_repair(stub, None, p, pr, "ci")
        self.assertEqual(len(reran), 1)
        self.assertEqual(workers, [])

        # Tick 3 (new failing job 902 arrives even inside cooldown): fires rerun 2/2
        statuses[0]["target_url"] = "/O/R/actions/runs/500/jobs/902"
        pr.ci_since = t0 + 70.0
        now[0] = t0 + 80.0
        Loop.start_repair(stub, None, p, pr, "ci")
        self.assertEqual(len(reran), 2)
        self.assertEqual(workers, [])
        pr.comments.append(Comment(2, OP, comments[-1][2], created_at="2026-11-26T04:01:20Z"))

        # Tick 4 (30s later, stale status after rerun 2/2): MUST hold, NOT prematurely spawn AI worker
        now[0] = t0 + 110.0
        Loop.start_repair(stub, None, p, pr, "ci")
        self.assertEqual(len(reran), 2)
        self.assertEqual(workers, [])

        # Tick 5 (after cooldown expires): reruns exhausted -> falls through to AI repair
        now[0] = t0 + 500.0
        Loop.start_repair(stub, None, p, pr, "ci")
        self.assertEqual(len(reran), 2)
        self.assertEqual(len(workers), 1)

    def test_pr_rerun_forge_error_falls_back_or_keeps_partial_success(self) -> None:
        statuses = [{"context": "CI / a", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"}]
        job_logs = {901: stamped("Error response from daemon: boom")}

        def always_fail(repo, run_id):
            raise ForgeError(500, "boom", "POST rerun")

        stub, _reran, comments, workers, logs = self._make_stub(statuses, job_logs, rerun_fn=always_fail)
        Loop.start_repair(stub, None, plan_pr("P1", [1]), pull(number=42, head_sha=HEAD), "ci")
        self.assertEqual(len(workers), 1)
        self.assertEqual(markers.parse(comments[0][2])[0][0], "repair")
        self.assertTrue(any("rerun_run failed" in m for m in logs))

        # Partial success: run 500 succeeds, run 501 raises ForgeError -> posts rerun for 500, skips worker
        statuses2 = [
            {"context": "CI / a", "status": "failure", "target_url": "/O/R/actions/runs/500/jobs/901"},
            {"context": "CI / b", "status": "failure", "target_url": "/O/R/actions/runs/501/jobs/902"},
        ]
        job_logs2 = {901: stamped("failed to create network"), 902: stamped("failed to create network")}
        ok_runs = []

        def partial_fail(repo, run_id):
            if run_id == 501:
                raise ForgeError(500, "boom", "POST rerun")
            ok_runs.append(run_id)

        stub2, _, comments2, workers2, _ = self._make_stub(statuses2, job_logs2, rerun_fn=partial_fail)
        Loop.start_repair(stub2, None, plan_pr("P1", [1]), pull(number=42, head_sha=HEAD), "ci")
        self.assertEqual(ok_runs, [500])
        self.assertEqual(workers2, [])
        self.assertEqual(markers.parse(comments2[0][2])[0][1]["run"], "500")


# ---------------------------------------------------------------------------
# 3. main-red Per-SHA Lifecycle + Auto-Clear + main Infra Auto-Rerun
# ---------------------------------------------------------------------------

class TestMainRedLifecycleAndRerun(unittest.TestCase):
    def test_read_snapshot_populates_main_sha(self) -> None:
        _t, forge = chain_world(main_sha="deadbeef" * 5)
        s = read_snapshot(forge, "O/R#1", "op", now=1000.0)
        self.assertEqual(s.main_sha, "deadbeef" * 5)

    def test_run_key_and_manager_failures_for_main_red_per_sha(self) -> None:
        def s(fp="fp", main_sha="sha2", main_ci="failure", paused=False):
            return SimpleNamespace(fingerprint=fp, main_sha=main_sha, main_ci=main_ci,
                                   root=SimpleNamespace(has=lambda label: paused))

        self.assertEqual(Loop.run_key("main-red", s(main_sha="sha2")), "main-red@sha2")
        self.assertEqual(Loop.run_key("main-red", s(main_sha="")), "main-red")

        class Stub:
            def __init__(self, runs, running=()):
                self.runs, self.policy = dict(runs), Policy()
                self.sessions = SimpleNamespace(running=lambda: {k: None for k in running})
                self.run_key = Loop.run_key
            def manager_runs(self): return dict(self.runs)
            def save_manager_runs(self, runs): self.runs = dict(runs)

        # Legacy bare "main-red" and older SHA do not apply to sha2
        stub = Stub({"main-red": 2, "main-red@sha1": 2, "retro:P1": 1})
        self.assertEqual(Loop.manager_failures(stub, s(main_sha="sha2", main_ci="failure")), {"retro:P1": 1})

        # Current SHA count applies while red
        stub.runs["main-red@sha2"] = 2
        self.assertEqual(Loop.manager_failures(stub, s(main_sha="sha2", main_ci="failure")),
                         {"retro:P1": 1, "main-red": 2})

        # Turning green ignores even current SHA count
        self.assertEqual(Loop.manager_failures(stub, s(main_sha="sha2", main_ci="success")), {"retro:P1": 1})

        # Prune drops legacy bare and old SHA even while manager runs
        stub_running = Stub({"main-red": 2, "main-red@sha1": 2, "main-red@sha2": 2}, running=("manager",))
        Loop.prune_manager_runs(stub_running, s(main_sha="sha2", main_ci="failure"), [])
        self.assertEqual(stub_running.runs, {"main-red@sha2": 2})

        # Prune auto-clears current SHA as soon as main turns green
        stub_green = Stub({"main-red@sha2": 2, "retro:P1": 1})
        Loop.prune_manager_runs(stub_green, s(main_sha="sha2", main_ci="success"), [Action("manager", data={"events": ["retro:P1"]})])
        self.assertEqual(stub_green.runs, {"retro:P1": 1})

    def test_tick_reruns_main_infra_refreshes_snapshot_and_unblocks_green_pr(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        main_sha = "m" * 40
        main_state = {"ci": "failure"}
        reran = []

        plan = Plan(prs=[plan_pr("P1", [2], branch="feat/p1")], basis="fp")
        # Build a FakeForge-like minimal object
        class MainInfraForge:
            def version(self): return "1.27.3"
            def ensure_labels(self, repo, names): return {}
            def default_branch(self, repo): return "main"
            def branch_head(self, repo, branch): return main_sha
            def issue(self, repo, n):
                if n == 1:
                    return {"number": 1, "title": "root", "body": "", "state": "open",
                            "labels": [{"name": "pwf/chain"}, {"name": "pwf/go"}], "updated_at": "2026-11-26T00:00:00Z"}
                return {"number": 2, "title": "child", "body": "", "state": "open",
                        "labels": [{"name": "pwf/managed"}], "updated_at": "2026-11-26T00:00:00Z", "assignees": [{"login": OP}]}
            def dependencies(self, repo, n):
                return [self.issue(repo, 2)]
            def comments(self, repo, n):
                if n == 1:
                    # Stamp basis matching current fingerprint so manager doesn't fire issues-changed
                    from pwf.chain import fingerprint
                    fp = fingerprint(Issue("O/R", 1, "root", "", "open", ["pwf/chain", "pwf/go"]),
                                     {2: Issue("O/R", 2, "child", "", "open", ["pwf/managed"])})
                    p = Plan(prs=[plan_pr("P1", [2], branch="feat/p1")], basis=fp)
                    return [{"id": 1, "user": {"login": OP}, "body": markers.plan_comment(p, "plan"), "created_at": "2026-11-26T00:00:00Z"}]
                if n == 2:
                    return [{"id": 2, "user": {"login": OP}, "body": markers.fmt("taken", root=1), "created_at": "2026-11-26T00:00:00Z"}]
                if n == 10:
                    return [{"id": 3, "user": {"login": OP}, "body": markers.fmt("review", pr="P1", sha=HEAD, verdict="PASS", attempt=1),
                             "created_at": "2026-11-26T00:00:00Z"}]
                return []
            def pr_by_branch(self, repo, base, branch):
                return {"number": 10, "title": "P1", "state": "open", "merged": False, "mergeable": True,
                        "head": {"ref": branch, "sha": HEAD}, "base": {"ref": "main", "sha": main_sha},
                        "user": {"login": OP}, "updated_at": "2026-11-26T00:00:00Z", "merged_at": ""}
            def combined_status(self, repo, sha):
                if sha == main_sha:
                    return {"state": main_state["ci"], "statuses": [
                        {"context": "CI / build", "status": main_state["ci"],
                         "target_url": "/O/R/actions/runs/700/jobs/7001", "updated_at": "2026-11-26T00:00:00Z"}]}
                return {"state": "success", "statuses": [
                    {"context": "CI / build", "status": "success",
                     "target_url": "/O/R/actions/runs/701/jobs/7011", "updated_at": "2026-11-26T00:00:00Z"}]}
            def run_jobs(self, repo, run_id):
                return [{"id": 7001, "steps": []}]
            def job_log(self, repo, job_id):
                return stamped("Error response from daemon: all predefined address pools have been fully subnetted")
            def rerun_run(self, repo, run_id):
                reran.append((repo, run_id))
                main_state["ci"] = "pending"

        cfg = {"operator": OP, "spec_repo": "O/Spec", "memory_repo": "O/R", "workspace": str(tmp),
               "gitea_py": "x", "clis": {}, "roles": {}}
        work = SimpleNamespace(
            worktree_path=lambda r, b: tmp / "no-wt",
            spec_main=lambda r: "s" * 40,
            spec_tree=lambda r, s: tmp,
            remove_worktree=lambda r, b: None,
        )
        ctx = ops.Ctx(cfg, tmp / "config.json", MainInfraForge(), work, "O/R#1", home=tmp)
        merged = []
        priv = SimpleNamespace(
            merge=lambda repo, num, sha, cf="": (merged.append((repo, num, sha)), (True, "ok"))[1],
            close_issue=lambda *a: None,
        )
        dms = []
        notifier = Notifier(cfg, ctx.rundir, sink=lambda _k, text: dms.append(text))
        loop = Loop(ctx, priv=priv, notifier=notifier, disk_free=lambda _p: 50 * (1024 ** 3))
        # Seed an old SHA in main-reruns.json to verify pruning
        (ctx.rundir / "main-reruns.json").write_text(json.dumps({"old_sha": 2}))

        actions = loop.tick()

        self.assertEqual(reran, [("O/R", 700)])
        saved = json.loads((ctx.rundir / "main-reruns.json").read_text())
        self.assertEqual((saved["sha"], saved["count"], saved["jobs"]), (main_sha, 1, [7001]))
        self.assertGreater(saved["at"], 0)
        self.assertEqual(kinds(actions), ["merge"])
        self.assertEqual(merged, [("O/R", 10, HEAD)])
        self.assertEqual(dms, [])

    def test_maybe_rerun_main_infra_cooldown_cap_forge_error_and_atomic_write(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        reran = []
        now = [10_000.0]
        cur_job = [8001]
        log_text = {"text": stamped("Error response from daemon: boom")}
        fail_post = [False]

        def do_rerun(repo, run_id):
            if fail_post[0]:
                raise ForgeError(500, "server error", "POST rerun")
            reran.append((repo, run_id))

        forge = SimpleNamespace(
            combined_status=lambda repo, sha: {"state": "failure", "statuses": [
                {"context": "CI / build", "status": "failure",
                 "target_url": f"/O/R/actions/runs/800/jobs/{cur_job[0]}"}]},
            run_jobs=lambda repo, run_id: [{"id": cur_job[0], "steps": []}],
            job_log=lambda repo, job_id: log_text["text"],
            rerun_run=do_rerun,
        )
        cfg = {"operator": OP, "spec_repo": "O/Spec", "memory_repo": "O/R", "workspace": str(tmp),
               "gitea_py": "x", "clis": {}, "roles": {},
               "policy": {"max_infra_reruns": 2, "infra_rerun_cooldown_seconds": 300.0}}
        ctx = ops.Ctx(cfg, tmp / "config.json", forge, Work(tmp / "w", "file:///none"), "O/R#1", home=tmp)
        loop = Loop(ctx, clock=lambda: now[0], disk_free=lambda _p: 50 * (1024 ** 3))

        s1 = snap([], main_ci="failure")
        s1.main_sha = "sha1"
        # First rerun succeeds
        self.assertTrue(loop.maybe_rerun_main_infra(s1))
        self.assertEqual(len(reran), 1)
        # Immediate next tick on unchanged job 8001 within cooldown MUST NOT burn rerun 2/2
        now[0] += 60.0
        self.assertFalse(loop.maybe_rerun_main_infra(s1))
        self.assertEqual(len(reran), 1)
        # New failing job 8002 triggers rerun 2/2 even within cooldown
        cur_job[0] = 8002
        now[0] += 30.0
        self.assertTrue(loop.maybe_rerun_main_infra(s1))
        self.assertEqual(len(reran), 2)
        # Cap of 2 reached even after cooldown expires
        now[0] += 600.0
        self.assertFalse(loop.maybe_rerun_main_infra(s1))
        self.assertEqual(len(reran), 2)

        # Real code failure on new SHA does not rerun
        s2 = snap([], main_ci="failure")
        s2.main_sha = "sha2"
        log_text["text"] = stamped("not ok 1 - unit test failed", "Job 'build' failed")
        self.assertFalse(loop.maybe_rerun_main_infra(s2))
        self.assertEqual(len(reran), 2)

        # ForgeError on all rerun_run calls backs off without burning count
        log_text["text"] = stamped("Error response from daemon: subnet full")
        fail_post[0] = True
        self.assertFalse(loop.maybe_rerun_main_infra(s2))
        self.assertEqual(len(reran), 2)
        # Next tick within cooldown does NOT spam failing POSTs
        fail_post[0] = False
        now[0] += 60.0
        self.assertFalse(loop.maybe_rerun_main_infra(s2))
        self.assertEqual(len(reran), 2)

        # After backoff cooldown expires, sha2 succeeds and resets/prunes main-reruns.json
        now[0] += 400.0
        self.assertTrue(loop.maybe_rerun_main_infra(s2))
        self.assertEqual(len(reran), 3)
        saved = json.loads((ctx.rundir / "main-reruns.json").read_text())
        self.assertEqual((saved["sha"], saved["count"], saved["jobs"]), ("sha2", 1, [8002]))

        # Atomic write preserves existing main-reruns.json if ENOSPC occurs
        before = (ctx.rundir / "main-reruns.json").read_text()
        with mock.patch("os.replace", side_effect=OSError(28, "No space left on device")):
            ok = loop._write_json_atomic(ctx.rundir / "main-reruns.json", {"sha": "sha3", "count": 1})
        self.assertFalse(ok)
        self.assertEqual((ctx.rundir / "main-reruns.json").read_text(), before)
        self.assertEqual(list(ctx.rundir.glob("main-reruns.json.*.tmp")), [])


# ---------------------------------------------------------------------------
# 4. plan-put Snapshot-Basis Race Fix (#1564)
# ---------------------------------------------------------------------------

class TestPlanPutBasis(unittest.TestCase):
    def test_start_manager_passes_pwf_snapshot_basis_env(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        captured = {}

        class FakeSessions:
            def spawn(self, *args, **kwargs):
                captured["env"] = kwargs.get("env")
                return SimpleNamespace(key="manager")
            def running(self): return {}

        cfg = {"operator": OP, "spec_repo": "O/Spec", "memory_repo": "O/R", "workspace": str(tmp),
               "gitea_py": "x", "clis": {}, "roles": {}}
        forge = SimpleNamespace(search_issues=lambda *a, **kw: [{"number": 9, "state": "open"}],
                                comments=lambda *a, **kw: [])
        ctx = ops.Ctx(cfg, tmp / "config.json", forge, Work(tmp / "w", "file:///none"), "O/R#1", home=tmp)
        loop = Loop(ctx, sessions=FakeSessions())
        s = snap([plan_pr()], fp="fp-seen-by-manager")
        loop.start_manager(s, ["issues-changed"])
        self.assertEqual(captured["env"]["PWF_SNAPSHOT_BASIS"], "fp-seen-by-manager")

    def test_plan_put_uses_explicit_then_env_then_current_fingerprint(self) -> None:
        t, forge = chain_world()
        posted = []
        def spy_comment(repo, n, body):
            posted.append(body)
            return {"id": 99}
        forge.comment = spy_comment
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        ctx = ops.Ctx({"operator": "op"}, tmp / "config.json", forge, Work(tmp / "w", "file:///none"), "O/R#1", home=tmp)
        raw_plan = json.dumps({"parallel": 2, "prs": [
            {"id": "P1", "repo": "O/R", "issues": [2], "branch": "feat/p1", "title": "一"}]})

        current_fp = read_snapshot(forge, "O/R#1", "op", now=1000.0).fingerprint
        # A forge problem reading main or its checks must not block plan publication.
        branch_head = mock.patch.object(forge, "branch_head", side_effect=AssertionError("plan-put does not read main"))
        branch_head.start()
        self.addCleanup(branch_head.stop)

        # 1. No env, no arg -> stamps current snapshot fingerprint
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PWF_SNAPSHOT_BASIS", None)
            p1 = ops.plan_put(ctx, raw_plan, "s1")
        self.assertEqual(p1.basis, current_fp)

        # 2. PWF_SNAPSHOT_BASIS set -> stamps manager's snapshot basis even if chain moved (triggers issues-changed!)
        with mock.patch.dict(os.environ, {"PWF_SNAPSHOT_BASIS": "stale-fp-before-1564"}):
            p2 = ops.plan_put(ctx, raw_plan, "s2")
        self.assertEqual(p2.basis, "stale-fp-before-1564")
        self.assertNotEqual(p2.basis, current_fp)

        # 3. Explicit basis arg overrides PWF_SNAPSHOT_BASIS and whitespace is stripped
        with mock.patch.dict(os.environ, {"PWF_SNAPSHOT_BASIS": "  from-env  "}), \
                mock.patch.object(forge, "comments", wraps=forge.comments) as comments:
            p3 = ops.plan_put(ctx, raw_plan, "s3", basis="  explicit-basis  ")
            p4 = ops.plan_put(ctx, raw_plan, "s4", basis="   ")
            self.assertEqual(comments.call_args_list, [mock.call("O/R", 1), mock.call("O/R", 1)])
        self.assertEqual(p3.basis, "explicit-basis")
        self.assertEqual(p4.basis, "from-env")

        # 4. Whitespace-only env and basis fall back to current snapshot fingerprint
        with mock.patch.dict(os.environ, {"PWF_SNAPSHOT_BASIS": "   "}):
            p5 = ops.plan_put(ctx, raw_plan, "s5", basis="  ")
        self.assertEqual(p5.basis, current_fp)

    def test_tick_executes_close_issues_before_manager_so_basis_reflects_close(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        from pwf.chain import fingerprint
        child_state = {"state": "open"}
        order = []
        manager_env = {}

        class CloseThenManagerForge:
            def version(self): return "1.27.3"
            def ensure_labels(self, repo, names): return {}
            def default_branch(self, repo): return "main"
            def branch_head(self, repo, branch): return "m" * 40
            def issue(self, repo, n):
                if n == 1:
                    return {"number": 1, "title": "root", "body": "", "state": "open",
                            "labels": [{"name": "pwf/chain"}, {"name": "pwf/go"}], "updated_at": "2026-11-26T00:00:00Z"}
                return {"number": 2, "title": "c2", "body": "", "state": child_state["state"],
                        "labels": [{"name": "pwf/managed"}], "updated_at": "2026-11-26T00:00:00Z", "assignees": [{"login": OP}]}
            def dependencies(self, repo, n):
                return [self.issue(repo, 2)]
            def comments(self, repo, n):
                if n == 1:
                    fp = fingerprint(Issue("O/R", 1, "root", "", "open", ["pwf/chain", "pwf/go"]),
                                     {2: Issue("O/R", 2, "c2", "", "open", ["pwf/managed"])})
                    p = Plan(prs=[plan_pr("P1", [2], branch="feat/p1")], basis=fp)
                    return [{"id": 1, "user": {"login": OP}, "body": markers.plan_comment(p, "p"), "created_at": "2026-11-26T00:00:00Z"}]
                if n == 2:
                    return [{"id": 2, "user": {"login": OP}, "body": markers.fmt("taken", root=1), "created_at": "2026-11-26T00:00:00Z"}]
                return []
            def pr_by_branch(self, repo, base, branch):
                return {"number": 10, "title": "P1", "state": "closed", "merged": True, "mergeable": True,
                        "head": {"ref": branch, "sha": HEAD}, "base": {"ref": "main", "sha": "m" * 40},
                        "user": {"login": OP}, "updated_at": "2026-11-26T00:00:00Z", "merged_at": "2026-11-26T00:00:00Z"}
            def combined_status(self, repo, sha):
                return {"state": "success", "statuses": [{"status": "success", "context": "ci", "target_url": "",
                                                          "updated_at": "2026-11-26T00:00:00Z"}]}
            def search_issues(self, *a, **kw): return [{"number": 9, "state": "open"}]

        class SpySessions:
            def __init__(self): self.live = {}
            def poll(self): return []
            def running(self): return dict(self.live)
            def failures(self, *a): return 0
            def spawn(self, key, *args, **kwargs):
                order.append("manager")
                manager_env.update(kwargs.get("env") or {})
                self.live[key] = SimpleNamespace(key=key)
                return self.live[key]

        def do_close(repo, num, note):
            order.append(f"close:{num}")
            child_state["state"] = "closed"

        cfg = {"operator": OP, "spec_repo": "O/Spec", "memory_repo": "O/R", "workspace": str(tmp),
               "gitea_py": "x", "clis": {}, "roles": {}}
        work = SimpleNamespace(worktree_path=lambda r, b: tmp / "no-wt",
                               spec_main=lambda r: "s" * 40, spec_tree=lambda r, s: tmp)
        ctx = ops.Ctx(cfg, tmp / "config.json", CloseThenManagerForge(), work, "O/R#1", home=tmp)
        priv = SimpleNamespace(close_issue=do_close)
        loop = Loop(ctx, sessions=SpySessions(), priv=priv, disk_free=lambda _p: 50 * (1024 ** 3))

        loop.tick()

        self.assertEqual(order, ["close:2", "manager"])
        closed_fp = fingerprint(Issue("O/R", 1, "root", "", "open", ["pwf/chain", "pwf/go"]),
                                {2: Issue("O/R", 2, "c2", "", "closed", ["pwf/managed"])})
        self.assertEqual(manager_env["PWF_SNAPSHOT_BASIS"], closed_fp)

    def test_manager_prompt_documents_basis_env_and_flag(self) -> None:
        ctx = {"chain": "O/R#1", "snapshot_path": "/tmp/s.json", "memory": "",
               "pwf": "python3 -m pwf", "skills_dir": "/tmp/skills", "spec_tree": "/tmp/spec",
               "plan_schema": "{}"}
        text = prompts.manager(ctx, ["issues-changed"])
        self.assertIn("PWF_SNAPSHOT_BASIS", text)
        self.assertIn("--basis", text)

    def test_cli_plan_put_accepts_optional_basis_flag(self) -> None:
        ap = cli.parser()
        args_default = ap.parse_args(["plan-put", "p.json"])
        self.assertIsNone(args_default.basis)
        args_basis = ap.parse_args(["plan-put", "p.json", "--summary", "hi", "--basis", "abc123"])
        self.assertEqual(args_basis.basis, "abc123")

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        plan_file = tmp / "p.json"
        plan_file.write_text('{"prs": []}')
        seen = {}
        fake_ctx = SimpleNamespace(chain="O/R#1", cfg={})
        with mock.patch.object(ops, "load", return_value=fake_ctx), \
             mock.patch.object(ops, "plan_put", side_effect=lambda c, t, s, basis="": (seen.update(basis=basis), Plan(prs=[], v=2))[1]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["--chain", "O/R#1", "plan-put", str(plan_file), "--basis", "my-basis"])
        self.assertEqual((rc, seen["basis"]), (0, "my-basis"))


# ---------------------------------------------------------------------------
# 5. Targeted retrospective lookup
# ---------------------------------------------------------------------------

class TestRetrospective(unittest.TestCase):
    def test_retro_done_reads_only_the_plan_and_its_target_pr(self) -> None:
        transport, forge = chain_world()
        add_pr(transport, state="closed", merged=True)
        transport.on("POST", "/repos/O/R/issues/7/comments", {"id": 12}, status=201)
        ctx = ops.Ctx({"operator": "op"}, Path("config.json"), forge, mock.Mock(), "O/R#1")

        ops.retro_done(ctx, "P1", "复盘记录")

        self.assertEqual([(call.method, call.path) for call in transport.calls], [
            ("GET", "/repos/O/R/issues/1/comments"),
            ("GET", "/repos/O/R"),
            ("GET", "/repos/O/R/pulls/main/feat/p1"),
            ("POST", "/repos/O/R/issues/7/comments"),
        ])
        self.assertEqual(transport.calls[-1].body, {"body": "<!-- pwf:retro pr=P1 -->\n复盘记录\n"})


# ---------------------------------------------------------------------------
# 6. Host Safety Guards & Merge Pacing
# ---------------------------------------------------------------------------

class TestHostSafetyAndMergePacing(unittest.TestCase):
    def test_loop_log_handles_oserror_enospc_without_raising(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cfg = {"operator": OP, "spec_repo": "O/Spec", "memory_repo": "O/R", "workspace": str(tmp),
               "gitea_py": "x", "clis": {}, "roles": {}}
        ctx = ops.Ctx(cfg, tmp / "config.json", SimpleNamespace(), Work(tmp / "w", "file:///none"), "O/R#1", home=tmp)
        loop = Loop(ctx)

        err_buf = io.StringIO()
        out_buf = io.StringIO()
        with mock.patch("builtins.open", side_effect=OSError(28, "No space left on device")):
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                loop.log("tick crashed")  # must not raise
        self.assertIn("No space left on device", err_buf.getvalue())

    def test_low_disk_suppresses_start_impl_allows_merge_and_notifies_once(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        from pwf.chain import fingerprint
        root_i = Issue("O/R", 1, "root", "", "open", ["pwf/chain", "pwf/go"])
        kids = {
            2: Issue("O/R", 2, "c2", "", "open", ["pwf/managed"]),
            3: Issue("O/R", 3, "c3", "", "open", ["pwf/managed"]),
        }
        fp = fingerprint(root_i, kids)
        plan = Plan(prs=[
            plan_pr("P1", [2], branch="feat/p1"),
            plan_pr("P2", [3], branch="feat/p2"),
        ], basis=fp, parallel=3)

        class DiskForge:
            def version(self): return "1.27.3"
            def ensure_labels(self, repo, names): return {}
            def default_branch(self, repo): return "main"
            def branch_head(self, repo, branch): return "m" * 40
            def issue(self, repo, n):
                if n == 1:
                    return {"number": 1, "title": "root", "body": "", "state": "open",
                            "labels": [{"name": "pwf/chain"}, {"name": "pwf/go"}], "updated_at": "2026-11-26T00:00:00Z"}
                return {"number": n, "title": f"c{n}", "body": "", "state": "open",
                        "labels": [{"name": "pwf/managed"}], "updated_at": "2026-11-26T00:00:00Z", "assignees": [{"login": OP}]}
            def dependencies(self, repo, n):
                return [self.issue(repo, 2), self.issue(repo, 3)] if n == 1 else []
            def comment(self, repo, n, body):          # the claim record (intake) of P2's Issue
                return {"id": 100 + n}
            def comments(self, repo, n):
                if n == 1:
                    return [{"id": 1, "user": {"login": OP}, "body": markers.plan_comment(plan, "p"), "created_at": "2026-11-26T00:00:00Z"}]
                if n in (2, 3):
                    return [{"id": n, "user": {"login": OP}, "body": markers.fmt("taken", root=1), "created_at": "2026-11-26T00:00:00Z"}]
                if n == 10:
                    return [{"id": 10, "user": {"login": OP}, "body": markers.fmt("review", pr="P1", sha=HEAD, verdict="PASS", attempt=1),
                             "created_at": "2026-11-26T00:00:00Z"}]
                return []
            def pr_by_branch(self, repo, base, branch):
                if branch == "feat/p1":
                    return {"number": 10, "title": "P1", "state": "open", "merged": False, "mergeable": True,
                            "head": {"ref": branch, "sha": HEAD}, "base": {"ref": "main", "sha": "m" * 40},
                            "user": {"login": OP}, "updated_at": "2026-11-26T00:00:00Z", "merged_at": ""}
                return None
            def combined_status(self, repo, sha):
                return {"state": "success", "statuses": [{"status": "success", "context": "ci", "target_url": "",
                                                          "updated_at": "2026-11-26T00:00:00Z"}]}

        cfg = {"operator": OP, "spec_repo": "O/Spec", "memory_repo": "O/R", "workspace": str(tmp),
               "gitea_py": "x", "clis": {}, "roles": {}, "policy": {"min_free_gb": 5.0}}
        work = SimpleNamespace(
            worktree_path=lambda r, b: tmp / "no-wt",
            spec_main=lambda r: "s" * 40,
            spec_tree=lambda r, s: tmp,
            remove_worktree=lambda r, b: None,
        )
        ctx = ops.Ctx(cfg, tmp / "config.json", DiskForge(), work, "O/R#1", home=tmp)
        merged = []
        priv = SimpleNamespace(
            merge=lambda repo, num, sha, cf="": (merged.append((repo, num)), (True, "ok"))[1],
            close_issue=lambda *a: None,
        )
        dms = []
        notifier = Notifier(cfg, ctx.rundir, sink=lambda _k, text: dms.append(text))
        # Simulate low disk episode 1 at t=1000, deduplicated at t=1060, recovery at t=1120, episode 2 at t=2000
        now = [1000.0]
        free_bytes = [2 * (1024 ** 3)]
        loop = Loop(ctx, clock=lambda: now[0], priv=priv, notifier=notifier, disk_free=lambda _p: free_bytes[0])
        loop.start_worker = lambda *a, **kw: True

        actions1 = loop.tick()
        now[0] = 1060.0
        actions2 = loop.tick()

        self.assertNotIn("start_impl", kinds(actions1))
        self.assertIn("merge", kinds(actions1))
        self.assertEqual(merged, [("O/R", 10), ("O/R", 10)])
        self.assertEqual(len(dms), 1)  # deduplicated within episode 1
        self.assertIn("low-disk:1000", json.loads((ctx.rundir / "notified.json").read_text()))

        # Recovery (>= 5 GB): start_impl proceeds and low_disk_since resets
        now[0] = 1120.0
        free_bytes[0] = 20 * (1024 ** 3)
        actions_ok = loop.tick()
        self.assertIn("start_impl", kinds(actions_ok))
        self.assertIn("merge", kinds(actions_ok))
        self.assertEqual(len(dms), 1)

        # Episode 2 low disk at t=2000 sends a fresh notification
        now[0] = 2000.0
        free_bytes[0] = 1 * (1024 ** 3)
        actions_ep2 = loop.tick()
        self.assertNotIn("start_impl", kinds(actions_ep2))
        self.assertEqual(len(dms), 2)
        self.assertIn("low-disk:2000", json.loads((ctx.rundir / "notified.json").read_text()))

    def test_work_dirty_ignores_untracked_and_blocks_tracked_edits_and_conflicts(self) -> None:
        self.assertFalse(hasattr(loop_mod, "_JOB"))
        tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env_patch = mock.patch.dict(os.environ, {
            "HOME": str(tmp), "XDG_CONFIG_HOME": str(tmp), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_TERMINAL_PROMPT": "0",
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)

        bare = tmp / "remotes" / "O" / "R.git"
        bare.parent.mkdir(parents=True)
        git("init", "--bare", "-q", "-b", "main", str(bare))
        seed = tmp / "seed"
        git("clone", "-q", str(bare), str(seed))
        git("checkout", "-q", "-b", "main", cwd=seed)
        (seed / "a.txt").write_text("base\n")
        git("add", "a.txt", cwd=seed)
        git("commit", "-q", "-m", "init", cwd=seed)
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=seed)

        work = Work(tmp / "pw", f"file://{tmp / 'remotes'}/")
        wt = work.worktree("O/R", "feat/p1")
        self.assertFalse(work.dirty(wt))

        # Push initial PR commit
        (wt / "f.txt").write_text("v1\n")
        git("add", "f.txt", cwd=wt)
        git("commit", "-q", "-m", "v1", cwd=wt)
        work.push(wt, "feat/p1")

        # Unpushed commit + untracked build artifact (e.g. from reviewer) MUST NOT block push
        (wt / "f.txt").write_text("v2\n")
        git("add", "f.txt", cwd=wt)
        git("commit", "-q", "-m", "repair commit", cwd=wt)
        (wt / "build-artifact.tmp").write_text("untracked\n")
        self.assertTrue(work.unpushed(wt, "feat/p1"))
        self.assertFalse(work.dirty(wt))

        cfg = {"operator": OP, "spec_repo": "O/Spec", "memory_repo": "O/R", "workspace": str(tmp),
               "gitea_py": "x", "clis": {}, "roles": {}}
        forge = SimpleNamespace(default_branch=lambda r: "main")
        ctx = ops.Ctx(cfg, tmp / "config.json", forge, work, "O/R#1", home=tmp)
        loop = Loop(ctx)
        logged = []
        loop.log = lambda msg: logged.append(msg)

        s = snap([plan_pr("P1", [1], branch="feat/p1")], {"P1": pull(head_branch="feat/p1")})
        lf_untracked = loop.local_facts(s)
        self.assertTrue(lf_untracked.unpushed["P1"])
        self.assertEqual(logged, [])

        # Modified tracked file DOES mark dirty and holds push
        (wt / "f.txt").write_text("v2-dirty\n")
        self.assertTrue(work.dirty(wt))
        lf_dirty = loop.local_facts(s)
        self.assertFalse(lf_dirty.unpushed["P1"])
        self.assertTrue(any("dirty" in m for m in logged))

        # While impl:P1 is running, warning is suppressed even though unpushed stays False
        logged.clear()
        orig_running = loop.sessions.running
        loop.sessions.running = lambda: {"impl:P1": SimpleNamespace(key="impl:P1")}
        lf_running = loop.local_facts(s)
        self.assertFalse(lf_running.unpushed["P1"])
        self.assertEqual(logged, [])
        loop.sessions.running = orig_running

        # Staged change also marks dirty
        git("add", "f.txt", cwd=wt)
        self.assertTrue(work.dirty(wt))
        git("reset", "--hard", "HEAD", cwd=wt)
        self.assertFalse(work.dirty(wt))

        # Unresolved merge conflict (UU) also marks dirty
        (seed / "a.txt").write_text("main-side\n")
        git("add", "a.txt", cwd=seed)
        git("commit", "-q", "-m", "main edit", cwd=seed)
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=seed)
        (wt / "a.txt").write_text("pr-side\n")
        git("add", "a.txt", cwd=wt)
        git("commit", "-q", "-m", "pr edit", cwd=wt)
        work.fetch("O/R")
        merge_proc = subprocess.run(["git", "merge", "origin/main"], cwd=wt, capture_output=True, text=True)
        self.assertNotEqual(merge_proc.returncode, 0)
        self.assertTrue(work.dirty(wt))
        lf_conflict = loop.local_facts(s)
        self.assertFalse(lf_conflict.unpushed["P1"])

    def test_max_merges_per_tick_caps_merges_and_skips_merge_held_prs(self) -> None:
        plan = [plan_pr("P1", [1]), plan_pr("P2", [2]), plan_pr("P3", [3]), plan_pr("P4", [4])]
        pulls = {
            "P1": passed("P1", number=11),
            "P2": passed("P2", number=12),
            "P3": passed("P3", number=13),
        }
        s = snap(plan, pulls)

        # Default (0 = unlimited): all 3 merge + P4 starts
        acts_default = go(s, policy=Policy())
        self.assertEqual([a.pr for a in only(acts_default, "merge")], ["P1", "P2", "P3"])
        self.assertEqual([a.pr for a in only(acts_default, "start_impl")], ["P4"])

        # Cap = 1: only P1 merges, P4 still starts
        acts_one = go(s, policy=Policy(max_merges_per_tick=1))
        self.assertEqual([a.pr for a in only(acts_one, "merge")], ["P1"])
        self.assertEqual([a.pr for a in only(acts_one, "start_impl")], ["P4"])

        # Cap = 1 with P1 in merge_held: P2 merges instead of starving behind P1!
        acts_held = go(s, policy=Policy(max_merges_per_tick=1), merge_held={"P1"})
        self.assertEqual([a.pr for a in only(acts_held, "merge")], ["P2"])

        # Cap = 2: P1 and P2 merge
        acts_two = go(s, policy=Policy(max_merges_per_tick=2))
        self.assertEqual([a.pr for a in only(acts_two, "merge")], ["P1", "P2"])

        # Loop.local_facts populates merge_held from self.merge_backoff and expires after 1800s
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        now = [5000.0]
        cfg = {"operator": OP, "spec_repo": "O/Spec", "memory_repo": "O/R", "workspace": str(tmp),
               "gitea_py": "x", "clis": {}, "roles": {}}
        work = SimpleNamespace(worktree_path=lambda r, b: tmp / "no-wt")
        ctx = ops.Ctx(cfg, tmp / "config.json", SimpleNamespace(), work, "O/R#1", home=tmp)
        loop = Loop(ctx, clock=lambda: now[0])
        loop.merge_backoff[("P1", HEAD)] = 4500.0  # 500s ago (< 1800s)
        lf1 = loop.local_facts(s)
        self.assertEqual(lf1.merge_held, {"P1"})
        now[0] = 6500.0  # 2000s later (>= 1800s)
        lf2 = loop.local_facts(s)
        self.assertEqual(lf2.merge_held, set())


class TestLocalOnlyNotifierAndDoctor(unittest.TestCase):
    def test_notifier_local_only_no_feishu_or_subprocess(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        seen = []
        n = Notifier({}, tmp, sink=lambda k, text: seen.append((k, text)))
        out = io.StringIO()
        with mock.patch("subprocess.run", side_effect=AssertionError("must never spawn subprocess")):
            with contextlib.redirect_stdout(out):
                self.assertTrue(n.send("k1", "first alert"))
                self.assertTrue(n.send("k1", "duplicate ignored"))
                self.assertTrue(n.send("k2", "second alert"))
        self.assertEqual(seen, [("k1", "first alert"), ("k2", "second alert")])
        self.assertIn("[notify] k1: first alert", out.getvalue())
        self.assertNotIn("duplicate ignored", out.getvalue())
        saved = json.loads((tmp / "notified.json").read_text())
        self.assertEqual(saved, {"k1": "first alert", "k2": "second alert"})

        shadow_seen = []
        s = Notifier({}, tmp, shadow=True, sink=lambda k, text: shadow_seen.append((k, text)))
        shadow_out = io.StringIO()
        with contextlib.redirect_stdout(shadow_out):
            self.assertTrue(s.send("k3", "shadow alert"))
        self.assertEqual(shadow_seen, [])
        self.assertIn("[shadow] notify k3: shadow alert", shadow_out.getvalue())

    def test_doctor_passes_without_lead_dm(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        gitea_py = tmp / "gitea.py"
        secrets = tmp / "secrets.json"
        gitea_py.write_text("#!/usr/bin/env python3\n")
        secrets.write_text("{}\n")
        cfg = {
            "operator": OP,
            "spec_repo": "O/Spec",
            "memory_repo": "O/R",
            "workspace": str(tmp),
            "gitea_py": str(gitea_py),
            "secrets_file": str(secrets),
            "clis": {"true_cli": {"argv": ["true"]}},
            "roles": {},
        }
        self.assertNotIn("lead_dm", cfg)
        forge = SimpleNamespace(
            version=lambda: "1.27.3",
            me=lambda: OP,
            search_issues=lambda repo, labels: [{"number": 9, "state": "open"}],
        )
        ctx = ops.Ctx(cfg, tmp / "config.json", forge, Work(tmp / "w", "file:///none"), "", home=tmp)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ops.doctor(ctx)
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertNotIn("lead_dm", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
