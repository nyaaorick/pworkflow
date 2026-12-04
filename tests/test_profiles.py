"""Profiles: fixed platforms, isolated credentials and state, same-name repositories, the active profile, chain
bindings, and a running chain that keeps its profile when the active profile is switched from the CLI."""
from __future__ import annotations

import http.client
import io
import json
import os
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pwf import cli, intake, ops, profiles
from pwf.github import GitHub
from pwf.loop import Loop
from pwf.model import PlanPR
from pwf.notify import Notifier
from pwf.sessions import chain_lock, is_chain_locked
from pwf.web import Panel, make_server
from pwf.work import Work

from .fake_github import API, FakeGitHub
from .test_multichain import FakeSessions, MultiChainForge
from .test_state import OP

REF = "Calc/App#100"


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def write_config(tmp: Path, **personal) -> tuple:
    company_secrets = tmp / "company-secrets.json"
    company_secrets.write_text(json.dumps({"gitea": {"token": "gitea-tok"}, "github": {"token": "COMPANY-GH"}}))
    personal_secrets = tmp / "personal-secrets.json"
    personal_secrets.write_text(json.dumps({"github": {"token": "tok"}}))
    cfg = {"gitea_url": "http://127.0.0.1:13000", "secrets_file": str(company_secrets), "operator": OP,
           "workspace": str(tmp), "gitea_py": "x", "spec_repo": "Calculation-Studio/Spec",
           "memory_repo": "Calculation-Studio/Spec", "tick_seconds": 60, "policy": {"max_repairs": 2},
           "clis": {"fake": {"argv": ["true"]}}, "roles": {r: [{"cli": "fake"}] for r in
                                                           ("manager", "implementer", "reviewer")},
           "profiles": {"personal": {"operator": OP, "secrets_file": str(personal_secrets), "api_url": API,
                                     "spec_repo": "me/Spec", "spec_branch": "trunk",
                                     "repos": {"me/App": {"auto_merge": True},
                                               "Me/Lib": {"ci": True, "merge_method": "rebase"}}, **personal}}}
    path = tmp / "config.json"
    path.write_text(json.dumps(cfg))
    return path, cfg


class Config(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path, self.cfg = write_config(self.tmp)

    def test_legacy_top_level_config_is_the_company_profile(self) -> None:
        legacy = {k: v for k, v in self.cfg.items() if k != "profiles"}
        self.assertEqual(profiles.configured(legacy), ["company"])
        eff = profiles.effective(legacy, "company")
        self.assertEqual((eff["platform"], eff["gitea_url"], eff["spec_repo"]),
                         ("gitea", "http://127.0.0.1:13000", "Calculation-Studio/Spec"))
        with self.assertRaisesRegex(profiles.ProfileError, "not configured"):
            profiles.effective(legacy, "personal")

    def test_personal_never_inherits_company_keys_or_credentials(self) -> None:
        eff = profiles.effective(self.cfg, "personal")
        for key in ("gitea_url", "gitea_py", "workspace"):
            self.assertNotIn(key, eff)
        self.assertEqual(eff["secrets_file"], str(self.tmp / "personal-secrets.json"))
        self.assertEqual((eff["platform"], eff["spec_repo"], eff["spec_branch"], eff["memory_repo"]),
                         ("github", "me/Spec", "trunk", ""))
        self.assertEqual((eff["clis"], eff["policy"], eff["merge_method"]), (self.cfg["clis"], {"max_repairs": 2},
                                                                             "squash"))
        self.assertEqual(profiles.token(eff), "tok")          # not the github token in the company secrets file
        self.assertEqual(profiles.token(profiles.effective(self.cfg, "company")), "gitea-tok")
        with mock.patch.dict(os.environ, {"PWF_TEST_GH": "from-env"}):
            env_cfg = write_config(self.tmp, token_env="PWF_TEST_GH")[1]
            self.assertEqual(profiles.token(profiles.effective(env_cfg, "personal")), "from-env")

    def test_platforms_are_fixed_and_placeholders_are_refused(self) -> None:
        with self.assertRaisesRegex(profiles.ProfileError, "always runs on github"):
            profiles.effective(write_config(self.tmp, platform="gitea")[1], "personal")
        with self.assertRaisesRegex(profiles.ProfileError, "unknown profile"):
            profiles.effective(self.cfg, "staging")
        with self.assertRaisesRegex(profiles.ProfileError, "spec_repo"):
            profiles.effective(write_config(self.tmp, spec_repo="<YOUR_LOGIN>/<SPEC_REPO>")[1], "personal")
        with self.assertRaisesRegex(profiles.ProfileError, "merge_method"):
            profiles.effective(write_config(self.tmp, merge_method="fast-forward")[1], "personal")

    def test_repository_rules_per_profile(self) -> None:
        company, personal = profiles.effective(self.cfg, "company"), profiles.effective(self.cfg, "personal")
        self.assertEqual(profiles.policy(company, "Calc/App"),
                         {"require_ci": True, "auto_merge": True, "local_ci": False, "one_review": True})
        self.assertEqual(profiles.policy(personal, "me/App"),
                         {"require_ci": False, "auto_merge": True, "local_ci": True, "one_review": False})
        self.assertEqual(profiles.policy(personal, "me/lib"),             # names match without case
                         {"require_ci": True, "auto_merge": False, "local_ci": True, "one_review": False})
        self.assertEqual(profiles.policy(personal, "me/Other"),
                         {"require_ci": False, "auto_merge": False, "local_ci": True, "one_review": False})
        self.assertEqual((profiles.merge_method(personal, "me/App"), profiles.merge_method(personal, "me/Lib")),
                         ("squash", "rebase"))

    def test_repository_rules_must_have_the_right_types(self) -> None:
        bad = [{"me/App": {"auto_merge": "false"}}, {"me/App": {"ci": 1}}, {"me/App": {"verify": "make test"}},
               {"me/App": {"merge_method": "octopus"}}, {"me/App": {"automerge": True}}, {"me/App": True}, ["me/App"]]
        for repos in bad:
            with self.assertRaises(profiles.ProfileError, msg=repos):
                profiles.effective(write_config(self.tmp, repos=repos)[1], "personal")

    def test_git_credentials_of_personal_come_from_its_own_token_only(self) -> None:
        company, personal = profiles.effective(self.cfg, "company"), profiles.effective(self.cfg, "personal")
        self.assertEqual(profiles.git_env(company, self.tmp, "gitea-tok"), {})
        env = profiles.git_env(personal, self.tmp / "p", "tok")
        self.assertEqual((env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]), ("credential.helper", ""))
        ask = lambda prompt: subprocess.run([env["GIT_ASKPASS"], prompt], env={**os.environ, **env},
                                            capture_output=True, text=True).stdout.strip()
        self.assertEqual(ask("Username for 'https://github.com': "), "x-access-token")
        self.assertEqual(ask("Password for 'https://x-access-token@github.com': "), "tok")
        self.assertEqual(os.stat(env["GIT_ASKPASS"]).st_mode & 0o777, 0o700)
        work = Work(self.tmp / "w", "https://github.com", env=env)
        helpers = work._run(["config", "--get-all", "credential.helper"]).stdout.splitlines()
        self.assertEqual(helpers[-1:], [""])                  # the empty value resets every configured helper


class Isolation(unittest.TestCase):
    """The same Owner/Repo#N under both profiles: nothing on disk is shared."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path, self.cfg = write_config(self.tmp)
        self.company = ops.make_ctx(self.cfg, self.path, "company", REF, home=self.tmp, forge=MultiChainForge())
        self.personal = ops.make_ctx(self.cfg, self.path, "personal", REF, home=self.tmp,
                                     forge=GitHub(API, "tok", transport=FakeGitHub()))

    def test_run_records_clones_worktrees_and_locks_are_per_profile(self) -> None:
        c, p = self.company, self.personal
        self.assertEqual(c.state_dir, self.tmp)                                     # company: legacy layout
        self.assertEqual(p.state_dir, self.tmp / "profiles" / "personal")
        self.assertEqual(c.rundir, self.tmp / "run" / "Calc__App__100")
        self.assertEqual(p.rundir, self.tmp / "profiles" / "personal" / "run" / "Calc__App__100")
        pairs = [(c.work.clone_path("Calc/App"), p.work.clone_path("Calc/App")),
                 (c.work.worktree_path("Calc/App", "feat/x"), p.work.worktree_path("Calc/App", "feat/x")),
                 (c.work.lock_path("Calc/App"), p.work.lock_path("Calc/App")),
                 (intake.lock_path(c.state_dir, "Calc/App"), intake.lock_path(p.state_dir, "Calc/App"))]
        for a, b in pairs:
            self.assertNotEqual(a, b)
            self.assertFalse(str(b).startswith(str(self.tmp / "work")), b)
        with chain_lock(c.rundir), chain_lock(p.rundir):                            # both instances can run
            self.assertTrue(is_chain_locked(c.rundir) and is_chain_locked(p.rundir))
            (c.rundir / "inflight.json").write_text(json.dumps({"repo": "Calc/App", "branches": ["feat/x"]}))
            self.assertEqual(ops.peer_chains(p, exclude=self.tmp / "nothing"), [])   # a company chain is no peer

    def test_personal_keeps_same_name_repositories_of_two_owners_apart(self) -> None:
        w = self.personal.work
        self.assertNotEqual(w.clone_path("alice/Spec"), w.clone_path("bob/Spec"))
        self.assertNotEqual(w.worktree_path("alice/App", "feat/x"), w.worktree_path("bob/App", "feat/x"))
        self.assertNotEqual(w.lock_path("alice/Spec"), w.lock_path("bob/Spec"))
        # the legacy company layout keys by name only, which is why the personal profile qualifies the owner
        self.assertEqual(self.company.work.clone_path("alice/Spec"), self.company.work.clone_path("bob/Spec"))

    @unittest.skipUnless(shutil.which("git"), "git not available")
    def test_same_name_spec_repositories_get_their_own_clone_and_trees(self) -> None:
        remotes = self.tmp / "remotes"
        shas = {}
        for owner in ("alice", "bob"):
            bare = remotes / owner / "Spec.git"
            git("init", "-q", "--bare", "-b", "main", str(bare))
            src = self.tmp / "src" / owner
            git("init", "-q", "-b", "main", str(src))
            (src / "README.md").write_text(f"{owner}'s spec\n")
            git("add", "README.md", cwd=src)
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", owner, cwd=src)
            git("push", "-q", str(bare), "main", cwd=src)
            shas[owner] = git("rev-parse", "HEAD", cwd=src)
        w = Work(self.tmp / "pwork", f"file://{remotes}", qualify_owner=True, partial=False)
        self.assertEqual({o: w.spec_main(f"{o}/Spec") for o in shas}, shas)
        trees = {o: w.spec_tree(f"{o}/Spec", shas[o]) for o in shas}
        self.assertEqual((trees["alice"] / "README.md").read_text(), "alice's spec\n")
        self.assertEqual((trees["bob"] / "README.md").read_text(), "bob's spec\n")
        self.assertNotEqual(trees["alice"].parent, trees["bob"].parent)

    def test_the_loops_privileges_are_not_reachable_through_pwf_api_on_github(self) -> None:
        for method, path in (("PUT", "/repos/me/App/pulls/5/merge"), ("POST", "/repos/me/App/pulls/5/reviews"),
                             ("PUT", "/repos/me/App/pulls/5/update-branch"), ("PATCH", "/repos/me/App/git/refs/heads/main"),
                             ("PUT", "/repos/me/App/contents/a.txt"), ("POST", "/repos/me/App/merges"),
                             ("PUT", "/repos/me/App/branches/main/protection")):
            with self.assertRaises(SystemExit, msg=path):
                ops.check_api(self.personal, method, path)
        for method, path in (("GET", "/repos/me/App/pulls/5/merge"), ("POST", "/repos/me/App/issues/5/comments"),
                             ("PATCH", "/repos/me/App/issues/5")):
            ops.check_api(self.personal, method, path)
        ops.check_api(self.company, "PUT", "/repos/me/App/pulls/5/merge")      # company: Gitea as before

    def test_pwf_api_never_closes_a_pull_request(self) -> None:
        """Only the loop's CI refire closes one, and it reopens it at once. A person closes a PR for good."""
        def issue(repo: str, n: int) -> dict:
            if n == 99:
                raise OSError("forge down")
            return {"number": n, "pull_request": {"url": "x"} if n == 5 else None}
        closed = {"state": "closed"}
        for ctx in (self.personal, self.company):
            with mock.patch.object(ctx.forge, "issue", side_effect=issue):
                for method, path, body in (
                        ("PATCH", "/repos/me/App/pulls/5", closed), ("patch", "/repos/me/App/pulls/5/", closed),
                        ("POST", "/repos/me/App/pulls/5", closed), ("PATCH", "/repos/me/App/pulls/5?x=1", {"state": "Closed"}),
                        ("PATCH", "/repos/me/App//pulls/5", closed), ("PATCH", "/repos/me/App/%70ulls/5", closed),
                        ("PATCH", "/repos/me/App/issues/5", closed), ("PATCH", "/repos/me/App/issues/5", {"state": "closed", "title": "t"}),
                        ("DELETE", "/repos/me/App/issues/5", None), ("DELETE", "/repos/me/App/branches/feat/one", None),
                        ("PATCH", "/repos/me/App/issues/99", closed)):              # unsure: stop
                    with self.assertRaises(SystemExit, msg=(ctx.profile, method, path)):
                        ops.check_api(ctx, method, path, body)
                for method, path, body in (
                        ("PATCH", "/repos/me/App/issues/6", closed), ("PATCH", "/repos/me/App/issues/5", {"title": "t"}),
                        ("PATCH", "/repos/me/App/pulls/5", {"title": "t"}), ("PATCH", "/repos/me/App/pulls/5", {"state": "open"}),
                        ("GET", "/repos/me/App/pulls/5", None), ("GET", "/repos/me/App/branches/main", None),
                        ("POST", "/repos/me/App/issues/5/comments", {"body": "kept open", "state": "closed"})):
                    ops.check_api(ctx, method, path, body)
        with self.assertRaises(SystemExit):                                         # GitHub's other routes to the same write
            ops.check_api(self.personal, "PATCH", "/repositories/1/pulls/5", closed)
        with self.assertRaises(SystemExit):
            ops.check_api(self.personal, "POST", "/graphql", {"query": "mutation{closePullRequest(input:{}){clientMutationId}}"})
        ops.check_api(self.personal, "POST", "/graphql", {"query": "query{viewer{login}}"})

    def test_the_api_command_checks_the_body_it_sends(self) -> None:
        from pwf import cli
        data = self.tmp / "body.json"
        data.write_text('{"state": "closed"}')
        with mock.patch.object(cli.ops, "load", return_value=self.personal), \
                mock.patch.object(self.personal.forge, "request") as request:
            with self.assertRaises(SystemExit):
                cli.main(["api", "PATCH", "/repos/me/App/pulls/5", "--data", str(data)])
            request.assert_not_called()

    def test_workers_do_not_inherit_the_personal_token(self) -> None:
        self.assertEqual(ops.worker_env_unset(self.company), [])
        with mock.patch.dict(os.environ, {"PWF_TEST_GH": "secret"}):
            path, cfg = write_config(self.tmp, token_env="PWF_TEST_GH", secrets_file="")
            ctx = ops.make_ctx(cfg, path, "personal", REF, home=self.tmp, forge=GitHub(API, "x", transport=FakeGitHub()))
            self.assertEqual(ops.worker_env_unset(ctx), ["PWF_TEST_GH"])
            from pwf.sessions import Sessions
            sessions = Sessions(self.tmp / "s", {"sh": {"argv": ["/bin/sh"]}}, {"implementer": [{"cli": "sh"}]})
            s = sessions.spawn("impl:P1", "implementer", "P1", 1, self.tmp, 'echo "token=[$PWF_TEST_GH]"', 30,
                               unset=["PWF_TEST_GH"])
            import time
            for _ in range(200):
                if Path(s.exitfile).exists() and Path(s.exitfile).read_text().strip():
                    break
                time.sleep(0.02)
            self.assertIn("token=[]", Path(s.log).read_text())
            with self.assertRaisesRegex(SystemExit, "secrets_file"):           # a LaunchAgent would not see it
                ops.launchd_plist(ctx)

    def test_launch_agents_pin_the_profile(self) -> None:
        c = plistlib.loads(ops.launchd_plist(self.company))
        p = plistlib.loads(ops.launchd_plist(self.personal))
        self.assertEqual(c["Label"], "com.pworkflow.calc.app.100")                # unchanged for company
        self.assertEqual(p["Label"], "com.pworkflow.personal.calc.app.100")
        self.assertEqual(c["ProgramArguments"][-4:], ["--profile", "company", "run", REF])
        self.assertEqual(p["ProgramArguments"][-4:], ["--profile", "personal", "run", REF])


class ActiveProfileAndBinding(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path, self.cfg = write_config(self.tmp)

    def test_active_profile_defaults_switches_and_validates(self) -> None:
        self.assertEqual(profiles.active(self.tmp, self.cfg), "company")
        self.assertEqual(profiles.active(self.tmp, {**self.cfg, "profile": "personal"}), "personal")
        profiles.set_active(self.tmp, "personal", self.cfg)
        self.assertEqual(profiles.active(self.tmp, self.cfg), "personal")
        legacy = {k: v for k, v in self.cfg.items() if k != "profiles"}
        with self.assertRaises(profiles.ProfileError):                            # cannot switch to nothing
            profiles.set_active(self.tmp, "personal", legacy)

    def test_resolution_explicit_then_binding_then_active_and_ambiguity(self) -> None:
        self.assertEqual(profiles.resolve(self.cfg, self.tmp, REF), "company")
        profiles.set_active(self.tmp, "personal", self.cfg)
        self.assertEqual(profiles.resolve(self.cfg, self.tmp, REF), "personal")
        company = profiles.effective(self.cfg, "company")
        rundir = profiles.state_dir(self.tmp, company) / "run" / profiles.chain_dirname(REF)
        rundir.mkdir(parents=True)
        (rundir / "lock").write_text("1\n")                                       # a company chain from before
        self.assertEqual(profiles.resolve(self.cfg, self.tmp, REF), "company")
        self.assertEqual(profiles.resolve(self.cfg, self.tmp, REF, "personal"), "personal")
        personal = profiles.effective(self.cfg, "personal")
        prun = profiles.state_dir(self.tmp, personal) / "run" / profiles.chain_dirname(REF)
        prun.mkdir(parents=True)
        profiles.bind(prun, personal, REF)
        with self.assertRaisesRegex(profiles.ProfileError, "pass --profile"):
            profiles.resolve(self.cfg, self.tmp, REF)
        self.assertEqual(json.loads((prun / "profile.json").read_text())["platform"], "github")


class PerRepositorySpec(unittest.TestCase):
    """One Spec per project on personal: `repos[<repo>].spec_repo` / `spec_branch` pick the Spec of the chains rooted
    in that repository; a started chain keeps the Spec its binding recorded; company always uses its own."""

    REPOS = {"me/App": {"auto_merge": True, "spec_repo": "me/AppSpec"},
             "Me/Lib": {"ci": True, "spec_branch": "lib"},
             "me/Both": {"spec_repo": "other/Spec", "spec_branch": "v2"},
             "me/Plain": {"auto_merge": True}}

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path, self.cfg = write_config(self.tmp, repos=json.loads(json.dumps(self.REPOS)))

    def ctx(self, ref, name="personal"):
        return ops.make_ctx(self.cfg, self.path, name, ref, home=self.tmp, forge=FakeGitHub(login=OP))

    def test_the_spec_follows_the_repository_of_the_root(self) -> None:
        eff = profiles.effective(self.cfg, "personal")
        self.assertEqual(profiles.spec_of(eff, "me/App"), ("me/AppSpec", "main", ""))     # own repo: its main
        self.assertEqual(profiles.spec_of(eff, "me/lib"), ("me/Spec", "lib", ""))         # a branch of the profile's
        self.assertEqual(profiles.spec_of(eff, "me/Both"), ("other/Spec", "v2", ""))
        self.assertEqual(profiles.spec_of(eff, "me/Plain"), ("me/Spec", "trunk", ""))     # the profile's own
        self.assertEqual(profiles.spec_of(eff, "me/Unlisted"), ("me/Spec", "trunk", ""))
        company = profiles.effective(self.cfg, "company")
        self.assertEqual(profiles.spec_of(company, "me/App"), ("Calculation-Studio/Spec", "main", ""))
        self.assertEqual((self.ctx("me/App#7").cfg["spec_repo"], self.ctx("me/Plain#7").cfg["spec_repo"]),
                         ("me/AppSpec", "me/Spec"))
        self.assertEqual(self.ctx("me/App#7").cfg["memory_repo"], "me/App")         # lessons stay with the project

    def test_spec_keys_are_checked_and_personal_only(self) -> None:
        for bad in ({"spec_repo": "<YOUR_LOGIN>/<ITS_SPEC>"}, {"spec_repo": "no-owner"}, {"spec_repo": 3},
                    {"spec_repo": "a/b/c"}, {"spec_branch": ""}, {"spec_branch": "  "}, {"spec_branch": None}):
            with self.assertRaises(profiles.ProfileError, msg=bad):
                profiles.effective(write_config(self.tmp, repos={"me/App": bad})[1], "personal")
        company = {**self.cfg, "repos": {"Calc/App": {"spec_repo": "Calc/Other"}}}
        with self.assertRaisesRegex(profiles.ProfileError, "always uses its own Spec"):
            profiles.effective(company, "company")

    def test_a_started_chain_keeps_its_spec_when_the_config_changes(self) -> None:
        ctx = self.ctx("me/App#7")
        profiles.bind(ctx.rundir, ctx.cfg, ctx.chain)
        rec = json.loads((ctx.rundir / "profile.json").read_text())
        self.assertEqual((rec["profile"], rec["spec_repo"], rec["spec_branch"]), ("personal", "me/AppSpec", "main"))
        self.cfg["profiles"]["personal"]["repos"]["me/App"] = {"spec_repo": "me/NewSpec", "spec_branch": "dev"}
        kept = self.ctx("me/App#7").cfg
        self.assertEqual((kept["spec_repo"], kept["spec_branch"], kept["spec_config"]),
                         ("me/AppSpec", "main", ["me/NewSpec", "dev", ""]))
        fresh = self.ctx("me/App#8").cfg                                             # a chain not started yet
        self.assertEqual((fresh["spec_repo"], fresh["spec_branch"]), ("me/NewSpec", "dev"))
        self.assertNotIn("spec_config", fresh)
        company = self.ctx("Calc/App#1", "company")
        profiles.bind(company.rundir, company.cfg, company.chain)
        self.assertNotIn("spec_repo", json.loads((company.rundir / "profile.json").read_text()))

    def test_a_binding_written_before_specs_were_recorded_gets_its_spec_once(self) -> None:
        ctx = self.ctx("me/App#7")
        legacy = {"profile": "personal", "platform": "github", "url": API, "operator": OP, "chain": "me/App#7"}
        (ctx.rundir / "profile.json").write_text(json.dumps(legacy))
        ctx = self.ctx("me/App#7")
        self.assertEqual(ctx.cfg["spec_repo"], "me/AppSpec")
        profiles.bind(ctx.rundir, ctx.cfg, ctx.chain)
        self.assertEqual(json.loads((ctx.rundir / "profile.json").read_text()),
                         {**legacy, "spec_repo": "me/AppSpec", "spec_branch": "main", "spec_dir": ""})
        self.cfg["profiles"]["personal"]["repos"]["me/App"]["spec_repo"] = "me/NewSpec"
        later = self.ctx("me/App#7")
        profiles.bind(later.rundir, later.cfg, later.chain)
        self.assertEqual(json.loads((ctx.rundir / "profile.json").read_text())["spec_repo"], "me/AppSpec")

    def test_doctor_checks_every_spec_without_a_chain_and_the_chains_own_with_one(self) -> None:
        fake = FakeGitHub(login=OP)
        for repo, branch in (("me/Spec", "trunk"), ("me/AppSpec", "main"), ("me/Spec", "lib"),
                             ("other/Spec", "v2")):
            fake.repo(repo)["branches"][branch] = "a" * 40
        gh = GitHub(API, "tok", transport=fake)

        def doctor(ref):
            ctx = ops.make_ctx(self.cfg, self.path, "personal", ref, home=self.tmp, forge=gh)
            out = io.StringIO()
            with redirect_stdout(out):
                ops.doctor(ctx)
            return [line for line in out.getvalue().splitlines() if "spec repo" in line]

        self.assertEqual(doctor(""), ["✓ spec repo: me/Spec@trunk aaaaaaaaaaaa",
                                      "✓ spec repo for Me/Lib: me/Spec@lib aaaaaaaaaaaa",
                                      "✓ spec repo for me/App: me/AppSpec@main aaaaaaaaaaaa",
                                      "✓ spec repo for me/Both: other/Spec@v2 aaaaaaaaaaaa"])
        self.assertEqual(doctor("me/App#7"), ["✓ spec repo (this chain): me/AppSpec@main aaaaaaaaaaaa"])


class InRepositorySpec(unittest.TestCase):
    """Most projects keep their Spec in their own `spec/`: personal `spec_dir` (profile-wide or per repository) makes
    a chain's Spec that directory of its root's repository; company never takes it."""

    REPOS = {"me/App": {"auto_merge": True}, "me/Docs": {"spec_dir": "docs/spec/"},
             "me/Ext": {"spec_repo": "me/ExtSpec"}, "me/Mono": {"spec_repo": "me/Specs", "spec_dir": "mono"},
             "me/Dev": {"spec_branch": "dev"}}

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path, self.cfg = write_config(self.tmp, spec_repo=None, spec_branch="main", spec_dir="spec",
                                           memory_repo="me/Private", repos=json.loads(json.dumps(self.REPOS)))

    def ctx(self, ref, name="personal", cfg=None):
        return ops.make_ctx(cfg or self.cfg, self.path, name, ref, home=self.tmp, forge=FakeGitHub(login=OP))

    def test_spec_is_the_default_for_every_project(self) -> None:
        _, cfg = write_config(self.tmp, spec_repo=None, memory_repo="me/Private", repos={"me/Ext": {"spec_repo": "me/ExtSpec"}})
        for key in ("spec_repo", "spec_branch", "spec_dir"):
            cfg["profiles"]["personal"].pop(key, None)
        eff = profiles.effective(cfg, "personal")
        self.assertEqual(profiles.spec_of(eff, "me/App"), ("me/App", "main", "spec"))
        self.assertEqual(profiles.spec_of(eff, "me/Ext"), ("me/ExtSpec", "main", ""))          # an exception stays one
        cfg["profiles"]["personal"]["spec_repo"] = "me/Spec"                                    # a Spec repository: whole
        self.assertEqual(profiles.spec_of(profiles.effective(cfg, "personal"), "me/App"), ("me/Spec", "main", ""))
        cfg["profiles"]["personal"]["spec_repo"] = "<YOUR_LOGIN>/<SPEC_REPO>"                   # unfilled: still refused
        with self.assertRaisesRegex(profiles.ProfileError, "spec_repo"):
            profiles.effective(cfg, "personal")

    def test_each_chain_reads_the_spec_directory_of_its_own_repository(self) -> None:
        eff = profiles.effective(self.cfg, "personal")
        self.assertEqual((eff["spec_repo"], eff["spec_dir"], eff["memory_repo"]), ("", "spec", "me/Private"))
        cases = {"me/App": ("me/App", "main", "spec"), "me/Unlisted": ("me/Unlisted", "main", "spec"),
                 "me/Docs": ("me/Docs", "main", "docs/spec"), "me/Ext": ("me/ExtSpec", "main", ""),
                 "me/Mono": ("me/Specs", "main", "mono"), "me/Dev": ("me/Dev", "dev", "spec")}
        for repo, spec in cases.items():
            self.assertEqual(profiles.spec_of(eff, repo), spec, repo)
        cfg = self.ctx("me/App#7").cfg
        self.assertEqual((cfg["spec_repo"], cfg["spec_branch"], cfg["spec_dir"], cfg["memory_repo"]),
                         ("me/App", "main", "spec", "me/Private"))
        shared = write_config(self.tmp, spec_dir="handbook")[1]          # a directory of the profile's Spec repo
        self.assertEqual(profiles.spec_of(profiles.effective(shared, "personal"), "me/Other"),
                         ("me/Spec", "trunk", "handbook"))
        self.assertEqual(profiles.spec_label(("", "main", "spec")), "<each repository>@main spec/")

    def test_the_directory_and_the_memory_repository_are_checked(self) -> None:
        _, cfg = write_config(self.tmp, spec_repo=None, spec_dir="spec")
        cfg["profiles"]["personal"].pop("memory_repo", None)                  # lessons: each chain's own repository
        self.assertEqual(profiles.effective(cfg, "personal")["memory_repo"], "")
        for repo in ("me/App", "me/Other"):
            self.assertEqual(self.ctx(f"{repo}#7", cfg=cfg).cfg["memory_repo"], repo)
        with self.assertRaisesRegex(SystemExit, "no chain"):
            ops.memory_issue(self.ctx("", cfg=cfg))
        for bad in ("/spec", "../x", "a/../b", "", "  ", "<SPEC_DIR>", 3, ".git", "sp ec", None):
            with self.assertRaises(profiles.ProfileError, msg=bad):
                profiles.effective(write_config(self.tmp, spec_dir=bad)[1], "personal")
            with self.assertRaises(profiles.ProfileError, msg=bad):
                profiles.effective(write_config(self.tmp, repos={"me/App": {"spec_dir": bad}})[1], "personal")
        self.assertEqual(profiles.effective(write_config(self.tmp, spec_dir="docs/spec/")[1], "personal")["spec_dir"],
                         "docs/spec")

    def test_company_is_untouched(self) -> None:
        company = self.ctx("Calc/App#1", "company")
        self.assertEqual(company.cfg, profiles.effective(self.cfg, "company"))
        self.assertNotIn("spec_dir", company.cfg)
        self.assertEqual(profiles.spec_of(company.cfg, "Calc/App"), ("Calculation-Studio/Spec", "main", ""))
        profiles.bind(company.rundir, company.cfg, company.chain)
        self.assertEqual(sorted(json.loads((company.rundir / "profile.json").read_text())),
                         ["chain", "operator", "platform", "profile", "url"])
        for cfg in ({**self.cfg, "spec_dir": "spec"},
                    {**self.cfg, "profiles": {**self.cfg["profiles"], "company": {"spec_dir": "spec"}}},
                    {**self.cfg, "repos": {"Calc/App": {"spec_dir": "spec"}}}):
            with self.assertRaisesRegex(profiles.ProfileError, "own Spec"):
                profiles.effective(cfg, "company")
        calls = []
        work = SimpleNamespace(spec_tree=lambda r, s: calls.append(("tree", r, s)) or self.tmp / "t",
                               spec_folder_snapshot=lambda r, s, d: calls.append(("dir", r, s, d)) or self.tmp / "d")
        for cfg in (company.cfg, self.ctx("me/App#7").cfg, self.ctx("me/Ext#7").cfg):
            Loop.tree_for(SimpleNamespace(cfg=cfg, ctx=SimpleNamespace(work=work), spec_trees={}), "a" * 40)
        self.assertEqual(calls, [("tree", "Calculation-Studio/Spec", "a" * 40), ("dir", "me/App", "a" * 40, "spec"),
                                 ("tree", "me/ExtSpec", "a" * 40)])

    def test_a_started_chain_keeps_its_spec_directory(self) -> None:
        ctx = self.ctx("me/App#7")
        profiles.bind(ctx.rundir, ctx.cfg, ctx.chain)
        rec = json.loads((ctx.rundir / "profile.json").read_text())
        self.assertEqual((rec["spec_repo"], rec["spec_branch"], rec["spec_dir"]), ("me/App", "main", "spec"))
        self.cfg["profiles"]["personal"]["spec_dir"] = "docs"
        kept = self.ctx("me/App#7").cfg
        self.assertEqual((kept["spec_dir"], kept["spec_config"]), ("spec", ["me/App", "main", "docs"]))
        self.assertEqual(self.ctx("me/App#8").cfg["spec_dir"], "docs")

    def test_doctor_checks_that_each_repository_has_its_spec_directory(self) -> None:
        fake = FakeGitHub(login=OP)
        for repo, branch in (("me/App", "main"), ("me/Docs", "main"), ("me/ExtSpec", "main"), ("me/Specs", "main"),
                             ("me/Dev", "dev")):
            fake.repo(repo)["branches"][branch] = "b" * 40
        fake.repo("me/App")["paths"].add("spec/roadmap.md")
        fake.repo("me/Specs")["paths"].add("mono/rules.md")
        fake.repo("me/Dev")["paths"].add("spec/a.md")
        gh = GitHub(API, "tok", transport=fake)

        def doctor(ref):
            ctx = ops.make_ctx(self.cfg, self.path, "personal", ref, home=self.tmp, forge=gh)
            out = io.StringIO()
            with redirect_stdout(out):
                ops.doctor(ctx)
            return [line for line in out.getvalue().splitlines() if "spec repo" in line]

        self.assertEqual(doctor(""), [
            "✓ spec repo: <each repository>@main spec/ (in each chain's root repository)",
            "✓ spec repo for me/App: me/App@main spec/ bbbbbbbbbbbb",
            "✓ spec repo for me/Dev: me/Dev@dev spec/ bbbbbbbbbbbb",
            "✗ spec repo for me/Docs: me/Docs@main docs/spec/: no docs/spec/ on that branch",
            "✓ spec repo for me/Ext: me/ExtSpec@main bbbbbbbbbbbb",
            "✓ spec repo for me/Mono: me/Specs@main mono/ bbbbbbbbbbbb"])
        self.assertEqual(doctor("me/App#7"), ["✓ spec repo (this chain): me/App@main spec/ bbbbbbbbbbbb"])


class DoctorReadsCi(unittest.TestCase):
    """Every tick reads the CI of main and of each open head, `ci` or not, so `pwf doctor` reads it once per target
    repository and names the permission a fine-grained token lacks (GitHub's X-Accepted-GitHub-Permissions)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path, self.cfg = write_config(self.tmp)
        self.fake = FakeGitHub(login=OP)
        for repo, branch in (("me/Spec", "trunk"), ("me/Spec", "lib"), ("me/App", "main"), ("Me/Lib", "main")):
            self.fake.repo(repo)["branches"][branch] = "c" * 40
        self.gh = GitHub(API, "tok", transport=self.fake)

    def doctor(self, ref=""):
        ctx = ops.make_ctx(self.cfg, self.path, "personal", ref, home=self.tmp, forge=self.gh)
        out = io.StringIO()
        with redirect_stdout(out):
            ops.doctor(ctx)
        return [line for line in out.getvalue().splitlines() if "ci readable" in line]

    def test_each_target_repository_or_the_chains_own(self) -> None:
        self.fake.repo("me/App")["statuses"]["c" * 40] = [{"state": "success", "context": "ci"}]
        self.assertEqual(self.doctor(), ["✓ ci readable for Me/Lib: Me/Lib@main cccccccccccc no status yet",
                                         "✓ ci readable for me/App: me/App@main cccccccccccc success"])
        self.assertEqual(self.doctor("me/App#7"), ["✓ ci readable for me/App: me/App@main cccccccccccc success"])

    def test_a_missing_permission_is_named(self) -> None:
        self.fake.deny[r"/commits/[^/]+/status$"] = "statuses=read"
        (line,) = self.doctor("me/App#7")
        self.assertTrue(line.startswith("✗ ci readable for me/App: GET /repos/me/App/commits/"), line)
        self.assertIn("HTTP 403: token needs statuses=read", line)
        self.fake.deny = {r"/check-runs$": "checks=read"}
        self.assertIn("token needs checks=read", self.doctor("me/App#7")[0])
        with self.assertRaisesRegex(Exception, "token needs checks=read"):
            self.gh.combined_status("me/App", "c" * 40)


class SwitchKeepsRunningChains(unittest.TestCase):
    """切换后旧链继续: a company chain runs on; switching the active profile changes only what new chains use."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path, self.cfg = write_config(self.tmp)
        self.gitea = MultiChainForge()
        self.ref = self.gitea.add_chain("Calc/App", 100, [101, 102], [
            PlanPR(id="P1", repo="Calc/App", issues=[101], branch="feat/a", title="A"),
            PlanPR(id="P2", repo="Calc/App", issues=[102], branch="feat/b", title="B")], parallel=1)
        self.github = FakeGitHub()
        ctx = ops.make_ctx(self.cfg, self.path, "company", self.ref, home=self.tmp, forge=self.gitea)
        wt = self.tmp / "wt"
        ctx.work = SimpleNamespace(
            namespace="chain-100", worktree_path=lambda r, b: wt / b.replace("/", "--"),
            worktree=lambda r, b, base="main": (wt / b.replace("/", "--")).mkdir(parents=True, exist_ok=True)
            or wt / b.replace("/", "--"),
            fetch=lambda r: None, head=lambda p: "0" * 40, ahead=lambda p, b="origin/main": 0,
            changed_files=lambda p, b="origin/main": [], unpushed=lambda p, b: False, foreign=lambda p, b: False, code_lines=lambda *a, **k: 0,
            dirty=lambda p: False, spec_main=lambda r: "c" * 40, spec_tree=lambda r, s: self.tmp,
            remove_worktree=lambda r, b: None)
        self.ctx = ctx
        self.sessions = FakeSessions()
        self.spawned = []
        spawn = self.sessions.spawn
        self.sessions.spawn = lambda *a, **kw: (self.spawned.append((a, kw)), spawn(*a, **kw))[1]
        self.loop = Loop(ctx, clock=lambda: 2_000_000.0, sessions=self.sessions,
                         notifier=Notifier(ctx.cfg, ctx.rundir),
                         priv=SimpleNamespace(merge=lambda *a, **k: (True, ""), close_issue=lambda *a: None,
                                              publish_review=lambda *a, **k: None),
                         disk_free=lambda _p: 50 * (1024 ** 3))
        self.loop.bind()

    def test_switching_the_active_profile_leaves_the_running_chain_on_company(self) -> None:
        first = [a.kind for a in self.loop.tick()]
        self.assertIn("start_impl", first)
        self.assertEqual(profiles.active(self.tmp, self.cfg), "company")
        with mock.patch.object(ops, "HOME", self.tmp), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--config", str(self.path), "profile", "use", "personal"]), 0)
        self.assertEqual(profiles.active(self.tmp, self.cfg), "personal")
        self.assertEqual(profiles.resolve(self.cfg, self.tmp, self.ref), "company")       # the bound chain
        self.assertEqual(profiles.resolve(self.cfg, self.tmp, "me/New#1"), "personal")    # a new chain
        self.assertEqual(Panel(self.ctx).state()["profile"], {"chain": "company", "platform": "gitea"})

        self.sessions.live.clear()                                  # P1's implementer finished; the chain goes on
        self.gitea.set_pr("Calc/App", 200, "feat/a")
        reads = len(self.gitea.comments_map)
        acts = [a.kind for a in self.loop.tick()]
        self.assertIn("review", acts)
        self.assertGreaterEqual(len(self.gitea.comments_map), reads)
        self.assertEqual(self.github.calls, [])                     # the personal forge was never touched
        self.loop.start_manager(self.loop.snapshot(2_000_000.0), ["start"])
        env = self.spawned[-1][1]["env"]
        self.assertEqual((env["PWF_PROFILE"], env["PWF_CHAIN"]), ("company", self.ref))
        self.assertEqual(plistlib.loads(ops.launchd_plist(self.ctx))["ProgramArguments"][-4:-2],
                         ["--profile", "company"])
        claims = [c["body"] for c in self.gitea.comments_map[("Calc/App", 101)] if "spec=" in c["body"]]
        self.assertEqual(len(claims), 1)
        self.assertIn("profile=company", claims[0])

    def test_panel_cannot_switch_the_active_profile(self) -> None:
        server = make_server(Panel(self.ctx), 0)
        import threading
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/api/profile", '{"profile":"personal"}',
                     {"Content-Type": "application/json", "X-PWF-Control": "1"})
        self.assertEqual(conn.getresponse().status, 404)
        self.assertEqual(profiles.active(self.tmp, self.cfg), "company")


if __name__ == "__main__":
    unittest.main()
