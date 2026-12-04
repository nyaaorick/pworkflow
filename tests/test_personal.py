"""The personal profile end to end: the real GitHub client over the GitHub REST fake, local bare Git remotes, real
sessions running fake CLIs, the real local verification step and the real privileged merge. No remote CI.

Covered: a two-Issue chain (the second blocked by the first) from claim to the root closed, merged with squash on
the reviewed head; a head that moves after a passing review runs local CI and only the new head merges; a
repository rule that wants an approval holds the merge until someone else approves; plus the merge gates of
`state.decide` and the privileged merge in isolation."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from pwf import markers, ops, reviewflow
from pwf.act import Privileged
from pwf.github import GitHub
from pwf.loop import Loop
from pwf.model import Policy
from pwf.notify import Notifier

from .fake_github import API, FakeGitHub
from .test_state import HEAD, OLD, OP, child, go, kinds, only, passed, plan_pr, pull, rev, snap

REPO, SPEC, APP_SPEC = "me/App", "me/Spec", "me/AppSpec"

FAKE_CLI = r"""#!/bin/sh
cat > /dev/null
case "$PWF_SESSION" in
  impl:*)
    if [ -f "$PWF_PRDIR/../../empty-worker" ]; then
      git -c user.name=t -c user.email=t@example.com commit --allow-empty -qm "no work"
      echo "no change" > "$PWF_PRDIR/pr.md"
      exit 0
    fi
    if [ -n "$PWF_REPAIR_DIR" ] && [ -f "$PWF_PRDIR/../../empty-repair-once" ]; then
      rm "$PWF_PRDIR/../../empty-repair-once"
      git -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m "empty repair"
      exit 0
    fi
    if [ -f "$PWF_PRDIR/../../big-once" ]; then             # five lines of code; the .txt and test file do not count
      rm -f "$PWF_PRDIR/../../big-once"
      mkdir -p src tests
      printf '1\n2\n3\n4\n5\n' > src/big.py
      printf '1\n2\n3\n4\n5\n6\n' > tests/test_big.py
      git add -- src/big.py tests/test_big.py
    fi
    echo "$PWF_SESSION" >> "work-$(echo "$PWF_SESSION" | tr ':' '-').txt"
    git add -- work-*.txt
    if [ -f "$PWF_PRDIR/../../edit-spec-once" ]; then        # this PR also changes the repository's own Spec
      rm -f "$PWF_PRDIR/../../edit-spec-once"
      echo "rule 2 (added by $PWF_SESSION)" >> spec/rules.md
      git add -- spec/rules.md
    fi
    git -c user.name=t -c user.email=t@example.com commit -qm "work $PWF_SESSION"
    if [ -n "$PWF_REPAIR_DIR" ]; then
      echo "Fixed the invalid return and checked the caller." > "$PWF_REPAIR_DIR/$(git rev-parse HEAD).md"
    fi
    printf '实现 %s\n## 关联工单\n\n## 改动说明\n\n## 验证结果\n' "$PWF_SESSION" > "$PWF_PRDIR/pr.md" ;;
  review:*)
    python3 -I - "$PWF_REVIEW_DIR" <<'PY'
import json, pathlib, subprocess, sys
d = pathlib.Path(sys.argv[1])
req = json.loads((d / "request.json").read_text())
if (d.parents[2] / "missing-report").exists():
    sys.exit(0)
if (d.parents[2] / "needs-device").exists():
    pathlib.Path(req["QUESTION_FILE"]).write_text("Need receiver device observation for acceptance.")
    sys.exit(0)
flag = d.parents[2] / "move-head-once"                  # <rundir>/prs/<id>/review-<sha>
if flag.exists():                                       # a late commit lands after the review looked at the head
    flag.unlink()
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
                    "--allow-empty", "-m", "late change"], check=True)
fail = d.parents[2] / "fail-once"
always = (d.parents[2] / "fail-always").exists() and d.parents[0].name == "P1"
blockers = ["Invalid return in the changed caller."] if fail.exists() or always else []
if blockers and not always:
    fail.unlink()
step = d.parents[2] / "next-step"
if blockers and step.exists():
    (d / "action.json").write_text(step.read_text())
    step.unlink()
(d / "report.json").write_text(json.dumps({
    "head_sha": req["HEAD_SHA"], "spec_sha": req["SPEC_SHA"], "verdict": "FAIL" if blockers else "PASS",
    "summary": "fake reviewer: review complete.", "blockers": blockers,
    "evidence": ["Checked the changed file " + subprocess.check_output(
        ["git", "diff", "--name-only", req.get("REPAIR", {}).get("previous_head", req["BASE_SHA"]), req["HEAD_SHA"]],
        text=True).strip().splitlines()[-1]]}))
(d / "conditions.json").write_text("[]")
PY
    ;;
esac
exit 0
"""


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which("git"), "git not available")
class PersonalEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.remotes = self.tmp / "remotes"
        seeds = {REPO: {"README.md": "app\n", "spec/rules.md": "rule 1\n", "src/app.py": "code\n"},
                 SPEC: {"AGENTS.md": "personal rules\n", "skills/review/SKILL.md": "review like this\n"},
                 APP_SPEC: {"CLAUDE.md": "this project's own rules\n"}}
        for name, files in seeds.items():
            bare = self.remotes / f"{name}.git"
            git("init", "-q", "--bare", "-b", "main", str(bare))
            src = self.tmp / "seed" / name
            git("init", "-q", "-b", "main", str(src))
            for rel, text in files.items():
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text(text)
            git("add", "-A", cwd=src)
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "seed", cwd=src)
            git("push", "-q", str(bare), "main", cwd=src)
        self.spec_sha = self.head(SPEC, "main")
        self.fake = FakeGitHub(login=OP, heads=self.head, squash=self.squash)
        for name in seeds:
            self.fake.repo(name)
        gh = GitHub(API, "tok", transport=self.fake)
        root = gh.create_issue(REPO, "【PS】个人链", "root", labels=["pwf/chain", "pwf/go"])["number"]
        self.a = gh.create_issue(REPO, "【PS-01】一", "验收 一")["number"]
        self.b = gh.create_issue(REPO, "【PS-02】二", "验收 二")["number"]
        for n in (self.a, self.b):
            gh.add_dependency(REPO, root, REPO, n)
        gh.add_dependency(REPO, self.b, REPO, self.a)            # B is blocked by A
        cli = self.tmp / "fakecli.sh"
        cli.write_text(FAKE_CLI)
        cli.chmod(0o755)
        secrets = self.tmp / "personal-secrets.json"
        secrets.write_text(json.dumps({"github": {"token": "tok"}}))
        cfg = {"clis": {"fake": {"argv": [str(cli), "{model}"], "limit": "LIMIT-HIT"}},
               "roles": {r: [{"cli": "fake", "model": "m"}] for r in ("manager", "implementer", "reviewer")},
               "timeouts": {"manager": 60, "implementer": 60, "reviewer": 60}, "tick_seconds": 1,
               "profiles": {"personal": {
                   "operator": OP, "secrets_file": str(secrets), "api_url": API, "git_url": f"file://{self.remotes}",
                   "spec_repo": SPEC, "memory_repo": SPEC,
                   "repos": {REPO: {"auto_merge": True, "verify": ["ls work-*.txt", "git log -1 --format=%s"]}}}}}
        self.cfg, self.gh, self.root = cfg, gh, root
        self.attempt, self.brief = 1, ""
        self.start()

    def start(self) -> None:
        """The chain's Ctx and Loop from `self.cfg`, as `pwf run` makes them (bound on the first tick)."""
        path = self.tmp / "config.json"
        path.write_text(json.dumps(self.cfg))
        self.ctx = ops.make_ctx(self.cfg, path, "personal", f"{REPO}#{self.root}", home=self.tmp, forge=self.gh)
        self.notes = []
        self.loop = Loop(self.ctx, notifier=Notifier(self.ctx.cfg, self.ctx.rundir,
                                                     sink=lambda _k, text: self.notes.append(text)))

    def tearDown(self) -> None:
        self.loop.sessions.stop_all()

    # -- the world -------------------------------------------------------------------------------------------------

    def head(self, repo, branch):
        done = subprocess.run(["git", "--git-dir", str(self.remotes / f"{repo}.git"), "rev-parse", "--verify",
                               "--quiet", f"refs/heads/{branch}"], capture_output=True, text=True)
        return done.stdout.strip() or None

    def squash(self, repo, it):
        with tempfile.TemporaryDirectory() as tmp:
            git("clone", "-q", str(self.remotes / f"{repo}.git"), tmp)
            git("merge", "--squash", f"origin/{it['head']['ref']}", cwd=tmp)
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", it["title"], cwd=tmp)
            git("push", "-q", "origin", "HEAD:main", cwd=tmp)
        return self.head(repo, "main")

    def settle(self):
        """Wait for running sessions, then act as the manager for the events it was woken with."""
        deadline = time.time() + 30
        while self.loop.sessions.running() and time.time() < deadline:
            if all(Path(s.exitfile).exists() and Path(s.exitfile).read_text().strip()
                   for s in self.loop.sessions.running().values()):
                break
            time.sleep(0.05)
        manager = self.loop.sessions.running().get("manager")
        if manager:
            for event in manager.kind.split(","):
                if event.startswith("retro:"):
                    ops.retro_done(self.ctx, event.split(":", 1)[1], "复盘: 无")
            plan = {"parallel": 2, "prs": [
                {"id": "P1", "repo": REPO, "issues": [self.a], "branch": "feat/one", "title": "一",
                 "attempt": self.attempt, "notes": self.brief},
                {"id": "P2", "repo": REPO, "issues": [self.b], "branch": "feat/two", "title": "二"}]}
            if manager.kind.find("triage:P1") >= 0:            # this manager always tries once more
                self.attempt += 1
                plan["prs"][0].update(attempt=self.attempt, notes="Use the parser the project already has.")
            ops.plan_put(self.ctx, json.dumps(plan), "计划")

    def run_chain(self, ticks=40, until=None):
        self.loop.bind()
        seen = []
        for _ in range(ticks):
            seen += [(a.kind, a.pr) for a in self.loop.tick()]
            if self.loop.done or (until and until(seen)):
                break
            self.settle()
        return seen

    def merges(self):
        return [(int(c[1].split("/")[-2]), c[3]) for c in self.fake.writes("PUT", r"/pulls/\d+/merge$")]

    def pr_number(self, branch):
        return next(n for n, it in self.fake.repos[REPO]["items"].items() if it.get("head", {}).get("ref") == branch)

    def reviews(self, branch):
        n = self.pr_number(branch)
        return [f for c in self.fake.repos[REPO]["comments"].get(n, []) for k, f in markers.parse(c["body"])
                if k == "review"]

    # -- tests -----------------------------------------------------------------------------------------------------

    def test_chain_without_ci_merges_with_squash_on_the_reviewed_head_and_closes_everything(self) -> None:
        seen = self.run_chain()
        self.assertTrue(self.loop.done, f"chain did not finish: {seen}")
        r = self.fake.repos[REPO]
        self.assertEqual((r["statuses"], r["checks"]), ({}, {}))               # no CI at all
        merges = self.merges()
        self.assertEqual(len(merges), 2)
        for (n, body), branch in zip(merges, ("feat/one", "feat/two")):
            self.assertEqual(body["merge_method"], "squash")
            self.assertTrue(body["commit_title"].endswith(f"(#{n})"))
            (review,) = self.reviews(branch)
            self.assertEqual((review["verdict"], review["sha"], review["spec"]), ("PASS", body["sha"], self.spec_sha))
            self.assertEqual(r["items"][n]["head"]["sha"], body["sha"])
        # B was claimed only after A was delivered and closed (its native blocker)
        order = [k for k in seen if k[0] in ("merge", "start_impl")]
        self.assertLess(order.index(("merge", "P1")), order.index(("start_impl", "P2")))
        for n in (self.a, self.b):
            self.assertEqual(r["items"][n]["state"], "closed")
            (claim,) = [f for c in r["comments"][n] for k, f in markers.parse(c["body"]) if k == "taken"]
            self.assertEqual((claim["spec"], claim["profile"]), (self.spec_sha, "personal"))
        self.assertEqual(r["items"][self.root]["state"], "closed")
        verify = sorted(self.ctx.rundir.glob("prs/*/ci/verify.json"))
        self.assertEqual(len(verify), 2)
        self.assertTrue(all(json.loads(v.read_text())["ok"] for v in verify))
        main_log = git("--git-dir", str(self.remotes / f"{REPO}.git"), "log", "--format=%s", "main")
        self.assertEqual(main_log.splitlines()[:3], ["实现 impl:P2", "实现 impl:P1", "seed"])   # one commit per PR
        bare = str(self.remotes / f"{REPO}.git")
        self.assertNotIn("review.py", git("--git-dir", bare, "ls-tree", "-r", "--name-only", "main"))   # nothing added
        for prompt in (self.ctx.rundir / "sessions").glob("review_*.prompt"):
            text = prompt.read_text()
            self.assertIn("one or two highest-risk", text)
            self.assertIn("question.md", text)
            self.assertNotIn("<plan>", text)
            self.assertNotIn("<memory>", text)
        self.assertEqual(self.notes, [])

    def test_scaffold_does_not_turn_an_empty_worker_delivery_into_a_pr(self) -> None:
        (self.ctx.rundir / "empty-worker").touch()
        actions = self.run_chain(ticks=6)
        self.assertNotIn(("push_open_pr", "P1"), actions)
        self.assertIsNone(self.head(REPO, "feat/one"))
        path = self.ctx.work.worktree_path(REPO, "feat/one")
        self.assertFalse(list(path.rglob("review.py")))

    def test_custom_review_script_is_pinned_through_conclusion(self) -> None:
        src = self.tmp / "seed" / REPO
        remote = str(self.remotes / f"{REPO}.git")
        gate = src / "spec/review.py"
        gate.write_text("from pathlib import Path\nimport sys\n"
                        "with Path(sys.argv[2]).with_name('calls').open('a') as log: print(sys.argv[1], file=log)\n"
                        "print('Inspect the startup callback.' if sys.argv[1] == 'prepare' else '{\"verdict\":\"PASS\"}')\n")
        (gate.parent / "README.md").write_text("Project review standards.")
        git("add", "spec/README.md", cwd=src)
        personal = self.cfg["profiles"]["personal"]
        del personal["spec_repo"]
        personal.pop("memory_repo")
        self.start()
        def commit_gate(message):
            git("add", "spec/review.py", cwd=src)
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", message, cwd=src)
        commit_gate("original project gate")
        gate_base = git("rev-parse", "HEAD", cwd=src)
        git("push", "-q", remote, "main", cwd=src)
        git("switch", "-qc", "feat/one", cwd=src)
        gate.write_text("raise RuntimeError('candidate gate executed')\n")
        commit_gate("propose project gate update")
        candidate = git("rev-parse", "HEAD", cwd=src)
        git("push", "-q", remote, "feat/one", cwd=src)
        self.gh.create_pr(REPO, "feat/one", "main", "Existing PR", "")
        self.run_chain(until=lambda _: "review:P1" in self.loop.sessions.running())
        git("switch", "-q", "main", cwd=src)
        gate.write_text("raise RuntimeError('later base gate executed')\n")
        commit_gate("update gate after prepare")
        git("push", "-q", remote, "main", cwd=src)
        self.settle()
        self.loop.tick()
        d = self.loop.review_dir("P1", candidate, 1)
        self.assertEqual((d / "calls").read_text().splitlines(), ["prepare", "conclude"])
        self.assertEqual(json.loads((d / "request.json").read_text())["BASE_SHA"], gate_base)
        self.assertEqual(self.reviews("feat/one")[0]["verdict"], "PASS")
        self.assertEqual(self.head(REPO, "feat/one"), candidate)
        prompt, = (self.ctx.rundir / "sessions").glob("review_P1-*.prompt")
        self.assertIn("Inspect the startup callback.", prompt.read_text())

    def test_generated_gate_rejects_generic_evidence_before_publishing(self) -> None:
        self.run_chain(until=lambda _: "review:P1" in self.loop.sessions.running())
        self.settle()
        d, = self.ctx.rundir.glob("prs/P1/review-*")
        report = d / "report.json"
        data = json.loads(report.read_text())
        data["evidence"] = ["looks good"]
        report.write_text(json.dumps(data))
        self.loop.tick()
        self.assertTrue(list(d.glob("report.invalid.*.json")))
        self.assertEqual(self.reviews("feat/one"), [])
        self.assertEqual(self.merges(), [])

    def test_empty_reviewer_output_uses_existing_failure_limit(self) -> None:
        (self.ctx.rundir / "missing-report").touch()
        seen = self.run_chain(until=lambda _: self.loop.local_fails("P1", "reviewer", 1) >= 2)
        self.assertEqual(seen.count(("review", "P1")), 2)
        self.assertEqual(self.reviews("feat/one"), [])
        self.assertEqual(self.merges(), [])

    def test_missing_device_evidence_holds_the_issue_without_another_review(self) -> None:
        (self.ctx.rundir / "needs-device").touch()
        seen = self.run_chain(until=lambda _: bool(self.notes))
        self.assertIn("receiver device observation", self.notes[0])
        self.assertIn("pwf/attention", ops.label_names(self.gh.issue(REPO, self.a)))
        seen += self.run_chain(ticks=3)
        self.assertEqual(seen.count(("review", "P1")), 1)
        self.assertNotIn(("repair", "P1"), seen)
        self.assertEqual(self.merges(), [])

    def test_the_reviewer_reloads_the_local_guide_without_the_full_plan(self) -> None:
        guide = self.tmp / "docs" / "REVIEW.md"
        guide.parent.mkdir()
        guide.write_text("Read only the affected caller.\n", encoding="utf-8")
        self.cfg["profiles"]["personal"]["repos"][REPO]["review_guide"] = str(guide)
        self.start()
        self.run_chain(until=lambda _: bool(self.merges()))
        guide.write_text("Read only the affected lifecycle.\n", encoding="utf-8")
        self.run_chain()
        prompts = sorted((self.ctx.rundir / "sessions").glob("review_*.prompt"))
        first, second = (path.read_text() for path in prompts)
        self.assertIn("Read only the affected caller.", first)
        self.assertIn("Read only the affected lifecycle.", second)
        for prompt in (first, second):
            self.assertIn("git diff --stat", prompt)
            self.assertNotIn("verify.json", prompt)
            self.assertNotIn("<plan>", prompt)
            self.assertNotIn("<memory>", prompt)
        self.assertEqual(len(self.merges()), 2)

    def test_a_repository_with_its_own_spec_is_claimed_reviewed_and_bound_under_that_spec(self) -> None:
        self.cfg["profiles"]["personal"]["repos"][REPO]["spec_repo"] = APP_SPEC
        self.start()
        app_sha = self.head(APP_SPEC, "main")
        self.assertNotEqual(app_sha, self.spec_sha)
        seen = self.run_chain()
        self.assertTrue(self.loop.done, f"chain did not finish: {seen}")
        r = self.fake.repos[REPO]
        for n in (self.a, self.b):
            (claim,) = [f for c in r["comments"][n] for k, f in markers.parse(c["body"]) if k == "taken"]
            self.assertEqual(claim["spec"], app_sha)
        for branch in ("feat/one", "feat/two"):
            (review,) = self.reviews(branch)
            self.assertEqual((review["verdict"], review["spec"]), ("PASS", app_sha))
        requests = sorted(self.ctx.rundir.glob("prs/*/review-*/request.json"))
        self.assertEqual(len(requests), 2)
        for req in requests:
            req = json.loads(req.read_text())
            self.assertEqual((req["SPEC_REPO"], req["SPEC_SHA"]), (APP_SPEC, app_sha))
        trees = sorted(p.name for p in (self.ctx.state_dir / "work" / "spec").iterdir())
        self.assertEqual(trees, ["me__AppSpec"])                                # the profile's Spec never fetched
        binding = json.loads((self.ctx.rundir / "profile.json").read_text())
        self.assertEqual((binding["spec_repo"], binding["spec_branch"]), (APP_SPEC, "main"))
        self.assertEqual(len(self.merges()), 2)

    def test_a_spec_kept_in_the_repository_is_read_at_each_claim_and_a_pr_never_rewrites_its_own(self) -> None:
        personal = self.cfg["profiles"]["personal"]
        del personal["spec_repo"]
        personal.pop("memory_repo")                                            # nothing configured: spec/, own Issues
        src = self.tmp / "seed" / REPO
        (src / "spec" / "REVIEW.md").write_text("Check every changed caller twice.\n")
        git("add", "spec/REVIEW.md", cwd=src)
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "review rules", cwd=src)
        git("push", "-q", str(self.remotes / f"{REPO}.git"), "main", cwd=src)
        self.start()
        (self.ctx.rundir / "edit-spec-once").write_text("")                    # P1 edits spec/rules.md
        seed = self.head(REPO, "main")
        seen = self.run_chain()
        self.assertTrue(self.loop.done, f"chain did not finish: {seen}")
        r = self.fake.repos[REPO]
        claimed = {n: f["spec"] for n in (self.a, self.b) for c in r["comments"][n]
                   for k, f in markers.parse(c["body"]) if k == "taken"}
        after_p1 = git("--git-dir", str(self.remotes / f"{REPO}.git"), "log", "-1", "--format=%H",
                       "--grep", "实现 impl:P1", "main")
        self.assertEqual((claimed[self.a], claimed[self.b]), (seed, after_p1))  # main of the repository at each claim
        for branch, spec in (("feat/one", seed), ("feat/two", after_p1)):
            (review,) = self.reviews(branch)
            self.assertEqual((review["verdict"], review["spec"]), ("PASS", spec))
        requests = [json.loads(q.read_text()) for q in sorted(self.ctx.rundir.glob("prs/*/review-*/request.json"))]
        self.assertEqual([(q["SPEC_REPO"], q["SPEC_DIR"], q["SPEC_SHA"]) for q in requests],
                         [(REPO, "spec", seed), (REPO, "spec", after_p1)])
        copies = self.ctx.state_dir / "work" / "spec"
        self.assertEqual(sorted(x.name for x in copies.iterdir()), ["me__App"])   # the profile's Spec never fetched
        p1_copy, p2_copy = copies / "me__App" / f"{seed}~spec", copies / "me__App" / f"{after_p1}~spec"
        self.assertEqual((p1_copy / "spec" / "rules.md").read_text(), "rule 1\n")   # P1 judged by the rules it found
        self.assertIn("rule 2", (p2_copy / "spec" / "rules.md").read_text())       # P2 by the rules P1 merged
        for copy in (p1_copy, p2_copy):
            self.assertEqual(sorted(str(x.relative_to(copy)) for x in copy.rglob("*") if x.is_file()),
                             ["README.md", "spec/REVIEW.md", "spec/rules.md"])        # no code, no work files
        (prompt,) = self.ctx.rundir.rglob("review_P1-*.prompt")                 # session key review:P1
        text = prompt.read_text()
        self.assertIn(str(p1_copy), text)
        self.assertIn("never against the PR's own `spec/`", text)
        self.assertIn("# This project's review rules (spec/REVIEW.md)\nCheck every changed caller twice.", text)
        self.assertIn("each a non-blocking follow-up", text)                    # a project's rules keep the follow-ups
        memory = [it for it in r["items"].values() if "pwf/memory" in [x["name"] for x in it.get("labels", [])]]
        self.assertEqual((len(memory), self.ctx.cfg["memory_repo"]), (1, REPO))  # lessons: an Issue of this repository
        binding = json.loads((self.ctx.rundir / "profile.json").read_text())
        self.assertEqual((binding["spec_repo"], binding["spec_dir"]), (REPO, "spec"))
        self.assertIn("rule 2", git("--git-dir", str(self.remotes / f"{REPO}.git"), "show", "main:spec/rules.md"))

    def test_a_later_head_runs_placeholder_ci_and_keeps_the_review(self) -> None:
        self.cfg["profiles"]["personal"]["repos"][REPO]["verify"] = []
        self.start()
        (self.ctx.rundir / "move-head-once").write_text("")
        seen = self.run_chain()
        self.assertTrue(self.loop.done, f"chain did not finish: {seen}")
        first, = self.reviews("feat/one")
        merged = dict(self.merges())
        n = self.pr_number("feat/one")
        result = json.loads((self.ctx.rundir / "prs/P1/ci/verify.json").read_text())
        self.assertTrue(result["ok"])
        self.assertTrue((self.ctx.rundir / "local-ci.sh").exists())
        self.assertEqual(merged[n]["sha"], result["request"]["HEAD_SHA"])
        self.assertNotIn(first["sha"], [body["sha"] for _, body in self.merges()])
        self.assertIn(("push_open_pr", "P1"), seen)                            # the late commit was pushed first

    def test_remote_fast_forward_rechecks_candidate_after_green_ci(self) -> None:
        self.run_chain(until=lambda actions: ("check_ci", "P1") in actions)
        initial, = self.reviews("feat/one")
        branch = "feat/one"
        other = self.tmp / "contributor"
        git("clone", "-q", "-b", branch, str(self.remotes / f"{REPO}.git"), str(other))
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-qm", "follow-up", cwd=other)
        successor = git("rev-parse", "HEAD", cwd=other)
        git("push", "-q", "origin", branch, cwd=other)
        actions = self.run_chain(until=lambda actions: ("merge", "P1") in actions)
        self.assertEqual(self.reviews(branch), [initial])
        self.assertIn(("check_ci", "P1"), actions)
        self.assertEqual(self.merges()[0][1]["sha"], successor)

    def test_failed_review_then_worker_repair_reviews_only_the_increment(self) -> None:
        (self.ctx.rundir / "fail-once").touch()
        seen = self.run_chain(until=lambda actions: ("merge", "P1") in actions)
        failed, passed = self.reviews("feat/one")
        self.assertEqual([failed["verdict"], passed["verdict"]], ["FAIL", "PASS"])
        self.assertNotEqual(failed["sha"], passed["sha"])
        self.assertEqual(seen.count(("review", "P1")), 2)
        d = self.loop.review_dir("P1", passed["sha"], 1)
        req = json.loads((d / "request.json").read_text())
        delta = f"git diff {failed['sha']} {passed['sha']}"
        prompts = [f.read_text() for f in (self.ctx.rundir / "sessions").glob("review_P1-*.prompt")]
        latest, = [text for text in prompts if delta in text]
        self.assertIn("Invalid return in the changed caller.", latest)
        self.assertIn("Fixed the invalid return and checked the caller.", latest)
        self.assertNotIn(f"{req['BASE_SHA']}...", latest)
        self.assertNotIn("<acceptance>", latest)
        self.assertNotIn("<plan>", latest)
        self.assertNotIn("fake reviewer: review complete.", latest)
        self.assertIn("only when the repair affects it", latest)
        self.assertEqual(req["REPAIR"]["previous_head"], failed["sha"])
        self.assertEqual(self.merges()[0][1]["sha"], passed["sha"])

    def test_empty_repair_keeps_the_blockers_without_a_model_review(self) -> None:
        for flag in ("fail-once", "empty-repair-once"):
            (self.ctx.rundir / flag).touch()
        self.run_chain(until=lambda actions: ("merge", "P1") in actions)
        first, empty, passing = self.reviews("feat/one")
        self.assertEqual([first["verdict"], empty["verdict"], passing["verdict"]], ["FAIL", "FAIL", "PASS"])
        empty_dir = self.loop.review_dir("P1", empty["sha"], 1)
        self.assertFalse((empty_dir / "request.json").exists())
        self.assertFalse((empty_dir / "report.json").exists())
        request = self.loop.review_dir("P1", passing["sha"], 1) / "request.json"
        repair = json.loads(request.read_text())["REPAIR"]
        self.assertEqual(repair["previous_head"], first["sha"])
        self.assertIn("Invalid return in the changed caller.", repair["findings"])
        self.assertIn("Fixed the invalid return", repair["worker_reply"])
        asked = [q.read_text() for q in self.loop.prdir("P1").glob("question*")]   # the manager is asked why
        self.assertTrue(any(f"has the same tree as failed head {first['sha']}" in text for text in asked), asked)

    def test_failed_local_ci_repairs_from_the_command_output_without_a_second_review(self) -> None:
        repo = self.cfg["profiles"]["personal"]["repos"][REPO]
        repo["verify"] = ['test -e "$PWF_REVIEW_DIR/tried" || { touch "$PWF_REVIEW_DIR/tried"; echo repair-me; exit 1; }']
        self.start()
        actions = self.run_chain()
        self.assertTrue(self.loop.done, actions)
        self.assertEqual(len(self.reviews("feat/one")), 1)
        self.assertIn(("repair", "P1"), actions)
        prompts = list((self.ctx.rundir / "sessions").glob("impl_P1-*.prompt"))
        self.assertTrue(any("repair-me" in prompt.read_text() for prompt in prompts))

    def test_a_redesign_verdict_wakes_the_manager_and_repairs_the_same_commit_without_another_review(self) -> None:
        (self.ctx.rundir / "fail-once").touch()
        (self.ctx.rundir / "next-step").write_text('{"action": "redesign", "reason": "Regexes cannot parse this."}')
        seen = self.run_chain(until=lambda _: bool(self.merges()))
        self.assertTrue(self.merges(), seen)
        first, second = self.reviews("feat/one")[:2]
        self.assertEqual((first["verdict"], first["action"], first["attempt"]), ("FAIL", "redesign", "1"))
        self.assertEqual((second["verdict"], second["attempt"]), ("PASS", "2"))
        self.assertNotEqual(first["sha"], second["sha"])                  # the failed commit was not reviewed again
        p1 = [k for k in seen if k[1] == "P1" and k[0] in ("review", "repair")]
        self.assertEqual(p1[:3], [("review", "P1"), ("repair", "P1"), ("review", "P1")])
        prompts = [p.read_text() for p in (self.ctx.rundir / "sessions").glob("impl_P1-*.prompt")]
        self.assertTrue(any("Use the parser the project already has." in t and "Regexes cannot parse this." in t
                            and "the brief decides the approach" in t for t in prompts))
        manager = [p.read_text() for p in (self.ctx.rundir / "sessions").glob("manager-*.prompt")]
        self.assertTrue(any("- triage:P1" in t and "redesign" in t for t in manager))

    def test_a_pr_that_keeps_failing_stops_for_the_user_and_stays_open(self) -> None:
        (self.ctx.rundir / "fail-always").touch()
        seen = self.run_chain(ticks=80, until=lambda _: bool(self.notes))
        self.assertTrue(self.notes, seen)
        fails = self.reviews("feat/one")
        self.assertEqual([f["verdict"] for f in fails], ["FAIL"] * 4)
        self.assertEqual(len({f["sha"] for f in fails}), 4)
        self.assertEqual(sorted({f["attempt"] for f in fails}), ["1", "2"])     # the new attempt did not reset the count
        self.assertIn("pwf grant", self.notes[0])
        self.assertIn("pwf/attention", ops.label_names(self.gh.issue(REPO, self.a)))
        self.assertEqual(self.gh.pull(REPO, self.pr_number("feat/one"))["state"], "open")
        seen = self.run_chain(ticks=4)
        self.assertNotIn(("repair", "P1"), seen)
        self.assertNotIn(("review", "P1"), seen)
        ops.grant(self.ctx, "P1", 1)
        (self.ctx.rundir / "fail-always").unlink()
        self.run_chain(ticks=30, until=lambda _: bool(self.merges()))
        self.assertEqual([n for n, _ in self.merges()][:1], [self.pr_number("feat/one")])

    def test_an_oversized_pr_waits_for_the_manager_once_and_its_size_is_recorded(self) -> None:
        self.cfg["policy"] = {"pr_lines_oversize": 2}
        self.start()
        (self.ctx.rundir / "big-once").touch()
        seen = self.run_chain(until=lambda _: "oversize:P1" in getattr(
            self.loop.sessions.running().get("manager"), "kind", ""))
        self.assertNotIn(("review", "P1"), seen)
        ops.size_ok(self.ctx, "P1", "one outcome")
        seen = self.run_chain(until=lambda _: bool(self.merges()))
        self.assertIn(("review", "P1"), seen)
        sizes = json.loads((self.ctx.rundir / "sizes.json").read_text())
        self.assertEqual(sizes["P1"], {"estimated": 0, "actual": 5})
        prompts = [f.read_text() for f in (self.ctx.rundir / "sessions").glob("manager-*.prompt")]
        self.assertTrue(any("800 to 1200 changed lines" in t for t in prompts))

    def test_a_malformed_next_step_is_an_ordinary_repair(self) -> None:
        (self.ctx.rundir / "fail-once").touch()
        (self.ctx.rundir / "next-step").write_text('{"action": ')
        seen = self.run_chain(until=lambda _: bool(self.merges()))
        self.assertIn(("repair", "P1"), seen)
        self.assertNotIn("action", self.reviews("feat/one")[0])

    def test_a_new_attempt_reviews_the_same_head_again(self) -> None:
        self.cfg["profiles"]["personal"]["repos"][REPO]["auto_merge"] = False
        self.start()
        self.run_chain(until=lambda seen: bool(self.notes))
        first, = self.reviews("feat/one")
        snapshot = self.loop.snapshot(time.time())
        self.gh.edit_issue(REPO, self.a, body="新的验收标准")
        prs = [dict(id=p.id, repo=p.repo, issues=p.issues, branch=p.branch, title=p.title,
                    attempt=2 if p.id == "P1" else p.attempt) for p in snapshot.plan.prs]
        ops.plan_put(self.ctx, json.dumps({"parallel": 2, "prs": prs}), "更新验收")

        self.loop.tick()
        self.assertIn("review:P1", self.loop.sessions.running())
        self.settle()
        self.loop.tick()
        _, second = self.reviews("feat/one")
        self.assertEqual((first["sha"], first["attempt"]), (second["sha"], "1"))
        self.assertEqual(second["attempt"], "2")
        requests = list(self.ctx.rundir.glob("prs/P1/review-*/request.json"))
        self.assertEqual(len(requests), 2)
        self.assertTrue(any("新的验收标准" in json.loads(p.read_text())["ACCEPTANCE"] for p in requests))

    def test_an_existing_pr_records_its_spec_before_review(self) -> None:
        source = self.tmp / "seed" / REPO
        git("switch", "-q", "-c", "feat/one", cwd=source)
        (source / "work-adopted.txt").write_text("existing change\n")
        git("add", "work-adopted.txt", cwd=source)
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "existing PR", cwd=source)
        git("push", "-q", str(self.remotes / f"{REPO}.git"), "feat/one", cwd=source)
        self.gh.create_pr(REPO, "feat/one", "main", "已有 PR", "")

        seen = self.run_chain(until=lambda actions: bool(self.loop.sessions.running().get("review:P1")))
        self.assertLess(seen.index(("claim", "P1")), seen.index(("review", "P1")))
        issue = self.loop.snapshot(time.time()).children[self.a]
        taken = markers.find(issue.comments, "taken", author=OP, root=self.root)
        self.assertEqual(len(taken), 1)
        request, = self.ctx.rundir.glob("prs/P1/review-*/request.json")
        self.assertEqual(json.loads(request.read_text())["SPEC_SHA"], taken[0][1]["spec"])

    def test_a_rule_that_wants_an_approval_holds_the_merge_until_someone_else_approves(self) -> None:
        self.fake.repos[REPO]["rules"]["main"] = [
            {"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]
        seen = self.run_chain(until=lambda s: bool(self.notes))
        self.assertEqual(self.merges(), [])
        self.assertIn("approval from an eligible account", self.notes[0])
        self.fake.approve(REPO, self.pr_number("feat/one"), OP)               # the author's own approval: no
        self.run_chain(ticks=3)
        self.assertEqual(self.merges(), [])
        self.fake.approve(REPO, self.pr_number("feat/one"), "a-maintainer")
        self.run_chain(until=lambda s: ("merge", "P1") in s)
        self.assertEqual([n for n, _ in self.merges()], [self.pr_number("feat/one")])


class MergeGates(unittest.TestCase):
    """`state.decide` with the personal Policy: persistent decisions, candidate CI, the platform's rules."""

    PERSONAL = Policy(require_ci=False, auto_merge=True, local_ci=True, one_review=False)   # as profiles.policy sets it

    @staticmethod
    def claimed(pr):
        issue = child(1, comments=[markers_taken(1, "s" * 40)])
        return snap([plan_pr()], {"P1": pr}, {1: issue})

    def test_an_adopted_pr_claims_its_issue_before_review(self) -> None:
        snapshot = snap([plan_pr()], {"P1": pull()})
        actions = go(snapshot, policy=self.PERSONAL)
        self.assertEqual([(a.kind, a.data) for a in actions], [("claim", {"claim": [1]})])
        snapshot.root.labels.append("pwf/pause")
        self.assertEqual(go(snapshot, policy=self.PERSONAL), [])
        snapshot.root.labels.remove("pwf/pause")
        snapshot.children[1].blocked_by.append("O/R#8")
        self.assertEqual(kinds(go(snapshot, policy=self.PERSONAL)), ["notify"])

    def test_no_ci_merges_on_a_pass_for_this_head(self) -> None:
        for ci in ("", "pending", "failure"):
            acts = go(self.claimed(passed(ci_state=ci, merge_state="clean")), policy=self.PERSONAL)
            self.assertEqual(kinds(acts), ["check_ci"], ci)

    def test_ci_enabled_for_the_repository_gates_as_on_company(self) -> None:
        policy = Policy(require_ci=True, auto_merge=True, local_ci=True)
        self.assertEqual(kinds(go(self.claimed(passed(ci_state="failure")), policy=policy, local_ci={"P1": "success"})), ["repair"])
        self.assertEqual(go(self.claimed(passed(ci_state="pending")), policy=policy, local_ci={"P1": "success"}), [])

    def test_a_pass_on_another_head_requires_local_ci_and_a_changed_spec_requires_review(self) -> None:
        moved = pull(comments=[rev(1, "PASS", sha=OLD)])
        acts = go(self.claimed(moved), policy=self.PERSONAL)
        self.assertEqual([(a.kind, a.data) for a in acts], [("check_ci", {})])
        children = {1: child(1, comments=[markers_taken(1, "s" * 40)])}
        other_spec = pull(comments=[mark_review(2, spec="t" * 40)])
        self.assertEqual(kinds(go(snap([plan_pr()], {"P1": other_spec}, children), policy=self.PERSONAL)), ["review"])
        same_spec = pull(comments=[mark_review(2, spec="s" * 40)])
        self.assertEqual(kinds(go(snap([plan_pr()], {"P1": same_spec}, children), policy=self.PERSONAL)), ["check_ci"])
        # company carries a decision to later heads (Spec v2.18i)
        self.assertEqual(kinds(go(snap([plan_pr()], {"P1": pull(comments=[rev(1, "PASS", sha=OLD)])}))), ["merge"])

    def test_a_conflict_is_repaired_before_reviewing_the_current_head(self) -> None:
        pr = pull(mergeable=False, merge_state="dirty")
        actions = go(self.claimed(pr), policy=self.PERSONAL)
        self.assertEqual([(a.kind, a.data) for a in actions], [("repair", {"kind": "conflict", "sha": HEAD})])

    def test_a_legacy_review_survives_a_pr_body_edit(self) -> None:
        pr = pull(body="New evidence", comments=[mark_review(1, body="legacy-digest")])
        self.assertEqual(kinds(go(self.claimed(pr), policy=self.PERSONAL, local_ci={"P1": "success"})), ["merge"])

    def test_fail_then_rework_then_review_of_the_new_head(self) -> None:
        failed = pull(comments=[rev(1, "FAIL")])
        self.assertEqual([(a.kind, a.data["kind"]) for a in go(self.claimed(failed),
                                                                 policy=self.PERSONAL)], [("repair", "review")])
        reworked = pull(comments=[rev(1, "FAIL", sha=OLD)])
        self.assertEqual(kinds(go(self.claimed(reworked), policy=self.PERSONAL)), ["review"])
        exhausted = pull(comments=[rev(i, "FAIL", sha=str(i) * 40) for i in range(1, 4)])
        self.assertEqual(events_of(go(self.claimed(exhausted), policy=self.PERSONAL)), ["triage:P1"])

    def test_platform_rules_hold_the_merge(self) -> None:
        cases = {"blocked": "rules", "draft": "rules", "behind": "repair", "unknown": None}
        for state, want in cases.items():
            acts = go(self.claimed(passed(merge_state=state)), policy=self.PERSONAL, local_ci={"P1": "success"})
            if want == "rules":
                self.assertEqual([a.data["key"].split(":")[0] for a in acts], ["rules"], state)
            elif want == "repair":
                self.assertEqual([(a.kind, a.data["kind"]) for a in acts], [("repair", "conflict")], state)
            else:
                self.assertEqual(acts, [], state)
        acts = go(self.claimed(passed(merge_state="blocked", needs_approval=True)), policy=self.PERSONAL, local_ci={"P1": "success"})
        self.assertEqual([a.data["key"].split(":")[0] for a in acts], ["approval"])
        self.assertEqual(kinds(go(self.claimed(passed(merge_state="unstable")), policy=self.PERSONAL, local_ci={"P1": "success"})),
                         ["merge"])

    def test_a_repository_without_auto_merge_waits_for_a_person(self) -> None:
        policy = Policy(require_ci=False, auto_merge=False, local_ci=True)
        acts = go(self.claimed(passed(merge_state="clean")), policy=policy, local_ci={"P1": "success"})
        self.assertEqual([(a.kind, a.data["key"].split(":")[0]) for a in acts], [("notify", "manual-merge")])


def markers_taken(cid, spec):
    from pwf.model import Comment
    return Comment(cid, OP, markers.fmt("taken", root=100, spec=spec))


def mark_review(cid, spec="s" * 40, **fields):
    from pwf.model import Comment
    return Comment(cid, OP, markers.fmt("review", pr="P1", sha=HEAD, verdict="PASS", attempt=1, spec=spec, **fields))


def events_of(acts):
    m = only(acts, "manager")
    return m[0].data["events"] if m else []


class PrivilegedMerge(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fake = FakeGitHub(login=OP)
        self.r = self.fake.repo(REPO)
        self.r["branches"].update({"main": "m" * 40, "feat/a": "a" * 40})
        self.gh = GitHub(API, "tok", transport=self.fake)
        self.n = self.gh.create_pr(REPO, "feat/a", "main", "标题", "")["number"]
        self.cfg = {"platform": "github", "merge_method": "squash",
                    "repos": {REPO: {"merge_method": "merge", "auto_merge": True}}}
        self.slept = []

    def priv(self, shadow=False):
        return Privileged(self.gh, self.cfg, self.tmp, shadow=shadow, sleep=self.slept.append)

    def test_merges_the_reviewed_head_with_the_configured_method(self) -> None:
        ok, _ = self.priv().merge(REPO, self.n, "a" * 40, "", title="标题")
        self.assertTrue(ok)
        (put,) = self.fake.writes("PUT", r"/merge$")
        self.assertEqual(put[3], {"sha": "a" * 40, "merge_method": "merge", "commit_title": f"标题 (#{self.n})"})

    def test_a_moved_head_or_unsatisfied_rules_never_reach_the_merge_call(self) -> None:
        self.r["branches"]["feat/a"] = "b" * 40
        ok, out = self.priv().merge(REPO, self.n, "a" * 40)
        self.assertFalse(ok)
        self.assertIn("merge candidate changed", out)
        ok, out = self.priv().merge(REPO, self.n, "b" * 40, base_sha="x" * 40)
        self.assertFalse(ok)
        self.assertIn("merge candidate changed", out)
        self.r["items"][self.n]["_state"] = "blocked"
        ok, out = self.priv().merge(REPO, self.n, "b" * 40)
        self.assertFalse(ok)
        self.assertIn("blocked", out)
        self.assertEqual(self.fake.writes("PUT", r"/merge$"), [])

    def test_a_repository_off_the_allow_list_is_refused_at_the_exit_too(self) -> None:
        self.cfg["repos"][REPO]["auto_merge"] = False
        ok, out = self.priv().merge(REPO, self.n, "a" * 40)
        self.assertFalse(ok)
        self.assertIn("not allowed to auto-merge", out)
        self.assertEqual(self.fake.writes("PUT", r"/merge$"), [])

    def test_a_merge_state_github_is_still_computing_is_waited_for_not_refused(self) -> None:
        self.r["items"][self.n]["_state"] = "unknown"
        ok, out = self.priv().merge(REPO, self.n, "a" * 40)
        self.assertFalse(ok)
        self.assertTrue(out.startswith("pending: "), out)               # the loop sets no backoff and sends no alert
        self.assertEqual(len(self.slept), 5)
        self.r["items"][self.n]["_state"] = ""
        self.assertTrue(self.priv().merge(REPO, self.n, "a" * 40)[0])

    def test_shadow_records_and_sends_nothing(self) -> None:
        self.assertEqual(self.priv(shadow=True).merge(REPO, self.n, "a" * 40), (True, "shadow"))
        self.assertEqual(self.fake.writes("PUT", r"/merge$"), [])
        record = json.loads((self.tmp / "actions.jsonl").read_text().splitlines()[0])
        self.assertEqual((record["kind"], record["method"], record["shadow"]), ("merge", "merge", True))

    def test_review_marker_carries_the_spec_sha(self) -> None:
        self.priv().publish_review(REPO, self.n, [], "P1", "a" * 40, "PASS", 1, "结论 @octocat", spec="s" * 40)
        body = self.r["comments"][self.n][0]["body"]
        self.assertIn("**pworkflow review: Passed**", body)
        self.assertIn("@\u200boctocat", body)                    # agent text never pings anyone on GitHub
        self.assertEqual(markers.parse(body)[0][1], {"pr": "P1", "sha": "a" * 40, "verdict": "PASS", "attempt": "1",
                                                      "spec": "s" * 40})


class LocalReviewReport(unittest.TestCase):
    def setUp(self) -> None:
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        req = reviewflow.local_request(["me/App#2"], SPEC, "s" * 40, "验收", 5, "b" * 40, "h" * 40)
        (self.d / "request.json").write_text(json.dumps(req))
    def report(self, **over):
        rep = {"head_sha": "h" * 40, "spec_sha": "s" * 40, "verdict": "PASS", "summary": "ok", "blockers": [],
               "evidence": ["ran make test"], **over}
        (self.d / "report.json").write_text(json.dumps(rep))

    def conclude(self):
        return reviewflow.conclude_local(self.d / "request.json", self.d / "report.json")

    def test_a_report_is_bound_to_its_head_and_spec(self) -> None:
        self.report()
        self.assertEqual(self.conclude()["verdict"], "PASS")
        for field in ("head_sha", "spec_sha"):
            self.report(**{field: "x" * 40})
            with self.assertRaises(reviewflow.ReviewInvalid):
                self.conclude()
        self.report(extra=1)
        with self.assertRaises(reviewflow.ReviewInvalid):
            self.conclude()

class ConfirmBeforeClosing(unittest.TestCase):
    def test_an_issue_closes_only_when_every_plan_pr_naming_it_is_merged_on_the_forge(self) -> None:
        state = {"feat/p1": True, "feat/p2": False}
        forge = SimpleNamespace(pr_by_branch=lambda repo, base, branch: {"merged": state[branch]},
                                default_branch=lambda repo: "main")
        loop = SimpleNamespace(ctx=SimpleNamespace(forge=forge), default_branch=lambda repo: "main",
                               log=lambda msg: None)
        s = snap([plan_pr("P1", [1, 2], branch="feat/p1"), plan_pr("P2", [2], branch="feat/p2")])
        self.assertTrue(Loop.all_merged(loop, s, 1))
        self.assertFalse(Loop.all_merged(loop, s, 2))
        state["feat/p2"] = True
        self.assertTrue(Loop.all_merged(loop, s, 2))


if __name__ == "__main__":
    unittest.main()
