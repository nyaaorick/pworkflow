"""GitHub client: the real `pwf.github.GitHub` over the in-memory REST fake (no network)."""
from __future__ import annotations

import json
import unittest

from pwf.forge import ForgeError
from pwf.github import API_VERSION, GitHub
from pwf.loop import _inspect_ci_failures

from .fake_github import API, FakeGitHub

REPO = "me/App"


def client(fake: FakeGitHub, token: str = "tok") -> GitHub:
    return GitHub(API, token, transport=fake)


class Basics(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeGitHub(login="me")
        self.fake.repo(REPO)["branches"]["main"] = "m" * 40
        self.gh = client(self.fake)

    def test_headers_pin_the_api_version_and_never_leak_the_token(self) -> None:
        seen = []

        def transport(method, url, headers, data, timeout):
            seen.append(headers)
            return 403, {}, b'{"message": "token tok is not allowed"}'
        gh = GitHub(API, "tok", transport=transport)
        with self.assertRaises(ForgeError) as cm:
            gh.me()
        self.assertEqual(seen[0]["X-GitHub-Api-Version"], API_VERSION)
        self.assertEqual(seen[0]["Authorization"], "Bearer tok")
        self.assertNotIn("tok ", str(cm.exception))
        self.assertIn("***", cm.exception.body)

    def test_version_user_repo_and_branch(self) -> None:
        self.assertIn("4990/5000", self.gh.version())
        self.assertEqual(self.gh.me(), "me")
        self.assertEqual(self.gh.default_branch(REPO), "main")
        self.assertEqual(self.gh.branch_head(REPO, "main"), "m" * 40)

    def test_unchanged_gets_are_conditional_and_answered_from_the_cache(self) -> None:
        n = self.fake.add_issue(REPO, "t")["number"]
        first = self.gh.issue(REPO, n)
        first["title"] = "changed by the caller"
        again = self.gh.issue(REPO, n)
        self.assertEqual(self.fake.not_modified, 1)
        self.assertEqual(again["title"], "t")              # a fresh object, not the caller's mutated copy
        self.gh.edit_issue(REPO, n, title="new")
        self.assertEqual(self.gh.issue(REPO, n)["title"], "new")

    def test_edit_comment_replaces_its_body(self) -> None:
        """ops.prune_plans cuts old plan comments on GitHub too."""
        n = self.fake.add_issue(REPO, "t")["number"]
        cid = self.gh.comment(REPO, n, "long plan")["id"]
        self.gh.edit_comment(REPO, cid, "cut plan")
        self.assertEqual([c["body"] for c in self.gh.comments(REPO, n)], ["cut plan"])

    def test_pagination_reads_every_page(self) -> None:
        n = self.fake.add_issue(REPO, "t")["number"]
        for i in range(230):
            self.fake.comment_as(REPO, n, "me", f"c{i}")
        self.assertEqual(len(self.gh.comments(REPO, n)), 230)
        pages = [c[2]["page"] for c in self.fake.calls if c[1].endswith(f"/issues/{n}/comments")]
        self.assertEqual(pages, ["1", "2", "3"])

    def test_issues_carry_their_repository_and_search_skips_pull_requests(self) -> None:
        n = self.fake.add_issue(REPO, "t", labels=("pwf/memory",))["number"]
        self.assertEqual(self.gh.issue(REPO, n)["repository"]["full_name"], REPO)
        self.fake.repo(REPO)["branches"]["feat/x"] = "h" * 40
        self.gh.create_pr(REPO, "feat/x", "main", "pr", "body")
        found = self.gh.search_issues(REPO, ["pwf/memory"])
        self.assertEqual([i["number"] for i in found], [n])
        self.assertEqual(len(self.gh.search_issues(REPO, [])), 1)

    def test_labels_are_created_once_and_removed_by_name(self) -> None:
        n = self.fake.add_issue(REPO, "t")["number"]
        self.gh.add_labels(REPO, n, ["pwf/managed"])
        self.gh.add_labels(REPO, n, ["pwf/managed"])
        self.assertEqual(len(self.fake.writes("POST", r"^/repos/[^/]+/[^/]+/labels$")), 1)
        self.assertEqual(self.fake.repo(REPO)["labels"]["pwf/managed"]["color"], "5319e7")
        self.gh.remove_label(REPO, n, "pwf/managed")
        self.gh.remove_label(REPO, n, "pwf/managed")          # 404 is fine
        self.assertEqual(self.gh.issue(REPO, n)["labels"], [])
        self.assertTrue(any(c[1].endswith("/labels/pwf/managed") for c in self.fake.calls if c[0] == "DELETE"))

    def test_blocked_by_uses_the_issue_id_and_is_safe_to_repeat(self) -> None:
        root = self.fake.add_issue(REPO, "root")
        kid = self.fake.add_issue(REPO, "kid")
        self.gh.add_dependency(REPO, root["number"], REPO, kid["number"])
        self.gh.add_dependency(REPO, root["number"], REPO, kid["number"])
        posts = self.fake.writes("POST", r"/dependencies/blocked_by$")
        self.assertEqual([c[3] for c in posts], [{"issue_id": kid["id"]}])
        deps = self.gh.dependencies(REPO, root["number"])
        self.assertEqual([(d["number"], d["repository"]["full_name"]) for d in deps], [(kid["number"], REPO)])


class PullRequests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeGitHub(login="me")
        self.r = self.fake.repo(REPO)
        self.r["branches"].update({"main": "m" * 40, "feat/a": "a" * 40})
        self.gh = client(self.fake)
        self.n = self.gh.create_pr(REPO, "feat/a", "main", "标题", "Closes #1")["number"]

    def test_pr_by_branch_is_normalised_and_finds_merged_ones(self) -> None:
        pr = self.gh.pr_by_branch(REPO, "main", "feat/a")
        self.assertEqual((pr["number"], pr["merged"], pr["mergeable"], pr["mergeable_state"]),
                         (self.n, False, True, "clean"))
        self.assertEqual((pr["head"]["sha"], pr["base"]["sha"]), ("a" * 40, "m" * 40))
        self.assertNotIn("merge_commit_sha", pr)                 # API 2026-03-10 has none
        self.assertIsNone(self.gh.pr_by_branch(REPO, "main", "feat/none"))
        self.gh.merge_pr(REPO, self.n, "a" * 40)
        merged = self.gh.pr_by_branch(REPO, "main", "feat/a")
        self.assertTrue(merged["merged"])
        self.assertEqual(self.fake.versions, {"2026-03-10"})

    def test_batch_lookup_finds_latest_same_owner_pr_and_reads_live_details(self) -> None:
        self.gh.set_pr_state(REPO, self.n, "closed")
        latest = self.gh.create_pr(REPO, "feat/a", "main", "replacement", "")
        fork = self.fake.add_issue(REPO, "same branch name on a fork")
        fork.update(head={"ref": "feat/a", "label": "someone:feat/a"}, base={"ref": "main"})
        self.r["branches"]["feat/a"] = "b" * 40
        start = len(self.fake.calls)
        prs = self.gh.prs_by_branch(REPO, "main", ["feat/a", "feat/absent"])
        self.assertEqual(set(prs), {"feat/a"})
        self.assertEqual((prs["feat/a"]["number"], prs["feat/a"]["head"]["sha"]), (latest["number"], "b" * 40))
        calls = self.fake.calls[start:]
        self.assertEqual([c[1] for c in calls], [f"/repos/{REPO}/pulls", f"/repos/{REPO}/pulls/{latest['number']}"])
        self.assertNotIn("head", calls[0][2])

    def test_batch_lookup_falls_back_to_exact_lookup_for_an_older_pr(self) -> None:
        for i in range(100):
            branch = f"feat/other-{i}"
            pr = self.fake.add_issue(REPO, branch)
            pr.update(head={"ref": branch}, base={"ref": "main"})
        start = len(self.fake.calls)
        prs = self.gh.prs_by_branch(REPO, "main", ["feat/a"])
        self.assertEqual(prs["feat/a"]["number"], self.n)
        listing = [c[2] for c in self.fake.calls[start:] if c[1] == f"/repos/{REPO}/pulls"]
        self.assertEqual([q.get("head") for q in listing], [None, "me:feat/a"])

    def test_commit_pulls_finds_the_merged_pr_behind_a_main_commit(self) -> None:
        ok, out = self.gh.merge_pr(REPO, self.n, "a" * 40)
        merge_sha = json.loads(out)["sha"]
        self.r["branches"]["main"] = merge_sha
        self.assertEqual([(x["number"], bool(x["merged_at"])) for x in self.gh.commit_pulls(REPO, merge_sha)],
                         [(self.n, True)])
        self.assertEqual(self.gh.commit_pulls(REPO, "f" * 40), [])

    def test_creating_an_existing_pr_returns_it(self) -> None:
        self.assertEqual(self.gh.create_pr(REPO, "feat/a", "main", "again", "")["number"], self.n)

    def test_merge_carries_the_sha_and_method_and_refuses_a_moved_head(self) -> None:
        self.r["branches"]["feat/a"] = "b" * 40                 # someone pushed after the review
        ok, out = self.gh.merge_pr(REPO, self.n, "a" * 40, "squash", "标题 (#2)")
        self.assertFalse(ok)
        self.assertIn("409", out)
        ok, _ = self.gh.merge_pr(REPO, self.n, "b" * 40, "squash", "标题 (#2)")
        self.assertTrue(ok)
        put = self.fake.writes("PUT", r"/merge$")[-1][3]
        self.assertEqual(put, {"sha": "b" * 40, "merge_method": "squash", "commit_title": "标题 (#2)"})

    def test_combined_status_folds_statuses_and_check_runs(self) -> None:
        sha = "a" * 40
        self.assertEqual(self.gh.combined_status(REPO, sha), {"state": "", "statuses": []})   # no CI at all
        self.r["checks"][sha] = [{"name": "test", "status": "in_progress", "details_url": "u/actions/runs/1/job/2"}]
        self.assertEqual(self.gh.combined_status(REPO, sha)["state"], "pending")
        self.r["checks"][sha] = [{"name": "test", "status": "completed", "conclusion": "success",
                                  "completed_at": "2026-11-29T00:00:00Z"},
                                 {"name": "lint", "status": "completed", "conclusion": "skipped"}]
        self.r["statuses"][sha] = [{"state": "success", "context": "ext", "updated_at": "2026-11-29T00:00:00Z"}]
        st = self.gh.combined_status(REPO, sha)
        self.assertEqual((st["state"], len(st["statuses"])), ("success", 3))
        self.r["checks"][sha][0]["conclusion"] = "failure"
        self.assertEqual(self.gh.combined_status(REPO, sha)["state"], "failure")

    def test_every_check_run_and_status_is_read(self) -> None:
        sha = "a" * 40
        runs = [{"name": f"job{i}", "status": "completed", "conclusion": "success"} for i in range(150)]
        runs[140]["conclusion"] = "failure"                     # past the first page
        self.r["checks"][sha] = runs
        self.assertEqual(self.gh.combined_status(REPO, sha)["state"], "failure")
        self.r["checks"][sha] = []
        self.r["statuses"][sha] = [{"state": "success", "context": f"s{i}"} for i in range(120)]
        self.r["statuses"][sha][110]["state"] = "pending"
        st = self.gh.combined_status(REPO, sha)
        self.assertEqual(st["state"], "pending")
        self.assertGreaterEqual(len(st["statuses"]), 120)

    def test_approval_needed_counts_others_approvals_against_the_rules(self) -> None:
        self.assertFalse(self.gh.approval_needed(REPO, self.n, "main", "me"))
        self.r["rules"]["main"] = [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]
        self.assertTrue(self.gh.approval_needed(REPO, self.n, "main", "me"))
        self.fake.approve(REPO, self.n, "me")                    # the author's own approval never counts
        self.assertTrue(self.gh.approval_needed(REPO, self.n, "main", "me"))
        self.fake.approve(REPO, self.n, "reviewer")
        self.assertFalse(self.gh.approval_needed(REPO, self.n, "main", "me"))
        self.r["protection"]["main"] = {"required_approving_review_count": 2}
        self.assertTrue(self.gh.approval_needed(REPO, self.n, "main", "me"))

    def test_job_log_follows_the_redirect_without_the_token(self) -> None:
        seen = []

        def transport(method, url, headers, data, timeout):
            seen.append((url, dict(headers)))
            if "/actions/jobs/" in url:
                return 302, {"location": "https://blob.test/log?sig=x"}, b""
            return 200, {}, b"line 1\nnot ok 1 - boom\n"
        gh = GitHub(API, "tok", transport=transport)
        self.assertIn("boom", gh.job_log(REPO, 7))
        self.assertIn("Authorization", seen[0][1])
        self.assertNotIn("Authorization", seen[1][1])

    def test_inspection_distinguishes_an_unassigned_runner_from_a_code_failure(self) -> None:
        sha = "a" * 40
        self.r["checks"][sha] = [{"name": "Rust (macos-latest)", "status": "completed",
                                  "conclusion": "cancelled", "details_url": "u/actions/runs/5/job/7"}]
        job = {"id": 7, "status": "completed", "runner_id": 0, "steps": [],
               "check_run_url": f"{API}/repos/{REPO}/check-runs/9"}
        capacity_note = {"path": ".github", "annotation_level": "notice",
                         "message": "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."}
        assignment_error = {"path": ".github", "annotation_level": "failure",
                            "message": "The job was not acquired by Runner of type hosted even after multiple attempts"}
        annotations = [assignment_error, capacity_note]

        def transport(method, url, headers, data, timeout):
            if f"/repos/{REPO}/actions/runs/5/jobs?" in url:
                return 200, {}, json.dumps({"jobs": [job]}).encode()
            if url.endswith("/actions/jobs/7/logs"):
                return 404, {}, b""
            if f"/repos/{REPO}/check-runs/9/annotations?" in url:
                return 200, {}, json.dumps(annotations).encode()
            return self.fake(method, url, headers, data, timeout)

        gh = GitHub(API, "tok", transport=transport)
        infrastructure, runs, jobs, details = _inspect_ci_failures(gh, REPO, sha)
        self.assertTrue(infrastructure)
        self.assertEqual((runs, jobs), ([5], [7]))
        self.assertIn(assignment_error["message"], details)

        annotations.remove(assignment_error)
        self.assertFalse(_inspect_ci_failures(gh, REPO, sha)[0])
        annotations.append(assignment_error)
        job.update(runner_id=12, steps=[{"name": "Run cargo test", "conclusion": "failure"}])
        self.assertFalse(_inspect_ci_failures(gh, REPO, sha)[0])



class MainRedAfterOurs(unittest.TestCase):
    """API 2026-03-10 has no merge commit on PRs: the snapshot asks GitHub which PR brought main's head in."""

    def setUp(self) -> None:
        from pwf import markers
        from pwf.model import Plan, PlanPR
        self.fake = FakeGitHub(login="op")
        self.r = self.fake.repo(REPO)
        self.r["branches"].update({"main": "m" * 40, "feat/p1": "a" * 40})
        self.gh = client(self.fake)
        root = self.gh.create_issue(REPO, "root", "", labels=["pwf/chain"])["number"]
        kid = self.gh.create_issue(REPO, "kid", "")["number"]
        self.gh.add_dependency(REPO, root, REPO, kid)
        plan = Plan(prs=[PlanPR("P1", REPO, [kid], "feat/p1", "one")])
        self.gh.comment(REPO, root, markers.plan_comment(plan, "计划"))
        self.ref = f"{REPO}#{root}"
        self.n = self.gh.create_pr(REPO, "feat/p1", "main", "one", "")["number"]

    def snap(self):
        from pwf.chain import read_snapshot
        return read_snapshot(self.gh, self.ref, "op", now=1.0)

    def lookups(self):
        return [c for c in self.fake.calls if c[1].endswith("/pulls") and "/commits/" in c[1]]

    def test_red_main_at_our_merge_is_ours_and_green_main_asks_nothing(self) -> None:
        ok, out = self.gh.merge_pr(REPO, self.n, "a" * 40)
        self.r["branches"]["main"] = sha = json.loads(out)["sha"]
        self.assertFalse(self.snap().main_red_after_ours)
        self.assertEqual(self.lookups(), [])                     # main green: no reverse lookup at all
        self.r["statuses"][sha] = [{"state": "failure", "context": "ci", "updated_at": "2026-11-29T00:00:00Z"}]
        self.assertTrue(self.snap().main_red_after_ours)
        self.assertEqual(len(self.lookups()), 1)

    def test_red_main_after_someone_elses_commit_is_not_ours(self) -> None:
        self.gh.merge_pr(REPO, self.n, "a" * 40)
        self.r["branches"]["main"] = "e" * 40                    # a teammate pushed after our merge
        self.r["statuses"]["e" * 40] = [{"state": "failure", "context": "ci", "updated_at": "2026-11-29T00:00:00Z"}]
        self.assertFalse(self.snap().main_red_after_ours)


if __name__ == "__main__":
    unittest.main()


class KeepAliveTransport(unittest.TestCase):
    """`_KeepAlive` against a real local HTTP/1.1 server: one connection for many requests, a new one after the
    server closed it, a resend for reads only, and urllib when a proxy is configured."""

    def setUp(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        test = self
        self.peers, self.requests, self.drop_after = [], [], set()
        self.drop_before = set()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def handle_one_request(self) -> None:
                if self.client_address not in test.peers:
                    test.peers.append(self.client_address)
                super().handle_one_request()

            def answer(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size) if size else b""
                test.requests.append((self.command, self.path, body))
                if len(test.requests) in test.drop_before:
                    self.close_connection = True
                    return
                out = json.dumps({"n": len(test.requests)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                if len(test.requests) in test.drop_after:
                    self.close_connection = True          # closed without "Connection: close": the client keeps it

            do_GET = do_POST = answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        from unittest.mock import patch
        patcher = patch("urllib.request.getproxies", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def transport(self, clock=None):
        from pwf.github import _KeepAlive
        t = _KeepAlive(clock=clock) if clock else _KeepAlive()
        self.addCleanup(t._drop)
        return t

    def test_requests_share_one_connection(self) -> None:
        t = self.transport()
        for i in range(3):
            status, headers, body = t("GET", self.url + f"/repos/a/b?page={i}", {"Accept": "x"}, None, 5)
            self.assertEqual((status, headers["content-type"], json.loads(body)["n"]), (200, "application/json", i + 1))
        self.assertEqual(len(self.peers), 1)
        self.assertEqual(self.requests[2][1], "/repos/a/b?page=2")

    def test_a_read_on_a_connection_the_server_closed_is_sent_again_on_a_new_one(self) -> None:
        import time
        t = self.transport()
        self.drop_after = {1}
        t("GET", self.url + "/one", {}, None, 5)
        time.sleep(0.1)
        status, _, body = t("GET", self.url + "/two", {}, None, 5)
        self.assertEqual((status, json.loads(body)["n"]), (200, 2))
        self.assertEqual(len(self.peers), 2)

    def test_disconnect_on_a_fresh_connection_retries_reads_only_once(self) -> None:
        from pwf.github import _urllib_transport

        for send in (self.transport(), _urllib_transport):
            with self.subTest(transport=type(send).__name__):
                self.requests.clear()
                self.drop_before = {1}
                status, _, body = send("GET", self.url + "/read", {}, None, 5)
                self.assertEqual((status, json.loads(body)["n"]), (200, 2))

                self.requests.clear()
                self.drop_before = {1, 2}
                with self.assertRaises(ForgeError):
                    send("GET", self.url + "/read", {}, None, 5)
                self.assertEqual(len(self.requests), 2)

                self.requests.clear()
                self.drop_before = {1}
                with self.assertRaises(ForgeError):
                    send("POST", self.url + "/merge", {}, b"{}", 5)
                self.assertEqual([r[0] for r in self.requests], ["POST"])

    def test_a_write_is_never_sent_twice(self) -> None:
        import time
        t = self.transport()
        self.drop_after = {1}
        t("GET", self.url + "/one", {}, None, 5)
        time.sleep(0.1)
        with self.assertRaises(ForgeError) as caught:
            t("POST", self.url + "/merge", {"Content-Type": "application/json"}, b"{}", 5)
        self.assertEqual(caught.exception.status, 0)
        self.assertEqual([r[0] for r in self.requests], ["GET"])
        status, _, _ = t("POST", self.url + "/merge", {"Content-Type": "application/json"}, b"{}", 5)
        self.assertEqual((status, [r[0] for r in self.requests]), (200, ["GET", "POST"]))   # the next call reconnects

    def test_an_idle_connection_is_replaced_before_use(self) -> None:
        now = [100.0]
        t = self.transport(clock=lambda: now[0])
        t("GET", self.url + "/one", {}, None, 5)
        now[0] += t.IDLE + 1
        t("GET", self.url + "/two", {}, None, 5)
        self.assertEqual((len(self.peers), len(self.requests)), (2, 2))

    def test_a_configured_proxy_goes_through_urllib(self) -> None:
        from unittest.mock import patch
        from pwf.github import _KeepAlive
        seen = []
        t = _KeepAlive(fallback=lambda *args: seen.append(args[:2]) or (200, {}, b"{}"))
        with patch("urllib.request.getproxies", return_value={"https": "http://proxy.example:3128"}), \
                patch("urllib.request.proxy_bypass", return_value=False):
            t("GET", "https://api.github.com/user", {}, None, 5)
        self.assertEqual(seen, [("GET", "https://api.github.com/user")])

    def test_an_unreachable_host_is_a_forge_error(self) -> None:
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with self.assertRaises(ForgeError):
            self.transport()("GET", f"http://127.0.0.1:{port}/x", {}, None, 2)

    def test_github_uses_it_by_default(self) -> None:
        from pwf.github import _KeepAlive
        self.assertIsInstance(GitHub(API, "tok")._transport, _KeepAlive)
