"""The failure budget (pwf/budget.py), the reviewer's next step, and no second review of an unchanged commit."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from pwf import budget, cli, ops
from pwf.model import Comment, Issue, Plan, PlanPR, Policy
from tests.test_state import HEAD, OLD, OP, child, go, kinds, mark, plan_pr, pull, rev, snap

SCOPE = budget.scope([child(1)])


def fail(cid, sha=HEAD, attempt=1, pid="P1", **fields):
    return mark(cid, "review", pr=pid, sha=sha, verdict="FAIL", attempt=attempt, **fields)


def sha(n):
    return f"{n:040x}"


def one(comments, attempt=1, policy=None, root=(), head=HEAD, children=None, **pr_fields):
    p = plan_pr(attempt=attempt, **pr_fields)
    s = snap([p], {"P1": pull(comments=list(comments), head_sha=head)}, comments=root, children=children)
    return go(s, policy=policy)


class NextStep(unittest.TestCase):
    def test_a_fail_without_a_next_step_is_repaired_as_before(self):
        self.assertEqual(kinds(one([fail(1)])), ["repair"])
        self.assertEqual(kinds(one([fail(1, action="fix")])), ["repair"])
        self.assertEqual(kinds(one([fail(1, action="nonsense")])), ["repair"])

    def test_redesign_goes_to_the_manager_without_a_repair(self):
        acts = one([fail(1, action="redesign")])
        self.assertEqual([(a.kind, a.data) for a in acts], [("manager", {"events": ["triage:P1"]})])

    def test_after_the_manager_changed_the_approach_the_same_head_is_repaired(self):
        acts = one([fail(1, action="redesign", scope=SCOPE)], attempt=2)
        self.assertEqual([(a.kind, a.data["kind"]) for a in acts], [("repair", "review")])

    def test_environment_goes_to_the_manager_once_and_then_to_the_user(self):
        self.assertEqual(one([fail(1, action="environment")])[0].data, {"events": ["triage:P1"]})
        again = one([fail(1, action="environment", scope=SCOPE), fail(2, attempt=2, action="environment", scope=SCOPE)],
                    attempt=2)
        self.assertEqual([(a.kind, a.data["issue"]) for a in again], [("attention", 1)])

    def test_an_environment_stop_is_reviewed_again_at_the_next_attempt(self):
        self.assertEqual(kinds(one([fail(1, action="environment", scope=SCOPE)], attempt=2)), ["review"])


class UnchangedCommit(unittest.TestCase):
    def test_a_new_attempt_does_not_review_a_failed_commit_again(self):
        self.assertEqual(kinds(one([fail(1, scope=SCOPE)], attempt=2)), ["repair"])

    def test_it_does_when_the_issue_changed(self):
        changed = {1: Issue("O/R", 1, "I1", "narrowed acceptance", "open", ["pwf/managed"])}
        self.assertEqual(kinds(one([fail(1, scope=SCOPE)], attempt=2, children=changed)), ["review"])

    def test_it_does_when_the_old_review_recorded_no_scope(self):
        self.assertEqual(kinds(one([fail(1)], attempt=2)), ["review"])

    def test_it_does_for_a_new_commit_and_after_a_later_pass(self):
        self.assertEqual(kinds(one([fail(1, sha=OLD, scope=SCOPE)], attempt=2)), ["review"])
        self.assertEqual(kinds(one([fail(1, scope=SCOPE), rev(2, "PASS", attempt=2)], attempt=3)), ["review"])

    def test_scope_follows_the_issue_text_only(self):
        a, b = child(1), child(1, labels=("pwf/managed", "other"))
        self.assertEqual(budget.scope([a]), budget.scope([b]))
        self.assertEqual(budget.scope([a, child(2)]), budget.scope([child(2), a]))
        self.assertNotEqual(budget.scope([a]), budget.scope([Issue("O/R", 1, "I1", "x", "open", [])]))
        self.assertEqual(budget.scope([None]), "")


class Budget(unittest.TestCase):
    def test_failures_count_across_attempts(self):
        three = [fail(n, sha=sha(n)) for n in (1, 2)] + [fail(3, sha=HEAD, attempt=2, scope=SCOPE)]
        self.assertEqual(kinds(one(three, attempt=2)), ["repair"])
        four = [fail(9, sha=sha(9))] + three
        acts = one(four, attempt=2)
        self.assertEqual([(a.kind, a.data["issue"]) for a in acts], [("attention", 1)])
        self.assertIn("pwf grant", acts[0].data["text"])
        self.assertIn("PR #10 stays open", acts[0].data["text"])

    def test_the_budget_wins_over_a_conflict_repair_and_a_triage(self):
        four = [fail(n, sha=sha(n)) for n in (1, 2, 3)] + [fail(4)]
        p = plan_pr()
        taken = {1: child(1, comments=[mark(50, "taken", root=100, spec="s1", profile="personal")])}
        s = snap([p], {"P1": pull(comments=four, mergeable=False)}, children=taken)
        self.assertEqual(kinds(go(s, policy=Policy(local_ci=True))), ["attention"])

    def test_the_same_commit_and_environment_stops_do_not_count_twice(self):
        comments = [fail(1, sha=sha(1)), fail(2, sha=sha(1)), fail(3, sha=sha(2), action="environment"),
                    fail(4, sha=sha(3)), fail(5, attempt=2, scope=SCOPE)]
        self.assertEqual(budget.failed_heads(budget.reviews(comments, OP, "P1")), 3)
        self.assertEqual(kinds(one(comments, attempt=2)), ["repair"])

    def test_what_replaced_prs_spent_counts(self):
        self.assertEqual(kinds(one([fail(1)], carried=2)), ["repair"])
        self.assertEqual(kinds(one([fail(1)], carried=3)), ["attention"])

    def test_a_replacement_with_nothing_left_never_starts(self):
        s = snap([plan_pr(carried=4)])
        self.assertEqual(kinds(go(s)), ["attention"])
        self.assertEqual(kinds(go(snap([plan_pr(carried=3)]))), ["start_impl"])

    def test_a_grant_by_the_operator_adds_failures(self):
        self.assertEqual(kinds(one([fail(1)], carried=3, root=[mark(90, "grant", pr="P1", n=2)])), ["repair"])
        for forged in (mark(90, "grant", user="mallory", pr="P1", n=2), mark(90, "grant", pr="P2", n=2),
                       mark(90, "grant", pr="P1", n="x")):
            self.assertEqual(kinds(one([fail(1)], carried=3, root=[forged])), ["attention"])

    def test_forged_reviews_do_not_count(self):
        forged = [mark(n, "review", user="mallory", pr="P1", sha=sha(n), verdict="FAIL", attempt=1) for n in range(1, 9)]
        self.assertEqual(kinds(one(forged + [fail(20)])), ["repair"])

    def test_zero_turns_the_budget_off(self):
        self.assertEqual(kinds(one([fail(1)], carried=99, policy=Policy(max_failed_reviews=0))), ["repair"])

    def test_a_commit_pushed_after_the_stop_is_still_reviewed_and_a_pass_still_merges(self):
        again = Policy(one_review=False)
        self.assertEqual(kinds(one([fail(1, sha=OLD)], carried=9, policy=again)), ["review"])
        self.assertEqual(kinds(one([rev(1, "PASS")], carried=9, policy=again)), ["merge"])

    def test_with_one_review_a_commit_pushed_after_the_stop_merges_on_green_ci(self):
        self.assertEqual(kinds(one([fail(1, sha=OLD)], carried=9)), ["merge"])

    def test_attention_already_raised_holds_the_pr_quietly(self):
        held = {1: child(1, labels=("pwf/managed", "pwf/attention"))}
        self.assertEqual(one([fail(1)], carried=9, children=held), [])


class PlanFields(unittest.TestCase):
    def test_empty_fields_are_left_out_so_an_older_runner_reads_the_plan(self):
        text = Plan([plan_pr()]).to_json()
        for key in ("replaces", "carried", "retired"):
            self.assertNotIn(key, text)

    def test_round_trip_and_validation(self):
        plan = Plan([plan_pr("P2", replaces=["P1"], carried=3)], retired=["P0"])
        back = Plan.from_json(plan.to_json())
        self.assertEqual((back.prs[0].replaces, back.prs[0].carried, back.retired), (["P1"], 3, ["P0"]))
        self.assertTrue(Plan([plan_pr(replaces=["P1"])]).validate())
        self.assertTrue(Plan([plan_pr(replaces="P0")]).validate())
        self.assertTrue(Plan([plan_pr()], retired="P0").validate())


class FakeForge:
    """Just what plan_put, grant and spent_by read and write."""
    def __init__(self):
        self.root, self.prs, self.pr_comments, self.labels = [], {}, {}, {1: ["pwf/managed"], 2: ["pwf/managed"]}

    def comment(self, repo, n, body):
        (self.root if n == 100 else self.pr_comments.setdefault(n, [])).append(
            {"id": 1000 + len(self.root), "user": {"login": OP}, "body": body, "created_at": ""})
        return {"id": 1}

    def comments(self, repo, n):
        return self.root if n == 100 else self.pr_comments.get(n, [])

    def edit_comment(self, repo, cid, body):
        for c in [*self.root, *(c for cs in self.pr_comments.values() for c in cs)]:
            if c["id"] == cid:
                c["body"] = body
        return {"id": cid}

    def issue(self, repo, n):
        return {"number": n, "title": "t", "body": "", "state": "open", "comments": len(self.root),
                "labels": [{"name": x} for x in self.labels.get(n, [])], "repository": {"full_name": repo}}

    def dependencies(self, repo, n):
        return [self.issue(repo, 1), self.issue(repo, 2)]

    def default_branch(self, repo):
        return "main"

    def pr_by_branch(self, repo, base, branch):
        return self.prs.get(branch)

    def remove_label(self, repo, n, name):
        self.labels[n].remove(name)


class PlanPut(unittest.TestCase):
    def setUp(self):
        self.forge = FakeForge()
        self.ctx = ops.Ctx({"operator": OP}, None, self.forge, None, chain="O/R#100")

    def put(self, *prs, retired=()):
        raw = [{"repo": "O/R", "title": p["id"], "branch": f"feat/{p['id'].lower()}", "issues": [1], **p} for p in prs]
        return ops.plan_put(self.ctx, json.dumps({"prs": raw, "retired": list(retired)}), "s")

    def failed(self, branch, number, pid, n, start=1, merged=False):
        self.forge.prs[branch] = {"number": number, "merged": merged, "state": "open"}
        self.forge.pr_comments[number] = [
            {"id": i, "user": {"login": OP}, "created_at": "", "body": fail(i, sha=sha(i), pid=pid).body}
            for i in range(start, start + n)]

    def test_a_replacement_carries_what_the_old_pr_spent_even_for_a_new_issue(self):
        self.put({"id": "P1"})
        self.failed("feat/p1", 10, "P1", 3)
        plan = self.put({"id": "P2", "issues": [2], "replaces": ["P1"]})
        self.assertEqual(plan.get("P2").carried, 3)
        self.assertEqual(self.put({"id": "P2", "issues": [2], "replaces": ["P1"]}).get("P2").carried, 3)   # stable

    def test_the_count_runs_through_a_chain_of_replacements(self):
        self.put({"id": "P1"})
        self.failed("feat/p1", 10, "P1", 2)
        self.put({"id": "P2", "replaces": ["P1"]})
        self.failed("feat/p2", 11, "P2", 1, start=50)
        self.assertEqual(self.put({"id": "P3", "replaces": ["P2"]}).get("P3").carried, 3)

    def test_the_manager_cannot_set_or_lower_the_count(self):
        self.assertEqual(self.put({"id": "P1", "carried": 0}).get("P1").carried, 0)
        self.failed("feat/p1", 10, "P1", 2)
        self.put({"id": "P2", "replaces": ["P1"], "carried": 0})
        self.assertEqual(self.put({"id": "P2", "replaces": [], "carried": 0}).get("P2").carried, 2)

    def test_dropping_a_failed_pr_must_say_what_takes_over(self):
        self.put({"id": "P1"}, {"id": "P5"})
        self.failed("feat/p1", 10, "P1", 1)
        with self.assertRaisesRegex(SystemExit, "P1 has 1 failed review"):
            self.put({"id": "P5"}, {"id": "P2"})
        self.put({"id": "P5"}, {"id": "P2"}, retired=["P1"])

    def test_dropping_an_unstarted_passing_or_merged_pr_needs_nothing(self):
        self.put({"id": "P1"}, {"id": "P2"}, {"id": "P3"}, {"id": "P4"})
        self.failed("feat/p2", 11, "P2", 0)
        self.failed("feat/p3", 12, "P3", 2, merged=True)
        self.put({"id": "P4"})

    def test_replacing_a_pr_retired_earlier_still_carries(self):
        self.put({"id": "P1"}, {"id": "P9"})
        self.failed("feat/p1", 10, "P1", 2)
        self.put({"id": "P9"}, retired=["P1"])
        self.assertEqual(self.put({"id": "P9"}, {"id": "P2", "replaces": ["P1"]}).get("P2").carried, 2)

    def test_an_unknown_id_and_a_moved_branch(self):
        self.put({"id": "P1"})
        with self.assertRaisesRegex(SystemExit, "unknown PR 'P8'"):
            self.put({"id": "P1"}, {"id": "P2", "replaces": ["P8"]})
        self.failed("feat/p1", 10, "P1", 2)
        self.assertEqual(self.put({"id": "P1", "branch": "feat/other"}).get("P1").carried, 2)

    def test_grant_is_for_the_user_or_the_escort_and_clears_attention(self):
        """A manager session (PWF_SNAPSHOT_BASIS set) is refused; the user's or the escort's shell is not."""
        self.put({"id": "P1"})
        self.forge.labels[1].append("pwf/attention")
        with mock.patch.dict("os.environ", {"PWF_SNAPSHOT_BASIS": "x"}), \
                self.assertRaisesRegex(SystemExit, "only the user or the escort"):
            ops.grant(self.ctx, "P1", 2)
        with self.assertRaisesRegex(SystemExit, "no plan PR"):
            ops.grant(self.ctx, "P7", 2)
        with self.assertRaises(SystemExit):
            ops.grant(self.ctx, "P1", 0)
        ops.grant(self.ctx, "P1", 2)
        self.assertNotIn("pwf/attention", self.forge.labels[1])
        self.failed("feat/p1", 10, "P1", 3)
        self.assertEqual(self.put({"id": "P2", "replaces": ["P1"]}).get("P2").carried, 1)      # 3 spent, 2 granted

    def test_the_grant_command(self):
        args = cli.parser().parse_args(["grant", "O/R#100", "P1", "2"])
        self.assertEqual((args.ref, args.pr, args.n), ("O/R#100", "P1", 2))


if __name__ == "__main__":
    unittest.main()
