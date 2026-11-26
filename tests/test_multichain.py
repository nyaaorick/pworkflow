"""Multi-chain same-repo and cross-repo coordination tests:
- `is_chain_locked` non-blocking flock probe (dead/crashed chains auto-clear)
- `inflight.json` atomic lifecycle (immediate write on `start_impl`, real vs predicted files, cleared on merge/exit)
- End-to-end two-chain coordination on the same repo + cross-repo isolation + malformed peer tolerance
- `Loop.preview()` / `pwf web` read-only guarantee (never writes `inflight.json` to `rundir`)
"""
from __future__ import annotations

import json
import os
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Tuple

from pwf import markers, ops
from pwf.chain import fingerprint
from pwf.loop import Loop
from pwf.model import Issue, Plan, PlanPR
from pwf.notify import Notifier
from pwf.sessions import chain_lock, is_chain_locked
from pwf.web import Panel
from pwf.work import Work

from .test_state import HEAD, OP, kinds, only, plan_pr

REPO = "Calc/App"
OTHER_REPO = "Calc/Other"


def git(*args: str, cwd=None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class MultiChainForge:
    """In-memory multi-repo, multi-chain Gitea double with zero network calls."""

    def __init__(self) -> None:
        self.issues: dict = {}
        self.deps: dict = {}
        self.comments_map: dict = {}
        self.prs: dict = {}
        self.cid = 0

    def add_issue(self, repo: str, number: int, title: str, labels=("pwf/managed",), state: str = "open") -> dict:
        it = {
            "number": number,
            "title": title,
            "body": f"body {number}",
            "state": state,
            "labels": [{"name": x} for x in labels],
            "assignees": [{"login": OP}],
            "updated_at": "2026-11-26T00:00:00Z",
            "pull_request": None,
            "repository": {"full_name": repo},
        }
        self.issues[(repo, number)] = it
        return it

    def add_chain(self, repo: str, root_no: int, child_nos: list, prs: list, parallel: int = 3) -> str:
        self.add_issue(repo, root_no, f"【C{root_no}】Root", labels=("pwf/chain", "pwf/go"))
        kids_model = {}
        for n in child_nos:
            self.add_issue(repo, n, f"【C{root_no}-{n}】Child {n}", labels=("pwf/managed",))
            self.add_comment(repo, n, markers.fmt("taken", root=root_no))
            kids_model[n] = Issue(repo, n, f"【C{root_no}-{n}】Child {n}", f"body {n}", "open", ["pwf/managed"])
        self.deps[(repo, root_no)] = list(child_nos)
        root_model = Issue(repo, root_no, f"【C{root_no}】Root", f"body {root_no}", "open", ["pwf/chain", "pwf/go"])
        fp = fingerprint(root_model, kids_model)
        if prs is not None:
            plan = Plan(prs=prs, parallel=parallel, basis=fp)
            self.add_comment(repo, root_no, markers.plan_comment(plan, "plan"))
        return f"{repo}#{root_no}"

    def add_comment(self, repo: str, number: int, body: str) -> dict:
        self.cid += 1
        c = {"id": self.cid, "user": {"login": OP}, "body": body, "created_at": "2026-11-26T00:00:00Z"}
        self.comments_map.setdefault((repo, number), []).append(c)
        return c

    def set_pr(self, repo: str, number: int, branch: str, sha: str = HEAD, state: str = "open",
               merged: bool = False, ci: str = "pending", verdict: str = "") -> None:
        self.prs[(repo, branch)] = {
            "number": number,
            "title": f"PR {number}",
            "state": "closed" if merged else state,
            "merged": merged,
            "mergeable": True,
            "head": {"ref": branch, "sha": sha},
            "base": {"ref": "main", "sha": "m" * 40},
            "user": {"login": OP},
            "updated_at": "2026-11-26T00:00:00Z",
            "merged_at": "2026-11-26T00:00:00Z" if merged else "",
            "merge_commit_sha": "m" * 40 if merged else "",
            "_ci": ci,
        }
        if verdict:
            # Find matching plan PR id from root comments if needed, or caller passes comments directly
            pass

    def version(self) -> str: return "1.27.3"
    def ensure_labels(self, repo, names): return {}
    def default_branch(self, repo) -> str: return "main"
    def branch_head(self, repo, branch) -> str: return "m" * 40
    def issue(self, repo, n): return self.issues[(repo, n)]
    def dependencies(self, repo, n): return [self.issues[(repo, c)] for c in self.deps.get((repo, n), [])]
    def comments(self, repo, n): return list(self.comments_map.get((repo, n), []))
    def pr_by_branch(self, repo, base, branch): return self.prs.get((repo, branch))
    def combined_status(self, repo, sha):
        for pr in self.prs.values():
            if pr["head"]["sha"] == sha:
                st = pr.get("_ci", "success")
                return {"state": st, "statuses": [{"status": st, "context": "ci", "target_url": "",
                                                   "updated_at": "2026-11-26T00:00:00Z"}]}
        return {"state": "success", "statuses": [{"status": "success", "context": "ci", "target_url": "",
                                                  "updated_at": "2026-11-26T00:00:00Z"}]}
    def search_issues(self, repo, labels, state="all"):
        return [{"number": 999, "state": "open"}]
    def remove_label(self, repo, n, name):
        it = self.issues[(repo, n)]
        it["labels"] = [lab for lab in it["labels"] if lab["name"] != name]
    def add_labels(self, repo, n, names):
        it = self.issues[(repo, n)]
        have = {lab["name"] for lab in it["labels"]}
        it["labels"] += [{"name": x} for x in names if x not in have]
    def comment(self, repo, n, body): return self.add_comment(repo, n, body)


class FakeSessions:
    def __init__(self) -> None:
        self.live: dict = {}

    def poll(self): return []
    def running(self): return dict(self.live)
    def failures(self, *a): return 0

    def spawn(self, key: str, role: str, pr: str, attempt: int, cwd: str, prompt: str, timeout: float, **kw):
        s = SimpleNamespace(key=key, role=role, pr=pr, attempt=attempt, cwd=cwd, kind=kw.get("kind", ""))
        self.live[key] = s
        return s

    def stop(self, key: str) -> None:
        self.live.pop(key, None)

    def stop_all(self) -> None:
        self.live.clear()


class TestChainLockProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_missing_dir_or_lock_returns_false_without_creating_files(self) -> None:
        missing = self.tmp / "no-such-rundir"
        self.assertFalse(is_chain_locked(missing))
        self.assertFalse(missing.exists())

        empty_dir = self.tmp / "empty-rundir"
        empty_dir.mkdir()
        self.assertFalse(is_chain_locked(empty_dir))
        self.assertEqual(list(empty_dir.iterdir()), [])

    def test_in_process_and_cross_process_lock_and_crash_release(self) -> None:
        rundir = self.tmp / "run" / "Calc__App__100"
        with chain_lock(rundir):
            self.assertTrue(is_chain_locked(rundir))
        self.assertFalse(is_chain_locked(rundir))

        # Spawn a child process that acquires chain_lock and then gets SIGKILLed (simulating hard crash)
        code = (
            "import sys\nfrom pwf.sessions import chain_lock\n"
            "with chain_lock(sys.argv[1]):\n"
            "    print('held', flush=True)\n"
            "    sys.stdin.read()\n"
        )
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(rundir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env={**os.environ, "PYTHONPATH": str(repo_root)},
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        self.assertEqual(proc.stdout.readline().strip(), "held")
        self.assertTrue(is_chain_locked(rundir))

        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        self.assertTrue((rundir / "lock").exists())          # lock file remains on disk after crash
        self.assertFalse(is_chain_locked(rundir))            # kernel flock was released immediately!


class TestInflightAndTwoChainCoordination(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.forge = MultiChainForge()
        self.now = [2_000_000.0]
        self.cfg = {
            "operator": OP,
            "spec_repo": "Calc/Spec",
            "memory_repo": REPO,
            "workspace": str(self.tmp),
            "gitea_py": "x",
            "lead_dm": "x",
            "clis": {"fake": {"argv": ["true"]}},
            "roles": {r: [{"cli": "fake"}] for r in ("manager", "implementer", "reviewer")},
        }

    def _make_loop(self, chain_ref: str, work=None, priv=None) -> Tuple[Loop, FakeSessions]:
        ns = ops.chain_namespace(chain_ref)
        w = work or SimpleNamespace(
            namespace=ns,
            worktree_path=lambda r, b: self.tmp / "work" / "wt" / r.split("/")[1] / ns / b.replace("/", "--"),
            worktree=lambda r, b, base="main": self._ensure_dir(
                self.tmp / "work" / "wt" / r.split("/")[1] / ns / b.replace("/", "--")),
            fetch=lambda r: None,
            head=lambda p: "0" * 40,
            ahead=lambda p, b="origin/main": 0,
            changed_files=lambda p, b="origin/main": [],
            unpushed=lambda p, b: False,
            foreign=lambda p, b: False,
            dirty=lambda p: False,
            spec_main=lambda r: "s" * 40,
            spec_tree=lambda r, s: self.tmp,
            remove_worktree=lambda r, b: None,
        )
        ctx = ops.Ctx(self.cfg, self.tmp / "config.json", self.forge, w, chain_ref, home=self.tmp)
        sessions = FakeSessions()
        notifier = Notifier(self.cfg, ctx.rundir, run=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
        p = priv or SimpleNamespace(
            merge=lambda repo, num, sha, cf="": (True, "merged"),
            close_issue=lambda *a: None,
            publish_review=lambda *a: None,
        )
        loop = Loop(ctx, clock=lambda: self.now[0], sessions=sessions, notifier=notifier, priv=p,
                    disk_free=lambda _p: 50 * (1024 ** 3))
        return loop, sessions

    @staticmethod
    def _ensure_dir(path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_inflight_written_immediately_on_start_impl_and_cleared_on_merge_and_stop(self) -> None:
        prs = [
            PlanPR(id="P1", repo=REPO, issues=[101], branch="feat/a-one", title="A1", files=["src/a/"]),
            PlanPR(id="P2", repo=REPO, issues=[102], branch="feat/a-two", title="A2", files=["src/b/"]),
        ]
        ref = self.forge.add_chain(REPO, 100, [101, 102], prs, parallel=2)
        loop, sessions = self._make_loop(ref)

        snapshots_during_spawn = []
        orig_spawn = sessions.spawn

        def spy_spawn(key, *args, **kw):
            # When P2 spawns, P1's start_impl has ALREADY finished — inflight.json must already list P1!
            inflight_path = loop.rundir / "inflight.json"
            if key == "impl:P2":
                snapshots_during_spawn.append(json.loads(inflight_path.read_text()))
            return orig_spawn(key, *args, **kw)

        sessions.spawn = spy_spawn
        acts = loop.tick()
        self.assertEqual([a.pr for a in only(acts, "start_impl")], ["P1", "P2"])
        self.assertEqual(len(snapshots_during_spawn), 1)
        self.assertEqual(snapshots_during_spawn[0]["branches"], ["feat/a-one"])
        self.assertEqual(snapshots_during_spawn[0]["files"], ["src/a/"])

        inflight = json.loads((loop.rundir / "inflight.json").read_text())
        self.assertEqual(inflight["chain"], ref)
        self.assertEqual(inflight["repo"], REPO)
        self.assertEqual(inflight["pid"], os.getpid())
        self.assertEqual(inflight["branches"], ["feat/a-one", "feat/a-two"])
        self.assertEqual(inflight["files"], ["src/a/", "src/b/"])

        # Simulate P1 & P2 sessions done, P1 ready to merge (PASS + CI green), P2 handed back / closed
        sessions.live.clear()
        self.forge.set_pr(REPO, 11, "feat/a-one", sha=HEAD, ci="success")
        self.forge.add_comment(REPO, 11, markers.fmt("review", pr="P1", sha=HEAD, verdict="PASS", attempt=1))
        self.forge.issues[(REPO, 102)]["state"] = "closed"

        acts2 = loop.tick()
        self.assertIn("merge", kinds(acts2))
        # Immediately after P1 merged in this tick (and P2's issue closed), inflight.json has empty branches & files!
        inflight2 = json.loads((loop.rundir / "inflight.json").read_text())
        self.assertEqual(inflight2["branches"], [])
        self.assertEqual(inflight2["files"], [])

        # Removing pwf/go triggers stop_all / inactive -> cleans up inflight.json
        self.forge.remove_label(REPO, 100, "pwf/go")
        loop.tick()
        self.assertFalse((loop.rundir / "inflight.json").exists())

    def test_inflight_uses_real_changed_files_when_branch_has_commits(self) -> None:
        bare = self.tmp / "remotes" / "Calc" / "App.git"
        bare.parent.mkdir(parents=True)
        git("init", "--bare", "-q", "-b", "main", str(bare))
        seed = self.tmp / "seed"
        git("clone", "-q", str(bare), str(seed))
        git("checkout", "-q", "-b", "main", cwd=seed)
        (seed / "README.md").write_text("hi\n")
        git("add", "README.md", cwd=seed)
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init", cwd=seed)
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=seed)

        work = Work(self.tmp / "work", f"file://{self.tmp / 'remotes'}", namespace="chain-100")
        wt = work.worktree(REPO, "feat/real-diff")
        (wt / "src" / "actual.py").parent.mkdir(parents=True)
        (wt / "src" / "actual.py").write_text("x = 1\n")
        git("add", "src/actual.py", cwd=wt)
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "real edit", cwd=wt)

        prs = [PlanPR(id="P1", repo=REPO, issues=[101], branch="feat/real-diff", title="R", files=["src/predicted/"])]
        ref = self.forge.add_chain(REPO, 100, [101], prs)
        self.forge.set_pr(REPO, 11, "feat/real-diff", sha=work.head(wt), ci="pending")
        self.forge.add_comment(REPO, 11, markers.fmt("review", pr="P1", sha=work.head(wt), verdict="PASS", attempt=1))

        self.cfg["spec_repo"] = REPO
        loop, _ = self._make_loop(ref, work=work)
        loop.tick()
        inflight = json.loads((loop.rundir / "inflight.json").read_text())
        self.assertEqual(inflight["files"], ["src/actual.py"])

    def test_two_chain_same_repo_coordination_cross_repo_isolation_and_crash_recovery(self) -> None:
        # Chain A on Calc/App#100 claims branch "feat/shared-branch" and files ["src/auth/"]
        prs_a = [PlanPR(id="PA1", repo=REPO, issues=[101], branch="feat/shared-branch", title="PA1", files=["src/auth/"])]
        ref_a = self.forge.add_chain(REPO, 100, [101], prs_a)
        loop_a, _ = self._make_loop(ref_a)

        # Chain C on Calc/Other#300 (different repo!) touches ["src/billing/"]
        prs_c = [PlanPR(id="PC1", repo=OTHER_REPO, issues=[301], branch="feat/billing", title="PC1", files=["src/billing/"])]
        ref_c = self.forge.add_chain(OTHER_REPO, 300, [301], prs_c)
        loop_c, _ = self._make_loop(ref_c)

        # Chain B on Calc/App#200 has 3 ready PRs:
        # - PB1 collides on branch "feat/shared-branch" (disjoint files)
        # - PB2 overlaps files "src/auth/login.ts" with Chain A
        # - PB3 touches "src/billing/pay.ts" (overlaps Chain C on ANOTHER repo -> MUST NOT block!)
        prs_b = [
            PlanPR(id="PB1", repo=REPO, issues=[201], branch="feat/shared-branch", title="PB1", files=["src/docs/"]),
            PlanPR(id="PB2", repo=REPO, issues=[202], branch="feat/auth-tweak", title="PB2", files=["src/auth/login.ts"]),
            PlanPR(id="PB3", repo=REPO, issues=[203], branch="feat/billing", title="PB3", files=["src/billing/pay.ts"]),
        ]
        ref_b = self.forge.add_chain(REPO, 200, [201, 202, 203], prs_b, parallel=3)
        loop_b, sessions_b = self._make_loop(ref_b)

        # Also plant two locked sibling rundirs with corrupt/non-dict inflight.json to prove resilience
        corrupt1 = self.tmp / "run" / "Calc__App__901"
        corrupt2 = self.tmp / "run" / "Calc__App__902"

        with chain_lock(loop_a.rundir), chain_lock(loop_c.rundir), chain_lock(corrupt1), chain_lock(corrupt2):
            (corrupt1 / "inflight.json").write_text("{malformed json")
            (corrupt2 / "inflight.json").write_text('["not", "a", "dict"]')

            self.assertEqual([a.pr for a in only(loop_a.tick(), "start_impl")], ["PA1"])
            self.assertEqual([a.pr for a in only(loop_c.tick(), "start_impl")], ["PC1"])

            # Chain B ticks while Chain A & Chain C hold their locks:
            with chain_lock(loop_b.rundir):
                acts_b1 = loop_b.tick()
                self.assertEqual([a.pr for a in only(acts_b1, "start_impl")], ["PB3"])

                # Verify start_manager includes live same-repo peer_chains in snapshot.json
                snap_b = loop_b.snapshot(self.now[0])
                loop_b.start_manager(snap_b, ["issues-changed"])
                snap_dump = json.loads((loop_b.rundir / "snapshot.json").read_text())
                self.assertEqual(len(snap_dump["peer_chains"]), 1)
                self.assertEqual(snap_dump["peer_chains"][0]["chain"], ref_a)
                self.assertEqual(snap_dump["peer_chains"][0]["branches"], ["feat/shared-branch"])
                self.assertEqual(snap_dump["peer_chains"][0]["files"], ["src/auth/"])
                cli_snap = json.loads(ops.snapshot_json(loop_b.ctx))
                self.assertEqual(cli_snap["peer_chains"], snap_dump["peer_chains"])

        # Now Chain A has exited/crashed: its chain_lock is released, EVEN THOUGH its inflight.json is still on disk!
        self.assertTrue((loop_a.rundir / "inflight.json").exists())
        self.assertFalse(is_chain_locked(loop_a.rundir))

        with chain_lock(loop_b.rundir):
            acts_b2 = loop_b.tick()
            self.assertEqual([a.pr for a in only(acts_b2, "start_impl")], ["PB1", "PB2"])

    def test_preview_and_web_panel_never_write_inflight_json_to_rundir(self) -> None:
        prs_a = [PlanPR(id="PA1", repo=REPO, issues=[101], branch="feat/a", title="PA1", files=["src/shared/"])]
        ref_a = self.forge.add_chain(REPO, 100, [101], prs_a)
        loop_a, _ = self._make_loop(ref_a)

        prs_b = [
            PlanPR(id="PB1", repo=REPO, issues=[201], branch="feat/b1", title="PB1", files=["src/shared/x.ts"]),
            PlanPR(id="PB2", repo=REPO, issues=[202], branch="feat/b2", title="PB2", files=["src/clean/y.ts"]),
        ]
        ref_b = self.forge.add_chain(REPO, 200, [201, 202], prs_b, parallel=2)
        ctx_b = ops.Ctx(self.cfg, self.tmp / "config.json", self.forge,
                        Work(self.tmp / "work", "file:///none", namespace="chain-200"), ref_b, home=self.tmp)
        rundir_b = ctx_b.rundir

        with chain_lock(loop_a.rundir):
            loop_a.tick()
            panel = Panel(ctx_b, clock=lambda: self.now[0])
            before = sorted(p.name for p in rundir_b.iterdir())
            state = panel.state()
            after = sorted(p.name for p in rundir_b.iterdir())
            self.assertEqual(after, before)
            self.assertFalse((rundir_b / "inflight.json").exists())
            # Preview accurately reflects peer avoidance (only PB2 would start, PB1 deferred)
            self.assertEqual([a["pr"] for a in state["actions"] if a["kind"] == "start_impl"], ["PB2"])


if __name__ == "__main__":
    unittest.main()
