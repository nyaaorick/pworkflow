"""End to end: a fake Gitea, local bare Git remotes, fake CLI sessions and the real pinned Spec review script drive a
two-PR chain from start to the root being closed."""
from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from pwf import ops
from pwf.act import Privileged
from pwf.loop import Loop
from pwf.notify import Notifier
from pwf.work import Work

SPEC_REVIEW = Path("/Users/nyaaorick/Developer/project/.spec-skills/revisions/"
                   "39ac8f20971009bb30b8ab7a9c988fd2b0ff4d10/skills/review")
OP = "op"
REPO = "Calc/App"

FAKE_CLI = r"""#!/bin/sh
cat > /dev/null
case "$PWF_SESSION" in
  impl:*)
    [ -e "$PWF_PRDIR/../../../../lazy" ] && exit 0
    echo "$PWF_SESSION" >> "work-$(echo "$PWF_SESSION" | tr ':' '-').txt"
    git add -- work-*.txt
    git -c user.name=t -c user.email=t@example.com commit -qm "work $PWF_SESSION"
    printf '实现 %s\n## 关联工单\n\n## 改动说明\n\n## 验证结果\n' "$PWF_SESSION" > "$PWF_PRDIR/pr.md" ;;
  review:*)
    python3 -I - "$PWF_REVIEW_DIR" <<'PY'
import json, sys, pathlib
d = pathlib.Path(sys.argv[1])
req = json.loads((d / "request.json").read_text())
(d / "report.json").write_text(json.dumps({"versions": req["VERSIONS"], "acceptance": "met", "blockers": [],
                                           "evidence": ["fake reviewer ran the checks"]}))
extra = d.parents[4] / "conditions.json"   # <tmp>/run/<chain>/prs/<id>/review-<sha>
(d / "conditions.json").write_text(extra.read_text() if extra.exists() else "[]")
PY
    ;;
esac
exit 0
"""


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class FakeForge:
    """Just enough of Gitea, shaped like its JSON, for chain/ops/loop."""

    def __init__(self, remotes: Path):
        self.remotes, self.n, self.cid, self.clock = remotes, 0, 0, 0
        self.items, self.notes, self.deps, self.label_ids, self.status = {}, {}, {}, {}, {}

    def _ts(self):
        self.clock += 1
        return (datetime.datetime(2026, 11, 24) + datetime.timedelta(seconds=self.clock)).isoformat() + "Z"

    def _head(self, branch):
        return git("rev-parse", branch, cwd=self.remotes / f"{REPO}.git")

    def _label_objs(self, names):
        return [{"id": self.ensure_labels(REPO, [n])[n], "name": n} for n in names]

    # server / repo
    def version(self): return "1.27.3"
    def me(self): return OP
    def default_branch(self, repo): return "main"
    def branch_head(self, repo, branch): return self._head(branch)

    # issues
    def create_issue(self, repo, title, body, labels=()):
        self.n += 1
        self.items[self.n] = {"number": self.n, "title": title, "body": body, "state": "open",
                              "labels": self._label_objs(labels), "assignees": [], "updated_at": self._ts(),
                              "pull_request": None}
        return self.items[self.n]

    def issue(self, repo, n): return self.items[n]

    def edit_issue(self, repo, n, **fields):
        it = self.items[n]
        if "assignees" in fields:
            fields["assignees"] = [{"login": a} for a in fields["assignees"]]
        it.update(fields)
        it["updated_at"] = self._ts()
        return it

    def comments(self, repo, n): return list(self.notes.get(n, []))

    def comment(self, repo, n, body):
        self.cid += 1
        c = {"id": self.cid, "user": {"login": OP}, "body": body, "created_at": self._ts()}
        self.notes.setdefault(n, []).append(c)
        self.items[n]["updated_at"] = self._ts()
        return c

    def delete_comment(self, repo, cid):
        for lst in self.notes.values():
            lst[:] = [c for c in lst if c["id"] != cid]

    def edit_comment(self, repo, cid, body):
        for lst in self.notes.values():
            for c in lst:
                if c["id"] == cid:
                    c["body"] = body
        return {"id": cid}

    def dependencies(self, repo, n): return [self.items[d] for d in self.deps.get(n, [])]

    def add_dependency(self, repo, n, dep_repo, dep_n):
        if dep_n not in self.deps.setdefault(n, []):
            self.deps[n].append(dep_n)

    def ensure_labels(self, repo, names):
        for name in names:
            self.label_ids.setdefault(name, len(self.label_ids) + 1)
        return {name: self.label_ids[name] for name in names}

    def get_all(self, path, params=None):
        return [{"id": i, "name": n} for n, i in self.label_ids.items()]

    def add_labels(self, repo, n, names):
        have = {lab["name"] for lab in self.items[n]["labels"]}
        self.items[n]["labels"] += self._label_objs([x for x in names if x not in have])
        self.items[n]["updated_at"] = self._ts()

    def remove_label(self, repo, n, name):
        self.items[n]["labels"] = [lab for lab in self.items[n]["labels"] if lab["name"] != name]
        self.items[n]["updated_at"] = self._ts()

    def search_issues(self, repo, labels, state="all"):
        return [i for i in self.items.values() if not i["pull_request"]
                and set(labels) <= {lab["name"] for lab in i["labels"]}]

    # pull requests
    def _pr_view(self, it):
        if it["state"] == "open":
            it["head"]["sha"] = self._head(it["head"]["ref"])
        return it

    def pr_by_branch(self, repo, base, branch):
        hits = [i for i in self.items.values() if i["pull_request"] and i["head"]["ref"] == branch]
        return self._pr_view(hits[-1]) if hits else None

    def create_pr(self, repo, head, base, title, body):
        self.n += 1
        self.items[self.n] = {"number": self.n, "title": title, "body": body, "state": "open", "merged": False,
                              "merged_at": None, "mergeable": True, "labels": [], "assignees": [],
                              "head": {"ref": head, "sha": self._head(head)},
                              "base": {"ref": base, "sha": self._head(base)}, "user": {"login": OP},
                              "updated_at": self._ts(), "merge_commit_sha": None, "pull_request": {"merged": False}}
        return self.items[self.n]

    def set_pr_state(self, repo, n, state): self.items[n]["state"] = state

    def combined_status(self, repo, sha):
        state = self.status.get(sha, "success")
        return {"state": state, "statuses": [{"status": state, "context": "ci", "target_url": "u",
                                              "updated_at": "2026-11-24T00:00:00Z"}]}

    def merge(self, n):
        it = self.items[n]
        bare = self.remotes / f"{REPO}.git"
        with tempfile.TemporaryDirectory() as tmp:
            git("clone", "-q", str(bare), tmp)
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "merge", "-q", "--no-ff",
                f"origin/{it['head']['ref']}", "-m", f"Merge #{n}", cwd=tmp)
            git("push", "-q", "origin", "HEAD:main", cwd=tmp)
        it.update(state="closed", merged=True, merged_at=self._ts(), merge_commit_sha=self._head("main"))


@unittest.skipUnless(SPEC_REVIEW.exists() and shutil.which("git"), "pinned Spec review skill not available")
class ChainEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        remotes = self.tmp / "remotes"
        for name, seed in ((REPO, None), ("Calc/Spec", SPEC_REVIEW)):
            bare = remotes / f"{name}.git"
            git("init", "-q", "--bare", "-b", "main", str(bare))
            src = self.tmp / "seed" / name
            git("init", "-q", "-b", "main", str(src))
            (src / "README.md").write_text("seed\n")
            if seed:
                shutil.copytree(seed, src / "skills" / "review")
            git("add", "-A", cwd=src)
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "seed", cwd=src)
            git("push", "-q", str(bare), "main", cwd=src)
        cli = self.tmp / "fakecli.sh"
        cli.write_text(FAKE_CLI)
        cli.chmod(0o755)
        self.forge = FakeForge(remotes)
        cfg = {"operator": OP, "spec_repo": "Calc/Spec", "memory_repo": REPO, "workspace": str(self.tmp),
               "gitea_py": "x", "tick_seconds": 1,
               "clis": {"fake": {"argv": [str(cli), "{model}"], "limit": "LIMIT-HIT"}},
               "roles": {r: [{"cli": "fake", "model": "m"}] for r in ("manager", "implementer", "reviewer")},
               "timeouts": {"manager": 60, "implementer": 60, "reviewer": 60}}
        root = self.forge.create_issue(REPO, "【AH】链根", "root", labels=["pwf/chain", "pwf/go"])["number"]
        self.kids = [self.forge.create_issue(REPO, f"【AH-0{i}】工单 {i}", f"验收 {i}")["number"] for i in (1, 2)]
        for k in self.kids:
            self.forge.add_dependency(REPO, root, REPO, k)
        self.ctx = ops.Ctx(cfg, self.tmp / "config.json", self.forge, Work(self.tmp / "work", f"file://{remotes}"),
                           f"{REPO}#{root}", home=self.tmp)
        self.dms = []
        merge_run = lambda cmd, **kw: (self.forge.merge(int(cmd[cmd.index("bot-review") + 2])),
                                       SimpleNamespace(returncode=0, stdout="merged", stderr=""))[1]
        self.loop = Loop(self.ctx, priv=Privileged(self.forge, cfg, self.ctx.rundir, run=merge_run),
                         notifier=Notifier(cfg, self.ctx.rundir, sink=lambda _k, text: self.dms.append(text)))

    def tearDown(self):
        self.loop.sessions.stop_all()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def settle(self):
        """Wait for running sessions, then act as the manager for the events it was woken with."""
        deadline = time.time() + 30
        while self.loop.sessions.running() and time.time() < deadline:
            if all(Path(s.exitfile).exists() and Path(s.exitfile).read_text().strip()
                   for s in self.loop.sessions.running().values()):
                break
            time.sleep(0.05)
        manager = self.loop.sessions.running().get("manager")
        if manager:
            for event in manager.kind.split(","):
                if event.startswith("retro:"):
                    ops.retro_done(self.ctx, event.split(":", 1)[1], "复盘: 无")
            plan = {"parallel": 2, "prs": [
                {"id": "P1", "repo": REPO, "issues": [self.kids[0]], "branch": "feat/one", "title": "一"},
                {"id": "P2", "repo": REPO, "issues": [self.kids[1]], "branch": "feat/two", "title": "二",
                 "after": ["P1"]}]}
            ops.plan_put(self.ctx, json.dumps(plan), "计划")

    def test_chain_runs_to_the_end(self):
        seen = []
        for _ in range(40):
            seen += [a.kind for a in self.loop.tick()]
            if self.loop.done:
                break
            self.settle()
        self.assertTrue(self.loop.done, f"chain did not finish; actions seen: {seen}")
        for kind in ("manager", "start_impl", "push_open_pr", "close_issues"):
            self.assertIn(kind, seen)
        self.assertEqual((seen.count("review"), seen.count("merge")), (2, 2), seen)
        self.assertTrue(all(self.forge.items[k]["state"] == "closed" for k in self.kids))
        self.assertEqual(self.forge.items[int(self.ctx.chain.split("#")[1])]["state"], "closed")
        prs = [i for i in self.forge.items.values() if i["pull_request"]]
        self.assertEqual([p["merged"] for p in prs], [True, True])
        self.assertIn(f"Closes #{self.kids[0]}", prs[0]["body"])
        self.assertEqual(self.dms, [])

    def test_conditional_pass_merges_and_opens_one_issue_per_condition(self):
        (self.tmp / "conditions.json").write_text(json.dumps([{"title": "补充边界测试", "body": "空输入的情况。"}]))
        root = int(self.ctx.chain.split("#")[1])
        seen = []
        for _ in range(12):
            seen += [a.kind for a in self.loop.tick()]
            if "merge" in seen:
                break
            self.settle()
        self.assertIn("merge", seen)
        new = [i for i in self.forge.items.values() if "pwf:condition" in (i.get("body") or "")]
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["title"], "【AH-03】补充边界测试")
        self.assertIn(new[0]["number"], self.forge.deps[root])
        self.assertIn("pwf/managed", [lab["name"] for lab in new[0]["labels"]])
        self.assertTrue(any("Passed with follow-ups" in c["body"] for c in self.forge.notes[self.kids[0]]))

    def run_ticks(self, n):
        acts = []
        for _ in range(n):
            acts += self.loop.tick()
            self.settle()
        return acts

    def test_shadow_mode_reviews_once_records_once_and_keeps_the_worktree(self):
        self.ctx.shadow = self.loop.priv.shadow = True
        self.run_ticks(10)
        history = json.loads((self.ctx.rundir / "sessions.json").read_text())["history"]
        self.assertEqual(sum(1 for h in history if h["role"] == "reviewer"), 1)
        records = [json.loads(x) for x in (self.ctx.rundir / "actions.jsonl").read_text().splitlines()]
        self.assertEqual([r["kind"] for r in records], ["publish_review"])   # no decision on Gitea → no merge
        self.assertTrue(self.ctx.work.worktree_path(REPO, "feat/one").exists())
        self.assertFalse(any(i["pull_request"] and i["merged"] for i in self.forge.items.values()))

    def test_a_worker_exiting_0_without_progress_is_counted_and_triaged(self):
        (self.tmp / "lazy").write_text("")
        acts = self.run_ticks(10)
        history = json.loads((self.ctx.rundir / "sessions.json").read_text())["history"]
        self.assertEqual(sum(1 for h in history if h["role"] == "implementer"), 2)
        self.assertIn("triage:P1", [e for a in acts if a.kind == "manager" for e in a.data["events"]])

    def test_a_closed_root_ends_the_instance_cleanly(self):
        self.forge.items[int(self.ctx.chain.split("#")[1])]["state"] = "closed"
        self.loop.tick()
        self.assertTrue(self.loop.done)

    def test_launchd_plist_restarts_only_after_a_crash(self):
        import plistlib
        d = plistlib.loads(ops.launchd_plist(self.ctx))
        self.assertEqual(d["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(d["ProgramArguments"][-2:], ["run", self.ctx.chain])
        self.assertTrue(d["Label"].startswith("com.pworkflow.calc.app."))

    def test_pr_text_uses_part_of_for_multi_pr_issue_until_final_leg(self):
        from pwf.model import Issue, Plan, PlanPR, PullRequest, Snapshot
        p1 = PlanPR("P1", REPO, [10, 11], "feat/p1", "part one")
        p2 = PlanPR("P2", REPO, [10], "feat/p2", "part two", after=["P1"])
        plan = Plan(prs=[p1, p2], basis="fp")
        root = Issue(REPO, 1, "root", "", "open", ["pwf/chain", "pwf/go"])
        snap_before = Snapshot(root, {10: Issue(REPO, 10, "t", "", "open"), 11: Issue(REPO, 11, "t2", "", "open")},
                               plan, {}, "fp", "success", False, OP, 1000.0)
        d1 = self.loop.prdir("P1")
        d1.mkdir(parents=True, exist_ok=True)
        (d1 / "pr.md").write_text("标题一\n## 关联工单\nCloses #10\nFixes #10\n")
        _t1, b1 = self.loop.pr_text(p1, snap_before)
        self.assertNotIn("Closes #10", b1)
        self.assertNotIn("Fixes #10", b1)
        self.assertIn("Part of #10", b1)
        self.assertIn("Closes #11", b1)
        # Once P1 is merged, P2 is the final PR for #10 and gets Closes #10
        merged_p1 = PullRequest(REPO, 5, "part one", "closed", True, "feat/p1", "a" * 40, "main", "b" * 40,
                                True, "success", 1000.0, OP)
        snap_after = Snapshot(root, snap_before.children, plan, {"P1": merged_p1}, "fp", "success", False, OP, 1001.0)
        d2 = self.loop.prdir("P2")
        d2.mkdir(parents=True, exist_ok=True)
        (d2 / "pr.md").write_text("标题二\n## 关联工单\nPart of #10\n")
        _t2, b2 = self.loop.pr_text(p2, snap_after)
        self.assertIn("Closes #10", b2)


if __name__ == "__main__":
    unittest.main()
