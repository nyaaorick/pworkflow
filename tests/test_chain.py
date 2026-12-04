"""Chain reader tests: real Forge over the fake transport from test_forge; no network."""
from __future__ import annotations

import hashlib
import json
import unittest

from pwf import markers
from pwf.chain import (comment_from, fingerprint, iso_epoch, issue_from, latest_plan, parse_ref, read_snapshot)
from pwf.forge import Forge
from pwf.model import Comment, Issue, Plan, PlanPR

from .test_forge import FakeTransport

UPD = "2026-11-24T10:00:00Z"


def issue_json(n, title="T", body="B", state="open", labels=(), updated=UPD, repo="O/R", pr=False, comments=None):
    d = {"number": n, "title": title, "body": body, "state": state, "updated_at": updated,
         "labels": [{"id": i, "name": name} for i, name in enumerate(labels, 1)],
         "repository": {"full_name": repo}}
    if pr:
        d["pull_request"] = {"merged": False}
    if comments is not None:
        d["comments"] = comments
    return d


def comment_json(cid, user, body):
    return {"id": cid, "user": {"login": user}, "body": body, "created_at": UPD}


def pr_json(n=7, sha="h1", state="open", merged=False, ref="feat/p1", updated="2026-11-24T10:05:00Z",
            mergeable=True, merge_sha=None, merged_at=None):
    return {"number": n, "title": "PR", "state": state, "merged": merged, "merged_at": merged_at,
            "mergeable": mergeable, "merge_commit_sha": merge_sha, "updated_at": updated,
            "head": {"ref": ref, "sha": sha}, "base": {"ref": "main", "sha": "b1"}, "user": {"login": "bot"}}


def status_json(state, *stamps):
    return {"state": state, "statuses": [{"status": state, "context": f"c{i}", "target_url": "", "updated_at": s}
                                         for i, s in enumerate(stamps)]}


def plan_of(*prs):
    return Plan(prs=list(prs), basis="b")


P1 = PlanPR(id="P1", repo="O/R", issues=[2], branch="feat/p1", title="one")
P2 = PlanPR(id="P2", repo="O/R", issues=[3], branch="feat/p2", title="two")


def page(t, path, items):
    t.on("GET", path, items, query={"page": 1, "limit": 50})


def world(plan=None, children=None, root_comments=None, main_sha="m1", main_status=None):
    """A chain O/R#1 with one open child #2; routes can be overridden afterwards with t.on."""
    t = FakeTransport()
    forge = Forge("http://g.test", "tok", transport=t)
    plan = plan if plan is not None else plan_of(P1)
    kids = children if children is not None else [issue_json(2)]
    t.on("GET", "/repos/O/R/issues/1", issue_json(1, "Root", "root body"))
    page(t, "/repos/O/R/issues/1/comments",
         root_comments if root_comments is not None else [comment_json(10, "op", markers.plan_comment(plan, "摘要"))])
    page(t, "/repos/O/R/issues/1/dependencies", kids)
    for k in kids:
        if k["state"] == "open" and not k.get("pull_request") and k.get("repository", {}).get("full_name", "O/R") == "O/R":
            page(t, f"/repos/O/R/issues/{k['number']}/comments", [])
    for p in plan.prs:                                          # no PR yet; add_pr overrides
        t.on("GET", f"/repos/{p.repo}/pulls/main/{p.branch}", {"message": "nf"}, status=404)
    t.on("GET", "/repos/O/R", {"default_branch": "main"})
    t.on("GET", "/repos/O/R/branches/main", {"commit": {"id": main_sha}})
    t.on("GET", f"/repos/O/R/commits/{main_sha}/status", main_status or status_json("success", UPD))
    return t, forge


def add_pr(t, branch="feat/p1", sha="h1", status=None, comments=(), **kw):
    raw = pr_json(sha=sha, ref=kw.pop("ref", "refs/pull/7/head"), **kw)
    t.on("GET", f"/repos/O/R/pulls/main/{branch}", raw)
    page(t, f"/repos/O/R/issues/{raw['number']}/comments", list(comments))
    t.on("GET", f"/repos/O/R/commits/{sha}/status", status or status_json("success", UPD))


def snap(forge, **kw):
    return read_snapshot(forge, "O/R#1", "op", now=kw.pop("now", 1000.0), **kw)


class SmallPartsTest(unittest.TestCase):
    def test_parse_ref(self) -> None:
        self.assertEqual(parse_ref("Calculation-Studio/Client#12"), ("Calculation-Studio/Client", 12))
        for bad in ("O/R", "O/R#", "O/R#x", "#12", "O/R/S#1", "O/R#0", "O#1", "O/R#1 ", " O/R#1", "O/R#1\n", ""):
            with self.assertRaises(ValueError, msg=bad):
                parse_ref(bad)

    def test_iso_epoch(self) -> None:
        z = iso_epoch("2026-11-24T10:00:00Z")
        self.assertEqual(z, iso_epoch("2026-11-24T10:00:00+00:00"))
        self.assertEqual(iso_epoch("2026-11-24T18:00:00+08:00"), z)
        self.assertEqual(iso_epoch("2026-11-24T10:00:00"), z)          # naive means UTC
        self.assertEqual(iso_epoch("2026-11-24T10:00:01Z") - z, 1)
        self.assertEqual(iso_epoch(""), 0.0)
        with self.assertRaises(ValueError):
            iso_epoch("yesterday")

    def test_comment_from(self) -> None:
        c = comment_from(comment_json(5, "op", "hi"))
        self.assertEqual((c.id, c.user, c.body, c.created_at), (5, "op", "hi", UPD))
        c = comment_from({"id": 6, "user": None, "body": None})
        self.assertEqual((c.user, c.body), ("", ""))

    def test_issue_from(self) -> None:
        i = issue_from(issue_json(4, "Title", None, "closed", ["pwf/go", "x"]), "O/R")
        self.assertEqual((i.repo, i.number, i.title, i.body, i.state, i.labels, i.updated_at),
                         ("O/R", 4, "Title", "", "closed", ["pwf/go", "x"], UPD))
        self.assertEqual(i.comments, [])


class FingerprintTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Issue("O/R", 1, "Root", "rb", "open")
        self.kids = {2: Issue("O/R", 2, "A", "a", "open", ["x", "y"]), 3: Issue("O/R", 3, "B", "b", "closed")}

    def test_payload_shape(self) -> None:
        digest = hashlib.sha256(b"A\na").hexdigest()
        digest3 = hashlib.sha256(b"B\nb").hexdigest()
        payload = ["Root", "rb", [[2, "open", ["pwf/managed", "x", "y"], digest], [3, "closed", [], digest3]]]
        want = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        self.assertEqual(fingerprint(self.root, self.kids), want)

    def test_a_claim_is_no_change_but_a_hand_back_is(self) -> None:
        base = fingerprint(self.root, self.kids)
        self.kids[2].labels.append("pwf/managed")                       # intake claims #2
        self.kids[2].comments = [Comment(9, "op", markers.fmt("taken", root=1, spec="s" * 40))]
        self.assertEqual(fingerprint(self.root, self.kids), base)
        self.kids[2].labels.remove("pwf/managed")                       # the user hands it back
        self.assertNotEqual(fingerprint(self.root, self.kids), base)

    def test_stable_under_label_and_child_order(self) -> None:
        base = fingerprint(self.root, self.kids)
        self.kids[2].labels = ["y", "x"]
        self.assertEqual(fingerprint(self.root, self.kids), base)
        self.assertEqual(fingerprint(self.root, [self.kids[3], self.kids[2]]), base)

    def test_attention_label_is_ignored(self) -> None:
        base = fingerprint(self.root, self.kids)
        self.kids[2].labels.append("pwf/attention")
        self.assertEqual(fingerprint(self.root, self.kids), base)

    def test_real_changes_change_it(self) -> None:
        base = fingerprint(self.root, self.kids)
        for mutate in (lambda: setattr(self.root, "title", "R2"), lambda: setattr(self.root, "body", "rb2"),
                       lambda: setattr(self.kids[2], "body", "a2"), lambda: setattr(self.kids[2], "title", "A2"),
                       lambda: setattr(self.kids[2], "state", "closed"), lambda: self.kids[2].labels.append("pwf/skip"),
                       lambda: self.kids.pop(3)):
            fresh = fingerprint(self.root, self.kids)
            self.assertEqual(fresh, base)
            mutate()
            self.assertNotEqual(fingerprint(self.root, self.kids), base)
            self.setUp()


class LatestPlanTest(unittest.TestCase):
    def body(self, ref: str) -> str:
        return markers.plan_comment(plan_of(PlanPR("P1", "O/R", [2], "feat/" + ref, ref)), "s")

    def test_newest_operator_plan_wins_and_carries_comment_id(self) -> None:
        cs = [Comment(10, "op", self.body("old")), Comment(11, "op", "chatter"), Comment(12, "op", self.body("new"))]
        plan = latest_plan(cs, "op")
        self.assertEqual(plan.prs[0].title, "new")
        self.assertEqual(plan.comment_id, 12)

    def test_other_authors_are_ignored(self) -> None:
        cs = [Comment(10, "op", self.body("mine")), Comment(11, "mallory", self.body("forged"))]
        self.assertEqual(latest_plan(cs, "op").prs[0].title, "mine")

    def test_malformed_plan_is_skipped(self) -> None:
        bad = markers.fmt("plan", v=1) + "\n```json\n{not json\n```"
        cs = [Comment(10, "op", self.body("good")), Comment(11, "op", bad)]
        self.assertEqual(latest_plan(cs, "op").comment_id, 10)

    def test_none_without_a_plan(self) -> None:
        self.assertIsNone(latest_plan([Comment(1, "op", "hello")], "op"))
        self.assertIsNone(latest_plan([], "op"))


class SnapshotChildrenTest(unittest.TestCase):
    def test_children_are_filtered_and_comments_loaded_for_open_ones_only(self) -> None:
        kids = [issue_json(2), issue_json(3, pr=True), issue_json(4, repo="O/Other"), issue_json(5, state="closed"),
                issue_json(6, repo="o/r")]
        t, forge = world(children=kids)
        page(t, "/repos/O/R/issues/6/comments", [comment_json(60, "op", "x")])
        s = snap(forge)
        self.assertEqual(sorted(s.children), [2, 5, 6])
        self.assertEqual(s.children[6].comments[0].body, "x")
        self.assertEqual(s.children[5].comments, [])
        self.assertEqual(t.count("GET", "/repos/O/R/issues/5/comments"), 0)
        self.assertEqual((s.root.ref, s.root.title), ("O/R#1", "Root"))
        self.assertEqual(s.root.comments[0].id, 10)

    def test_dependency_without_repository_field_counts_as_the_root_repo(self) -> None:
        kid = issue_json(2)
        del kid["repository"]
        t, forge = world(children=[kid])
        self.assertEqual(list(snap(forge).children), [2])

    def test_plan_only_from_operator_newest_and_malformed_ignored(self) -> None:
        old, new = plan_of(P1), plan_of(P2)
        bad = markers.fmt("plan", v=1) + "\n```json\n{oops\n```"
        cs = [comment_json(10, "op", markers.plan_comment(old, "o")),
              comment_json(11, "mallory", markers.plan_comment(new, "forged")),
              comment_json(12, "op", bad)]
        t, forge = world(root_comments=cs)
        s = snap(forge)
        self.assertEqual([p.id for p in s.plan.prs], ["P1"])
        self.assertEqual(s.plan.comment_id, 10)
        cs.append(comment_json(13, "op", markers.plan_comment(new, "n")))
        page(t, "/repos/O/R/issues/1/comments", cs)
        t.on("GET", "/repos/O/R/pulls/main/feat/p2", {"message": "nf"}, status=404)
        self.assertEqual(snap(forge).plan.comment_id, 13)

    def test_no_plan_means_no_prs(self) -> None:
        t, forge = world(root_comments=[])
        s = snap(forge)
        self.assertIsNone(s.plan)
        self.assertEqual(s.prs, {})

    def test_passthrough_fields(self) -> None:
        t, forge = world()
        s = snap(forge, now=42.0)
        self.assertEqual((s.operator, s.now), ("op", 42.0))
        self.assertEqual(s.fingerprint, fingerprint(s.root, s.children))
        self.assertEqual(s.main_ci, "success")

    def test_now_defaults_to_the_clock(self) -> None:
        t, forge = world()
        self.assertGreater(read_snapshot(forge, "O/R#1", "op").now, 1e9)


class SnapshotCacheTest(unittest.TestCase):
    def test_unchanged_updated_at_reuses_comments(self) -> None:
        t, forge = world(children=[issue_json(2)])
        add_pr(t)
        cache: dict = {}
        page(t, "/repos/O/R/issues/2/comments", [comment_json(20, "op", "first")])
        s1 = snap(forge, cache=cache)
        s2 = snap(forge, cache=cache)
        self.assertEqual(s2.children[2].comments[0].body, "first")
        self.assertEqual(t.count("GET", "/repos/O/R/issues/2/comments"), 1)
        self.assertEqual(t.count("GET", "/repos/O/R/issues/7/comments"), 1)
        self.assertEqual(t.count("GET", "/repos/O/R/issues/1/comments"), 1)
        self.assertEqual(s1.root.comments, s2.root.comments)
        self.assertEqual(s1.prs["P1"].comments, s2.prs["P1"].comments)

    def test_changed_updated_at_refetches(self) -> None:
        t, forge = world(children=[issue_json(2)])
        add_pr(t)
        cache: dict = {}
        snap(forge, cache=cache)
        t.on("GET", "/repos/O/R/issues/1", issue_json(1, "Root", "root body", updated="2026-11-24T11:00:00Z"))
        page(t, "/repos/O/R/issues/1/comments", [comment_json(11, "op", markers.plan_comment(plan_of(P1), "updated"))])
        page(t, "/repos/O/R/issues/1/dependencies", [issue_json(2, updated="2026-11-24T11:00:00Z")])
        page(t, "/repos/O/R/issues/2/comments", [comment_json(21, "op", "new")])
        t.on("GET", "/repos/O/R/pulls/main/feat/p1", pr_json(ref="refs/pull/7/head", updated="2026-11-24T11:00:00Z"))
        page(t, "/repos/O/R/issues/7/comments", [comment_json(70, "op", "pr new")])
        s = snap(forge, cache=cache)
        self.assertEqual(s.root.comments[0].id, 11)
        self.assertEqual(s.children[2].comments[0].body, "new")
        self.assertEqual(s.prs["P1"].comments[0].body, "pr new")

    def test_a_new_comment_count_refetches_even_if_updated_at_is_the_same(self) -> None:
        t, forge = world(children=[issue_json(2, comments=0)])
        t.on("GET", "/repos/O/R/issues/1", issue_json(1, "Root", "root body", comments=1))
        cache: dict = {}
        snap(forge, cache=cache)
        t.on("GET", "/repos/O/R/issues/1", issue_json(1, "Root", "root body", comments=2))
        page(t, "/repos/O/R/issues/1/comments", [comment_json(12, "op", markers.plan_comment(plan_of(P1), "v2"))])
        page(t, "/repos/O/R/issues/1/dependencies", [issue_json(2, comments=1)])
        page(t, "/repos/O/R/issues/2/comments", [comment_json(22, "op", "late")])
        s = snap(forge, cache=cache)
        self.assertEqual(s.root.comments[0].id, 12)
        self.assertEqual(s.children[2].comments[0].body, "late")

    def test_without_a_cache_every_snapshot_refetches(self) -> None:
        t, forge = world()
        snap(forge)
        snap(forge)
        self.assertEqual(t.count("GET", "/repos/O/R/issues/1/comments"), 2)
        self.assertEqual(t.count("GET", "/repos/O/R/issues/2/comments"), 2)


class SnapshotPrTest(unittest.TestCase):
    def test_pr_fields_and_planned_head_branch(self) -> None:
        t, forge = world()
        add_pr(t, comments=[comment_json(70, "op", "hi")], merged=True, state="closed", mergeable=False,
               merged_at="2026-11-24T10:30:00Z", status=status_json("success", "2026-11-24T10:10:00Z", "2026-11-24T10:20:00Z"))
        pr = snap(forge).prs["P1"]
        self.assertEqual((pr.repo, pr.number, pr.state, pr.merged, pr.mergeable), ("O/R", 7, "closed", True, False))
        self.assertEqual(pr.head_branch, "feat/p1")          # not refs/pull/7/head
        self.assertEqual((pr.head_sha, pr.base_branch, pr.base_sha, pr.author), ("h1", "main", "b1", "bot"))
        self.assertEqual(pr.merged_at, "2026-11-24T10:30:00Z")
        self.assertEqual(pr.comments[0].body, "hi")
        self.assertEqual(pr.ci_state, "success")
        self.assertEqual(pr.ci_since, iso_epoch("2026-11-24T10:20:00Z"))

    def test_no_statuses_means_empty_ci_state_and_pr_updated_at(self) -> None:
        t, forge = world()
        add_pr(t, status={"state": "pending", "statuses": []}, updated="2026-11-24T10:05:00Z")
        pr = snap(forge).prs["P1"]
        self.assertEqual(pr.ci_state, "")
        self.assertEqual(pr.ci_since, iso_epoch("2026-11-24T10:05:00Z"))

    def test_mergeable_unknown_is_none(self) -> None:
        t, forge = world()
        add_pr(t, mergeable=None)
        self.assertIsNone(snap(forge).prs["P1"].mergeable)

    def test_missing_pr_is_absent(self) -> None:
        t, forge = world(plan=plan_of(P1, P2))
        add_pr(t)
        t.on("GET", "/repos/O/R/pulls/main/feat/p2", {"message": "nf"}, status=404)
        self.assertEqual(list(snap(forge).prs), ["P1"])

    def test_default_branch_is_fetched_once_per_repo_per_snapshot(self) -> None:
        t, forge = world(plan=plan_of(P1, P2), children=[issue_json(2), issue_json(3)])
        add_pr(t)
        t.on("GET", "/repos/O/R/pulls/main/feat/p2", {"message": "nf"}, status=404)
        snap(forge)
        self.assertEqual(t.count("GET", "/repos/O/R"), 1)
        snap(forge)
        self.assertEqual(t.count("GET", "/repos/O/R"), 2)


class MainRedTest(unittest.TestCase):
    def merged_world(self, merge_sha, main_status):
        t, forge = world(main_sha="m1", main_status=main_status)
        add_pr(t, merged=True, state="closed", merge_sha=merge_sha)
        return forge

    def test_red_main_at_our_merge_commit(self) -> None:
        s = snap(self.merged_world("m1", status_json("failure", UPD)))
        self.assertEqual(s.main_ci, "failure")
        self.assertTrue(s.main_red_after_ours)

    def test_error_state_counts_as_red(self) -> None:
        self.assertTrue(snap(self.merged_world("m1", status_json("error", UPD))).main_red_after_ours)

    def test_red_main_after_someone_elses_commit(self) -> None:
        s = snap(self.merged_world("zz", status_json("failure", UPD)))
        self.assertEqual(s.main_ci, "failure")
        self.assertFalse(s.main_red_after_ours)

    def test_green_main_at_our_merge_commit(self) -> None:
        self.assertFalse(snap(self.merged_world("m1", status_json("success", UPD))).main_red_after_ours)

    def test_main_without_statuses(self) -> None:
        s = snap(self.merged_world("m1", {"state": "pending", "statuses": []}))
        self.assertEqual(s.main_ci, "")
        self.assertFalse(s.main_red_after_ours)

    def test_unmerged_pr_never_counts(self) -> None:
        t, forge = world(main_status=status_json("failure", UPD))
        add_pr(t, merge_sha="m1")
        self.assertFalse(snap(forge).main_red_after_ours)

    def test_tag_release_and_tag_cd_failures_do_not_turn_green_main_red(self) -> None:
        main_status = {
            "state": "failure",
            "statuses": [
                {"status": "success", "context": "CI / build (push)",
                 "target_url": "/O/R/actions/runs/100/jobs/1", "updated_at": UPD},
                {"status": "failure", "context": "release/mac-dmg",
                 "target_url": "http://g.test/O/R/releases/tag/v0.1.10-alpha.1", "updated_at": UPD},
                {"status": "failure", "context": "CD / green (push)",
                 "target_url": "/O/R/actions/runs/101/jobs/2", "updated_at": UPD},
            ],
        }
        t, forge = world(main_sha="m1", main_status=main_status)
        add_pr(t, merged=True, state="closed", merge_sha="m1")
        t.on("GET", "/repos/O/R/actions/runs/100", {"id": 100, "head_branch": "main", "path": "ci.yml@refs/heads/main"})
        t.on("GET", "/repos/O/R/actions/runs/101", {"id": 101, "head_branch": None, "path": "cd.yml@refs/tags/v0.1.10-alpha.1"})
        cache: dict = {}
        s = snap(forge, cache=cache)
        self.assertEqual(s.main_ci, "success")
        self.assertFalse(s.main_red_after_ours)
        # second snapshot reuses cached run_tag lookups
        s2 = snap(forge, cache=cache)
        self.assertEqual(s2.main_ci, "success")
        self.assertEqual(t.count("GET", "/repos/O/R/actions/runs/100"), 1)
        self.assertEqual(t.count("GET", "/repos/O/R/actions/runs/101"), 1)

    def test_branch_ci_failure_still_turns_main_red_even_with_tag_failure(self) -> None:
        main_status = {
            "state": "failure",
            "statuses": [
                {"status": "failure", "context": "CI / build (push)",
                 "target_url": "/O/R/actions/runs/100/jobs/1", "updated_at": UPD},
                {"status": "failure", "context": "CD / green (push)",
                 "target_url": "/O/R/actions/runs/101/jobs/2", "updated_at": UPD},
            ],
        }
        t, forge = world(main_sha="m1", main_status=main_status)
        add_pr(t, merged=True, state="closed", merge_sha="m1")
        t.on("GET", "/repos/O/R/actions/runs/100", {"id": 100, "head_branch": "main", "path": "ci.yml@refs/heads/main"})
        t.on("GET", "/repos/O/R/actions/runs/101", {"id": 101, "head_branch": None, "path": "cd.yml@refs/tags/v0.1.10-alpha.1"})
        s = snap(forge)
        self.assertEqual(s.main_ci, "failure")
        self.assertTrue(s.main_red_after_ours)

    def test_only_tag_failures_keeps_combined_state(self) -> None:
        main_status = {
            "state": "failure",
            "statuses": [
                {"status": "failure", "context": "release/mac-dmg",
                 "target_url": "http://g.test/O/R/releases/tag/v0.1.10-alpha.1", "updated_at": UPD},
            ],
        }
        s = snap(self.merged_world("m1", main_status))
        self.assertEqual(s.main_ci, "failure")
        self.assertTrue(s.main_red_after_ours)



class FinalPrCacheTest(unittest.TestCase):
    def test_a_merged_pr_with_its_retro_is_read_once(self) -> None:
        t, forge = world()
        retro = comment_json(30, "op", markers.fmt("retro", pr="P1"))
        add_pr(t, merged=True, state="closed", merge_sha="mc", merged_at=UPD, comments=[retro])
        cache: dict = {}
        first = snap(forge, cache=cache)
        reads = len(t.calls)
        second = snap(forge, cache=cache)
        self.assertTrue(first.prs["P1"].merged and second.prs["P1"].merged)
        later = t.calls[reads:]
        self.assertFalse(any("/pulls/" in c.path or c.path.endswith("/issues/7/comments") for c in later), later)

    def test_without_its_retro_a_merged_pr_is_read_again(self) -> None:
        t, forge = world()
        add_pr(t, merged=True, state="closed", merge_sha="mc", merged_at=UPD)
        cache: dict = {}
        snap(forge, cache=cache)
        reads = len(t.calls)
        snap(forge, cache=cache)
        self.assertTrue(any("/pulls/" in c.path for c in t.calls[reads:]))


if __name__ == "__main__":
    unittest.main()
