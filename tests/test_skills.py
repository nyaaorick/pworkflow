"""skills: each pworkflow skill is a real SKILL.md with valid frontmatter, content and a bounded size."""
from __future__ import annotations

import unittest
from pathlib import Path

SKILLS = Path(__file__).resolve().parent.parent / "skills"
EXPECTED = ("pwf-escort", "pwf-plan", "pwf-retro", "pwf-triage")
MAX_LINES = 120


def frontmatter(text: str) -> dict:
    """The `key: value` pairs between the opening and closing `---` lines; {} when there is no block."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        key, sep, value = line.partition(":")
        if sep and key and not key[0].isspace():
            fields[key.strip()] = value.strip().strip("\"'")
    return {}                                   # never closed


class SkillsTest(unittest.TestCase):
    def skills(self):
        return sorted(p for p in SKILLS.iterdir() if p.is_dir())

    def test_the_four_skills_exist(self):
        self.assertLessEqual(set(EXPECTED), {p.name for p in self.skills()})

    def test_each_skill_file(self):
        for folder in self.skills():
            with self.subTest(folder.name):
                path = folder / "SKILL.md"
                self.assertTrue(path.is_file(), f"{path} is missing")
                text = path.read_text(encoding="utf-8")
                meta = frontmatter(text)
                self.assertEqual(meta.get("name"), folder.name, "frontmatter name must equal the directory")
                self.assertTrue(meta.get("description"), "frontmatter needs a description")
                self.assertNotIn("Placeholder.", text)
                lines = len(text.splitlines())
                self.assertLess(lines, MAX_LINES, f"{lines} lines")

    def test_no_skill_tells_the_manager_to_close_a_pr(self):
        for name in ("pwf-escort", "pwf-plan", "pwf-triage"):
            text = (SKILLS / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("Never close a PR; only a person does.", text)
            self.assertNotRegex(text, r"close (it|its open PR) with a comment")

    def test_notice_keeps_both_licenses(self):
        text = (SKILLS / "NOTICE").read_text(encoding="utf-8")
        self.assertEqual(text.count("Permission is hereby granted"), 2)
        self.assertEqual(text.count("Copyright (c) 2026 Lauren Tan"), 2)


if __name__ == "__main__":
    unittest.main()
