"""markers.gitea_refs: every #n either links in this repository or is defused (＃), never a wrong link."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from pwf.act import Privileged
from pwf.markers import gitea_refs

OK_BEFORE, OK_AFTER = set(" ([\"'\n\t"), set(" )]\"'\n\t:;,.?!")


def bad(text):
    """The rule of the workspace gitea.py reference check."""
    out = [m.group(0) for m in re.finditer(r"#\d+(?: \d+)+(?!\d)", text)]
    for m in re.finditer(r"#\d+", text):
        s, e = m.span()
        before, after = (text[s - 1] if s else " "), (text[e] if e < len(text) else " ")
        cross = re.search(r"(^|[\s(\[\"'])[\w.-]+/[\w.-]+$", text[:s]) and after in OK_AFTER
        if not cross and not (before in OK_BEFORE and after in OK_AFTER):
            out.append(m.group(0))
    return out


class GiteaRefs(unittest.TestCase):
    def test_glued_punctuation_gets_spaces(self):
        self.assertEqual(gitea_refs("（#1490 尚未实）"), "（ #1490 尚未实）")
        self.assertEqual(gitea_refs("未包含 #1462），"), "未包含 #1462 ），")

    def test_word_glued_and_its_range_are_defused(self):
        self.assertEqual(gitea_refs("AI#71–#82 与 #1120–#1122"), "AI＃71–＃82 与 #1120 – #1122")
        self.assertEqual(gitea_refs("PR#409。"), "PR＃409。")

    def test_number_after_a_reference_is_defused(self):
        self.assertEqual(gitea_refs("PR #1491 2026"), "PR ＃1491 2026")

    def test_valid_forms_stay(self):
        for text in ("Closes #5\n", "Calculation-Studio/AI#72 ok", "(#3) [#4] '#5'", "#6, #7."):
            self.assertEqual(gitea_refs(text), text)

    def test_output_passes_the_check(self):
        text = "AI#72 评测，（#1490）、#1462）`x` PR#9 #12 2026 a/b#3）"
        self.assertTrue(bad(text))
        self.assertEqual(bad(gitea_refs(text)), [])


class MergeBody(unittest.TestCase):
    def test_merge_sends_a_fixed_copy_of_the_conclusion(self):
        tmp = Path(tempfile.mkdtemp())
        conclusion = tmp / "conclusion.md"
        conclusion.write_text("见 AI#72（#1490）")
        calls = []

        class Done:
            returncode, stdout, stderr = 0, "merged", ""

        priv = Privileged(None, {"gitea_py": "gitea.py", "workspace": str(tmp)}, tmp, False,
                          run=lambda cmd, **kw: calls.append(cmd) or Done())
        ok, _ = priv.merge("O/R", 7, "a" * 40, str(conclusion))
        self.assertTrue(ok)
        body = Path(calls[0][calls[0].index("--body-file") + 1])
        self.assertEqual(body.read_text(), "见 AI＃72（ #1490 ）")
        self.assertEqual(conclusion.read_text(), "见 AI#72（#1490）")
        self.assertTrue(json.loads((tmp / "actions.jsonl").read_text().splitlines()[0])["kind"] == "merge")


if __name__ == "__main__":
    unittest.main()
