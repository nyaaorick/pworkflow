"""The status panel: the state JSON of a fake chain, the Gitea cache, the control endpoint and the loopback binding."""
from __future__ import annotations

import http.client
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from pwf import cli, markers, ops
from pwf.forge import ForgeError
from pwf.loop import Loop
from pwf.model import Plan, PlanPR
from pwf.sessions import is_chain_locked
from pwf.web import Panel, make_server, open_in_browser, running_panel
from pwf.work import Work

OP, REPO, ROOT = "op", "Calc/App", 100
SHA = {"P1": "a" * 40, "P2": "b" * 40}


def issue(n, title, labels=(), state="open"):
    return {"number": n, "title": title, "body": f"body {n}", "state": state, "updated_at": "2026-11-24T00:00:00Z",
            "labels": [{"name": x} for x in labels], "pull_request": None, "repository": {"full_name": REPO}}


def pull(n, sha, merged=False):
    return {"number": n, "title": f"PR {n}", "state": "closed" if merged else "open", "merged": merged, "mergeable": True,
            "head": {"sha": sha}, "base": {"ref": "main", "sha": "m" * 40}, "user": {"login": OP},
            "updated_at": "2026-11-24T00:00:00Z", "merged_at": "", "merge_commit_sha": ""}


class FakeForge:
    """Just enough of Gitea for chain.read_snapshot, plus the label calls the control endpoint makes."""

    def __init__(self):
        plan = Plan(parallel=2, prs=[
            PlanPR(id="P1", repo=REPO, issues=[101], branch="feat/one", title="一"),
            PlanPR(id="P2", repo=REPO, issues=[102], branch="feat/two", title="二", after=["P1"]),
            PlanPR(id="P3", repo=REPO, issues=[103], branch="feat/three", title="三", after=["P2"]),
            PlanPR(id="P4", repo=REPO, issues=[104], branch="feat/four", title="四", after=["P2", "P3"])])
        self.root_labels, self.reads, self.comment_reads, self.writes = ["pwf/chain", "pwf/go"], 0, 0, []
        self.children = [issue(101, "one", state="closed"), issue(102, "two"), issue(103, "three", ["pwf/attention"]),
                         issue(104, "four")]
        self.plan_comment = {"id": 1, "user": {"login": OP}, "body": markers.plan_comment(plan, "计划"),
                             "created_at": "2026-11-24T00:00:00Z"}
        self.prs = {"feat/one": pull(11, SHA["P1"], merged=True), "feat/two": pull(12, SHA["P2"])}

    def version(self): return "1.27.3"
    def default_branch(self, repo): return "main"
    def branch_head(self, repo, branch): return "m" * 40
    def issue(self, repo, n):
        self.reads += 1
        return issue(ROOT, "【AH】链根", self.root_labels)
    def comments(self, repo, n):
        self.comment_reads += 1
        return [self.plan_comment] if n == ROOT else []
    def dependencies(self, repo, n): return self.children
    def pr_by_branch(self, repo, base, branch): return self.prs.get(branch)
    def combined_status(self, repo, sha): return {"state": "success", "statuses": [{"updated_at": "2026-11-24T00:00:00Z"}]}

    def add_labels(self, repo, n, names):
        self.writes.append(("add", n, list(names)))
        self.root_labels += [x for x in names if x not in self.root_labels]

    def remove_label(self, repo, n, name):
        self.writes.append(("remove", n, name))
        self.root_labels = [x for x in self.root_labels if x != name]


class WorkSpy(Work):
    def __init__(self, *args):
        super().__init__(*args)
        self.fetches = []

    def fetch(self, repo):
        self.fetches.append(repo)


class PanelCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.forge, self.now = FakeForge(), [1_800_000_000.0]
        cfg = {"operator": OP, "clis": {"fake": {"argv": ["true"]}}, "roles": {"implementer": [{"cli": "fake"}]},
               "workspace": str(self.tmp)}
        self.work = WorkSpy(self.tmp / "work", "file:///none")
        self.ctx = ops.Ctx(cfg, self.tmp / "config.json", self.forge, self.work, f"{REPO}#{ROOT}", home=self.tmp)
        run = self.ctx.rundir
        (run / "sessions").mkdir()
        (run / "sessions" / "impl_P3-1.log").write_text("\x1b[32mgreen\x1b[0m start\n" + "".join(f"line {i}\n" for i in range(60)))
        started = self.now[0] - 120
        (run / "sessions.json").write_text(json.dumps({"running": {"impl:P3": {
            "key": "impl:P3", "role": "implementer", "pr": "P3", "attempt": 1, "cli": "fake", "model": "m", "pid": 1,
            "started": started, "timeout": 600.0, "log": str(run / "sessions" / "impl_P3-1.log"),
            "exitfile": str(run / "sessions" / "impl_P3-1.exit"), "cwd": "/", "kind": "new"}},
            "history": [{"key": "review:P2", "role": "reviewer", "pr": "P2", "attempt": 1, "cli": "fake", "kind": SHA["P2"],
                         "code": 0, "ended": self.now[0] - 30, "limit": False, "stopped": False}] * 20, "held": {}}))
        (run / "run.log").write_text("2026-11-25 12:00:00 pwf run Calc/App#100 (shadow)\n2026-11-25 12:01:00 action review P2\n")
        records = [{"kind": "publish_review", "shadow": True, "plan_id": "P1", "sha": SHA["P1"], "verdict": "PASS"},
                   {"kind": "publish_review", "shadow": True, "plan_id": "P2", "sha": "0" * 40, "verdict": "FAIL"},
                   {"kind": "publish_review", "shadow": True, "plan_id": "P2", "sha": SHA["P2"], "verdict": "CONDITIONAL"}]
        (run / "actions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records) + "not json\n")
        self.panel = Panel(self.ctx, clock=lambda: self.now[0])

    def prs(self, state):
        return {p["id"]: p for p in state["prs"]}


class StateTest(PanelCase):
    def test_state_of_a_fake_chain(self):
        state = json.loads(json.dumps(self.panel.state()))               # it must be JSON as it stands
        chain = state["chain"]
        self.assertEqual((chain["number"], chain["title"], chain["state"]), (ROOT, "【AH】链根", "open"))
        self.assertEqual(chain["labels"], ["pwf/chain", "pwf/go"])
        self.assertEqual((chain["paused"], chain["shadow"], chain["status"]), (False, True, "running"))
        self.assertEqual(state["plan"], {"v": 1, "parallel": 2, "basis": "stale"})
        prs = self.prs(state)
        self.assertEqual(list(prs), ["P1", "P2", "P3", "P4"])
        self.assertEqual((prs["P4"]["after"], prs["P2"]["issues"], prs["P2"]["branch"]), (["P2", "P3"], [102], "feat/two"))
        self.assertEqual((prs["P1"]["pr"]["number"], prs["P1"]["pr"]["merged"], prs["P1"]["phase"]), (11, True, "merged"))
        self.assertEqual((prs["P2"]["pr"]["state"], prs["P2"]["pr"]["ci"], prs["P2"]["pr"]["mergeable"]), ("open", "success", True))
        self.assertEqual((prs["P2"]["verdict"]["verdict"], prs["P2"]["verdict"]["current"]), ("CONDITIONAL", True))
        self.assertEqual(prs["P2"]["phase"], "in review decision")
        self.assertEqual((prs["P3"]["pr"], prs["P3"]["phase"]), (None, "implementing"))
        self.assertEqual((prs["P4"]["verdict"], prs["P4"]["phase"]), (None, "waiting"))
        self.assertEqual([a["number"] for a in state["attention"]], [103])
        self.assertIsInstance(state["actions"], list)

    def test_running_ended_and_log(self):
        state = self.panel.state()
        (live,) = state["running"]
        self.assertEqual((live["key"], live["cli"], live["model"], live["kind"], live["elapsed"]), ("impl:P3", "fake", "m", "new", 120))
        self.assertEqual(len(live["tail"]), 30)
        self.assertEqual(live["tail"][-1], "line 59")
        self.assertNotIn("\x1b", "".join(live["tail"]))
        self.assertEqual(len(state["ended"]), 15)
        self.assertEqual((state["ended"][0]["key"], state["ended"][0]["ago"]), ("review:P2", 30))
        self.assertEqual(state["log"][-1], "2026-11-25 12:01:00 action review P2")

    def test_review_phases_follow_the_head(self):
        self.forge.prs["feat/two"] = pull(12, "c" * 40)                  # a new head: the old verdict no longer counts
        state = self.panel.state()
        self.assertEqual((self.prs(state)["P2"]["verdict"]["current"], self.prs(state)["P2"]["phase"]), (False, "waiting"))

    def test_gitea_part_is_cached_for_30_seconds(self):
        self.panel.state()
        reads, comment_reads = self.forge.reads, self.forge.comment_reads
        self.now[0] += 29
        state = self.panel.state()
        self.assertEqual(self.forge.reads, reads)
        self.assertEqual(state["running"][0]["elapsed"], 149)            # local files are read on every request
        self.now[0] += 2
        self.panel.state()
        self.assertGreater(self.forge.reads, reads)
        self.assertEqual(self.forge.comment_reads, comment_reads)        # preview reuses Loop.cache when unchanged

    def test_a_failed_read_keeps_the_stale_copy_and_says_why(self):
        self.panel.state()
        self.now[0] += 60
        self.forge.issue = lambda repo, n: (_ for _ in ()).throw(ForgeError(0, "down"))
        state = self.panel.state()
        self.assertEqual(len(state["prs"]), 4)
        self.assertIn("down", state["gitea"]["error"])

    def test_the_view_never_fetches_and_never_writes_the_run_dir(self):
        self.work.worktree_path(REPO, "feat/two").mkdir(parents=True)    # a worktree makes the loop fetch
        before = sorted(p.name for p in self.ctx.rundir.iterdir())
        self.panel.state()
        self.assertEqual((self.work.fetches, sorted(p.name for p in self.ctx.rundir.iterdir())), ([], before))


class HttpTest(PanelCase):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.panel, 0)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=20)
        conn.putrequest(method, path, skip_host=host is not None)
        for key, value in {**({"Host": host} if host else {}), **(headers or {})}.items():
            conn.putheader(key, value)
        data = json.dumps(body).encode() if body is not None else b""
        conn.putheader("Content-Length", str(len(data)))
        conn.endheaders(data)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, raw

    def control(self, action, headers):
        return self.call("POST", "/api/control", {"action": action}, headers)

    def test_binds_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_serves_the_page_and_the_state(self):
        status, raw = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js", raw)
        self.assertNotIn(b'id="prof"', raw)
        self.assertNotIn(b"/api/profile", raw)
        status, raw = self.call("GET", "/api/state")
        self.assertEqual((status, [p["id"] for p in json.loads(raw)["prs"]]), (200, ["P1", "P2", "P3", "P4"]))
        self.assertEqual(self.call("GET", "/nope")[0], 404)

    def test_a_foreign_host_name_is_refused(self):
        self.assertEqual(self.call("GET", "/api/state", host="evil.example:8765")[0], 403)
        self.assertEqual(self.call("POST", "/api/control", {"action": "pause"}, {"X-PWF-Control": "1"}, host="evil.example")[0], 403)
        self.assertEqual(self.forge.writes, [])

    def test_control_is_refused_without_the_header(self):
        self.assertEqual(self.control("pause", {})[0], 403)
        self.assertEqual(self.control("pause", {"X-PWF-Control": "0"})[0], 403)
        self.assertEqual((self.forge.writes, self.forge.root_labels), ([], ["pwf/chain", "pwf/go"]))

    def test_pause_and_resume_toggle_the_label(self):
        header = {"X-PWF-Control": "1"}
        self.assertEqual(self.call("GET", "/api/state")[0], 200)         # the cache is warm and says "running"
        self.assertEqual(self.control("pause", header)[0], 200)
        self.assertIn("pwf/pause", self.forge.root_labels)
        state = json.loads(self.call("GET", "/api/state")[1])
        self.assertEqual((state["chain"]["paused"], state["chain"]["status"]), (True, "paused"))
        self.assertEqual(self.control("resume", header)[0], 200)
        self.assertNotIn("pwf/pause", self.forge.root_labels)
        self.assertEqual(json.loads(self.call("GET", "/api/state")[1])["chain"]["paused"], False)
        self.assertEqual(self.forge.writes, [("add", ROOT, ["pwf/pause"]), ("remove", ROOT, "pwf/pause")])

    def test_bad_control_requests(self):
        header = {"X-PWF-Control": "1"}
        self.assertEqual(self.control("explode", header)[0], 400)
        self.assertEqual(self.call("POST", "/api/control", None, header)[0], 400)
        self.assertEqual(self.call("POST", "/api/state", {}, header)[0], 404)
        self.assertEqual(self.forge.writes, [])


class StartupTest(PanelCase):
    def run_cli(self, platform, *args):
        self.ctx.cfg["tick_seconds"] = 0

        def finish(loop):
            loop.done = True

        with patch.object(cli.ops, "load", return_value=self.ctx), patch.object(cli.sys, "platform", platform), \
                patch.object(Loop, "tick", new=finish), patch("pwf.loop.shutil.which", return_value=None):
            return cli.main(list(args))

    def test_mac_run_opens_its_chain_panel_and_closes_it_on_exit(self):
        def read_panel(url):
            self.assertTrue(is_chain_locked(self.ctx.rundir))
            address = urlsplit(url)
            self.assertEqual(address.hostname, "127.0.0.1")
            conn = http.client.HTTPConnection(address.hostname, address.port, timeout=5)
            try:
                conn.request("GET", "/api/state")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)["chain"]["ref"], self.ctx.chain)
            finally:
                conn.close()

        with patch("pwf.web.open_in_browser", side_effect=read_panel) as opener:
            self.assertEqual(self.run_cli("darwin", "run", self.ctx.chain), 0)
        opener.assert_called_once()
        address = urlsplit(opener.call_args.args[0])
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection((address.hostname, address.port), timeout=1)

    def test_headless_runs_skip_the_panel(self):
        with patch("pwf.web.running_panel") as panel:
            for platform, options in [("darwin", ["--no-ui"]), ("darwin", ["--once"]), ("linux", [])]:
                with self.subTest(platform=platform, options=options):
                    self.assertEqual(self.run_cli(platform, "run", self.ctx.chain, *options), 0)
        panel.assert_not_called()

    def test_standalone_mac_panel_opens_unless_disabled(self):
        with patch("pwf.web.serve") as serve:
            self.assertEqual(self.run_cli("darwin", "web", self.ctx.chain, "--port", "7777"), 0)
            serve.assert_called_once_with(self.ctx, 7777, open_ui=True)
            serve.reset_mock()
            self.assertEqual(self.run_cli("darwin", "web", self.ctx.chain, "--no-open"), 0)
            serve.assert_called_once_with(self.ctx, 8765, open_ui=False)

    def test_automatic_ports_allow_parallel_panels(self):
        with running_panel(self.ctx, port=0) as (first, _), running_panel(self.ctx, port=0) as (second, _):
            self.assertNotEqual(urlsplit(first).port, urlsplit(second).port)

    def test_open_uses_macos_default_browser(self):
        url = "http://127.0.0.1:7777/"
        with patch("pwf.web.subprocess.run") as run:
            open_in_browser(url)
        run.assert_called_once_with(["/usr/bin/open", url], check=True, timeout=5)


if __name__ == "__main__":
    unittest.main()
