"""Intake (接单) on both platforms: one rule, the same scenario on an in-memory Gitea and on the real GitHub client
over the GitHub REST fake. Claims follow native "blocked by" dependencies and free slots, record the profile's
latest Spec SHA (kept on resume), stop while intake is paused, and happen once per Issue."""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from pwf import intake, markers, ops
from pwf.chain import comment_from
from pwf.github import GitHub
from pwf.loop import Loop
from pwf.model import Comment, Issue
from pwf.notify import Notifier

from .fake_github import API, FakeGitHub
from .test_loop import FakeForge
from .test_multichain import FakeSessions
from .test_state import child, go, kinds, mark, only, plan_pr, pull, snap

OP = "op"
S1, S2 = "1" * 40, "2" * 40


class MemGitea(FakeForge):
    """test_loop's Gitea double without Git remotes behind it."""

    def __init__(self) -> None:
        super().__init__(Path("/nonexistent"))

    def _head(self, branch):
        return "m" * 40


def labels(forge, repo, n):
    return {lab["name"] for lab in forge.issue(repo, n)["labels"]}


def claims(forge, repo, n):
    return [f for c in forge.comments(repo, n) for k, f in markers.parse(c["body"]) if k == "taken"]


class IntakeScenario:
    """Mixed into one TestCase per platform: `make_forge` returns (forge, repo, platform, profile)."""

    def make_forge(self):
        raise NotImplementedError

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.forge, self.repo, platform, profile = self.make_forge()
        self.spec = [S1]                                         # the head of the profile's Spec branch
        self.cfg = {"operator": OP, "spec_repo": "me/Spec", "memory_repo": self.repo, "platform": platform,
                    "profile": profile, "clis": {"fake": {"argv": ["true"]}},
                    "roles": {r: [{"cli": "fake"}] for r in ("manager", "implementer", "reviewer")}}

    def chain(self, title="【IN】链根", kids=("A", "B", "C", "D"), blocked=(("B", "A"),)):
        f, repo = self.forge, self.repo
        root = f.create_issue(repo, title, "root", labels=["pwf/chain", "pwf/go"])["number"]
        nums = {k: f.create_issue(repo, f"【IN-{k}】{k}", f"验收 {k}")["number"] for k in kids}
        for n in nums.values():
            f.add_dependency(repo, root, repo, n)
        for kid, blocker in blocked:
            f.add_dependency(repo, nums[kid], repo, nums[blocker])
        return f"{repo}#{root}", root, nums

    def loop(self, ref, sessions=None):
        wt = self.tmp / "wt" / ref.replace("/", "_").replace("#", "_")
        work = SimpleNamespace(
            namespace=ops.chain_namespace(ref), worktree_path=lambda r, b: wt / b.replace("/", "--"),
            worktree=lambda r, b, base="main": (wt / b.replace("/", "--")).mkdir(parents=True, exist_ok=True)
            or wt / b.replace("/", "--"),
            fetch=lambda r: None, head=lambda p: "0" * 40, ahead=lambda p, b="origin/main": 0,
            changed_files=lambda p, b="origin/main": [], unpushed=lambda p, b: False, foreign=lambda p, b: False, code_lines=lambda *a, **k: 0,
            dirty=lambda p: False, spec_main=lambda r, branch="main": self.spec[0], spec_tree=lambda r, s: self.tmp,
            remove_worktree=lambda r, b: None)
        ctx = ops.Ctx(self.cfg, self.tmp / "config.json", self.forge, work, ref, home=self.tmp,
                      profile=self.cfg["profile"], state=self.tmp / self.cfg["profile"])
        loop = Loop(ctx, clock=lambda: 2_000_000.0, sessions=sessions or FakeSessions(),
                    notifier=Notifier(self.cfg, ctx.rundir),
                    priv=SimpleNamespace(merge=lambda *a, **k: (True, ""), close_issue=lambda *a: None,
                                         publish_review=lambda *a, **k: None),
                    disk_free=lambda _p: 50 * (1024 ** 3))
        return ctx, loop

    def plan(self, ctx, nums, parallel, keys=("A", "B", "C", "D")):
        prs = [{"id": f"P{k}", "repo": self.repo, "issues": [nums[k]], "branch": f"feat/{k.lower()}", "title": k}
               for k in keys]
        ops.plan_put(ctx, json.dumps({"parallel": parallel, "prs": prs}), "计划")

    def started(self, acts):
        return [(a.pr, a.data.get("claim")) for a in acts if a.kind == "start_impl"]

    # -- the scenario ----------------------------------------------------------------------------------------------

    def test_claims_follow_dependencies_slots_and_pause_and_keep_their_spec(self) -> None:
        ref, root, n = self.chain()
        ctx, loop = self.loop(ref)
        self.plan(ctx, n, parallel=2)
        acts = loop.tick()
        # A and C have no open blocker and fill both slots; B waits for A; D waits for a slot
        self.assertEqual(self.started(acts), [("PA", [n["A"]]), ("PC", [n["C"]])])
        for k in ("A", "C"):
            self.assertIn("pwf/managed", labels(self.forge, self.repo, n[k]))
            self.assertEqual(claims(self.forge, self.repo, n[k]),
                             [{"root": str(root), "spec": S1, "profile": self.cfg["profile"]}])
            self.assertIn(OP, [a["login"] for a in self.forge.issue(self.repo, n[k])["assignees"]])
        for k in ("B", "D"):
            self.assertNotIn("pwf/managed", labels(self.forge, self.repo, n[k]))
            self.assertEqual(claims(self.forge, self.repo, n[k]), [])
        self.assertNotIn("manager", kinds(acts))                # a claim is no chain change for the manager

        # pause intake and open two more slots: nothing new is claimed
        self.forge.add_labels(self.repo, root, ["pwf/pause"])
        self.plan(ctx, n, parallel=4)
        self.spec[0] = S2                                      # Spec moved meanwhile
        self.assertEqual(self.started(loop.tick()), [])
        self.assertEqual(claims(self.forge, self.repo, n["D"]), [])

        # resume: D is claimed under the Spec as it is now; A and C keep the Spec they were claimed under
        self.forge.remove_label(self.repo, root, "pwf/pause")
        self.assertEqual(self.started(loop.tick()), [("PD", [n["D"]])])
        self.assertEqual(claims(self.forge, self.repo, n["D"])[0]["spec"], S2)
        _ctx2, restarted = self.loop(ref)                      # a restart reads the Spec SHAs back from the forge
        s = restarted.snapshot(2_000_000.0)
        self.assertEqual(restarted.pr_spec(s, s.plan.get("PA"))[0], S1)
        self.assertEqual(restarted.pr_spec(s, s.plan.get("PD"))[0], S2)

        # A is delivered and closed: B's blocker is gone, B is claimed
        self.forge.edit_issue(self.repo, n["A"], state="closed")
        loop.sessions.live.pop("impl:PA", None)
        self.assertEqual(self.started(loop.tick()), [("PB", [n["B"]])])
        self.assertEqual(claims(self.forge, self.repo, n["B"])[0]["spec"], S2)

    def test_a_pr_that_delivers_an_issue_and_its_blocker_claims_both(self) -> None:
        ref, root, n = self.chain(kids=("A", "B"))
        ctx, loop = self.loop(ref)
        prs = [{"id": "P1", "repo": self.repo, "issues": [n["A"], n["B"]], "branch": "feat/ab", "title": "AB"}]
        ops.plan_put(ctx, json.dumps({"parallel": 1, "prs": prs}), "计划")
        self.assertEqual(self.started(loop.tick()), [("P1", [n["A"], n["B"]])])

    def test_an_issue_is_claimed_once_across_chains(self) -> None:
        ref1, root1, n1 = self.chain("【X1】链根", kids=("A",), blocked=())
        root2 = self.forge.create_issue(self.repo, "【X2】链根", "root", labels=["pwf/chain", "pwf/go"])["number"]
        ref2 = f"{self.repo}#{root2}"
        self.forge.add_dependency(self.repo, int(ref2.split("#")[1]), self.repo, n1["A"])
        ctx2, loop2 = self.loop(ref2)
        ctx1, loop1 = self.loop(ref1)
        for ctx in (ctx1, ctx2):
            ops.plan_put(ctx, json.dumps({"parallel": 1, "prs": [
                {"id": "P1", "repo": self.repo, "issues": [n1["A"]], "branch": f"feat/a{ctx.root}", "title": "A"}]}),
                "计划")
        self.assertEqual(self.started(loop2.tick()), [("P1", [n1["A"]])])     # the second chain was first
        self.assertEqual(self.started(loop1.tick()), [])                        # owned elsewhere: never started
        self.assertEqual(self.started(loop1.tick()), [])
        self.assertEqual([c["root"] for c in claims(self.forge, self.repo, n1["A"])], [ref2.split("#")[1]])
        ok, why = ops.claim(ctx1, [n1["A"]], S1)                               # even a direct claim is refused
        self.assertFalse(ok)
        self.assertIn("elsewhere", why)

    def test_concurrent_claims_of_one_issue_let_exactly_one_chain_win(self) -> None:
        ref1, root1, n = self.chain("【Y1】链根", kids=("A",), blocked=())
        root2 = self.forge.create_issue(self.repo, "【Y2】链根", "root", labels=["pwf/chain", "pwf/go"])["number"]
        lock = intake.lock_path(self.tmp / "shared", self.repo)
        slow = self.forge.comments

        def comments(repo, k):                                  # widen the race window between read and write
            time.sleep(0.02)
            return slow(repo, k)
        self.forge.comments = comments
        results = {}

        def take(root):
            results[root] = intake.claim(self.forge, self.repo, root, [n["A"]], OP, S1, self.cfg["profile"], lock)
        threads = [threading.Thread(target=take, args=(r,)) for r in (root1, root2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.forge.comments = slow
        self.assertEqual(sorted(ok for ok, _ in results.values()), [False, True])
        self.assertEqual(len(claims(self.forge, self.repo, n["A"])), 1)


class GiteaIntake(IntakeScenario, unittest.TestCase):
    def make_forge(self):
        return MemGitea(), "Calc/App", "gitea", "company"


class GitHubIntake(IntakeScenario, unittest.TestCase):
    def make_forge(self):
        fake = FakeGitHub(login=OP)
        fake.repo("me/App")["branches"]["main"] = "m" * 40
        self.fake = fake
        return GitHub(API, "tok", transport=fake), "me/App", "github", "personal"

    def test_the_native_blocked_by_api_carries_the_dependencies(self) -> None:
        ref, root, n = self.chain(kids=("A", "B"))
        posts = self.fake.writes("POST", r"/dependencies/blocked_by$")
        self.assertEqual(len(posts), 3)                         # root ← A, root ← B, B ← A
        self.assertTrue(all("issue_id" in c[3] for c in posts))


class ClaimStates(unittest.TestCase):
    """The pure part: claim states and the decisions they lead to."""

    def taken(self, cid, root=100, spec="", user=OP):
        fields = {"root": root, **({"spec": spec} if spec else {})}
        return Comment(cid, user, markers.fmt("taken", **fields))

    def test_states(self) -> None:
        free = Issue("O/R", 1, "t", "", "open")
        self.assertEqual(intake.state(free, 100, OP), intake.FREE)
        self.assertEqual(intake.state(Issue("O/R", 1, "t", "", "open", ["pwf/managed"]), 100, OP), intake.LEGACY)
        legacy_marker = Issue("O/R", 1, "t", "", "open", ["pwf/managed"], comments=[self.taken(1)])
        self.assertEqual(intake.state(legacy_marker, 100, OP), intake.LEGACY)
        ours = Issue("O/R", 1, "t", "", "open", ["pwf/managed"], comments=[self.taken(1), self.taken(2, spec=S1)])
        self.assertEqual((intake.state(ours, 100, OP), intake.spec_of(ours, 100, OP)), (intake.OURS, S1))
        back = Issue("O/R", 1, "t", "", "open", [], comments=[self.taken(1, spec=S1)])
        self.assertEqual(intake.state(back, 100, OP), intake.HANDED_BACK)
        other = Issue("O/R", 1, "t", "", "open", ["pwf/managed"], comments=[self.taken(1, root=7, spec=S1),
                                                                             self.taken(2, spec=S2)])
        self.assertEqual(intake.state(other, 100, OP), intake.ELSEWHERE)
        forged = Issue("O/R", 1, "t", "", "open", [], comments=[self.taken(1, root=7, user="stranger")])
        self.assertEqual(intake.state(forged, 100, OP), intake.FREE)            # only the operator's markers count

    def test_decisions(self) -> None:
        blocked = child(1, labels=())
        blocked.blocked_by = ["O/R#2"]
        acts = go(snap([plan_pr()], children={1: blocked}))               # #2 is outside the chain: say so, once
        self.assertEqual([(a.kind, a.data["key"]) for a in acts], [("notify", "blocked-outside:P1:O/R#2")])
        in_chain = go(snap([plan_pr(), plan_pr("P2", [2])], children={1: blocked, 2: child(2, labels=())}))
        self.assertEqual([(a.kind, a.pr) for a in in_chain], [("start_impl", "P2")])   # P1 waits for #2 quietly
        (act,) = go(snap([plan_pr(issues=[1, 2])], children={1: blocked, 2: child(2, labels=())}))
        self.assertEqual(act.data, {"claim": [1, 2]})
        skipped = {1: blocked, 2: child(2, labels=("pwf/skip",))}            # a skipped blocker never closes
        self.assertEqual(kinds(go(snap([plan_pr()], children=skipped))), ["start_impl"])
        elsewhere = child(1, comments=[mark(1, "taken", root=7, spec=S1)])
        acts = go(snap([plan_pr()], children={1: elsewhere}))
        self.assertEqual([(a.kind, a.data["key"]) for a in acts], [("notify", "claimed-elsewhere:P1:#1")])
        ours = child(1, comments=[mark(1, "taken", root=100, spec=S1)])
        paused = ("pwf/chain", "pwf/go", "pwf/pause")
        (act,) = go(snap([plan_pr()], children={1: ours}, labels=paused))   # claimed work starts even when paused
        self.assertEqual((act.kind, act.data), ("start_impl", {}))

    def test_a_hand_back_is_announced_once_even_without_a_claim_marker(self) -> None:
        closed = pull(state="closed")
        self.assertEqual(kinds(go(snap([plan_pr()], {"P1": closed}))), ["handback", "notify"])   # label only
        self.assertEqual(go(snap([plan_pr()], {"P1": closed}, children={1: child(1, labels=())})), [])


if __name__ == "__main__":
    unittest.main()
