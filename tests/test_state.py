"""state.decide is pure: every test builds a small Snapshot and checks the Actions."""
from __future__ import annotations

import unittest
from typing import Dict, List

from pwf import markers
from pwf.model import (Comment, Issue, LocalFacts, Plan, PlanPR, Policy, PullRequest, Session, Snapshot,
                       failure_key)
from pwf.state import decide

OP = "pwf-op"
HEAD = "a" * 40
OLD = "b" * 40
NOW = 1_000_000.0


def plan_pr(pid="P1", issues=(1,), **kw) -> PlanPR:
    kw.setdefault("repo", "O/R")
    kw.setdefault("branch", f"feat/{pid.lower()}")
    kw.setdefault("title", pid)
    return PlanPR(id=pid, issues=list(issues), **kw)


def child(n, state="open", labels=("pwf/managed",), comments=()) -> Issue:
    return Issue("O/R", n, f"I{n}", "", state, list(labels), comments=list(comments))


def pull(**kw) -> PullRequest:
    d = dict(repo="O/R", number=10, title="t", state="open", merged=False, head_branch="b", head_sha=HEAD,
             base_branch="main", base_sha="m" * 40, mergeable=True, ci_state="success", ci_since=NOW, author=OP)
    d.update(kw)
    return PullRequest(**d)


def mark(cid, kind, /, user=OP, **fields) -> Comment:
    # Built by hand: markers.fmt(kind, ...) cannot carry a field that is itself called `kind` (repair markers).
    body = " ".join([f"pwf:{kind}"] + [f"{k}={v}" for k, v in fields.items()])
    assert markers.parse(f"<!-- {body} -->") == [(kind, {k: str(v) for k, v in fields.items()})]
    return Comment(cid, user, f"<!-- {body} -->")


def rev(cid, verdict, sha=HEAD, attempt=1, pid="P1", user=OP) -> Comment:
    return mark(cid, "review", user, pr=pid, sha=sha, verdict=verdict, attempt=attempt)


def passed(pid="P1", **kw) -> PullRequest:
    """An open PR that already holds a PASS decision."""
    comments = kw.pop("comments", []) + [rev(1, "PASS", pid=pid)]
    return pull(comments=comments, **kw)


def snap(prs, pulls=None, children=None, labels=("pwf/chain", "pwf/go"), state="open", comments=(),
         plan=True, parallel=3, basis="fp", fp="fp", main_ci="success", main_red=False) -> Snapshot:
    if children is None:
        children = {n: child(n) for p in prs for n in p.issues}
    root = Issue("O/R", 100, "root", "", state, list(labels), comments=list(comments))
    return Snapshot(root=root, children=children, plan=Plan(prs=prs, parallel=parallel, basis=basis) if plan else None,
                    prs=pulls or {}, fingerprint=fp, main_ci=main_ci, main_red_after_ours=main_red,
                    operator=OP, now=NOW)


def sessions(*keys) -> Dict[str, Session]:
    def one(k):
        role = "manager" if k == "manager" else ("implementer" if k.startswith("impl") else "reviewer")
        return Session(k, role, k.partition(":")[2], 1, "c", "m", 1, 0.0, 60.0, "", "", "")
    return {k: one(k) for k in keys}


def go(s, running=(), policy=None, **local) -> list:
    return decide(s, sessions(*running), LocalFacts(**local), policy or Policy())


def kinds(acts) -> List[str]:
    return [a.kind for a in acts]


def only(acts, kind):
    return [a for a in acts if a.kind == kind]


def events(acts) -> List[str]:
    m = only(acts, "manager")
    return m[0].data["events"] if m else []


class RootState(unittest.TestCase):
    def test_closed_root_stops_everything_running(self):
        self.assertEqual(kinds(go(snap([plan_pr()], state="closed"), ["impl:P1", "manager"])), ["stop_all"])

    def test_closed_root_with_nothing_running_is_idle(self):
        self.assertEqual(go(snap([plan_pr()], state="closed")), [])

    def test_missing_go_label_stops_all(self):
        s = snap([plan_pr()], labels=("pwf/chain",))
        self.assertEqual(kinds(go(s, ["review:P1"])), ["stop_all"])
        self.assertEqual(go(s), [])


class Stops(unittest.TestCase):
    def test_pr_left_the_plan(self):
        acts = go(snap([plan_pr("P2", [2])]), ["impl:P1"])
        self.assertEqual([(a.pr, a.data) for a in only(acts, "stop")], [("P1", {"key": "impl:P1"})])

    def test_all_issues_closed_or_skipped(self):
        children = {1: child(1, "closed"), 2: child(2, labels=("pwf/managed", "pwf/skip"))}
        acts = go(snap([plan_pr(issues=[1, 2])], children=children), ["review:P1"])
        self.assertEqual([a.data["key"] for a in only(acts, "stop")], ["review:P1"])

    def test_one_open_issue_keeps_the_session(self):
        children = {1: child(1, "closed"), 2: child(2)}
        self.assertEqual(only(go(snap([plan_pr(issues=[1, 2])], children=children), ["impl:P1"]), "stop"), [])

    def test_handed_back_issue_stops_session(self):
        children = {1: child(1), 2: child(2, labels=(), comments=[mark(1, "taken", root=100)])}
        acts = go(snap([plan_pr(issues=[1, 2])], children=children), ["impl:P1"])
        self.assertEqual([a.data["key"] for a in only(acts, "stop")], ["impl:P1"])

    def test_manager_is_never_stopped_and_no_plan_no_stops(self):
        self.assertEqual(only(go(snap([plan_pr()]), ["manager"]), "stop"), [])
        self.assertEqual(only(go(snap([], plan=False), ["impl:P1"]), "stop"), [])


class ManagerEvents(unittest.TestCase):
    def test_no_plan_is_start(self):
        self.assertEqual(events(go(snap([], plan=False))), ["start"])

    def test_quiet_chain_has_no_events(self):
        self.assertEqual(go(snap([plan_pr()], {"P1": passed(ci_state="pending")})), [])

    def test_no_events_while_manager_runs_and_pause_keeps_planning(self):
        s = snap([], plan=False)
        self.assertEqual(go(s, ["manager"]), [])
        # pwf/pause pauses intake only: the manager still plans (planning claims nothing)
        self.assertEqual(events(go(snap([], plan=False, labels=("pwf/chain", "pwf/go", "pwf/pause")))), ["start"])

    def test_basis_differs_is_issues_changed(self):
        self.assertEqual(events(go(snap([plan_pr()], basis="old", fp="new"))), ["issues-changed"])

    def test_retro_for_merged_pr_without_operator_marker(self):
        children = {1: child(1, "closed")}
        merged = dict(merged=True, state="closed")
        s = snap([plan_pr()], {"P1": pull(**merged)}, children)
        self.assertEqual(events(go(s)), ["retro:P1"])
        forged = pull(comments=[mark(5, "retro", user="mallory", pr="P1")], **merged)
        self.assertEqual(events(go(snap([plan_pr()], {"P1": forged}, children))), ["retro:P1"])
        done = pull(comments=[mark(5, "retro", pr="P1")], **merged)
        self.assertEqual(events(go(snap([plan_pr()], {"P1": done}, children))), [])

    def test_insertion_by_operator_until_acked(self):
        ask = Comment(7, OP, "  /pwf do this first")
        pulls = {"P1": passed(ci_state="pending")}
        self.assertEqual(events(go(snap([plan_pr()], pulls, comments=[ask]))), ["insertion:7"])
        acked = [ask, mark(8, "ack", id=7)]
        self.assertEqual(events(go(snap([plan_pr()], pulls, comments=acked))), [])

    def test_insertion_ignores_other_authors_and_forged_acks(self):
        pulls = {"P1": passed(ci_state="pending")}
        other = Comment(7, "mallory", "/pwf stop")
        plain = Comment(9, OP, "thanks, /pwf later")
        self.assertEqual(events(go(snap([plan_pr()], pulls, comments=[other, plain]))), [])
        mine = Comment(7, OP, "/pwf go")
        forged = [mine, mark(8, "ack", user="mallory", id=7)]
        self.assertEqual(events(go(snap([plan_pr()], pulls, comments=forged))), ["insertion:7"])

    def test_insertion_on_a_child_issue(self):
        children = {1: child(1, comments=[Comment(21, OP, "/pwf narrow the scope")])}
        s = snap([plan_pr()], {"P1": passed(ci_state="pending")}, children)
        self.assertEqual(events(go(s)), ["insertion:21"])

    def test_question_and_main_red(self):
        s = snap([plan_pr()], {"P1": passed(ci_state="pending")}, main_red=True)
        self.assertEqual(events(go(s, questions={"P1": "which API?"})), ["question:P1", "main-red"])

    def test_events_are_listed_in_the_documented_order(self):
        plan = [plan_pr("P1", [1]), plan_pr("P2", [2]), plan_pr("P3", [3])]
        children = {1: child(1, "closed"), 2: child(2), 3: child(3)}
        fails = [mark(i, "review", pr="P2", sha=HEAD, verdict="FAIL", attempt=1) for i in (1, 2, 3)]
        pulls = {"P1": pull(merged=True, state="closed"), "P2": pull(comments=fails)}
        s = snap(plan, pulls, children, basis="old", fp="new", main_red=True,
                 comments=[Comment(7, OP, "/pwf hi")])
        self.assertEqual(events(go(s, questions={"P3": "q"})),
                         ["issues-changed", "retro:P1", "insertion:7", "triage:P2", "question:P3", "main-red"])


class ManagerFailures(unittest.TestCase):
    def test_event_failed_twice_becomes_a_notice(self):
        acts = go(snap([plan_pr()], basis="old", fp="new"), manager_failures={"issues-changed": 2})
        self.assertEqual(only(acts, "manager"), [])
        (note,) = only(acts, "notify")
        self.assertEqual(note.data["key"], "manager-failed:issues-changed")
        self.assertTrue(note.data["text"])

    def test_one_failure_is_still_sent_and_the_rest_go_on(self):
        acts = go(snap([plan_pr()], basis="old", fp="new", main_red=True),
                  manager_failures={"issues-changed": 1, "main-red": 2})
        self.assertEqual(events(acts), ["issues-changed"])
        self.assertEqual([a.data["key"] for a in only(acts, "notify")], ["manager-failed:main-red"])

    def test_failed_triage_raises_attention_on_the_first_issue(self):
        fails = [mark(i, "review", pr="P1", sha=HEAD, verdict="FAIL", attempt=1) for i in (1, 2, 3)]
        s = snap([plan_pr(issues=[4, 5])], {"P1": pull(comments=fails)})
        acts = go(s, manager_failures={"triage:P1": 2})
        self.assertEqual(only(acts, "manager"), [])
        (att,) = only(acts, "attention")
        self.assertEqual((att.pr, att.data["issue"]), ("P1", 4))
        self.assertTrue(att.data["text"])
        self.assertEqual(only(acts, "notify"), [])


class Done(unittest.TestCase):
    MERGED = dict(merged=True, state="closed")

    def test_merged_pr_closes_its_open_issues(self):
        children = {1: child(1), 2: child(2, "closed"), 3: child(3, labels=("pwf/managed", "pwf/skip")),
                    4: child(4)}
        s = snap([plan_pr(issues=[1, 2, 3, 4])], {"P1": pull(**self.MERGED)}, children)
        (act,) = only(go(s), "close_issues")
        self.assertEqual((act.pr, act.data["issues"]), ("P1", [1, 4]))

    def test_issue_named_by_an_unmerged_pr_stays_open(self):
        plan = [plan_pr("P1", [1, 2]), plan_pr("P2", [2, 3])]
        s = snap(plan, {"P1": pull(**self.MERGED)})
        self.assertEqual([a.data["issues"] for a in only(go(s), "close_issues")], [[1]])
        both = snap(plan, {"P1": pull(**self.MERGED), "P2": pull(number=11, **self.MERGED)})
        self.assertEqual([a.data["issues"] for a in only(go(both), "close_issues")], [[1, 2], [2, 3]])

    def test_nothing_to_close_emits_nothing(self):
        s = snap([plan_pr()], {"P1": pull(**self.MERGED)}, {1: child(1, "closed")})
        self.assertEqual(only(go(s), "close_issues"), [])

    def test_closed_issues_mean_done_and_start_nothing(self):
        self.assertEqual(go(snap([plan_pr()], children={1: child(1, "closed")})), [])

    def test_done_wins_over_attention_and_pause(self):
        children = {1: child(1, labels=("pwf/managed", "pwf/attention"))}
        s = snap([plan_pr()], {"P1": pull(**self.MERGED)}, children, labels=("pwf/chain", "pwf/go", "pwf/pause"))
        self.assertEqual(kinds(go(s)), ["manager", "close_issues"])
        self.assertEqual(events(go(s)), ["retro:P1"])


class Waiting(unittest.TestCase):
    def test_attention_on_any_issue_waits(self):
        children = {1: child(1), 2: child(2, labels=("pwf/managed", "pwf/attention"))}
        self.assertEqual(go(snap([plan_pr(issues=[1, 2])], children=children)), [])

    def test_busy_pr_gets_no_action(self):
        self.assertEqual(go(snap([plan_pr()], {"P1": pull()}), ["review:P1"]), [])
        self.assertEqual(go(snap([plan_pr()]), ["impl:P1"]), [])

    def test_pause_claims_nothing_new_but_claimed_work_continues(self):
        paused = ("pwf/chain", "pwf/go", "pwf/pause")
        self.assertEqual(kinds(go(snap([plan_pr()], {"P1": pull()}, labels=paused))), ["review"])
        self.assertEqual(go(snap([plan_pr()], labels=paused)), [])          # not claimed with a Spec SHA yet: frozen
        self.assertEqual(kinds(go(snap([plan_pr()], {"P1": passed(ci_state="success")}, labels=paused))), ["merge"])

    def test_pause_does_not_hold_back_a_hand_back(self):
        paused = ("pwf/chain", "pwf/go", "pwf/pause")
        s = snap([plan_pr()], {"P1": pull(state="closed")}, labels=paused)
        self.assertEqual(kinds(go(s)), ["handback", "notify"])

    def test_a_worker_question_holds_its_pr(self):
        self.assertNotIn("start_impl", kinds(go(snap([plan_pr()]), questions={"P1": "?"})))
        self.assertIn("manager", kinds(go(snap([plan_pr()]), questions={"P1": "?"})))

    def test_our_own_refire_close_is_reopened_not_handed_back(self):
        closed = pull(state="closed", comments=[mark(9, "refire", sha=HEAD)])
        acts = go(snap([plan_pr()], {"P1": closed}))
        self.assertEqual([(a.kind, a.data.get("reopen")) for a in acts], [("refire_ci", True)])

    def test_unclaimed_issue_starts_with_a_claim(self):
        (act,) = go(snap([plan_pr()], children={1: child(1, labels=())}))
        self.assertEqual((act.kind, act.data), ("start_impl", {"claim": [1]}))

    def test_handed_back_issue_means_no_start_and_no_repeated_handback(self):
        children = {1: child(1, labels=(), comments=[mark(1, "taken", root=100)])}
        self.assertEqual(go(snap([plan_pr()], children=children)), [])
        closed = snap([plan_pr()], {"P1": pull(state="closed")}, children)
        self.assertEqual(go(closed), [])
        foreign = snap([plan_pr()], {"P1": pull()}, children)
        self.assertEqual(go(foreign, foreign_push={"P1": True}), [])

    def test_issue_missing_from_children_counts_as_closed_not_unmanaged(self):
        s = snap([plan_pr(issues=[1, 2])], children={1: child(1)})
        self.assertEqual(kinds(go(s)), ["start_impl"])


class StartImpl(unittest.TestCase):
    def test_ready_pr_starts(self):
        (act,) = go(snap([plan_pr()]))
        self.assertEqual((act.kind, act.pr), ("start_impl", "P1"))

    def test_after_must_be_done(self):
        plan = [plan_pr("A", [1]), plan_pr("B", [2], after=["A"])]
        self.assertEqual([a.pr for a in go(snap(plan, {"A": passed("A", ci_state="pending")}))], [])
        merged = {"A": pull(merged=True, state="closed", comments=[mark(9, "retro", pr="A")])}
        acts = go(snap(plan, merged, {1: child(1, "closed"), 2: child(2)}))
        self.assertEqual([(a.kind, a.pr) for a in acts], [("start_impl", "B")])
        skipped = snap(plan, children={1: child(1, labels=("pwf/managed", "pwf/skip")), 2: child(2)})
        self.assertEqual([(a.kind, a.pr) for a in go(skipped)], [("start_impl", "B")])

    def test_delivered_commits_are_pushed_and_a_pr_opened(self):
        acts = go(snap([plan_pr()]), delivered={"P1": True}, ahead={"P1": 2})
        self.assertEqual(kinds(acts), ["push_open_pr"])

    def test_commits_without_delivery_resume_the_session(self):
        self.assertEqual(kinds(go(snap([plan_pr()]), ahead={"P1": 2})), ["start_impl"])

    def test_failed_sessions_at_this_attempt_go_to_triage(self):
        key = failure_key("implementer", "P1", 1)
        acts = go(snap([plan_pr()]), failures={key: 2})
        self.assertEqual(kinds(acts), ["manager"])
        self.assertEqual(events(acts), ["triage:P1"])
        self.assertEqual(kinds(go(snap([plan_pr(attempt=2)]), failures={key: 2})), ["start_impl"])
        self.assertEqual(kinds(go(snap([plan_pr()]), failures={key: 1})), ["start_impl"])

    def test_foreign_push_without_pr_is_handed_back(self):
        acts = go(snap([plan_pr()]), foreign_push={"P1": True})
        self.assertEqual(kinds(acts), ["handback", "notify"])


class ConflictGroupsAndFiles(unittest.TestCase):
    def two(self, a=None, b=None, **flight):
        plan = [plan_pr("A", [1], **(a or {})), plan_pr("B", [2], **(b or {}))]
        pulls = {"A": passed("A", ci_state="pending")} if flight.pop("open", False) else {}
        return [x.pr for x in only(go(snap(plan, pulls), **flight), "start_impl")]

    def test_group_blocked_by_open_pr_busy_session_or_local_commits(self):
        g = dict(group="g")
        self.assertEqual(self.two(g, g, open=True), [])
        plan = [plan_pr("A", [1], **g), plan_pr("B", [2], **g)]
        self.assertEqual(only(go(snap(plan), ["impl:A"]), "start_impl"), [])
        resumed = only(go(snap(plan), ahead={"A": 1}), "start_impl")
        self.assertEqual([a.pr for a in resumed], ["A"])  # A resumes, B waits

    def test_other_group_or_no_group_is_free(self):
        self.assertEqual(self.two(dict(group="g"), dict(group="h"), open=True), ["B"])
        self.assertEqual(self.two(open=True), ["B"])

    def test_finished_pr_in_the_group_does_not_block(self):
        g = dict(group="g")
        plan = [plan_pr("A", [1], **g), plan_pr("B", [2], **g)]
        s = snap(plan, {"A": pull(merged=True, state="closed")}, {1: child(1, "closed"), 2: child(2)})
        self.assertEqual([a.pr for a in only(go(s), "start_impl")], ["B"])

    def test_two_ready_prs_of_one_group_start_one_at_a_time(self):
        g = dict(group="g")
        self.assertEqual(self.two(g, g), ["A"])

    def test_predicted_files_overlap_blocks(self):
        self.assertEqual(self.two(dict(files=["src/a"]), dict(files=["src/a/x.py"]), open=True), [])
        self.assertEqual(self.two(dict(files=["src/a/x.py"]), dict(files=["src/a/"]), open=True), [])
        self.assertEqual(self.two(dict(files=["src/a.py"]), dict(files=["src/a.py"]), open=True), [])

    def test_prefix_must_end_at_a_slash(self):
        self.assertEqual(self.two(dict(files=["src/ab"]), dict(files=["src/abc"]), open=True), ["B"])
        self.assertEqual(self.two(dict(files=["src/a"]), dict(files=["src/ab/x"]), open=True), ["B"])

    def test_parked_pr_reserves_its_scope_but_not_incidental_files(self):
        plan = [plan_pr("A", [1], files=["product"]), plan_pr("B", [2], files=["gate"]),
                plan_pr("C", [3], files=["product"])]
        snapshot = snap(plan, {"A": pull()})
        snapshot.children[1].labels.append("pwf/attention")
        local = {"A": ["product", "gate"]}
        self.assertEqual([a.pr for a in only(go(snapshot, files=local), "start_impl")], ["B"])
        self.assertFalse(only(go(snapshot, ["impl:A"], files=local), "start_impl"))

    def test_empty_file_lists_never_overlap(self):
        self.assertEqual(self.two(dict(files=[]), dict(files=["src/a"]), open=True), ["B"])
        self.assertEqual(self.two(dict(files=[]), dict(files=[]), open=True), ["B"])

    def test_real_files_replace_the_prediction(self):
        a, b = dict(files=["src/a"]), dict(files=["src/a"])
        self.assertEqual(self.two(a, b, open=True, files={"A": ["docs/x.md"]}), ["B"])

    def test_an_empty_real_diff_keeps_the_prediction(self):
        a, b = dict(files=["src/a"]), dict(files=["src/a/x.py"])
        self.assertEqual(self.two(a, b, open=True, files={"A": []}), [])

    def test_two_ready_prs_with_overlapping_files_start_one_at_a_time(self):
        self.assertEqual(self.two(dict(files=["src"]), dict(files=["src/x"])), ["A"])


class PeerChainAvoidance(unittest.TestCase):
    def test_peer_files_overlap_defers_start_impl_and_starts_disjoint_pr(self):
        plan = [
            plan_pr("P1", [1], branch="feat/p1", files=["src/hub/api.ts"]),
            plan_pr("P2", [2], branch="feat/p2", files=["src/billing/invoice.ts"]),
            plan_pr("P3", [3], branch="feat/p3", files=["src/hu"]),
        ]
        acts = go(snap(plan), peer_files=["src/hub/"])
        self.assertEqual([a.pr for a in only(acts, "start_impl")], ["P2", "P3"])

        acts2 = go(snap([plan_pr("P1", [1], files=["src/hub/"])]), peer_files=["src/hub/deep/file.ts"])
        self.assertEqual(only(acts2, "start_impl"), [])

    def test_real_files_override_prediction_against_peer_files(self):
        p = plan_pr("P1", [1], files=["src/hub/api.ts"])
        # Resuming local commits whose real diff moved away from peer_files
        acts = go(snap([p]), ahead={"P1": 1}, files={"P1": ["docs/readme.md"]}, peer_files=["src/hub/"])
        self.assertEqual([a.pr for a in only(acts, "start_impl")], ["P1"])

    def test_peer_branches_defers_start_impl_even_without_file_overlap(self):
        plan = [
            plan_pr("P1", [1], branch="feat/shared", files=[]),
            plan_pr("P2", [2], branch="feat/unique", files=["src/other.ts"]),
        ]
        acts = go(snap(plan), peer_branches={"feat/shared"})
        self.assertEqual([a.pr for a in only(acts, "start_impl")], ["P2"])

    def test_peer_files_and_branches_never_block_open_pr_progress(self):
        p = plan_pr("P1", [1], branch="feat/shared", files=["src/hub/api.ts"])
        peer = dict(peer_files=["src/hub/"], peer_branches={"feat/shared"})
        self.assertEqual(kinds(go(snap([p], {"P1": pull()}), **peer)), ["review"])
        self.assertEqual(kinds(go(snap([p], {"P1": pull(comments=[rev(1, "FAIL")])}), **peer)), ["repair"])
        self.assertEqual(kinds(go(snap([p], {"P1": passed()}), **peer)), ["merge"])
        self.assertEqual(kinds(go(snap([p]), delivered={"P1": True}, ahead={"P1": 1}, **peer)), ["push_open_pr"])


class OpenPr(unittest.TestCase):
    def run_pr(self, plan_kw=None, **pull_kw):
        plan = [plan_pr(**(plan_kw or {}))]
        return go(snap(plan, {"P1": pull(**pull_kw)}))

    def test_unpushed_head_is_pushed_and_nothing_else(self):
        acts = go(snap([plan_pr()], {"P1": pull()}), unpushed={"P1": True})
        self.assertEqual(kinds(acts), ["push_open_pr"])

    def test_no_review_marker_means_review(self):
        (act,) = self.run_pr()
        self.assertEqual((act.kind, act.pr, act.data), ("review", "P1", {"sha": HEAD}))

    def test_markers_by_others_or_other_attempts_do_not_count(self):
        forged = [rev(1, "PASS", user="mallory")]
        self.assertEqual(kinds(self.run_pr(comments=forged)), ["review"])
        old_attempt = [rev(1, "PASS", attempt=1)]
        self.assertEqual(kinds(self.run_pr({"attempt": 2}, comments=old_attempt)), ["review"])
        self.assertEqual(kinds(self.run_pr(comments=[rev(1, "PASS", pid="P2")])), ["review"])

    def test_fail_on_the_current_head_is_repaired(self):
        (act,) = self.run_pr(comments=[rev(1, "FAIL")])
        self.assertEqual((act.kind, act.data), ("repair", {"kind": "review", "sha": HEAD}))

    def test_repaired_head_after_a_fail_merges_on_green_ci_without_a_second_review(self):
        for count in (1, 2, 3):
            (act,) = self.run_pr(comments=[rev(i, "FAIL", sha=OLD) for i in range(1, count + 1)])
            self.assertEqual((act.kind, act.data), ("merge", {"sha": HEAD}))

    def test_repaired_head_after_a_fail_still_needs_green_ci(self):
        failed = rev(1, "FAIL", sha=OLD)
        self.assertEqual(self.run_pr(ci_state="pending", comments=[failed]), [])
        (act,) = self.run_pr(ci_state="failure", comments=[failed])
        self.assertEqual((act.kind, act.data["kind"]), ("repair", "ci"))

    def test_third_fail_on_the_current_head_goes_to_triage(self):
        two = self.run_pr(comments=[rev(1, "FAIL", sha=OLD), rev(2, "FAIL")])
        self.assertEqual(kinds(two), ["repair"])
        three = self.run_pr(comments=[rev(1, "FAIL", sha=OLD), rev(2, "FAIL", sha=OLD), rev(3, "FAIL")])
        self.assertEqual(kinds(three), ["manager"])
        self.assertEqual(events(three), ["triage:P1"])

    def test_fails_of_an_earlier_attempt_do_not_count(self):
        old = [rev(i, "FAIL", sha=OLD, attempt=1) for i in (1, 2, 3)]
        self.assertEqual(kinds(self.run_pr({"attempt": 2}, comments=old)), ["review"])

    def test_pass_decision_carries_to_a_new_head(self):
        for verdict in ("PASS", "CONDITIONAL"):
            (act,) = self.run_pr(comments=[rev(1, verdict, sha=OLD)])
            self.assertEqual((act.kind, act.data), ("merge", {"sha": HEAD}))

    def test_session_failures_stop_review_and_repair_candidates(self):
        for role in ("implementer", "reviewer"):
            failures = {failure_key(role, "P1", 1): 2}
            acts = go(snap([plan_pr()], {"P1": pull()}), failures=failures)
            self.assertEqual((kinds(acts), events(acts)), (["manager"], ["triage:P1"]))
            repair = go(snap([plan_pr()], {"P1": pull(comments=[rev(1, "FAIL")])}), failures=failures)
            self.assertEqual(events(repair), ["triage:P1"])
        other_attempt = {failure_key("reviewer", "P1", 1): 2}
        self.assertEqual(kinds(go(snap([plan_pr(attempt=2)], {"P1": pull()}), failures=other_attempt)), ["review"])

    def test_session_failures_do_not_hold_back_a_merge(self):
        failures = {failure_key("implementer", "P1", 1): 5}
        self.assertEqual(kinds(go(snap([plan_pr()], {"P1": passed()}), failures=failures)), ["merge"])

    def test_closed_unmerged_pr_is_handed_back(self):
        acts = go(snap([plan_pr()], {"P1": pull(state="closed")}))
        self.assertEqual(kinds(acts), ["handback", "notify"])
        self.assertEqual(acts[0].data, {"issues": [1], "why": "pr-closed"})
        self.assertEqual(acts[1].data["key"], "handback:P1")

    def test_foreign_push_hands_the_pr_back(self):
        acts = go(snap([plan_pr(issues=[1, 2])], {"P1": pull()}), foreign_push={"P1": True})
        self.assertEqual(kinds(acts), ["handback", "notify"])
        self.assertEqual(acts[0].data, {"issues": [1, 2], "why": "foreign-push"})


class MergeGate(unittest.TestCase):
    def run_pr(self, plan_kw=None, **pull_kw):
        return go(snap([plan_pr(**(plan_kw or {}))], {"P1": passed(**pull_kw)}))

    def repairs(self, kind, n, attempt=1, user=OP):
        return [mark(10 + i, "repair", user=user, pr="P1", kind=kind, sha=OLD, attempt=attempt) for i in range(n)]

    def test_green_and_mergeable_merges(self):
        (act,) = self.run_pr()
        self.assertEqual((act.kind, act.pr, act.data), ("merge", "P1", {"sha": HEAD}))

    def test_main_red_holds_the_merge_with_one_notice(self):
        for state in ("failure", "error"):
            acts = go(snap([plan_pr()], {"P1": passed()}, main_ci=state))
            self.assertEqual(kinds(acts), ["notify"])
            self.assertEqual(acts[0].data["key"], "main-red:O/R")

    def test_a_main_fix_pr_merges_while_main_is_red(self):
        acts = go(snap([plan_pr(main_fix=True)], {"P1": passed()}, main_ci="failure"))
        self.assertEqual(kinds(acts), ["merge"])

    def test_red_ci_waits_while_main_is_red(self):
        for state in ("failure", "error"):
            acts = go(snap([plan_pr()], {"P1": passed(ci_state="failure")}, main_ci=state))
            self.assertNotIn("repair", kinds(acts))

    def test_the_main_fix_pr_repairs_its_ci_while_main_is_red(self):
        (act,) = go(snap([plan_pr(main_fix=True)], {"P1": passed(ci_state="failure")}, main_ci="failure"))
        self.assertEqual((act.kind, act.data["kind"]), ("repair", "ci"))

    def test_no_main_red_event_while_a_fix_is_in_flight(self):
        plan = [plan_pr(), plan_pr("F", [2], main_fix=True)]
        children = {1: child(1), 2: child(2)}
        s = snap(plan, {"P1": passed(ci_state="pending")}, children, main_red=True)
        self.assertNotIn("main-red", events(go(s)))

    def test_conflict_is_repaired(self):
        (act,) = self.run_pr(mergeable=False)
        self.assertEqual((act.kind, act.data), ("repair", {"kind": "conflict", "sha": HEAD}))

    def test_conflict_repairs_are_counted_per_attempt_kind_and_author(self):
        two = self.repairs("conflict", 2)
        self.assertEqual(events(self.run_pr(mergeable=False, comments=two)), ["triage:P1"])
        self.assertEqual(kinds(self.run_pr(mergeable=False, comments=self.repairs("conflict", 1))), ["repair"])
        self.assertEqual(kinds(self.run_pr(mergeable=False, comments=self.repairs("ci", 2))), ["repair"])
        self.assertEqual(kinds(self.run_pr({"attempt": 2}, mergeable=False,
                                           comments=self.repairs("conflict", 2) + [rev(30, "PASS", attempt=2)])),
                         ["repair"])
        forged = self.repairs("conflict", 2, user="mallory")
        self.assertEqual(kinds(self.run_pr(mergeable=False, comments=forged)), ["repair"])

    def test_unknown_mergeability_waits(self):
        self.assertEqual(self.run_pr(mergeable=None), [])

    def test_failed_ci_is_repaired_until_the_limit(self):
        for state in ("failure", "error"):
            (act,) = self.run_pr(ci_state=state)
            self.assertEqual((act.kind, act.data), ("repair", {"kind": "ci", "sha": HEAD}))
        acts = self.run_pr(ci_state="failure", comments=self.repairs("ci", 2))
        self.assertEqual((kinds(acts), events(acts)), (["manager"], ["triage:P1"]))

    def test_pending_ci_waits_until_it_is_stuck(self):
        for state in ("pending", ""):
            self.assertEqual(self.run_pr(ci_state=state, ci_since=NOW - 60), [])
            self.assertEqual(self.run_pr(ci_state=state, ci_since=NOW - 3600), [])

    def test_stuck_ci_is_refired_once_then_notified(self):
        (act,) = self.run_pr(ci_state="pending", ci_since=NOW - 3601)
        self.assertEqual((act.kind, act.data), ("refire_ci", {"sha": HEAD}))
        done = [mark(20, "refire", sha=HEAD)]
        (note,) = self.run_pr(ci_state="", ci_since=NOW - 7200, comments=done)
        self.assertEqual((note.kind, note.data["key"]), ("notify", f"ci-stuck:P1:{HEAD[:12]}"))
        forged = [mark(20, "refire", user="mallory", sha=HEAD)]
        self.assertEqual(kinds(self.run_pr(ci_state="pending", ci_since=NOW - 7200, comments=forged)),
                         ["refire_ci"])
        other_sha = [mark(20, "refire", sha=OLD)]
        self.assertEqual(kinds(self.run_pr(ci_state="pending", ci_since=NOW - 7200, comments=other_sha)),
                         ["refire_ci"])

    def test_policy_thresholds_are_respected(self):
        s = snap([plan_pr()], {"P1": passed(ci_state="pending", ci_since=NOW - 301)})
        self.assertEqual(go(s), [])
        self.assertEqual(kinds(go(s, policy=Policy(ci_stuck_minutes=5))), ["refire_ci"])
        s = snap([plan_pr()], {"P1": passed(mergeable=False, comments=self.repairs("conflict", 1))})
        self.assertEqual(events(go(s, policy=Policy(max_repairs=1))), ["triage:P1"])


class SlotsAndOrder(unittest.TestCase):
    def mixed(self, parallel):
        plan = [plan_pr("S", [1]), plan_pr("V", [2]), plan_pr("R", [3])]
        pulls = {"V": pull(number=11), "R": passed("R", number=12, mergeable=False)}
        return snap(plan, pulls, parallel=parallel)

    def test_repair_before_review_before_start(self):
        self.assertEqual([(a.kind, a.pr) for a in go(self.mixed(3))],
                         [("repair", "R"), ("review", "V"), ("start_impl", "S")])
        self.assertEqual(kinds(go(self.mixed(2))), ["repair", "review"])
        self.assertEqual(kinds(go(self.mixed(1))), ["repair"])

    def test_running_sessions_take_slots_but_the_manager_does_not(self):
        plan = [plan_pr("A", [1]), plan_pr("B", [2]), plan_pr("C", [3])]
        acts = go(snap(plan, {"A": pull()}, parallel=2), ["review:A"])
        self.assertEqual([a.pr for a in acts], ["B"])
        self.assertEqual([a.pr for a in go(snap(plan, parallel=1), ["manager"])], ["A"])

    def test_non_slot_actions_ignore_the_slot_limit(self):
        plan = [plan_pr("A", [1]), plan_pr("B", [2]), plan_pr("C", [3])]
        stuck = pull(number=12, comments=[rev(2, "PASS", pid="C")], ci_state="pending", ci_since=NOW - 9999)
        pulls = {"A": pull(number=10), "B": passed("B", number=11), "C": stuck}
        acts = go(snap(plan, pulls, parallel=1), ["impl:A"])
        self.assertEqual([(a.kind, a.pr) for a in acts], [("merge", "B"), ("refire_ci", "C")])

    def test_pause_freezes_new_claims_only(self):
        plan = [plan_pr("S", [1]), plan_pr("V", [2]), plan_pr("R", [3])]
        pulls = {"V": pull(number=11), "R": passed("R", number=12, mergeable=False)}
        s = snap(plan, pulls, labels=("pwf/chain", "pwf/go", "pwf/pause"))
        self.assertEqual([(a.kind, a.pr) for a in go(s)], [("repair", "R"), ("review", "V")])

    def test_output_order(self):
        plan = [plan_pr("A", [1]), plan_pr("B", [2])]
        s = snap(plan, {"A": pull(merged=True, state="closed")}, {1: child(1), 2: child(2)}, basis="old", fp="new")
        acts = go(s, ["impl:Z"])
        self.assertEqual(kinds(acts), ["stop", "manager", "close_issues", "start_impl"])


if __name__ == "__main__":
    unittest.main()
