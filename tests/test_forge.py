"""Forge tests: a fake transport keyed by (method, path, query); no network."""
from __future__ import annotations

import io
import json
import unittest
import urllib.error
from collections import namedtuple
from typing import Any
from unittest import mock
from urllib.parse import parse_qsl, urlencode, urlsplit

from pwf import forge as forge_mod
from pwf.forge import Forge, ForgeError

Call = namedtuple("Call", "method url path query headers body")


def _nq(query: Any) -> str:
    pairs = parse_qsl(query) if isinstance(query, str) else [(k, str(v)) for k, v in (query or {}).items()]
    return urlencode(sorted(pairs))


class FakeTransport:
    """Canned responses keyed by (method, path, query); records every call. An unknown route fails the test."""

    def __init__(self) -> None:
        self.routes: dict = {}
        self.calls: list = []

    def on(self, method: str, path: str, body: Any = None, query: Any = None, status: int = 200) -> None:
        self.routes[(method, path, _nq(query))] = (status, body)

    def count(self, method: str, path: str) -> int:
        return sum(1 for c in self.calls if c.method == method and c.path == path)

    def __call__(self, method, url, headers, data, timeout):
        parts = urlsplit(url)
        path = parts.path[len("/api/v1"):]
        query = _nq(parts.query)
        self.calls.append(Call(method, url, path, query, headers, json.loads(data) if data else None))
        key = (method, path, query)
        if key not in self.routes:
            raise AssertionError(f"unexpected call {key}")
        status, body = self.routes[key]
        if body is None:
            return status, b""
        if isinstance(body, str):
            return status, body.encode("utf-8")
        return status, json.dumps(body).encode("utf-8")


class RequestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.t = FakeTransport()
        self.f = Forge("http://g.test/", "SECRET", transport=self.t)

    def test_url_headers_and_json_body(self) -> None:
        self.t.on("POST", "/repos/O/R/issues/3/comments", {"id": 9}, status=201)
        self.assertEqual(self.f.comment("O/R", 3, "hi"), {"id": 9})
        call = self.t.calls[0]
        self.assertEqual(call.url, "http://g.test/api/v1/repos/O/R/issues/3/comments")
        self.assertEqual(call.headers["Authorization"], "token SECRET")
        self.assertEqual(call.body, {"body": "hi"})

    def test_empty_response_is_none(self) -> None:
        self.t.on("DELETE", "/x", None, status=204)
        self.assertIsNone(self.f.request("DELETE", "/x"))

    def test_params_are_url_encoded(self) -> None:
        self.t.on("GET", "/x", [], query={"a": "b c", "d": "é"})
        self.f.request("GET", "/x", params={"a": "b c", "d": "é"})
        self.assertIn("a=b+c", self.t.calls[0].url)

    def test_error_500_has_status_and_no_token(self) -> None:
        self.t.on("GET", "/x", "boom SECRET " + "y" * 900, status=500)
        with self.assertRaises(ForgeError) as cm:
            self.f.request("GET", "/x")
        err = cm.exception
        self.assertEqual(err.status, 500)
        self.assertLessEqual(len(err.body), 500)
        self.assertNotIn("SECRET", str(err))
        self.assertNotIn("SECRET", err.body)

    def test_non_json_success_raises(self) -> None:
        self.t.on("GET", "/x", "<html>login</html>", status=200)
        with self.assertRaises(ForgeError) as cm:
            self.f.request("GET", "/x")
        self.assertEqual(cm.exception.status, 200)

    def test_ok404(self) -> None:
        self.t.on("GET", "/x", {"message": "nf"}, status=404)
        self.assertIsNone(self.f.request("GET", "/x", ok404=True))
        with self.assertRaises(ForgeError) as cm:
            self.f.request("GET", "/x")
        self.assertEqual(cm.exception.status, 404)

    def test_ok404_does_not_hide_other_errors(self) -> None:
        self.t.on("GET", "/x", "no", status=403)
        with self.assertRaises(ForgeError):
            self.f.request("GET", "/x", ok404=True)

    def test_transport_failure_passes_through(self) -> None:
        def boom(*args):
            raise ForgeError(0, "refused")
        with self.assertRaises(ForgeError) as cm:
            Forge("http://g.test", "T", transport=boom).version()
        self.assertEqual(cm.exception.status, 0)


class PagingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.t = FakeTransport()
        self.f = Forge("http://g.test", "T", transport=self.t)

    def test_pages_until_a_short_page(self) -> None:
        for page, items in ((1, [1, 2]), (2, [3, 4]), (3, [5])):
            self.t.on("GET", "/x", items, query={"page": page, "limit": 2, "state": "all"})
        self.assertEqual(self.f.get_all("/x", {"state": "all"}, limit=2), [1, 2, 3, 4, 5])
        self.assertEqual(len(self.t.calls), 3)

    def test_empty_page_after_a_full_one_ends_it(self) -> None:
        self.t.on("GET", "/x", [1, 2], query={"page": 1, "limit": 2})
        self.t.on("GET", "/x", [], query={"page": 2, "limit": 2})
        self.assertEqual(self.f.get_all("/x", limit=2), [1, 2])

    def test_default_limit_is_50(self) -> None:
        self.t.on("GET", "/x", [1], query={"page": 1, "limit": 50})
        self.assertEqual(self.f.get_all("/x"), [1])

    def test_non_list_page_raises(self) -> None:
        self.t.on("GET", "/x", {"message": "odd"}, query={"page": 1, "limit": 50})
        with self.assertRaises(ForgeError):
            self.f.get_all("/x")

    def test_unpaginated_endpoint_returning_more_than_limit_stops_on_page_1(self) -> None:
        items = [{"id": i} for i in range(1, 5)]
        self.t.on("GET", "/c", items, query={"page": 1, "limit": 2})
        self.assertEqual(self.f.get_all("/c", limit=2), items)
        self.assertEqual(len(self.t.calls), 1)

    def test_unpaginated_endpoint_repeating_exact_limit_stops_without_duplicates(self) -> None:
        items = [{"id": 1}, {"id": 2}]
        self.t.on("GET", "/c", items, query={"page": 1, "limit": 2})
        self.t.on("GET", "/c", items, query={"page": 2, "limit": 2})
        self.assertEqual(self.f.get_all("/c", limit=2), items)
        self.assertEqual(len(self.t.calls), 2)

    def test_unpaginated_endpoint_growth_between_page_1_and_page_2_merges_without_duplicates(self) -> None:
        self.t.on("GET", "/c", [{"id": 1}, {"id": 2}], query={"page": 1, "limit": 2})
        self.t.on("GET", "/c", [{"id": 1}, {"id": 2}, {"id": 3}], query={"page": 2, "limit": 2})
        self.assertEqual(self.f.get_all("/c", limit=2), [{"id": 1}, {"id": 2}, {"id": 3}])
        self.assertEqual(len(self.t.calls), 2)

    def test_unpaginated_endpoint_edited_or_shrunk_page_2_with_seen_ids_stops_without_duplicates(self) -> None:
        self.t.on("GET", "/c", [{"id": 1, "body": "a"}, {"id": 2, "body": "b"}], query={"page": 1, "limit": 2})
        self.t.on("GET", "/c", [{"id": 1, "body": "a2"}], query={"page": 2, "limit": 2})
        self.assertEqual(self.f.get_all("/c", limit=2), [{"id": 1, "body": "a"}, {"id": 2, "body": "b"}])
        self.assertEqual(len(self.t.calls), 2)


class HelperTest(unittest.TestCase):
    def setUp(self) -> None:
        self.t = FakeTransport()
        self.f = Forge("http://g.test", "T", transport=self.t)

    def page(self, path: str, items: list, **extra: Any) -> None:
        self.t.on("GET", path, items, query=dict(extra, page=1, limit=50))

    def test_server_and_repository(self) -> None:
        self.t.on("GET", "/version", {"version": "1.27.3"})
        self.t.on("GET", "/user", {"login": "bot"})
        self.t.on("GET", "/repos/O/R", {"default_branch": "main"})
        self.t.on("GET", "/repos/O/R/branches/main", {"commit": {"id": "abc"}})
        self.t.on("GET", "/repos/O/R/branches/feat/x", {"commit": {"id": "def"}})
        self.assertEqual(self.f.version(), "1.27.3")
        self.assertEqual(self.f.me(), "bot")
        self.assertEqual(self.f.default_branch("O/R"), "main")
        self.assertEqual(self.f.branch_head("O/R", "main"), "abc")
        self.assertEqual(self.f.branch_head("O/R", "feat/x"), "def")

    def test_issue_and_comments(self) -> None:
        self.t.on("GET", "/repos/O/R/issues/4", {"number": 4})
        self.page("/repos/O/R/issues/4/comments", [{"id": 1}])
        self.assertEqual(self.f.issue("O/R", 4), {"number": 4})
        self.assertEqual(self.f.comments("O/R", 4), [{"id": 1}])

    def test_delete_comment_404_is_ok(self) -> None:
        self.t.on("DELETE", "/repos/O/R/issues/comments/5", {"message": "gone"}, status=404)
        self.assertIsNone(self.f.delete_comment("O/R", 5))

    def test_edit_issue_sends_only_given_fields(self) -> None:
        self.t.on("PATCH", "/repos/O/R/issues/4", {"number": 4})
        self.f.edit_issue("O/R", 4, state="closed", title="t")
        self.assertEqual(self.t.calls[0].body, {"state": "closed", "title": "t"})

    def test_search_issues(self) -> None:
        hit = {"number": 1, "labels": [{"name": "pwf/chain"}, {"name": "pwf/go"}]}
        self.page("/repos/O/R/issues", [hit], type="issues", state="all", labels="pwf/chain,pwf/go")
        self.assertEqual(self.f.search_issues("O/R", ["pwf/chain", "pwf/go"]), [hit])

    def test_search_issues_drops_unlabelled_issues_gitea_returns_for_an_unknown_label(self) -> None:
        self.page("/repos/O/R/issues", [{"number": 31, "labels": []}, {"number": 9, "labels": [{"name": "x"}]}],
                  type="issues", state="all", labels="pwf/memory")
        self.assertEqual(self.f.search_issues("O/R", ["pwf/memory"]), [])

    def test_create_issue_resolves_label_names_to_ids(self) -> None:
        self.page("/repos/O/R/labels", [{"id": 3, "name": "pwf/memory"}])
        self.t.on("POST", "/repos/O/R/issues", {"number": 8}, status=201)
        self.assertEqual(self.f.create_issue("O/R", "T", "B", ["pwf/memory"]), {"number": 8})
        self.assertEqual(self.t.calls[-1].body, {"title": "T", "body": "B", "labels": [3]})

    def test_create_issue_without_labels_skips_label_lookup(self) -> None:
        self.t.on("POST", "/repos/O/R/issues", {"number": 8}, status=201)
        self.f.create_issue("O/R", "T", "B")
        self.assertEqual(self.t.calls[0].body["labels"], [])
        self.assertEqual(len(self.t.calls), 1)

    def test_dependencies(self) -> None:
        self.page("/repos/O/R/issues/1/dependencies", [{"number": 2}])
        self.assertEqual(self.f.dependencies("O/R", 1), [{"number": 2}])
        self.t.on("POST", "/repos/O/R/issues/1/dependencies", {"number": 3}, status=201)
        self.f.add_dependency("O/R", 1, "P/Q", 3)
        self.assertEqual(self.t.calls[-1].body, {"owner": "P", "repo": "Q", "index": 3})

    def test_add_dependency_409_is_ok_only_when_it_exists(self) -> None:
        self.t.on("POST", "/repos/O/R/issues/1/dependencies", "exists", status=409)
        self.page("/repos/O/R/issues/1/dependencies", [{"number": 3, "repository": {"full_name": "O/R"}}])
        self.f.add_dependency("O/R", 1, "O/R", 3)
        with self.assertRaises(ForgeError):
            self.f.add_dependency("O/R", 1, "O/R", 4)

    def test_ensure_labels_creates_only_missing_and_caches(self) -> None:
        self.page("/repos/O/R/labels", [{"id": 1, "name": "pwf/go"}])
        self.t.on("POST", "/repos/O/R/labels", {"id": 2, "name": "pwf/chain"}, status=201)
        self.assertEqual(self.f.ensure_labels("O/R", ["pwf/go", "pwf/chain"]), {"pwf/go": 1, "pwf/chain": 2})
        posts = [c for c in self.t.calls if c.method == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].body, {"name": "pwf/chain", "color": "#1d76db", "description": "pwf"})
        n = len(self.t.calls)
        self.assertEqual(self.f.ensure_labels("O/R", ["pwf/chain"]), {"pwf/chain": 2})
        self.assertEqual(len(self.t.calls), n)

    def test_unknown_label_color_defaults(self) -> None:
        self.page("/repos/O/R/labels", [])
        self.t.on("POST", "/repos/O/R/labels", {"id": 9}, status=201)
        self.f.ensure_labels("O/R", ["other"])
        self.assertEqual(self.t.calls[-1].body["color"], "#cccccc")

    def test_ensure_labels_refreshes_cache_on_a_miss(self) -> None:
        self.page("/repos/O/R/labels", [{"id": 1, "name": "pwf/go"}])
        self.f.ensure_labels("O/R", ["pwf/go"])
        self.page("/repos/O/R/labels", [{"id": 1, "name": "pwf/go"}, {"id": 5, "name": "pwf/skip"}])
        self.assertEqual(self.f.ensure_labels("O/R", ["pwf/skip"]), {"pwf/skip": 5})
        self.assertEqual([c for c in self.t.calls if c.method == "POST"], [])

    def test_add_labels_posts_ids(self) -> None:
        self.page("/repos/O/R/labels", [{"id": 1, "name": "pwf/go"}, {"id": 4, "name": "pwf/skip"}])
        self.t.on("POST", "/repos/O/R/issues/7/labels", [], status=200)
        self.f.add_labels("O/R", 7, ["pwf/skip", "pwf/go"])
        self.assertEqual(self.t.calls[-1].body, {"labels": [4, 1]})

    def test_remove_label(self) -> None:
        self.page("/repos/O/R/labels", [{"id": 4, "name": "pwf/skip"}])
        self.t.on("DELETE", "/repos/O/R/issues/7/labels/4", None, status=204)
        self.f.remove_label("O/R", 7, "pwf/skip")
        self.assertEqual(self.t.count("DELETE", "/repos/O/R/issues/7/labels/4"), 1)

    def test_remove_label_404_ok_and_unknown_name_is_noop(self) -> None:
        self.page("/repos/O/R/labels", [{"id": 4, "name": "pwf/skip"}])
        self.t.on("DELETE", "/repos/O/R/issues/7/labels/4", {"message": "nf"}, status=404)
        self.f.remove_label("O/R", 7, "pwf/skip")
        self.f.remove_label("O/R", 7, "never-made")
        self.assertEqual([c for c in self.t.calls if c.method == "DELETE"][0].path, "/repos/O/R/issues/7/labels/4")
        self.assertEqual(len([c for c in self.t.calls if c.method == "DELETE"]), 1)

    def test_pr_by_branch_404_is_none(self) -> None:
        self.t.on("GET", "/repos/O/R/pulls/main/feat/x", {"message": "nf"}, status=404)
        self.assertIsNone(self.f.pr_by_branch("O/R", "main", "feat/x"))

    def test_pr_by_branch_keeps_slash_and_quotes_the_rest(self) -> None:
        self.t.on("GET", "/repos/O/R/pulls/main/feat/a%20b%23c", {"number": 3})
        self.assertEqual(self.f.pr_by_branch("O/R", "main", "feat/a b#c"), {"number": 3})

    def test_create_pr_and_state(self) -> None:
        self.t.on("POST", "/repos/O/R/pulls", {"number": 3}, status=201)
        self.t.on("PATCH", "/repos/O/R/pulls/3", {"number": 3, "state": "closed"})
        self.f.create_pr("O/R", "feat/x", "main", "T", "B")
        self.assertEqual(self.t.calls[0].body, {"head": "feat/x", "base": "main", "title": "T", "body": "B"})
        self.f.set_pr_state("O/R", 3, "closed")
        self.assertEqual(self.t.calls[1].body, {"state": "closed"})

    def test_create_pr_409_returns_the_open_pr(self) -> None:
        self.t.on("POST", "/repos/O/R/pulls", "exists", status=409)
        self.t.on("GET", "/repos/O/R/pulls/main/feat/x", {"number": 3, "state": "open"})
        self.assertEqual(self.f.create_pr("O/R", "feat/x", "main", "T", "B")["number"], 3)
        self.t.on("GET", "/repos/O/R/pulls/main/feat/x", {"number": 3, "state": "closed"})
        with self.assertRaises(ForgeError):
            self.f.create_pr("O/R", "feat/x", "main", "T", "B")

    def test_combined_status(self) -> None:
        self.t.on("GET", "/repos/O/R/commits/abc/status", {"state": "success", "statuses": []})
        self.assertEqual(self.f.combined_status("O/R", "abc")["state"], "success")


class DefaultTransportTest(unittest.TestCase):
    URL = "http://localhost:13000/api/v1/version"

    def test_http_error_returns_status_and_body(self) -> None:
        err = urllib.error.HTTPError(self.URL, 404, "nf", {}, io.BytesIO(b"nope"))
        with mock.patch.object(forge_mod._DIRECT, "open", side_effect=err):
            self.assertEqual(forge_mod._urllib_transport("GET", self.URL, {}, None, 5), (404, b"nope"))

    def test_url_error_becomes_forge_error_zero(self) -> None:
        with mock.patch.object(forge_mod._DIRECT, "open", side_effect=urllib.error.URLError("refused")):
            with self.assertRaises(ForgeError) as cm:
                forge_mod._urllib_transport("GET", self.URL, {}, None, 5)
        self.assertEqual((cm.exception.status, cm.exception.body), (0, "refused"))

    def test_os_error_becomes_forge_error_zero(self) -> None:
        with mock.patch.object(forge_mod._DIRECT, "open", side_effect=TimeoutError("timed out")):
            with self.assertRaises(ForgeError) as cm:
                forge_mod._urllib_transport("GET", self.URL, {}, None, 5)
        self.assertEqual(cm.exception.status, 0)

    def test_success_and_remote_hosts_use_the_default_opener(self) -> None:
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.status, resp.read.return_value = 200, b"{}"
        with mock.patch("urllib.request.urlopen", return_value=resp) as remote:
            self.assertEqual(forge_mod._urllib_transport("GET", "https://gitea.example/x", {}, None, 5), (200, b"{}"))
        remote.assert_called_once()
        with mock.patch.object(forge_mod._DIRECT, "open", return_value=resp) as direct:
            forge_mod._urllib_transport("GET", self.URL, {}, None, 5)
        direct.assert_called_once()


if __name__ == "__main__":
    unittest.main()
