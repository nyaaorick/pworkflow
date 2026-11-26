"""CI repair briefs carry an excerpt of each failing job's log (failure blocks and the last lines)."""
import types
import unittest

from pwf.forge import Forge, ForgeError
from pwf.loop import Loop, ci_excerpt
from tests.test_forge import FakeTransport

STAMP = "2026-11-25T20:59:39.7172517Z "


def log(lines):
    return "\n".join(STAMP + line for line in lines)


class Excerpt(unittest.TestCase):
    def test_keeps_the_failure_block_and_the_end_without_stamps(self):
        lines = [f"ok {i} - fine {i}" for i in range(400)]
        lines[200:200] = ["    not ok 5 - a window that is destroyed", "      error: |-", "        destroyed",
                          "      location: 'tests/wavefunctionIpc.test.ts:107:3'"]
        lines += ["# fail 1", "Job 'build' failed"]
        text = ci_excerpt(log(lines))
        self.assertIn("    not ok 5 - a window that is destroyed", text)
        self.assertIn("tests/wavefunctionIpc.test.ts:107:3", text)
        self.assertIn("Job 'build' failed", text)
        self.assertNotIn("fine 50\n", text)
        self.assertNotIn("2026-11-25T", text)
        self.assertIn("…", text)

    def test_other_markers_count(self):
        for marker in ("##[error]Process completed with exit code 1.", "npm ERR! code ELIFECYCLE",
                       "Traceback (most recent call last):", "Error: Cannot find module 'x'"):
            text = ci_excerpt(log(["noise"] * 300 + [marker, "detail line"] + ["noise"] * 300))
            self.assertIn(marker, text)
            self.assertIn("detail line", text)

    def test_budget_keeps_both_ends(self):
        lines = []
        for i in range(200):
            lines += [f"not ok {i} - case {i}"] + ["x" * 80] * 5
        text = ci_excerpt(log(lines), budget=4000)
        self.assertLessEqual(len(text), 4003)
        self.assertIn("not ok 0 - case 0", text)
        self.assertIn("not ok 199 - case 199", text)


class JobLog(unittest.TestCase):
    def test_plain_text_with_the_token_masked(self):
        t = FakeTransport()
        t.on("GET", "/repos/O/R/actions/jobs/12036/logs", "line one SECRET\nline two")
        self.assertEqual(Forge("http://g.test", "SECRET", transport=t).job_log("O/R", 12036),
                         "line one ***\nline two")

    def test_missing_job_raises(self):
        t = FakeTransport()
        t.on("GET", "/repos/O/R/actions/jobs/9/logs", "not found", status=404)
        with self.assertRaises(ForgeError):
            Forge("http://g.test", "T", transport=t).job_log("O/R", 9)


class RepairBrief(unittest.TestCase):
    def brief(self, job_log):
        seen = {}
        forge = types.SimpleNamespace(
            combined_status=lambda repo, sha: {"statuses": [
                {"context": "CI / build (pull_request)", "status": "failure",
                 "target_url": "/O/R/actions/runs/11799/jobs/12036"},
                {"context": "other", "status": "success", "target_url": "/O/R/actions/runs/11799/jobs/12037"}]},
            job_log=job_log, comment=lambda *a: None)
        stub = types.SimpleNamespace(ctx=types.SimpleNamespace(forge=forge),
                                     start_worker=lambda snap, p, kind, details: seen.update(details=details))
        Loop.start_repair(stub, None, types.SimpleNamespace(repo="O/R", id="P2"),
                          types.SimpleNamespace(head_sha="abc", number=1492), "ci")
        return seen["details"]

    def test_ci_repair_brief_has_the_failing_job_log(self):
        asked = []
        details = self.brief(lambda repo, job: asked.append(job) or log(["ok 1 - a", "not ok 2 - b", "boom"]))
        self.assertEqual(asked, [12036])
        self.assertIn("- CI / build (pull_request): failure /O/R/actions/runs/11799/jobs/12036", details)
        self.assertIn("Log excerpt of CI / build (pull_request) (job 12036):", details)
        self.assertIn("not ok 2 - b", details)

    def test_unreadable_log_still_gives_a_brief(self):
        def fail(repo, job):
            raise ForgeError(403, "forbidden", "GET logs")
        self.assertIn("(log unavailable:", self.brief(fail))


if __name__ == "__main__":
    unittest.main()
