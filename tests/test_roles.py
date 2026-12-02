"""Roles: the status panel's Roles box (ops.set_role / roles_view, POST /api/roles), roles read once when `pwf run`
starts (Loop.record_roles, a saved change shown as waiting for a restart), and doctor's warning for CLI templates that
start MCP servers."""
from __future__ import annotations

import json
import os
import stat
import unittest
from pathlib import Path
from unittest.mock import patch

from pwf import ops
from pwf.loop import Loop
from pwf.web import Panel

from . import test_web

CODEX = {"argv": ["codex", "exec", "--ignore-user-config", "-m", "{model}", "-c", "model_reasoning_effort={effort}", "-"],
         "models": ["gpt-6.2-sol"], "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"]}


def config(**extra):
    """A company configuration (legacy top-level keys) with two CLIs and a reviewer fallback."""
    cfg = {"gitea_url": "http://gitea.example", "secrets_file": "/s.json", "operator": "op",
           "clis": {"fake": {"argv": ["true"], "models": ["m1"]}, "codex": CODEX,
                    "ghost": {"argv": ["pwf-no-such-binary-xyz"]}},
           "roles": {"manager": [{"cli": "fake", "model": "m1", "effort": "high"}],
                     "implementer": [{"cli": "fake", "model": "m1", "effort": "high"}],
                     "reviewer": [{"cli": "fake", "model": "m1", "effort": "high"},
                                  {"cli": "codex", "model": "gpt-6.2-sol", "effort": "low"}]}}
    cfg.update(extra)
    return cfg


class SetRoleTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.path = self.tmp / "config.json"

    def write(self, cfg):
        self.path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
        os.chmod(self.path, 0o600)

    def read(self):
        return json.loads(self.path.read_text())

    def test_makes_the_choice_first_and_keeps_the_rest_of_the_file(self):
        self.write(config(tick_seconds=60, note="中文"))
        entry = ops.set_role(self.path, "company", "implementer", "codex", "gpt-6.2-sol", "xhigh")
        self.assertEqual(entry, {"cli": "codex", "model": "gpt-6.2-sol", "effort": "xhigh"})
        cfg = self.read()
        self.assertEqual(cfg["roles"]["implementer"], [entry])
        self.assertEqual((cfg["tick_seconds"], cfg["note"], cfg["roles"]["manager"]),
                         (60, "中文", [{"cli": "fake", "model": "m1", "effort": "high"}]))
        self.assertIn("中文", self.path.read_text())                       # written as UTF-8, not \u escapes
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)  # the file keeps its permissions
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["config.json"])  # no temporary file left

    def test_fallbacks_stay_but_not_a_second_entry_for_the_same_cli(self):
        self.write(config())
        ops.set_role(self.path, "company", "reviewer", "fake", "m2", "")
        self.assertEqual(self.read()["roles"]["reviewer"], [{"cli": "fake", "model": "m2", "effort": ""},
                                                            {"cli": "codex", "model": "gpt-6.2-sol", "effort": "low"}])
        ops.set_role(self.path, "company", "reviewer", "codex", "", "")
        self.assertEqual(self.read()["roles"]["reviewer"], [{"cli": "codex", "model": "", "effort": ""}])

    def test_a_profile_with_its_own_roles_is_written_there_and_the_shared_ones_stay(self):
        own = {"operator": "me", "secrets_file": "/p.json", "spec_repo": "me/spec",
               "roles": {"implementer": [{"cli": "fake", "model": "", "effort": ""}]}}
        self.write(config(profiles={"personal": own}))
        ops.set_role(self.path, "personal", "implementer", "codex", "gpt-6.2-sol", "high")
        cfg = self.read()
        self.assertEqual(cfg["profiles"]["personal"]["roles"]["implementer"][0]["cli"], "codex")
        self.assertEqual(cfg["roles"]["implementer"][0]["cli"], "fake")
        self.assertFalse(ops.roles_view(cfg, "personal")["shared"])
        self.assertTrue(ops.roles_view(cfg, "company")["shared"])

    def test_bad_input_is_refused_and_the_file_is_untouched(self):
        self.write(config())
        before = self.path.read_text()
        for args, message in [(("boss", "fake"), "unknown role"), (("manager", "nope"), "unknown cli"),
                              (("manager", "fake", "m1; rm -rf /"), "model"),
                              (("manager", "codex", "gpt-6.2-sol", "minimal"), "effort 'minimal' is not one of"),
                              (("manager", "fake", "m1", "Hi!"), "effort")]:
            with self.assertRaisesRegex(ValueError, message):
                ops.set_role(self.path, "company", *args)
        self.assertEqual(self.path.read_text(), before)

    def test_the_view_lists_each_cli_with_its_suggestions(self):
        view = ops.roles_view(config(), "company")
        self.assertEqual(list(view["roles"]), list(ops.ROLES))
        clis = {c["name"]: c for c in view["clis"]}
        self.assertTrue(clis["fake"]["installed"])
        self.assertFalse(clis["ghost"]["installed"])
        self.assertEqual(clis["fake"]["models"], ["m1"])                   # the list, plus models in use, once
        self.assertEqual(clis["codex"]["efforts"], CODEX["efforts"])

    def test_check_roles(self):
        ops.check_roles(config()["roles"], config()["clis"])
        with self.assertRaisesRegex(ValueError, "not in clis: gone"):
            ops.check_roles({"manager": [{"cli": "gone"}]}, config()["clis"])
        with self.assertRaisesRegex(ValueError, "must be a list"):
            ops.check_roles({"manager": {"cli": "fake"}}, config()["clis"])
        with self.assertRaisesRegex(ValueError, "argv"):
            ops.check_roles({}, {"x": {}})


class McpWarningTest(unittest.TestCase):
    def test_codex_and_claude_templates_need_their_flag(self):
        self.assertIn("--ignore-user-config", ops.mcp_warning({"argv": ["codex", "exec", "-m", "{model}", "-"]}))
        self.assertEqual(ops.mcp_warning(CODEX), "")
        self.assertIn("--strict-mcp-config", ops.mcp_warning({"argv": ["/usr/local/bin/claude", "-p"]}))
        self.assertEqual(ops.mcp_warning({"argv": ["claude", "-p", "--strict-mcp-config"]}), "")
        self.assertEqual(ops.mcp_warning({"argv": ["agy", "-p", "{prompt}"]}), "")

    def test_the_shipped_example_starts_no_mcp_servers(self):
        example = json.loads((Path(ops.HOME) / "config.example.json").read_text())
        self.assertEqual({n: ops.mcp_warning(s) for n, s in example["clis"].items()},
                         {n: "" for n in example["clis"]})


class PanelRolesTest(test_web.PanelCase):
    call = test_web.HttpTest.call                                          # the helper only, not HttpTest's tests

    def setUp(self):
        super().setUp()
        self.server = test_web.make_server(self.panel, 0)
        self.addCleanup(self.server.server_close)
        __import__("threading").Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.ctx.config_path.write_text(json.dumps(config(), indent=2) + "\n")

    def post(self, body, headers=None):
        status, raw = self.call("POST", "/api/roles", body, {"X-PWF-Control": "1"} if headers is None else headers)
        return status, json.loads(raw)

    def test_the_state_carries_the_roles(self):
        state = json.loads(self.call("GET", "/api/state")[1])
        self.assertEqual(state["roles"]["roles"]["reviewer"][1]["cli"], "codex")
        self.assertTrue(state["roles"]["shared"])

    def test_saving_a_role_rewrites_config_json(self):
        status, out = self.post({"role": "implementer", "cli": "codex", "model": "gpt-6.2-sol", "effort": "high"})
        self.assertEqual((status, out["entry"]["cli"]), (200, "codex"))
        cfg = json.loads(self.ctx.config_path.read_text())
        self.assertEqual(cfg["roles"]["implementer"], [{"cli": "codex", "model": "gpt-6.2-sol", "effort": "high"}])
        self.assertEqual(json.loads(self.call("GET", "/api/state")[1])["roles"]["roles"]["implementer"][0]["cli"], "codex")

    def test_refused_without_the_header_or_with_bad_input(self):
        before = self.ctx.config_path.read_text()
        self.assertEqual(self.post({"role": "manager", "cli": "codex"}, {})[0], 403)
        status, out = self.post({"role": "manager", "cli": "nope"})
        self.assertEqual((status, "unknown cli" in out["error"]), (400, True))
        self.assertEqual(self.call("POST", "/api/roles", None, {"X-PWF-Control": "1"})[0], 400)
        self.assertEqual(self.ctx.config_path.read_text(), before)

    def test_a_config_that_does_not_load_is_reported_not_raised(self):
        self.ctx.config_path.write_text("{not json")
        state = json.loads(self.call("GET", "/api/state")[1])
        self.assertIn("error", state["roles"])


class LoadingStatusTest(test_web.PanelCase):
    def test_the_root_says_loading_until_the_forge_part_arrives(self):
        with patch.object(Panel, "gitea", side_effect=OSError("slow")):
            state = self.panel.state()
        self.assertEqual(state["chain"]["status"], "loading")
        self.now[0] += 11                                                   # the retry after a failed read
        self.assertEqual(self.panel.state()["chain"]["status"], "running")


class RolesAtStartTest(test_web.PanelCase):
    """Roles are read when `pwf run` starts (record_roles); the panel shows a saved change as waiting for a restart."""

    def setUp(self):
        super().setUp()
        self.ctx.config_path.write_text(json.dumps(config(), indent=2) + "\n")
        self.ctx.cfg["roles"] = config()["roles"]
        self.loop = Loop(self.ctx, clock=lambda: self.now[0])
        self.logs = []
        self.loop.log = self.logs.append

    def test_the_loop_logs_and_records_the_roles_it_started_with(self):
        self.loop.record_roles()
        self.assertEqual(self.logs, ["roles: manager fake/m1/high, implementer fake/m1/high, reviewer fake/m1/high"])
        rec = json.loads((self.ctx.rundir / "roles.json").read_text())
        self.assertEqual((rec["pid"], rec["roles"]), (os.getpid(), config()["roles"]))

    def test_a_tick_does_not_pick_up_a_changed_config(self):
        cfg = config()
        cfg["roles"]["implementer"] = [{"cli": "codex", "model": "gpt-6.2-sol", "effort": "high"}]
        self.ctx.config_path.write_text(json.dumps(cfg))
        with patch.object(self.loop.ctx.forge, "version", side_effect=AttributeError("stop here")):
            with self.assertRaises(AttributeError):
                self.loop.tick()
        self.assertEqual(self.loop.sessions.roles["implementer"][0]["cli"], "fake")

    def test_the_panel_shows_a_saved_change_as_pending_while_the_old_run_is_alive(self):
        self.loop.record_roles()
        with patch("pwf.web.is_chain_locked", return_value=True):
            view = self.panel.roles()
            self.assertEqual((view["pending"], view["running"]["implementer"][0]["cli"]), (False, "fake"))
            ops.set_role(self.ctx.config_path, "company", "implementer", "codex", "gpt-6.2-sol", "high")
            self.assertTrue(self.panel.roles()["pending"])
        with patch("pwf.web.is_chain_locked", return_value=False):            # not running: nothing waits
            self.assertEqual((self.panel.roles()["running"], self.panel.roles()["pending"]), (None, False))

    def test_roles_summary(self):
        self.assertEqual(ops.roles_summary({"implementer": [{"cli": "codex", "model": "", "effort": "high"}]}),
                         "manager -, implementer codex/-/high, reviewer -")


if __name__ == "__main__":
    unittest.main()
