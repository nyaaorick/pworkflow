"""prompts: the role prompts carry the paths, the rules and the output contract."""
from __future__ import annotations

import copy
import json
import unittest

from pwf import prompts

SPEC = "/work/spec/abc123"
WT = "/work/Client-P1-wt"
RUN = "/run/chain/P1"
BASE_SHA, HEAD_SHA = "a" * 40, "b" * 40


def make_ctx():
    return {
        "chain": "CalcStudio/Client#1200",
        "root_title": "【Agent Hub-AH】代理中心",
        "pr": {"id": "P1", "repo": "CalcStudio/Client", "issues": [1124, 1125], "branch": "feat/ah02-hub-api",
               "title": "代理中心接口", "after": [], "group": "hub", "files": ["src/hub/", "server/hub.ts"],
               "cli": "", "model": "", "attempt": 1, "notes": "NOTES-MARK 先做接口再做界面"},
        "issues": [{"ref": "CalcStudio/Client#1124", "title": "标题一", "body": "BODY-ONE 验收：能列出代理"},
                   {"ref": "CalcStudio/Client#1125", "title": "标题二", "body": "BODY-TWO 验收：能停止代理"}],
        "worktree": WT, "branch": "feat/ah02-hub-api", "base": "main", "rundir": RUN,
        "spec_tree": SPEC, "memory": "LESSON-MARK 先跑 lint 再提交", "plan_summary": "PLAN-MARK P2 依赖 P1",
    }


def reviewer_ctx():
    ctx = make_ctx()
    ctx["versions"] = [{"repository": "CalcStudio/Client", "number": 7, "base_sha": BASE_SHA, "head_sha": HEAD_SHA}]
    ctx["head_sha"], ctx["base_sha"] = HEAD_SHA, BASE_SHA
    return ctx


def manager_ctx():
    return {"chain": "CalcStudio/Client#1200", "snapshot_path": "/run/chain/snapshot.json", "memory": "LESSON-MARK",
            "pwf": "python3 -m pwf", "skills_dir": "/Users/x/pworkflow/skills", "spec_tree": SPEC,
            "plan_schema": "SCHEMA-MARK {\"v\":1,\"prs\":[]}"}


ALL_EVENTS = ["start", "issues-changed", "retro:P1", "insertion:812", "triage:P2", "question:P3", "main-red"]


class Base(unittest.TestCase):
    def assertAll(self, text, *needles):
        for needle in needles:
            self.assertIn(needle, text)


class SharedWorkerRulesTest(Base):
    """What every implementing prompt (implementer, repair) must carry."""

    def prompts(self):
        ctx = make_ctx()
        return {"implementer": prompts.implementer(ctx),
                "repair-review": prompts.repair(ctx, "review", "DETAILS-MARK"),
                "repair-ci": prompts.repair(ctx, "ci", "DETAILS-MARK"),
                "repair-conflict": prompts.repair(ctx, "conflict", "DETAILS-MARK")}

    def test_paths_and_ids_of_ctx(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, WT, "feat/ah02-hub-api", "origin/main", RUN + "/pr.md", RUN + "/question.md",
                               "CalcStudio/Client#1200", "代理中心", "P1")

    def test_spec_skill_paths_and_agents_md(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, SPEC + "/skills/start-task/SKILL.md", SPEC + "/skills/fix-bug/SKILL.md",
                               SPEC + "/skills/subagent-driven-development/SKILL.md",
                               SPEC + "/skills/finish-task/SKILL.md", "AGENTS.md")

    def test_issues_memory_plan_and_notes(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, "CalcStudio/Client#1124", "标题一", "BODY-ONE", "CalcStudio/Client#1125",
                               "BODY-TWO", "LESSON-MARK", "PLAN-MARK", "NOTES-MARK")

    def test_english_output_rule(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertIn("English", text)

    def test_closes_rule_one_line_per_issue(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, "Closes #1124", "Closes #1125")

    def test_forbidden_actions(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, "git add -A", "Never push", "Gitea", "force", "rewrite history",
                               "other branches")
                self.assertNotIn("Feishu", text)
                self.assertNotIn("lead_dm", text)

    def test_out_of_scope_contract_changes_go_to_question_md(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, "contract", "cross-repository", "question.md")

    def test_free_port_and_targeted_checks(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, "free port", "AGENTS.md", ".gitea/workflows")

    def test_host_platform_only_verification_rule(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, "Multi-platform verification", "current host platform", "non-host platform")

    def test_sub_agent_worktrees(self):
        for name, text in self.prompts().items():
            with self.subTest(name):
                self.assertAll(text, WT + ".sub-<n>", "integrate", "remove")

    def test_ctx_must_carry_the_structural_keys(self):
        for key in ("pr", "issues", "worktree", "branch", "rundir", "spec_tree", "chain", "base"):
            ctx = make_ctx()
            del ctx[key]
            with self.subTest(key):
                with self.assertRaises(ValueError) as cm:
                    prompts.implementer(ctx)
                self.assertIn(key, str(cm.exception))

    def test_text_extras_may_be_missing(self):
        ctx = make_ctx()
        for key in ("memory", "plan_summary", "root_title"):
            del ctx[key]
        text = prompts.implementer(ctx)
        self.assertIn(WT, text)

    def test_ctx_is_not_modified(self):
        ctx = make_ctx()
        before = copy.deepcopy(ctx)
        prompts.implementer(ctx)
        prompts.repair(ctx, "ci", "d")
        self.assertEqual(ctx, before)


class ImplementerTest(Base):
    def setUp(self):
        self.text = prompts.implementer(make_ctx())

    def test_task_is_to_deliver_the_issues_on_the_branch(self):
        self.assertAll(self.text, "implementer", "deliver", "Issues")

    def test_pr_md_contract(self):
        self.assertAll(self.text, "Line 1", "title", "Related issues", "Changes", "Verification", ".gitea/",
                       "pull request template", "one `Closes #n` line per Issue")

    def test_start_task_only_where_the_spec_has_it(self):
        """Company Spec ships the start-task skill; a personal (GitHub) chain has none to follow."""
        self.assertIn("then follow start-task", self.text)
        self.assertNotIn("start-task", prompts.implementer({**make_ctx(), "platform": "github", "spec_guidance": []}))

    def test_cross_repo_remote_issue_ref_uses_full_form(self):
        ctx = make_ctx()
        ctx["issues"][1]["ref"] = "CalcStudio/Server#9"
        self.assertAll(prompts.implementer(ctx), "Closes #1124", "Closes CalcStudio/Server#9")

    def test_partial_issues_use_part_of_instead_of_closes(self):
        ctx = make_ctx()
        ctx["partial_issues"] = [1124]
        text = prompts.implementer(ctx)
        self.assertIn("Part of #1124", text)
        self.assertNotIn("Closes #1124", text)
        self.assertIn("Closes #1125", text)

    def test_question_md_stops_without_pr_md(self):
        self.assertAll(self.text, "question.md", "stop without writing pr.md", "path", "decide")

    def test_question_md_also_for_a_review_against_scope_or_an_undone_repair(self):
        """A worker hands these to the manager instead of repairing in a loop."""
        self.assertAll(self.text, "contradicts the accepted scope", "undoes a verified repair", "decision needed")

    def test_commits_by_path_and_resumes(self):
        self.assertAll(self.text, "Commit by path", "earlier session")

    def test_finish_task_is_verification_only(self):
        self.assertAll(self.text, "verification part only")

    def test_no_repair_text(self):
        self.assertNotIn("already has an open PR", self.text)


class RepairTest(Base):
    def test_frame_says_the_pr_is_open_and_pr_md_stays(self):
        for kind in ("review", "ci", "conflict"):
            text = prompts.repair(make_ctx(), kind, "D")
            with self.subTest(kind):
                self.assertAll(text, "already has an open PR", "pr.md", "scope changed")

    def test_review_kind(self):
        text = prompts.repair(make_ctx(), "review", "REVIEW-BLOCKER 空输入未处理")
        self.assertAll(text, "REVIEW-BLOCKER 空输入未处理", "blockers", "review")

    def test_ci_kind(self):
        text = prompts.repair(make_ctx(), "ci", "lint https://gitea/x/actions/runs/9")
        self.assertAll(text, "lint https://gitea/x/actions/runs/9", ".gitea/workflows/ci.yml", "Reproduce",
                       "CI failed")

    def test_conflict_kind(self):
        text = prompts.repair(make_ctx(), "conflict", "CONFLICT-DETAIL")
        self.assertAll(text, "git merge origin/main", "already fetched", "never rebase", "force", "CONFLICT-DETAIL")

    def test_each_kind_has_only_its_own_task(self):
        ci = prompts.repair(make_ctx(), "ci", "d")
        conflict = prompts.repair(make_ctx(), "conflict", "d")
        review = prompts.repair(make_ctx(), "review", "d")
        self.assertNotIn("git merge origin/main", ci + review)
        self.assertNotIn("CI failed", conflict + review)

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            prompts.repair(make_ctx(), "lint", "d")

    def test_base_is_configurable(self):
        ctx = make_ctx()
        ctx["base"] = "develop"
        self.assertIn("git merge origin/develop", prompts.repair(ctx, "conflict", "d"))


class ReviewerTest(Base):
    def setUp(self):
        self.instructions = "INSTRUCTIONS-MARK\nCompare the Issue's acceptance criteria.\n{\"ISSUE\": \"O/R#1\"}\n"
        self.text = prompts.reviewer(reviewer_ctx(), self.instructions, "/run/chain/P1/report.json",
                                     "/run/chain/P1/conditions.json")

    def test_embeds_the_instructions_verbatim(self):
        self.assertIn(self.instructions, self.text)

    def test_both_output_paths(self):
        self.assertAll(self.text, "/run/chain/P1/report.json", "/run/chain/P1/conditions.json")

    def test_diff_command_and_worktree(self):
        self.assertAll(self.text, WT, f"git diff {BASE_SHA}...{HEAD_SHA}", "read-only")

    def test_versions_to_copy_into_the_report(self):
        self.assertIn(json.dumps(reviewer_ctx()["versions"], ensure_ascii=False), self.text)

    def test_independent_and_forbidden_actions(self):
        self.assertAll(self.text, "independent reviewer", "did not implement", "Never modify files", "commit",
                       "push", "Gitea")
        self.assertNotIn("Feishu", self.text)
        self.assertNotIn("lead_dm", self.text)

    def test_report_schema_contract(self):
        self.assertAll(self.text, "exactly four fields", "versions", "acceptance", "blockers", "evidence",
                       "met", "unmet", "unverified", "concrete blocker")

    def test_conditions_contract(self):
        self.assertAll(self.text, "title", "body", "100", "[]", "non-blocking", "English",
                       "acceptance is met and blockers are empty")

    def test_checks_and_spec_review_skill(self):
        self.assertAll(self.text, "Run the relevant checks", SPEC + "/skills/review/SKILL.md", "LESSON-MARK")

    def test_host_platform_only_verification_rule(self):
        self.assertAll(self.text, "Multi-platform verification", "current host platform", "never fail or mark unverified")

    def test_head_must_match(self):
        self.assertAll(self.text, "rev-parse HEAD", HEAD_SHA)

    def test_issues_listed(self):
        self.assertAll(self.text, "CalcStudio/Client#1124", "标题一", "CalcStudio/Client#1125")

    def test_ctx_needs_review_keys(self):
        for key in ("versions", "head_sha", "base_sha", "worktree"):
            ctx = reviewer_ctx()
            del ctx[key]
            with self.subTest(key):
                with self.assertRaises(ValueError):
                    prompts.reviewer(ctx, "x", "r.json", "c.json")


class ManagerTest(Base):
    def setUp(self):
        self.text = prompts.manager(manager_ctx(), ALL_EVENTS)

    def test_ctx_paths(self):
        self.assertAll(self.text, "CalcStudio/Client#1200", "/run/chain/snapshot.json", "LESSON-MARK", "SCHEMA-MARK",
                       SPEC + "/docs/collaboration/workflow.md")

    def test_pworkflow_skill_files(self):
        base = "/Users/x/pworkflow/skills"
        self.assertAll(self.text, base + "/pwf-plan/SKILL.md", base + "/pwf-retro/SKILL.md",
                       base + "/pwf-triage/SKILL.md", "before acting")

    def test_every_command_is_listed_with_the_prefix(self):
        for cmd in ("snapshot", "api METHOD PATH [--data FILE]", "plan-put FILE --summary TEXT",
                    "ack COMMENT_ID [--note TEXT]", "child-new --title T --body-file F", "child-add N",
                    "attention N --text T", "memory-add --text T", "memory-merge ID [ID...] --text T",
                    "retro-done PRID [--note T]"):
            with self.subTest(cmd):
                self.assertIn("python3 -m pwf " + cmd, self.text)

    def test_pwf_prefix_comes_from_ctx(self):
        ctx = manager_ctx()
        ctx["pwf"] = "/venv/bin/python -m pwf"
        self.assertIn("/venv/bin/python -m pwf snapshot", prompts.manager(ctx, ["start"]))

    def test_events_listed_and_each_kind_explained(self):
        for event in ALL_EVENTS:
            self.assertIn(event, self.text)
        self.assertAll(self.text, "start", "issues-changed", "retro:<id>", "insertion:<comment id>", "triage:<id>",
                       "question:<id>", "main-red")

    def test_event_semantics(self):
        self.assertAll(self.text, "memory-add", "retro-done <id>", "ack <id>", "wins over the plan", "attention",
                       "bump", "attempt", "re-cut", "remove", "forward-fix", "revert", "two failed")

    def test_plan_rules(self):
        self.assertAll(self.text, "800 to 1200 changed lines", "without tests", "`hold`", "oversize:<id>", "size-ok", "Shared foundations first", "in parallel", "group", "files", "after",
                       "no stacking", "parallel", "worker sessions")

    def test_authority_and_english_comments(self):
        self.assertAll(self.text, "English", "split", "close", "rewrite", "narrow", "own Issue",
                       "pwf/managed")

    def test_host_platform_only_verification_rule(self):
        self.assertAll(self.text, "Multi-platform verification", "current host platform", "never raise `pwf/attention`")

    def test_plan_put_is_last(self):
        self.assertAll(self.text, "plan-put", "last", "basis")

    def test_never_implements_and_finishes_by_exiting(self):
        self.assertAll(self.text, "Never implement", "exit")

    def test_environment_note(self):
        self.assertAll(self.text, "PWF_CHAIN", "PWF_CONFIG")

    def test_events_are_required(self):
        with self.assertRaises(ValueError):
            prompts.manager(manager_ctx(), [])

    def test_unknown_event_is_shown_not_fatal(self):
        text = prompts.manager(manager_ctx(), ["start", "weird:1"])
        self.assertIn("weird:1", text)

    def test_ctx_needs_its_keys(self):
        for key in ("chain", "snapshot_path", "pwf", "skills_dir", "spec_tree", "plan_schema"):
            ctx = manager_ctx()
            del ctx[key]
            with self.subTest(key):
                with self.assertRaises(ValueError):
                    prompts.manager(ctx, ["start"])

    def test_memory_may_be_empty(self):
        ctx = manager_ctx()
        ctx["memory"] = ""
        self.assertIn("none yet", prompts.manager(ctx, ["start"]))

    def test_personal_chains_move_the_rules_to_spec_first_and_company_never(self):
        rule = "Every project keeps its Spec in `spec/`"
        base = dict(manager_ctx(), platform="github", spec_repo="me/App", spec_sha="a" * 40, spec_guidance=[])
        for folder, shown in (("docs", True), ("spec", True), ("handbook", False), ("", False)):
            self.assertEqual(rule in prompts.manager({**base, "spec_dir": folder}, ["start"]), shown, folder)
        self.assertNotIn(rule, prompts.manager(manager_ctx(), ["start"]))


if __name__ == "__main__":
    unittest.main()


class InRepositorySpecPromptTest(Base):
    """Personal prompts name a Spec kept in the repository's own `spec/`, and tell the reviewer that the PR's own edits
    to it are judged, not obeyed; the same prompts without `spec_dir` are unchanged."""

    REQUEST = {"SPEC_SHA": "c" * 40, "PR": 7, "ACCEPTANCE": "验收"}

    def personal(self, **extra):
        ctx = reviewer_ctx()
        ctx.update(platform="github", spec_repo="me/App", spec_sha="c" * 40, spec_tree="/w/spec/me__App/c~spec",
                   spec_guidance=["/w/spec/me__App/c~spec/README.md", "/w/spec/me__App/c~spec/spec/roadmap.md"],
                   **extra)
        return ctx

    def test_the_reviewer_judges_the_prs_own_spec_changes_against_the_claimed_spec(self):
        text = prompts.local_reviewer(self.personal(spec_dir="spec"), self.REQUEST, "/r.json", "/c.json")
        self.assertAll(text, "the `spec/` directory of me/App at `cccccccccccc`",
                       "/w/spec/me__App/c~spec/spec/roadmap.md", "never against the PR's own `spec/`",
                       "relaxes a rule this PR would otherwise break")
        self.assertNotIn("change it only where", text)                       # the reviewer edits nothing
        whole = prompts.local_reviewer(self.personal(), self.REQUEST, "/r.json", "/c.json")
        self.assertNotIn("spec/` directory", whole)
        self.assertNotIn("never against the PR's own", whole)
        self.assertIn("personal Spec me/App at `cccccccccccc`, checked out at", whole)

    def test_the_implementer_follows_the_claimed_copy_and_edits_its_own_spec_only_when_asked(self):
        text = prompts.implementer(self.personal(spec_dir="spec"))
        self.assertAll(text, "a read-only copy at /w/spec/me__App/c~spec", "Your worktree's own `spec/` may be newer")

    def test_the_manager_is_pointed_at_the_copy_without_the_editing_rule(self):
        ctx = {**manager_ctx(), "platform": "github", "spec_repo": "me/App", "spec_dir": "spec", "spec_sha": "c" * 40,
               "spec_guidance": ["/w/spec/me__App/c~spec/spec/roadmap.md"]}
        text = prompts.manager(ctx, ["start"])
        self.assertIn("the `spec/` directory of me/App at `cccccccccccc`", text)
        self.assertNotIn("change it only where", text)


class ReviewerShareTest(Base):
    """The personal reviewer judges a plan PR on its share when the plan splits an Issue across PRs."""

    REQUEST = {"SPEC_SHA": "c" * 40, "PR": 8, "ACCEPTANCE": "1. index under 50 ms"}

    def ctx(self, **extra):
        ctx = reviewer_ctx()
        ctx.update(platform="github", spec_repo="me/App", spec_sha="c" * 40, spec_tree="/w/spec/me__App/c~spec",
                   spec_guidance=["/w/spec/me__App/c~spec/README.md"], **extra)
        ctx["pr"] = {**ctx["pr"], "id": "P1", "title": "shared test stand-in", "notes": "only the in-memory Dexie stand-in"}
        return ctx

    def test_a_partial_pr_is_judged_on_its_part(self):
        text = prompts.local_reviewer(self.ctx(partial_issues=[3], plan_summary="- P6 search index (issues [3], after ['P1']): not started"),
                                      self.REQUEST, "/r.json", "/c.json")
        self.assertAll(text, "Plan PR P1: shared test stand-in", "Manager's brief: only the in-memory Dexie stand-in",
                       "The plan splits #3 across several PRs", "- P6 search index", "is not a blocker here",
                       "A regression always is", "still works as it did at the base",
                       "every acceptance criterion in this PR's share")
        self.assertNotIn("every acceptance criterion applies", text)

    def test_a_pr_that_delivers_its_issues_whole_is_judged_on_all_of_them(self):
        text = prompts.local_reviewer(self.ctx(), self.REQUEST, "/r.json", "/c.json")
        self.assertIn("on GitHub in English, the chain's language", text)
        self.assertIn("It delivers all of its Issues: every acceptance criterion applies.", text)
        self.assertNotIn("is not a blocker here", text)

    def test_the_company_reviewer_is_unchanged(self):
        text = prompts.reviewer(reviewer_ctx(), "instructions", "/r.json", "/c.json")
        self.assertNotIn("This PR's share", text)


class ChainLanguageTest(Base):
    """English is the default for agent-authored prose, and root markers can set a language."""

    def test_root_marker_selects_the_language(self):
        self.assertEqual(prompts.chain_language("## Goal\n\nno marker"), "English")
        self.assertEqual(prompts.chain_language(""), "English")
        self.assertEqual(prompts.chain_language("x\n<!-- pwf:language lang=en -->\n"), "English")
        self.assertEqual(prompts.chain_language("<!-- pwf:language lang=Brazilian_Portuguese -->"),
                         "Brazilian Portuguese")

    def test_english_chain_prompts_carry_no_chinese_rule(self):
        ctx, rctx, mctx = make_ctx(), reviewer_ctx(), manager_ctx()
        for c in (ctx, rctx, mctx):
            c["language"] = "English"
        texts = {"implementer": prompts.implementer(ctx),
                 "repair-review": prompts.repair(ctx, "review", "DETAILS-MARK"),
                 "reviewer": prompts.reviewer(rctx, "INSTRUCTIONS-MARK", "/r/report.json", "/r/conditions.json"),
                 "manager": prompts.manager(mctx, ALL_EVENTS)}
        for name, text in texts.items():
            with self.subTest(name):
                self.assertIn("in English, the chain's language", text)
                self.assertNotIn("Chinese", text)
        self.assertAll(texts["implementer"], "### Related issues", "### Changes", "### Verification",
                       "Closes #1124", "Closes #1125")
        self.assertNotIn("关联工单", texts["implementer"])
