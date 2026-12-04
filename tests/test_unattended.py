"""Root markers: chain language and attention off."""
import unittest
from types import SimpleNamespace

from pathlib import Path

from pwf import markers, ops, prompts
from pwf.loop import Loop
from pwf.model import Policy
from tests.test_prompts import make_ctx, manager_ctx, reviewer_ctx


class RootMarkers(unittest.TestCase):
    def test_language_marker(self):
        """The root marker picks the language; without one the profile's default holds."""
        self.assertEqual(prompts.chain_language("a <!-- pwf:language lang=en+zh --> b"), prompts.BILINGUAL)
        self.assertEqual(prompts.chain_language("<!-- pwf:language lang=zh -->"), prompts.CHINESE)
        self.assertEqual(prompts.chain_language("no marker", prompts.CHINESE), prompts.CHINESE)
        self.assertEqual(prompts.chain_language(""), prompts.DEFAULT_LANGUAGE)

    def test_prompt_language(self):
        """English plus a Chinese translation, or one language, in every rule the roles get."""
        self.assertIn("## 中文翻译", prompts._lang_rule({"language": prompts.BILINGUAL}, "x"))
        self.assertIn("in Simplified Chinese, the chain's language (x)", prompts._lang_rule({"language": prompts.CHINESE}, "x"))
        self.assertIn("in English, the chain's language (x)", prompts._lang_rule({"language": "English"}, "x"))
        self.assertNotIn("中文翻译", prompts._lang_rule({"language": "English"}, "x"))

    def test_fail_fast_reaches_every_role_of_a_company_chain_only(self):
        """FAIL_FAST is the company's rule: the worker, reviewer and manager get it with `fail_fast`, never without."""
        texts = lambda flag: [prompts.implementer({**make_ctx(), "fail_fast": flag}),
                              prompts.repair({**make_ctx(), "fail_fast": flag}, "ci", "d"),
                              prompts.reviewer({**reviewer_ctx(), "fail_fast": flag}, "I", "/r.json", "/c.json"),
                              prompts.manager({**manager_ctx(), "fail_fast": flag}, ["start"])]
        self.assertTrue(all(prompts.FAIL_FAST in t for t in texts(True)))
        self.assertFalse(any(prompts.FAIL_FAST in t for t in texts(False)))
        self.assertIn("no compatibility in either direction", prompts.FAIL_FAST)

    def test_clean_history_in_both_worker_tasks(self):
        """Implementer and repair both squash unpushed commits that the secret scan flags."""
        self.assertIn(prompts.CLEAN_HISTORY, prompts.implementer(make_ctx()))
        self.assertIn(prompts.CLEAN_HISTORY, prompts.repair(make_ctx(), "review", "d"))

    def test_one_review_repair_text(self):
        """Only with one review per PR does the review repair say no second review follows."""
        self.assertIn("There is no second review", prompts.repair({**make_ctx(), "one_review": True}, "review", "d"))
        self.assertNotIn("There is no second review", prompts.repair({**make_ctx(), "one_review": False}, "review", "d"))

    def test_no_attention_marker(self):
        self.assertTrue(markers.no_attention("x <!-- pwf:attention mode=off -->"))
        self.assertFalse(markers.no_attention("x <!-- pwf:attention mode=on -->"))
        self.assertFalse(markers.no_attention(""))

    def _loop(self, platform):
        loop = SimpleNamespace(ctx=SimpleNamespace(platform=platform), cfg={"spec_repo": "me/spec"},
                               policy=Policy(one_review=platform != "github"))
        loop.language = Loop.default_language(loop)
        return loop

    def test_profile_defaults_reach_the_prompts(self):
        """Without a language marker company chains write Chinese, personal ones English; only company gets FAIL_FAST."""
        company, personal = self._loop("gitea"), self._loop("github")
        self.assertEqual((company.language, personal.language), (prompts.CHINESE, prompts.DEFAULT_LANGUAGE))
        c, p = Loop.platform_ctx(company, Path(".")), Loop.platform_ctx(personal, Path("."))
        self.assertEqual((c["language"], c["fail_fast"], c["one_review"]), (prompts.CHINESE, True, True))
        self.assertEqual((p["language"], p.get("fail_fast"), p["one_review"]), (prompts.DEFAULT_LANGUAGE, None, False))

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
