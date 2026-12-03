"""The personal review gate: evidence must name a changed file, not a file whose name merely contains its path."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pwf import personal_review

PATH = "docs/review.py"


def names(text: str, path: str = PATH) -> bool:
    return personal_review.evidence_names_path(path, [text])


class EvidenceNamesPath(unittest.TestCase):
    def test_accepts_the_ways_reviewers_name_a_file(self) -> None:
        for text in ("docs/review.py", "Read docs/review.py.", "Read docs/review.py, then ran the tests.",
                     "Read `docs/review.py` fully.", "Read (docs/review.py).", "Read ./docs/review.py today",
                     "docs/review.py:13 checks the head", "docs/review.py:13:5 is wrong",
                     "Inspected the matcher at docs/review.py:13-20 and checked quoted paths.",
                     "`docs/review.py:13-20` rejects it", "`docs/review.py:214–269` rejects it",
                     "`docs/review.py:13-20,31` rejects it", "docs/review.py#L13-L20", "[gate](docs/review.py#L13)",
                     "对照 `docs/review.py:270`、`docs/other.py:3`，确认", "核对 docs/review.py：通过。", "见“docs/review.py”。",
                     "Ran `python3 docs/review.py prepare request.json`.", "`git diff a..b -- docs/review.py` is empty",
                     "`X=1 python3 -B docs/review.py`", "`git show HEAD:docs/review.py`", "Ran \"git log docs/review.py\"",
                     "```\ncat docs/other.py\ncat docs/review.py | head\n```"):
            self.assertTrue(names(text), text)

    def test_rejects_a_different_file_whose_name_contains_the_path(self) -> None:
        for text in ("Ran the tests for archived/docs/review.py.bak", "docs/review.py.bak", "archived/docs/review.py",
                     "`archived/docs/review.py`", "docs/review.pyc", "docs/review.py~", "docs/review.py/x",
                     "docs/review.py-old", "olddocs/review.py", "my-docs/review.py", "../docs/review.py", "/docs/review.py",
                     "归档docs/review.py", "~docs/review.py", "docs\\review.py", "docs/reviewXpy", "README.md", ""):
            self.assertFalse(names(text), text)

    def test_rejects_a_quoted_path_whose_directory_has_a_space(self) -> None:
        for text in ("Ran tests for `archived docs/review.py`.", "Ran tests for ``archived docs/review.py``.",
                     "Ran tests for \"archived docs/review.py\".", "Ran tests for “archived docs/review.py”.",
                     "`archived docs/review.py:13-20`", "`cat 'archived docs/review.py'`",
                     "`cat archived\\ docs/review.py`", "`unbalanced 'quote docs/review.py`"):
            self.assertFalse(names(text), text)

    def test_a_changed_path_may_itself_contain_spaces_or_regex_characters(self) -> None:
        self.assertTrue(names("Read `my docs/a.py:3`.", "my docs/a.py"))
        self.assertTrue(names("`git diff -- 'my docs/a.py'`", "my docs/a.py"))
        self.assertTrue(names("Read src/[id]/a+b.ts:4", "src/[id]/a+b.ts"))
        self.assertFalse(names("Read src/i/aab.ts", "src/[id]/a+b.ts"))

    def test_one_good_item_is_enough(self) -> None:
        self.assertTrue(personal_review.evidence_names_path(PATH, ["archived/docs/review.py.bak", "see docs/review.py:3"]))
        self.assertFalse(personal_review.evidence_names_path(PATH, []))


class Conclude(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.repo = self.dir / "repo"
        self.git("init", "-q", "-b", "main", str(self.repo), cwd=self.dir)
        self.base = self.commit("README.md")
        self.first = self.commit("docs/review.py")
        self.second = self.commit("display.py")

    def git(self, *args: str, cwd: Path = None) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              cwd=cwd or self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, name: str) -> str:
        path = self.repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(name)
        self.git("add", "-A")
        self.git("commit", "-qm", name)
        return self.git("rev-parse", "HEAD")

    def conclude(self, head: str, evidence: str, repair: str = "") -> subprocess.CompletedProcess:
        req = {"HEAD_SHA": head, "SPEC_SHA": "s", "BASE_SHA": self.base}
        if repair:
            req["REPAIR"] = {"previous_head": repair}
        rep = {"head_sha": head, "spec_sha": "s", "verdict": "PASS", "summary": "ok", "blockers": [],
               "evidence": [evidence]}
        (self.dir / "req.json").write_text(json.dumps(req))
        (self.dir / "rep.json").write_text(json.dumps(rep))
        return subprocess.run([sys.executable, "-I", personal_review.__file__, "conclude", str(self.dir / "req.json"),
                               str(self.dir / "rep.json")], cwd=self.repo, capture_output=True, text=True)

    def test_the_gate_as_a_script(self) -> None:
        self.assertEqual(json.loads(self.conclude(self.first, "Inspected docs/review.py:13-20.").stdout),
                         {"verdict": "PASS"})
        for text in ("Ran the tests for archived/docs/review.py.bak", "Ran tests for `archived docs/review.py`.",
                     "Read README.md"):
            done = self.conclude(self.first, text)
            self.assertEqual(done.returncode, 1, text)
            self.assertIn("evidence must name a changed file", done.stderr)

    def test_a_repair_is_held_to_the_repair_diff(self) -> None:
        self.assertEqual(self.conclude(self.second, "Read display.py:1", repair=self.first).returncode, 0)
        self.assertEqual(self.conclude(self.second, "Read docs/review.py:1", repair=self.first).returncode, 1)

    def test_prepare_says_how_to_name_a_file(self) -> None:
        (self.dir / "req.json").write_text("{}")
        out = subprocess.run([sys.executable, "-I", personal_review.__file__, "prepare", str(self.dir / "req.json")],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn("path/to/file.py:13-20", out)
