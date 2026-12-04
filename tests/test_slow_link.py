"""A slow or dropped link to the forge, and a root Issue that stays small."""
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from pwf import forge, markers, ops
from pwf.forge import Forge, ForgeError


class Reads(unittest.TestCase):
    def _forge(self, failures):
        calls = []

        def transport(method, url, headers, data, timeout):
            calls.append((method, timeout))
            if len(calls) <= failures:
                raise ForgeError(0, "timed out")
            return 200, b"{}"
        return Forge("http://x", "t", transport=transport), calls

    def test_get_retries_after_transport_failure(self):
        f, calls = self._forge(2)
        with mock.patch.object(forge.time, "sleep"):
            self.assertEqual(f.request("GET", "/a"), {})
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][1], 120)

    def test_get_gives_up(self):
        f, calls = self._forge(9)
        with mock.patch.object(forge.time, "sleep"), self.assertRaises(ForgeError):
            f.request("GET", "/a")
        self.assertEqual(len(calls), 3)

    def test_write_is_never_repeated(self):
        f, calls = self._forge(1)
        with self.assertRaises(ForgeError):
            f.request("POST", "/a", {"x": 1})
        self.assertEqual(len(calls), 1)


class Plans(unittest.TestCase):
    def _body(self, v):
        pr = {"id": "P1", "repo": "o/r", "issues": [7], "branch": "feat/x", "title": "t", "notes": "LONG " * 200,
              "files": ["a/", "b/"], "replaces": ["P0"], "carried": 2}
        plan = {"v": v, "parallel": 1, "basis": "b", "prs": [pr], "retired": ["P9"]}
        return f"<!-- pwf:plan v={v} -->\nsummary {v}\n\n```json\n{json.dumps(plan)}\n```\n"

    def test_superseded_plan_keeps_only_the_lineage(self):
        """A cut plan is small but still names each PR, its branch, `replaces`, `carried` and `retired` (budget.py)."""
        body = self._body(3)
        out = markers.superseded_plan(body)
        self.assertIn("summary 3", out)
        self.assertLess(len(out), len(body) // 2)
        cut = markers.plan_from_comment(out)
        p = cut.prs[0]
        self.assertEqual((cut.v, p.id, p.repo, p.branch, p.issues, p.replaces, p.carried, cut.retired),
                         (3, "P1", "o/r", "feat/x", [7], ["P0"], 2, ["P9"]))
        self.assertEqual((p.notes, p.files), ("", []))
        self.assertEqual(markers.superseded_plan(out), out)          # cutting twice changes nothing
        self.assertEqual(markers.superseded_plan("plain"), "plain")

    def test_prune_keeps_the_newest_and_foreign_comments(self):
        edited = []
        ctx = SimpleNamespace(operator="op", repo="o/r",
                              forge=SimpleNamespace(edit_comment=lambda repo, cid, body: edited.append(cid)))
        rows = [SimpleNamespace(id=i, user="op", body=self._body(i)) for i in (1, 2, 3)]
        rows.append(SimpleNamespace(id=4, user="someone", body=self._body(4)))
        rows.append(SimpleNamespace(id=5, user="op", body="plain"))
        self.assertEqual(ops.prune_plans(ctx, rows), 2)
        self.assertEqual(edited, [1, 2])
        rows[0].body = markers.superseded_plan(rows[0].body)          # already cut: not edited again
        edited.clear()
        self.assertEqual(ops.prune_plans(ctx, rows), 1)
        self.assertEqual(edited, [2])

    def test_failed_edit_does_not_fail_the_plan(self):
        def boom(*a):
            raise ForgeError(0, "timed out")
        ctx = SimpleNamespace(operator="op", repo="o/r", forge=SimpleNamespace(edit_comment=boom))
        rows = [SimpleNamespace(id=i, user="op", body=self._body(i)) for i in (1, 2)]
        with mock.patch("builtins.print"):
            self.assertEqual(ops.prune_plans(ctx, rows), 0)


if __name__ == "__main__":
    unittest.main()
