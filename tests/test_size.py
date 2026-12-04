"""PR size: what counts, the estimates in a plan, held PRs and oversized ones."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from pwf import ops, size
from pwf.model import LocalFacts, Plan, Policy
from pwf.work import Work
from tests.test_budget import FakeForge, fail
from tests.test_state import HEAD, OP, child, go, kinds, mark, passed, plan_pr, pull, rev, snap


class Counts(unittest.TestCase):
    def test_tests_docs_locks_and_generated_files_are_left_out(self):
        for path in ("tests/a.py", "src/__tests__/a.ts", "src/a.test.ts", "src/a.spec.tsx", "test_a.py", "pkg/conftest.py",
                     "a_test.go", "src/touch/tests.rs", "e2e/login.ts", "test/fixtures/x.json", "README.md", "docs/a.rst",
                     "package-lock.json", "Cargo.lock", "uv.lock", "go.sum", "dist/app.js", "a.min.js", "a.snap",
                     "src/api.generated.ts"):
            self.assertFalse(size.counts(path), path)
        for path in ("src/app.py", "src/latest.ts", "src/contest.py", "spec/model.rb", "src/testing_tools.py", "a/protest/x.rs",
                     "src/lockfile.rs", "docs.py", "scripts/distance.py"):
            self.assertTrue(size.counts(path), path)

    def test_numstat_reads_renames_and_skips_binaries(self):
        text = "3\t1\tsrc/a.py\0-\t-\tlogo.png\0" "2\t2\t\0old/b.py\0new/b.py\0" "5\t0\todd name.py\0"
        self.assertEqual(list(size.numstat(text)), [("src/a.py", 4), ("new/b.py", 4), ("odd name.py", 5)])

    def test_rust_test_module_start(self):
        for head in ("#[cfg(test)]\nmod tests {", "#[cfg(test)] mod tests {", "#[cfg(all(test, unix))]\n#[allow(x)]\npub(crate) mod t {"):
            self.assertEqual(size.tests_from("fn a() {}\n\n" + head), 3, head)
        for text in ("fn a() {}\n", "#[cfg(test)]\nmod tests;\n", "#[cfg(test)]\nuse x;\nfn a() {}\n"):
            self.assertEqual(size.tests_from(text), 10 ** 9, text)


@unittest.skipUnless(shutil.which("git"), "git not available")
class CodeLines(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.git("init", "-q", "-b", "main")
        self.write("src/a.rs", "fn a() {}\n\n#[cfg(test)]\nmod tests {\n    fn t() {}\n}\n")
        self.write("src/move.py", "".join(f"line {n}\n" for n in range(50)))
        self.commit()
        self.git("branch", "base")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.repo,
                              check=True, capture_output=True, text=True).stdout

    def write(self, name, text):
        (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / name).write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def lines(self):
        return Work(self.repo / "w", "file:///nowhere").code_lines(self.repo, "base")

    def test_inline_rust_tests_test_files_and_docs_do_not_count(self):
        self.write("src/a.rs", "fn a() {}\nfn b() {}\n\n#[cfg(test)]\nmod tests {\n    fn t() {}\n    fn u() {}\n    fn v() {}\n}\n")
        self.write("tests/t.py", "x\n" * 300)
        self.write("README.md", "x\n" * 300)
        self.write("src/new name.py", "a\nb\nc\n")
        self.commit()
        self.assertEqual(self.lines(), 1 + 3)

    def test_a_new_rust_file_counts_only_its_code_and_text_like_a_header_is_not_one(self):
        self.write("src/b.rs", "fn a() {}\n++ x\n-- y\n#[cfg(test)]\nmod tests {\n    fn t() {}\n}\n")
        self.commit()
        self.assertEqual(self.lines(), 3)

    def test_a_changed_line_that_looks_like_a_diff_header_is_only_a_line(self):
        self.write("src/a.rs", "fn a() {}\n++ x\n-- y\n\n#[cfg(test)]\nmod tests {\n    fn t() {}\n    fn u() {}\n}\n")
        self.commit()
        self.assertEqual(self.lines(), 2)                   # the second hunk is still inside the test module

    def test_removed_rust_tests_and_a_move_count_nothing_and_edits_do(self):
        self.write("src/a.rs", "fn a() {}\n")
        self.git("mv", "src/move.py", "src/moved.py")
        self.write("src/moved.py", "".join(f"line {n}\n" for n in range(50)) + "one more\n")
        self.commit()
        self.assertEqual(self.lines(), 1 + 1)               # the blank line before the removed module, and the added line

    def test_what_main_added_meanwhile_is_not_ours(self):
        self.git("checkout", "-q", "base")
        self.write("src/other.py", "x\n" * 40)
        self.commit()
        self.git("checkout", "-q", "main")
        self.write("src/mine.py", "y\n" * 7)
        self.commit()
        self.git("merge", "-q", "-m", "m", "base")
        self.assertEqual(self.lines(), 7)


class Oversize(unittest.TestCase):
    def one(self, lines, comments=(), policy=None, failures=None, **kw):
        p = plan_pr(**kw)
        return go(snap([p], {"P1": pull(comments=list(comments))}), policy=policy, lines={"P1": lines},
                  manager_failures=failures or {})

    def test_the_manager_judges_a_far_too_large_pr_before_its_first_review(self):
        self.assertEqual([(a.kind, a.data) for a in self.one(2401)], [("manager", {"events": ["oversize:P1"]})])

    def test_up_to_the_limit_it_is_reviewed_without_asking(self):
        for lines in (0, 900, 1201, 2400):
            self.assertEqual(kinds(self.one(lines)), ["review"])

    def test_accepted_reviewed_main_fix_and_switched_off(self):
        self.assertEqual(kinds(self.one(9000, [mark(1, "sized", pr="P1")])), ["review"])
        self.assertEqual(kinds(self.one(9000, [mark(1, "sized", user="mallory", pr="P1")])), ["manager"])
        self.assertEqual(kinds(self.one(9000, [fail(1)])), ["repair"])
        self.assertEqual(kinds(self.one(9000, [rev(1, "PASS")])), ["merge"])
        self.assertEqual(kinds(self.one(9000, main_fix=True)), ["review"])
        self.assertEqual(kinds(self.one(9000, policy=Policy(pr_lines_oversize=0))), ["review"])

    def test_a_manager_that_does_not_answer_never_blocks_the_pr(self):
        self.assertEqual(kinds(self.one(9000, failures={"oversize:P1": 2})), ["review"])


class Held(unittest.TestCase):
    def test_a_held_pr_waits_while_other_work_goes_on(self):
        prs = [plan_pr("P1"), plan_pr("P2", (2,), hold=True)]
        self.assertEqual([(a.kind, a.pr) for a in go(snap(prs))], [("start_impl", "P1")])
        self.assertEqual([a.pr for a in go(snap(prs, {"P1": pull(comments=[rev(1, "PASS")], ci_state="pending")}))], [])
        self.assertEqual([a.pr for a in go(snap(prs), running=("impl:P1",))], [])

    def test_it_starts_when_the_rest_is_done(self):
        prs = [plan_pr("P1"), plan_pr("P2", (2,), hold=True), plan_pr("P3", (3,), hold=True)]
        children = {1: child(1, state="closed"), 2: child(2), 3: child(3)}
        self.assertEqual([a.pr for a in go(snap(prs, children=children))], ["P2", "P3"])

    def test_releasing_it_in_the_plan_starts_it_at_once(self):
        self.assertEqual([a.pr for a in go(snap([plan_pr("P1"), plan_pr("P2", (2,))]))], ["P1", "P2"])

    def test_it_never_deadlocks_the_chain(self):
        needs_it = [plan_pr("P1", after=["P2"]), plan_pr("P2", (2,), hold=True)]
        self.assertEqual([a.pr for a in go(snap(needs_it))], ["P2"])
        stuck = {1: child(1, labels=("pwf/managed", "pwf/attention")), 2: child(2)}
        self.assertEqual([a.pr for a in go(snap([plan_pr("P1"), plan_pr("P2", (2,), hold=True)], children=stuck))], ["P2"])

    def test_work_that_needs_it_releases_it_while_other_work_moves(self):
        prs = [plan_pr("P1", after=["P2"]), plan_pr("P2", (2,), hold=True), plan_pr("P3", (3,)),
               plan_pr("P4", (4,), hold=True)]
        self.assertEqual([a.pr for a in go(snap(prs, parallel=9))], ["P3", "P2"])

    def test_an_open_pr_that_waits_for_the_user_does_not_keep_it_back(self):
        prs = [plan_pr("P1"), plan_pr("P2", (2,), hold=True)]
        stuck = {1: child(1, labels=("pwf/managed", "pwf/attention")), 2: child(2)}
        self.assertEqual([a.pr for a in go(snap(prs, {"P1": pull()}, children=stuck))], ["P2"])

    def test_one_that_already_started_goes_on(self):
        prs = [plan_pr("P1"), plan_pr("P2", (2,), hold=True)]
        acts = go(snap(prs, {"P2": passed("P2", number=11)}), running=("impl:P1",))
        self.assertEqual([(a.kind, a.pr) for a in acts], [("merge", "P2")])
        acts = go(snap(prs), running=("impl:P1",), ahead={"P2": 1}, delivered={"P2": True})
        self.assertEqual([(a.kind, a.pr) for a in acts], [("push_open_pr", "P2")])


class PlanFields(unittest.TestCase):
    def test_left_out_when_empty_and_validated(self):
        self.assertNotIn("lines", Plan([plan_pr()]).to_json())
        self.assertNotIn("hold", Plan([plan_pr()]).to_json())
        back = Plan.from_json(Plan([plan_pr(lines=900, hold=True)]).to_json()).prs[0]
        self.assertEqual((back.lines, back.hold), (900, True))
        for bad in (plan_pr(lines=-1), plan_pr(lines="900"), plan_pr(hold="yes"), plan_pr(lines=True)):
            self.assertTrue(Plan([bad]).validate(), bad)

    def test_notes_are_advice(self):
        prs = [plan_pr("P1", lines=1500), plan_pr("P2"), plan_pr("P3", lines=300, group="ui"),
               plan_pr("P4", lines=400, group="ui"), plan_pr("P5", lines=900, group="ui"),
               plan_pr("P6", lines=9000, main_fix=True), plan_pr("P7", lines=1000, group="core")]
        text = "\n".join(size.notes(prs, 800, 1200))
        self.assertIn("P1: about 1500 lines", text)
        self.assertIn("P2: no `lines` estimate", text)
        self.assertIn("P3, P4: together about 700 lines in group ui", text)
        for quiet in ("P5", "P6", "P7"):
            self.assertNotIn(quiet, text)

    def test_size_ok_marks_the_pr(self):
        forge = FakeForge()
        ctx = ops.Ctx({"operator": OP}, None, forge, None, chain="O/R#100")
        ops.plan_put(ctx, json.dumps({"prs": [{"id": "P1", "repo": "O/R", "issues": [1], "branch": "feat/p1", "title": "t"}]}), "s")
        with self.assertRaisesRegex(SystemExit, "no PR"):
            ops.size_ok(ctx, "P1", "x")
        forge.prs["feat/p1"] = {"number": 10, "merged": False, "state": "open"}
        ops.size_ok(ctx, "P1", "one schema, cannot be split")
        self.assertIn("pwf:sized pr=P1", forge.pr_comments[10][0]["body"])


if __name__ == "__main__":
    unittest.main()
