"""Sessions: detached CLI sessions driven by fake CLIs (tiny shell scripts); no network, no real AI."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path

from pwf.sessions import Locked, Sessions, chain_lock

# A fake CLI: reads the prompt on stdin, reports what it saw, then behaves as the FAKE_* environment says.
FAKE_CLI = r"""#!/bin/sh
prompt=$(cat)
echo "args:$*"
echo "prompt:$prompt"
echo "session:$PWF_SESSION"
echo "cwd:$(pwd)"
[ -n "$FAKE_SAY" ] && echo "$FAKE_SAY"
[ -n "$FAKE_IGNORE_TERM" ] && trap '' TERM
[ -n "$FAKE_READY" ] && : > "$FAKE_READY"
if [ -n "$FAKE_WAIT_FILE" ]; then
  while [ ! -e "$FAKE_WAIT_FILE" ]; do sleep 0.02; done
fi
[ -n "$FAKE_HANG" ] && { sleep 60; sleep 60; }
[ -n "$FAKE_KILL_PARENT" ] && { kill -9 $PPID; exit 0; }
[ -n "$FAKE_ORPHAN" ] && { sleep 60 & }
exit ${FAKE_EXIT:-0}
"""

# macOS scans a freshly written executable on its first run (0.5-1.7 s), so the fake CLI is written once per module.
_BIN: Path


def setUpModule() -> None:
    global _BIN
    _BIN = Path(tempfile.mkdtemp()).resolve()
    fake = write_script(_BIN, "fakecli", FAKE_CLI)
    subprocess.run([str(fake)], input="", capture_output=True, text=True)      # pay the first-run scan here
    # Popen objects of a first Sessions are reaped by a second one in the restart tests; that is expected there.
    warnings.simplefilter("ignore", ResourceWarning)


def tearDownModule() -> None:
    shutil.rmtree(_BIN, ignore_errors=True)


def write_script(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body)
    path.chmod(0o755)
    return path


def kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, 9)
    except (ProcessLookupError, PermissionError):
        pass


def group_gone(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return True
    return False


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cwd = self.tmp / "cwd"
        self.cwd.mkdir()
        self.run_dir = self.tmp / "run"
        self.now = [1000.0]
        fake = str(_BIN / "fakecli")
        self.clis = {
            "fake": {"argv": [fake, "--model", "{model}", "-c", "effort={effort}"], "limit": "(?i)usage limit"},
            "other": {"argv": [fake, "--other", "{model}"], "limit": ""},
            "ghost": {"argv": ["pwf-test-no-such-binary-xyz", "{model}"], "limit": ""},
        }
        self.roles = {
            "implementer": [{"cli": "fake", "model": "m1", "effort": "high"},
                            {"cli": "other", "model": "m2", "effort": "low"}],
            "manager": [{"cli": "fake", "model": "mm", "effort": "high"}],
            "reviewer": [{"cli": "ghost", "model": "g", "effort": "high"},
                         {"cli": "mystery", "model": "x", "effort": "high"}],
        }

    def make(self, **kw) -> Sessions:
        sessions = Sessions(self.run_dir, self.clis, self.roles, clock=lambda: self.now[0], **kw)
        self.addCleanup(sessions.stop_all)
        return sessions

    def state(self) -> dict:
        return json.loads((self.run_dir / "sessions.json").read_text())

    def spawn(self, sessions: Sessions, key: str = "impl:P1", env=None, **kw):
        defaults = dict(role="implementer", pr="P1", attempt=1, cwd=str(self.cwd), prompt="hello prompt", timeout=60)
        defaults.update(kw)
        return sessions.spawn(key, env=env, **defaults)

    def poll_until(self, sessions: Sessions, count: int = 1, limit: float = 3.0) -> list:
        done: list = []
        end = time.monotonic() + limit
        while len(done) < count and time.monotonic() < end:
            done += sessions.poll()
            if len(done) < count:
                time.sleep(0.01)
        return done

    def spawn_ready(self, sessions: Sessions, key: str = "impl:P1", env=None, **kw):
        """Spawn a fake CLI that touches a file once it runs, and wait for that file (no fixed sleeps)."""
        ready = self.tmp / f"ready-{key.replace(':', '_')}"
        sess = self.spawn(sessions, key, env={**(env or {}), "FAKE_READY": str(ready)}, **kw)
        end = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertTrue(ready.exists(), "the fake CLI never started")
        return sess

    def inject(self, **state) -> None:
        base = {"running": {}, "history": [], "held": {}}
        base.update(state)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "sessions.json").write_text(json.dumps(base))


class ArgvTests(Base):
    def test_fills_model_and_effort_also_inside_a_token(self) -> None:
        s = self.make()
        s.clis["codex"] = {"argv": ["codex", "exec", "-m", "{model}", "-c", "model_reasoning_effort={effort}", "-"]}
        self.assertEqual(s.argv("codex", "gpt", "high"),
                         ["codex", "exec", "-m", "gpt", "-c", "model_reasoning_effort=high", "-"])

    def test_empty_pure_placeholder_drops_its_flag(self) -> None:
        s = self.make()
        s.clis["c"] = {"argv": ["c", "-p", "--model", "{model}", "--effort", "{effort}"]}
        self.assertEqual(s.argv("c", "", "high"), ["c", "-p", "--effort", "high"])
        self.assertEqual(s.argv("c", "m", ""), ["c", "-p", "--model", "m"])
        self.assertEqual(s.argv("c", "", ""), ["c", "-p"])

    def test_empty_value_inside_a_token_drops_the_token_and_its_flag(self) -> None:
        s = self.make()
        s.clis["codex"] = {"argv": ["codex", "-m", "{model}", "-c", "model_reasoning_effort={effort}", "-"]}
        self.assertEqual(s.argv("codex", "gpt", ""), ["codex", "-m", "gpt", "-"])

    def test_empty_value_in_a_flag_token_keeps_the_previous_flag(self) -> None:
        s = self.make()
        s.clis["c"] = {"argv": ["c", "-p", "--model={model}"]}
        self.assertEqual(s.argv("c", "", "x"), ["c", "-p"])
        self.assertEqual(s.argv("c", "m", "x"), ["c", "-p", "--model=m"])


class PickTests(Base):
    def test_first_usable_entry_in_role_order(self) -> None:
        self.assertEqual(self.make().pick("implementer"), {"cli": "fake", "model": "m1", "effort": "high"})

    def test_preferred_cli_goes_first_and_takes_the_given_model(self) -> None:
        s = self.make()
        self.assertEqual(s.pick("implementer", cli="other"), {"cli": "other", "model": "m2", "effort": "low"})
        self.assertEqual(s.pick("implementer", cli="other", model="zz"),
                         {"cli": "other", "model": "zz", "effort": "low"})

    def test_preferred_cli_outside_the_role_is_allowed_when_known(self) -> None:
        got = self.make().pick("manager", cli="other", model="q")
        self.assertEqual(got, {"cli": "other", "model": "q", "effort": ""})

    def test_unknown_preferred_cli_falls_back_to_the_role(self) -> None:
        self.assertEqual(self.make().pick("implementer", cli="nope")["cli"], "fake")

    def test_held_cli_is_skipped_until_the_hold_expires(self) -> None:
        s = self.make()
        self.inject(held={"fake": self.now[0] + 100})
        self.assertEqual(s.pick("implementer")["cli"], "other")
        self.now[0] += 101
        self.assertEqual(s.pick("implementer")["cli"], "fake")

    def test_missing_binary_and_unknown_cli_are_skipped(self) -> None:
        self.assertIsNone(self.make().pick("reviewer"))    # ghost has no binary, mystery is not configured
        self.assertIsNone(self.make().pick("no-such-role"))

    def test_custom_which(self) -> None:
        s = self.make(which=lambda name: None)
        self.assertIsNone(s.pick("implementer"))


class SpawnPollTests(Base):
    def test_spawn_records_the_session_and_delivers_the_prompt(self) -> None:
        s = self.make()
        sess = self.spawn(s, env={"FAKE_SAY": "hello-env"}, kind="new")
        self.assertEqual((sess.key, sess.role, sess.pr, sess.attempt, sess.cli, sess.model, sess.kind),
                         ("impl:P1", "implementer", "P1", 1, "fake", "m1", "new"))
        self.assertEqual((sess.started, sess.timeout, sess.cwd), (1000.0, 60, str(self.cwd)))
        self.assertGreater(sess.pid, 0)
        self.assertEqual(Path(sess.log).parent, self.run_dir / "sessions")
        self.assertEqual(Path(sess.log).name, "impl_P1-1000.log")
        self.assertEqual(Path(sess.exitfile).name, "impl_P1-1000.exit")
        prompt = Path(sess.log).with_suffix(".prompt")
        self.assertEqual(prompt.read_text(), "hello prompt")
        self.assertEqual(list(s.running()), ["impl:P1"])
        self.assertEqual(s.running()["impl:P1"], sess)
        done = self.poll_until(s)
        self.assertEqual(len(done), 1)
        got, code, tail = done[0]
        self.assertEqual((got.key, code), ("impl:P1", 0))
        self.assertIn("args:--model m1 -c effort=high", tail)
        self.assertIn("prompt:hello prompt", tail)
        self.assertIn("session:impl:P1", tail)
        self.assertIn(f"cwd:{self.cwd}", tail)
        self.assertIn("hello-env", tail)

    def test_long_prompt_is_passed_as_a_file(self) -> None:
        """Linux refuses one argument over 128 KiB: a longer prompt is named by its file, so the session still starts."""
        s = self.make()
        s.clis["inline"] = {"argv": [str(_BIN / "fakecli"), "--model", "{model}", "-p", "{prompt}"]}
        text = "経験" * 25_000                                     # 150,000 bytes, 50,000 characters
        sess = self.spawn(s, cli="inline", prompt=text)
        _, code, _ = self.poll_until(s)[0]
        self.assertEqual(code, 0)
        prompt = Path(sess.log).with_suffix(".prompt")
        self.assertEqual(prompt.read_text(encoding="utf-8"), text)
        args = Path(sess.log).read_text(encoding="utf-8").split("\nprompt:", 1)[0]
        self.assertIn(str(prompt.resolve()), args)
        self.assertNotIn("経験", args)

    def test_prompt_token_passes_the_prompt_as_an_argument(self) -> None:
        s = self.make()
        s.clis["inline"] = {"argv": [str(_BIN / "fakecli"), "--model", "{model}", "-p", "{prompt}"]}
        sess = self.spawn(s, cli="inline", prompt="say 'hi' $HOME `x`")
        self.assertEqual(sess.cli, "inline")
        _, code, tail = self.poll_until(s)[0]
        self.assertEqual(code, 0)
        self.assertIn("args:-p say 'hi' $HOME `x`\n", tail)          # verbatim: no shell expansion

    def test_state_file_shape_and_atomic_writes(self) -> None:
        s = self.make()
        self.assertEqual(self.state(), {"running": {}, "history": [], "held": {}})
        self.spawn(s)
        state = self.state()
        self.assertEqual(set(state), {"running", "history", "held"})
        self.assertEqual(state["running"]["impl:P1"]["role"], "implementer")
        self.poll_until(s)
        self.assertEqual([p.name for p in self.run_dir.iterdir() if p.name.endswith(".tmp")], [])

    def test_exit_zero_and_history_entry(self) -> None:
        s = self.make()
        self.spawn(s, kind="new")
        self.now[0] = 1005.0
        (sess, code, tail), = self.poll_until(s)
        self.assertEqual(code, 0)
        self.assertEqual(s.running(), {})
        entry, = self.state()["history"]
        self.assertEqual(entry, {"key": "impl:P1", "role": "implementer", "pr": "P1", "attempt": 1, "cli": "fake",
                                 "kind": "new", "code": 0, "ended": 1005.0, "limit": False, "stopped": False})
        self.assertEqual(s.failures("implementer", "P1", 1), 0)

    def test_exit_three_counts_as_a_failure(self) -> None:
        s = self.make()
        self.spawn(s, env={"FAKE_EXIT": "3"})
        (_, code, _), = self.poll_until(s)
        self.assertEqual(code, 3)
        self.assertEqual(s.failures("implementer", "P1", 1), 1)
        self.assertEqual(s.failures("implementer", "P1", 2), 0)

    def test_duplicate_key_raises_and_nothing_pickable_returns_none(self) -> None:
        s = self.make()
        self.spawn(s, env={"FAKE_WAIT_FILE": str(self.tmp / "go")})
        with self.assertRaises(ValueError):
            self.spawn(s)
        self.assertIsNone(self.spawn(s, "rev:P1", role="reviewer"))
        self.assertEqual(list(s.running()), ["impl:P1"])

    def test_not_finished_stays_running(self) -> None:
        s = self.make()
        go = self.tmp / "go"
        self.spawn(s, env={"FAKE_WAIT_FILE": str(go)})
        self.assertEqual(s.poll(), [])
        self.assertEqual(list(s.running()), ["impl:P1"])
        go.write_text("x")
        (_, code, _), = self.poll_until(s)
        self.assertEqual(code, 0)

    def test_death_without_exit_file_is_minus_one(self) -> None:
        s = self.make()
        self.spawn(s, env={"FAKE_KILL_PARENT": "1"})
        (_, code, _), = self.poll_until(s)
        self.assertEqual(code, -1)
        self.assertEqual(s.failures("implementer", "P1", 1), 1)

    def test_timeout_kills_the_whole_group_and_gives_124(self) -> None:
        s = self.make()
        sess = self.spawn_ready(s, env={"FAKE_HANG": "1"}, timeout=30)
        self.assertEqual(s.poll(), [])
        self.now[0] = 1000.0 + 31
        (_, code, _), = s.poll()
        self.assertEqual(code, 124)
        self.assertTrue(group_gone(sess.pid))
        self.assertEqual(s.failures("implementer", "P1", 1), 1)
        self.assertEqual(s.running(), {})

    def test_processes_left_behind_by_a_finished_session_are_killed(self) -> None:
        s = self.make()
        sess = self.spawn(s, env={"FAKE_ORPHAN": "1"})
        (_, code, _), = self.poll_until(s)
        self.assertEqual(code, 0)
        self.assertTrue(group_gone(sess.pid))

    def test_log_tail_is_the_last_4000_characters(self) -> None:
        s = self.make()
        self.spawn(s, env={"FAKE_SAY": "a" * 6000 + "END"})
        (_, _, tail), = self.poll_until(s)
        self.assertEqual(len(tail), 4000)
        self.assertTrue(tail.rstrip().endswith("END"))

    def test_usage_limit_holds_the_cli_and_is_not_a_failure(self) -> None:
        s = self.make()
        self.spawn(s, env={"FAKE_SAY": "Error: Usage Limit reached", "FAKE_EXIT": "1"}, timeout=99999)
        self.now[0] = 2000.0
        self.poll_until(s)
        entry, = self.state()["history"]
        self.assertTrue(entry["limit"])
        self.assertEqual(s.held(), {"fake": 2000.0 + 1800})
        self.assertEqual(s.failures("implementer", "P1", 1), 0)
        self.assertEqual(s.pick("implementer")["cli"], "other")
        self.now[0] = 2000.0 + 1801
        self.assertEqual(s.held(), {})
        self.assertEqual(s.pick("implementer")["cli"], "fake")

    def test_limit_text_with_exit_zero_does_not_hold(self) -> None:
        s = self.make()
        self.spawn(s, env={"FAKE_SAY": "usage limit mentioned in passing"})
        self.poll_until(s)
        self.assertEqual(s.held(), {})
        self.assertFalse(self.state()["history"][0]["limit"])

    def test_history_keeps_the_last_300(self) -> None:
        entries = [{"key": f"k{i}", "role": "implementer", "pr": "P9", "attempt": 1, "cli": "fake", "kind": "",
                    "code": 0, "ended": 1.0, "limit": False, "stopped": False} for i in range(300)]
        self.inject(history=entries)
        s = self.make()
        self.spawn(s)
        self.poll_until(s)
        history = self.state()["history"]
        self.assertEqual(len(history), 300)
        self.assertEqual(history[0]["key"], "k1")
        self.assertEqual(history[-1]["key"], "impl:P1")


class StopTests(Base):
    def test_stop_kills_the_group_and_is_not_a_failure(self) -> None:
        s = self.make()
        sess = self.spawn_ready(s, env={"FAKE_HANG": "1"})
        s.stop("impl:P1")
        self.assertTrue(group_gone(sess.pid))
        self.assertEqual(s.running(), {})
        entry, = self.state()["history"]
        self.assertEqual((entry["code"], entry["stopped"], entry["limit"]), (-15, True, False))
        self.assertEqual(s.failures("implementer", "P1", 1), 0)

    def test_stop_of_a_missing_key_or_dead_process_is_fine(self) -> None:
        s = self.make()
        s.stop("nope")
        self.spawn(s, env={"FAKE_KILL_PARENT": "1"})
        self.poll_until(s)                      # finished and recorded
        sess = self.spawn(s)                    # quick exit
        while not Path(sess.exitfile).exists():
            time.sleep(0.01)                    # the process is done but not yet polled
        s.stop("impl:P1")
        self.assertEqual(s.running(), {})
        self.assertTrue(self.state()["history"][-1]["stopped"])

    def test_stop_escalates_to_sigkill_when_term_is_ignored(self) -> None:
        s = self.make()
        s.term_grace = 0.3
        sess = self.spawn_ready(s, env={"FAKE_HANG": "1", "FAKE_IGNORE_TERM": "1"})
        started = time.monotonic()
        s.stop("impl:P1")
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertTrue(group_gone(sess.pid))

    def test_stop_all(self) -> None:
        s = self.make()
        a = self.spawn_ready(s, "impl:P1", env={"FAKE_HANG": "1"})
        b = self.spawn_ready(s, "impl:P2", pr="P2", env={"FAKE_HANG": "1"})
        s.stop_all()
        self.assertEqual(s.running(), {})
        self.assertTrue(group_gone(a.pid) and group_gone(b.pid))
        self.assertEqual(len(self.state()["history"]), 2)


class CountTests(Base):
    @staticmethod
    def entry(**kw) -> dict:
        base = {"key": "k", "role": "implementer", "pr": "P1", "attempt": 1, "cli": "fake", "kind": "", "code": 1,
                "ended": 1.0, "limit": False, "stopped": False}
        base.update(kw)
        return base

    def test_failures_filter(self) -> None:
        self.inject(history=[
            self.entry(), self.entry(code=124), self.entry(code=0), self.entry(limit=True),
            self.entry(stopped=True, code=-15), self.entry(pr="P2"), self.entry(attempt=2),
            self.entry(role="reviewer"),
        ])
        s = self.make()
        self.assertEqual(s.failures("implementer", "P1", 1), 2)
        self.assertEqual(s.failures("implementer", "P2", 1), 1)
        self.assertEqual(s.failures("implementer", "P1", 2), 1)
        self.assertEqual(s.failures("reviewer", "P1", 1), 1)
        self.assertEqual(s.failures("reviewer", "P9", 1), 0)

    def test_manager_failures_split_the_events(self) -> None:
        m = dict(role="manager", pr="", attempt=0)
        self.inject(history=[
            self.entry(kind="start,insertion:12", **m),
            self.entry(kind="insertion:12", **m),
            self.entry(kind="start", code=0, **m),
            self.entry(kind="start", limit=True, **m),
            self.entry(kind="start", stopped=True, **m),
            self.entry(kind="", **m),
            self.entry(kind="retro:P1"),                       # not a manager entry
        ])
        self.assertEqual(self.make().manager_failures(), {"start": 1, "insertion:12": 2})


class RestartTests(Base):
    def test_new_object_tracks_and_finishes_a_running_session(self) -> None:
        go = self.tmp / "go"
        first = self.make()
        self.spawn(first, env={"FAKE_WAIT_FILE": str(go)}, kind="new")
        second = self.make()
        self.assertEqual(list(second.running()), ["impl:P1"])
        self.assertEqual(second.running()["impl:P1"].kind, "new")
        self.assertEqual(second.poll(), [])
        go.write_text("x")
        (sess, code, _), = self.poll_until(second)
        self.assertEqual((sess.key, code), ("impl:P1", 0))
        self.assertEqual(first.running(), {})

    def test_new_object_detects_a_dead_session_without_exit_file(self) -> None:
        first = self.make()
        sess = self.spawn(first, env={"FAKE_WAIT_FILE": str(self.tmp / "never")})
        self.addCleanup(kill_group, sess.pid)          # the fake CLI outlives its killed wrapper
        second = self.make()
        os.kill(sess.pid, 9)
        (_, code, _), = self.poll_until(second)
        self.assertEqual(code, -1)

    def test_new_object_can_stop_a_tracked_session(self) -> None:
        first = self.make()
        sess = self.spawn_ready(first, env={"FAKE_HANG": "1"})
        second = self.make()
        second.stop("impl:P1")
        self.assertTrue(group_gone(sess.pid))
        self.assertEqual(second.running(), {})

    def test_a_pid_that_is_not_ours_is_never_signalled(self) -> None:
        # a process nobody started through Sessions (as after a reboot recycled the pid)
        out = subprocess.run(["/bin/sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True)
        stranger = int(out.stdout.strip())

        def reap_stranger() -> None:
            try:
                os.kill(stranger, 9)
            except ProcessLookupError:
                pass

        self.addCleanup(reap_stranger)
        self.inject(running={"impl:P1": {
            "key": "impl:P1", "role": "implementer", "pr": "P1", "attempt": 1, "cli": "fake", "model": "m1",
            "pid": stranger, "started": 0.0, "timeout": 1.0, "log": str(self.tmp / "x.log"),
            "exitfile": str(self.tmp / "x.exit"), "cwd": str(self.cwd), "kind": ""}})
        s = self.make()
        (_, code, _), = s.poll()
        self.assertEqual(code, -1)
        os.kill(stranger, 0)                        # still alive


class AcrossProcessesTests(Base):
    """The spawning process exits; the session lives on and a later process tracks it by pid and exit file."""

    def spawn_in_another_process(self, env: dict, timeout: float = 600) -> None:
        code = ("import json,sys\nfrom pathlib import Path\nfrom pwf.sessions import Sessions\n"
                "cfg=json.loads(sys.argv[1])\n"
                "s=Sessions(Path(cfg['run']),cfg['clis'],cfg['roles'])\n"
                "s.spawn('impl:P1','implementer','P1',1,cfg['cwd'],'p',cfg['timeout'],env=cfg['env'])\n")
        cfg = json.dumps({"run": str(self.run_dir), "clis": self.clis, "roles": self.roles, "cwd": str(self.cwd),
                          "env": env, "timeout": timeout})
        root = Path(__file__).resolve().parent.parent
        subprocess.run([sys.executable, "-c", code, cfg], cwd=str(root), check=True, timeout=30)

    def test_session_outlives_its_parent_and_is_finished_by_the_next_process(self) -> None:
        go = self.tmp / "go"
        ready = self.tmp / "ready"
        self.spawn_in_another_process({"FAKE_WAIT_FILE": str(go), "FAKE_READY": str(ready)})
        s = self.make()
        self.addCleanup(kill_group, s.running()["impl:P1"].pid)
        self.assertEqual(list(s.running()), ["impl:P1"])
        end = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(s.poll(), [])                      # alive: found by pid, recognised as ours
        go.write_text("x")
        (sess, code, tail), = self.poll_until(s)
        self.assertEqual((sess.key, code), ("impl:P1", 0))
        self.assertIn("prompt:p", tail)

    def test_session_of_another_process_is_stopped_by_timeout(self) -> None:
        ready = self.tmp / "ready"
        self.spawn_in_another_process({"FAKE_HANG": "1", "FAKE_READY": str(ready)}, timeout=30)
        s = self.make()
        pid = s.running()["impl:P1"].pid
        self.addCleanup(kill_group, pid)
        end = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < end:
            time.sleep(0.01)
        self.now[0] = s.running()["impl:P1"].started       # the other process used the real clock
        self.assertEqual(s.poll(), [])
        self.now[0] += 31
        (_, code, _), = s.poll()
        self.assertEqual(code, 124)
        self.assertTrue(group_gone(pid))


class ChainLockTests(Base):
    def test_second_holder_is_refused_and_released_on_exit(self) -> None:
        with chain_lock(self.run_dir):
            self.assertTrue((self.run_dir / "lock").exists())
            with self.assertRaises(Locked):
                with chain_lock(self.run_dir):
                    pass
        with chain_lock(self.run_dir):
            pass

    def test_locked_is_a_runtime_error(self) -> None:
        self.assertTrue(issubclass(Locked, RuntimeError))

    def test_another_process_holding_the_lock(self) -> None:
        code = ("import fcntl,os,sys;fd=os.open(sys.argv[1],os.O_RDWR|os.O_CREAT);"
                "fcntl.flock(fd,fcntl.LOCK_EX);print('ready',flush=True);sys.stdin.read()")
        self.run_dir.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c", code, str(self.run_dir / "lock")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.stdin.close)
        self.assertEqual(holder.stdout.readline().strip(), "ready")
        with self.assertRaises(Locked):
            with chain_lock(self.run_dir):
                pass
        holder.stdin.close()
        holder.wait(timeout=5)
        with chain_lock(self.run_dir):
            pass


if __name__ == "__main__":
    unittest.main()


class LimitReset(unittest.TestCase):
    def test_codex_and_claude_reset_times(self):
        import datetime
        from pwf.sessions import limit_reset
        now = datetime.datetime(2026, 11, 25, 13, 40).timestamp()
        codex = "ERROR: You've hit your usage limit. ... try again at Nov 28th, 2026 5:41 PM."
        self.assertEqual(limit_reset(codex, now), datetime.datetime(2026, 11, 28, 17, 41).timestamp())
        self.assertEqual(limit_reset("5-hour limit reached ∙ resets 5pm", now),
                         datetime.datetime(2026, 11, 25, 17, 0).timestamp())
        self.assertEqual(limit_reset("limit reached, resets 9am", now), datetime.datetime(2026, 11, 26, 9, 0).timestamp())
        self.assertIsNone(limit_reset("usage limit", now))
