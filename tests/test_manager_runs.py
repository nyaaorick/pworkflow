"""Manager runs per event: `issues-changed` counts per chain fingerprint, so successful runs on a changing chain never
add up to "keeps failing"; two runs that leave the same chain state unplanned still do."""
import types
import unittest

from pwf.loop import Loop
from pwf.model import Action, Policy


def snap(fp, paused=False):
    return types.SimpleNamespace(fingerprint=fp, root=types.SimpleNamespace(has=lambda label: paused))


class Stub:
    def __init__(self, runs, running=()):
        self.runs, self.policy = dict(runs), Policy()
        self.sessions = types.SimpleNamespace(running=lambda: {k: None for k in running})
        self.run_key = Loop.run_key

    def manager_runs(self):
        return dict(self.runs)

    def save_manager_runs(self, runs):
        self.runs = dict(runs)


def manager(*events):
    return Action("manager", data={"events": list(events)})


class ManagerRuns(unittest.TestCase):
    def test_issues_changed_counts_only_for_the_current_fingerprint(self):
        stub = Stub({"issues-changed@old": 2, "issues-changed": 2, "retro:P1": 1})
        self.assertEqual(Loop.manager_failures(stub, snap("new")), {"retro:P1": 1})
        stub.runs["issues-changed@new"] = 2
        self.assertEqual(Loop.manager_failures(stub, snap("new")), {"retro:P1": 1, "issues-changed": 2})

    def test_other_events_keep_their_name(self):
        self.assertEqual(Loop.run_key("retro:P1", snap("fp")), "retro:P1")
        self.assertEqual(Loop.run_key("issues-changed", snap("fp")), "issues-changed@fp")

    def test_prune_drops_older_chain_states_even_while_the_manager_runs(self):
        stub = Stub({"issues-changed@old": 2, "retro:P1": 1}, running=("manager",))
        Loop.prune_manager_runs(stub, snap("new"), [])
        self.assertEqual(stub.runs, {"retro:P1": 1})

    def test_prune_keeps_present_and_exhausted_events(self):
        stub = Stub({"issues-changed@fp": 1, "retro:P1": 1, "triage:P2": 2, "question:P3": 1})
        Loop.prune_manager_runs(stub, snap("fp"), [manager("issues-changed", "retro:P1")])
        self.assertEqual(stub.runs, {"issues-changed@fp": 1, "retro:P1": 1, "triage:P2": 2})


if __name__ == "__main__":
    unittest.main()
