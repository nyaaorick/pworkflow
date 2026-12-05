"""reviewflow: the bridge to the pinned Spec review skill.

Tests that need the real review.py run it in a temp dir and skip when the pinned Spec tree is absent.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from pwf import reviewflow
from pwf.reviewflow import ReviewInvalid

PINNED = "/Users/nyaaorick/Developer/project/.spec-skills/revisions/39ac8f20971009bb30b8ab7a9c988fd2b0ff4d10"
SPEC_TREE = Path(os.environ.get("PWF_TEST_SPEC_TREE", PINNED))
HAVE_SPEC = (SPEC_TREE / reviewflow.SCRIPT).exists()

BASE, HEAD, SPEC = "a" * 40, "b" * 40, "1" * 40


def versions():
    return [{"repository": "Example/Engine", "number": 12, "base_sha": BASE, "head_sha": HEAD}]


def met_report(**over):
    report = {"versions": versions(), "acceptance": "met", "blockers": [], "evidence": ["ran test_empty: ok"]}
    report.update(over)
    return report


class TempDirCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, name, data, raw=False):
        path = self.dir / name
        path.write_text(data if raw else json.dumps(data), encoding="utf-8")
        return path


class BuildRequestTest(unittest.TestCase):
    def test_fields_and_defaults(self):
        req = reviewflow.build_request("Example/Engine#11", SPEC, "Empty input returns an empty list.", versions())
        self.assertEqual(req, {
            "ISSUE": "Example/Engine#11", "SPEC_SHA": SPEC, "ACCEPTANCE": "Empty input returns an empty list.",
            "VERSIONS": versions(), "PROFILE": "development", "PURPOSE": "independent"})

    def test_several_issues_become_one_string(self):
        refs = ["Example/Engine#11", "Example/Engine#12"]
        self.assertEqual(reviewflow.issue_ref(refs), "Example/Engine#11, Example/Engine#12")
        req = reviewflow.build_request(refs, SPEC, "x", versions())
        self.assertEqual(req["ISSUE"], "Example/Engine#11, Example/Engine#12")
        self.assertEqual(reviewflow.issue_ref("Example/Engine#11"), "Example/Engine#11")

    def test_issue_ref_rejects_empty(self):
        for bad in ([], [""], ["  "], ""):
            with self.assertRaises(ReviewInvalid):
                reviewflow.issue_ref(bad)

    def test_versions_are_copied_and_trimmed_to_the_schema_keys(self):
        extra = dict(versions()[0], title="not in the schema")
        req = reviewflow.build_request("O/R#1", SPEC, "x", [extra])
        self.assertEqual(req["VERSIONS"], versions())
        self.assertNotIn("title", req["VERSIONS"][0])
        self.assertIn("title", extra)          # the caller's dict is untouched

    def test_version_missing_a_key(self):
        with self.assertRaises(ReviewInvalid):
            reviewflow.build_request("O/R#1", SPEC, "x", [{"repository": "O/R", "number": 1}])


@unittest.skipUnless(HAVE_SPEC, "pinned Spec tree not available")
class RealReviewTest(TempDirCase):
    def request(self, **over):
        req = reviewflow.build_request("Example/Engine#11", SPEC, "Empty input returns an empty list.", versions())
        req.update(over)
        return self.write("request.json", req)

    def test_prepare_valid_request(self):
        text = reviewflow.prepare(SPEC_TREE, self.request())
        self.assertIn("Example/Engine#11", text)
        self.assertIn("Empty input returns an empty list.", text)
        self.assertIn(BASE, text)
        self.assertIn("acceptance", text)

    def test_prepare_keeps_chinese_acceptance(self):
        text = reviewflow.prepare(SPEC_TREE, self.request(ACCEPTANCE="空输入返回空列表。"))
        self.assertIn("空输入返回空列表。", text)

    def test_prepare_several_issues(self):
        req = reviewflow.build_request(["Example/Engine#11", "Example/Engine#12"], SPEC, "x", versions())
        text = reviewflow.prepare(SPEC_TREE, self.write("request.json", req))
        self.assertIn("Example/Engine#11, Example/Engine#12", text)

    def test_prepare_refuses_a_bad_request(self):
        with self.assertRaises(ReviewInvalid) as cm:
            reviewflow.prepare(SPEC_TREE, self.request(SPEC_SHA="short"))
        self.assertIn("SPEC_SHA", str(cm.exception))

    def test_prepare_refuses_duplicate_versions(self):
        with self.assertRaises(ReviewInvalid):
            reviewflow.prepare(SPEC_TREE, self.request(VERSIONS=versions() * 2))

    def test_conclude_valid_met_report(self):
        report = self.write("report.json", met_report())
        env = reviewflow.conclude(SPEC_TREE, self.request(), report)
        self.assertEqual(env["purpose"], "independent")
        self.assertEqual(env["profile"], "development")
        self.assertEqual(env["report"], met_report())

    def test_conclude_unmet_without_blockers_is_invalid(self):
        report = self.write("report.json", met_report(acceptance="unmet"))
        with self.assertRaises(ReviewInvalid) as cm:
            reviewflow.conclude(SPEC_TREE, self.request(), report)
        self.assertIn("blocker", str(cm.exception))

    def test_conclude_unverified_with_a_blocker_is_valid(self):
        report = self.write("report.json", met_report(acceptance="unverified", blockers=["no runner for the check"]))
        env = reviewflow.conclude(SPEC_TREE, self.request(), report)
        self.assertEqual(reviewflow.verdict(env["report"], []), "FAIL")

    def test_conclude_versions_must_match_the_request(self):
        other = [dict(versions()[0], head_sha="c" * 40)]
        report = self.write("report.json", met_report(versions=other))
        with self.assertRaises(ReviewInvalid) as cm:
            reviewflow.conclude(SPEC_TREE, self.request(), report)
        self.assertIn("versions", str(cm.exception))

    def test_conclude_refuses_extra_fields_and_missing_evidence(self):
        for bad in (met_report(score=90), met_report(evidence=[])):
            report = self.write("report.json", bad)
            with self.assertRaises(ReviewInvalid):
                reviewflow.conclude(SPEC_TREE, self.request(), report)

    def test_conclude_refuses_unreadable_report(self):
        with self.assertRaises(ReviewInvalid):
            reviewflow.conclude(SPEC_TREE, self.request(), self.write("report.json", "{not json", raw=True))
        with self.assertRaises(ReviewInvalid):
            reviewflow.conclude(SPEC_TREE, self.request(), self.dir / "missing.json")

    def test_markdown(self):
        report = self.write("report.json", met_report(evidence=["运行 test_empty 通过"]))
        text = reviewflow.markdown(SPEC_TREE, self.request(), report)
        self.assertIn("### Acceptance", text)
        self.assertIn("运行 test_empty 通过", text)
        self.assertIn("Example/Engine PR 12", text)

    def test_markdown_refuses_invalid_report(self):
        report = self.write("report.json", met_report(acceptance="unmet"))
        with self.assertRaises(ReviewInvalid):
            reviewflow.markdown(SPEC_TREE, self.request(), report)


class ScriptFailureTest(TempDirCase):
    """No Spec tree needed: a fake script in a temp tree stands in for review.py."""

    def tree(self, source):
        script = self.dir / "tree" / reviewflow.SCRIPT
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(source, encoding="utf-8")
        return self.dir / "tree"

    def test_missing_script(self):
        with self.assertRaises(ReviewInvalid):
            reviewflow.prepare(self.dir / "no-such-tree", self.dir / "request.json")

    def test_nonzero_exit_carries_stderr(self):
        tree = self.tree("import sys\nprint('Review error: boom', file=sys.stderr)\nsys.exit(2)\n")
        with self.assertRaises(ReviewInvalid) as cm:
            reviewflow.prepare(tree, self.dir / "request.json")
        self.assertIn("Review error: boom", str(cm.exception))

    def test_nonzero_exit_without_stderr_still_explains(self):
        tree = self.tree("import sys\nsys.exit(3)\n")
        with self.assertRaises(ReviewInvalid) as cm:
            reviewflow.conclude(tree, self.dir / "r.json", self.dir / "p.json")
        self.assertIn("3", str(cm.exception))

    def test_conclude_output_must_be_a_json_object(self):
        for printed in ("not json", "[1]"):
            tree = self.tree(f"print({printed!r})\n")
            with self.assertRaises(ReviewInvalid):
                reviewflow.conclude(tree, self.dir / "r.json", self.dir / "p.json")

    def test_runs_isolated_with_the_expected_arguments(self):
        tree = self.tree("import json, sys\nprint(json.dumps({'argv': sys.argv[1:], 'isolated': sys.flags.isolated}))\n")
        env = reviewflow.conclude(tree, "R.json", "P.json")
        self.assertEqual(env["argv"], ["conclude", "R.json", "P.json"])
        self.assertEqual(env["isolated"], 1)
        tree = self.tree("import sys\nprint(' '.join(sys.argv[1:]))\n")
        self.assertEqual(reviewflow.markdown(tree, "R.json", "P.json").split(),
                         ["conclude", "R.json", "P.json", "--format", "markdown"])
        self.assertEqual(reviewflow.prepare(tree, "R.json").split(), ["prepare", "R.json"])


class LoadConditionsTest(TempDirCase):
    def test_missing_file_is_empty(self):
        self.assertEqual(reviewflow.load_conditions(self.dir / "conditions.json"), [])

    def test_empty_list(self):
        self.assertEqual(reviewflow.load_conditions(self.write("c.json", [])), [])

    def test_good_input(self):
        good = [{"title": "补充空输入的错误提示", "body": "当前提示只有英文，建议补中文。"},
                {"title": "t" * 100, "body": "b"}]
        self.assertEqual(reviewflow.load_conditions(self.write("c.json", good)), good)

    def test_bad_input(self):
        ok = {"title": "t", "body": "b"}
        cases = {
            "not json": "{nope",
            "object": {"title": "t", "body": "b"},
            "string": "text",
            "item not an object": ["x"],
            "extra key": [dict(ok, severity="P2")],
            "missing body": [{"title": "t"}],
            "missing title": [{"body": "b"}],
            "empty title": [dict(ok, title="")],
            "blank title": [dict(ok, title="   ")],
            "empty body": [dict(ok, body="")],
            "blank body": [dict(ok, body="\n ")],
            "title not str": [dict(ok, title=3)],
            "body not str": [dict(ok, body=None)],
            "second item bad": [ok, dict(ok, title="")],
        }
        for name, data in cases.items():
            with self.subTest(name):
                path = self.write("c.json", data, raw=isinstance(data, str) and name == "not json")
                with self.assertRaises(ReviewInvalid):
                    reviewflow.load_conditions(path)

    def test_invalid_utf8_and_directory(self):
        bad = self.dir / "c.json"
        bad.write_bytes(b"\xff\xfe[")
        with self.assertRaises(ReviewInvalid):
            reviewflow.load_conditions(bad)
        with self.assertRaises(ReviewInvalid):
            reviewflow.load_conditions(self.dir)

    def test_overlong_title_is_shortened_not_rejected(self):
        # Seen in Calculation-Studio/CalcStudio-Client#2648 (P29, P45): a whole review was thrown away and rerun
        # because one follow-up title ran past 100 characters. The title is cut, and the full one opens the body.
        long_en = "Cover the settlement retry path " + "with a loaded runner " * 5
        long_zh = "补充" + "结算重试路径在高负载运行器上的覆盖" * 8
        path = self.write("c.json", [{"title": long_en, "body": "why"}, {"title": long_zh, "body": "原因"},
                                     {"title": "short", "body": "b"}])
        out = reviewflow.load_conditions(path)
        for item, full, body in zip(out, (long_en, long_zh), ("why", "原因")):
            self.assertLessEqual(len(item["title"]), reviewflow.TITLE_MAX)
            self.assertTrue(item["title"].endswith("…"))
            self.assertTrue(full.startswith(item["title"][:-1].rstrip()))
            self.assertEqual(item["body"], f"{full.strip()}\n\n{body}")
        self.assertFalse(out[0]["title"][:-1].endswith(" "))
        self.assertEqual(out[2], {"title": "short", "body": "b"})

    def test_title_over_the_limit_only_by_whitespace_is_stripped(self):
        path = self.write("c.json", [{"title": " " + "t" * 100 + "\n", "body": "b"}])
        self.assertEqual(reviewflow.load_conditions(path), [{"title": "t" * 100, "body": "b"}])

    def test_result_is_a_copy_of_only_the_two_fields(self):
        path = self.write("c.json", [{"title": "t", "body": "b"}])
        out = reviewflow.load_conditions(path)
        out[0]["title"] = "changed"
        self.assertEqual(reviewflow.load_conditions(path)[0]["title"], "t")


class VerdictTest(unittest.TestCase):
    COND = [{"title": "t", "body": "b"}]

    def test_pass(self):
        self.assertEqual(reviewflow.verdict(met_report(), []), "PASS")

    def test_conditional(self):
        self.assertEqual(reviewflow.verdict(met_report(), self.COND), "CONDITIONAL")

    def test_fail_when_acceptance_is_not_met(self):
        for acceptance in ("unmet", "unverified"):
            for conds in ([], self.COND):
                with self.subTest(acceptance=acceptance, conditions=len(conds)):
                    report = met_report(acceptance=acceptance, blockers=["x"])
                    self.assertEqual(reviewflow.verdict(report, conds), "FAIL")

    def test_fail_when_blockers_remain(self):
        for conds in ([], self.COND):
            self.assertEqual(reviewflow.verdict(met_report(blockers=["CI wiring missing"]), conds), "FAIL")

    def test_malformed_report_is_fail(self):
        # no field is no proof of "none": a report must say met AND carry an empty blockers list
        for report in ({}, {"acceptance": "MET", "blockers": []}, {"blockers": []}, {"acceptance": "met"},
                       {"acceptance": "met", "blockers": None}, {"acceptance": "met", "blockers": "none"}):
            self.assertEqual(reviewflow.verdict(report, []), "FAIL", report)

    def test_envelope_is_unwrapped(self):
        envelope = {"purpose": "independent", "profile": "development", "report": met_report()}
        self.assertEqual(reviewflow.verdict(envelope, []), "PASS")
        envelope["report"] = met_report(blockers=["x"])
        self.assertEqual(reviewflow.verdict(envelope, []), "FAIL")


if __name__ == "__main__":
    unittest.main()
