"""Root markers: chain language and attention off."""
import pathlib
import unittest
from types import SimpleNamespace

from pwf import markers, ops, prompts


class RootMarkers(unittest.TestCase):
    def test_language_marker(self):
        self.assertEqual(markers.root_flag("a <!-- pwf:language lang=en+zh --> b", "language", "lang"), "en+zh")
        self.assertEqual(markers.root_flag("no marker", "language", "lang"), "")
        self.assertEqual(markers.root_flag("", "language", "lang"), "")

    def test_prompt_language(self):
        self.assertIn("## 中文翻译", prompts._language({"language": "en+zh"}, "x"))
        self.assertIn("Simplified Chinese (x)", prompts._language({}, "x"))
        self.assertIn("Simplified Chinese (x)", prompts._language({"language": "fr"}, "x"))
        self.assertIn("in English (x)", prompts._language({"language": "en"}, "x"))
        self.assertNotIn("中文翻译", prompts._language({"language": "en"}, "x"))

    def test_fail_fast_reaches_every_role(self):
        source = (pathlib.Path(prompts.__file__)).read_text(encoding="utf-8")
        self.assertEqual(source.count('" " + FAIL_FAST'), 3)   # worker, reviewer and manager frames
        self.assertEqual(source.count("+ CLEAN_HISTORY"), 2)   # implementer and repair tasks
        self.assertIn("no compatibility in either direction", prompts.FAIL_FAST)

    def _ctx(self, body):
        calls = []
        forge = SimpleNamespace(issue=lambda repo, n: {"body": body, "labels": []},
                                add_labels=lambda *a: calls.append(a), comment=lambda *a: calls.append(a))
        ctx = SimpleNamespace(repo="o/r", root=1, chain="o/r#1", forge=forge, cfg={}, rundir=None, shadow=True)
        return ctx, calls

    def test_manager_attention_refused(self):
        ctx, calls = self._ctx("<!-- pwf:attention mode=off -->")
        with self.assertRaises(SystemExit):
            ops.manager_attention(ctx, 2, "pick one")
        self.assertEqual(calls, [])

    def test_manager_attention_allowed_without_marker(self):
        ctx, calls = self._ctx("plain root")
        seen = []
        original = ops.attention
        ops.attention = lambda *a, **k: seen.append(a)
        try:
            ops.manager_attention(ctx, 2, "needs a key")
        finally:
            ops.attention = original
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
