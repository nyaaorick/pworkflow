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
        plan = {"v": v, "parallel": 1, "basis": "b", "prs": []}
        return f"<!-- pwf:plan v={v} -->\nsummary {v}\n\n```json\n{json.dumps(plan)}\n```\n"

    def test_superseded_plan_is_not_a_plan(self):
        out = markers.superseded_plan(self._body(3))
        self.assertIn("summary 3", out)
        self.assertNotIn("```json", out)
        self.assertIsNone(markers.plan_from_comment(out))

    def test_prune_keeps_the_newest_and_foreign_comments(self):
        edited = []
        ctx = SimpleNamespace(operator="op", repo="o/r",
                              forge=SimpleNamespace(edit_comment=lambda repo, cid, body: edited.append(cid)))
        rows = [SimpleNamespace(id=i, user="op", body=self._body(i)) for i in (1, 2, 3)]
        rows.append(SimpleNamespace(id=4, user="someone", body=self._body(4)))
        rows.append(SimpleNamespace(id=5, user="op", body="plain"))
        snap = SimpleNamespace(root=SimpleNamespace(comments=rows))
        self.assertEqual(ops.prune_plans(ctx, snap), 2)
        self.assertEqual(edited, [1, 2])

    def test_failed_edit_does_not_fail_the_plan(self):
        def boom(*a):
            raise ForgeError(0, "timed out")
        ctx = SimpleNamespace(operator="op", repo="o/r", forge=SimpleNamespace(edit_comment=boom))
        rows = [SimpleNamespace(id=i, user="op", body=self._body(i)) for i in (1, 2)]
        with mock.patch("builtins.print"):
            self.assertEqual(ops.prune_plans(ctx, SimpleNamespace(root=SimpleNamespace(comments=rows))), 0)


if __name__ == "__main__":
    unittest.main()
