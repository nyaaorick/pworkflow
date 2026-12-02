"""Work: clones, worktrees and Spec trees against local bare "remotes" (no network)."""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from pwf import ops, reviewflow
from pwf.work import Work, WorkError

REPO = "Org/Repo"
SPEC = "Org/Spec"


def git(*args: str, cwd=None) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {done.stderr}")
    return done.stdout.strip()


class GitCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        home = self.tmp / "home"
        home.mkdir()
        patch = mock.patch.dict(os.environ, {
            "HOME": str(home), "XDG_CONFIG_HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_TERMINAL_PROMPT": "0"})
        patch.start()
        self.addCleanup(patch.stop)
        self.remotes = self.tmp / "remotes"
        self.seq = 0
        self.work = Work(self.tmp / "pwork", f"file://{self.remotes}/")

    # -- helpers ---------------------------------------------------------------------------------------------------
    def make_remote(self, repo: str, files: dict = None) -> Path:
        owner, name = repo.split("/")
        bare = self.remotes / owner / f"{name}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        git("init", "--bare", "-q", "-b", "main", str(bare))
        git("config", "uploadpack.allowFilter", "true", cwd=bare)
        git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
        seed = self.other_clone(repo)
        for name_, text in (files or {"README.md": "seed\n"}).items():
            self.commit(seed, name_, text, f"seed {name_}")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=seed)
        return bare

    def other_clone(self, repo: str) -> Path:
        """A plain working clone, standing for 'someone else' who pushes to the remote."""
        self.seq += 1
        owner, name = repo.split("/")
        path = self.tmp / f"other{self.seq}"
        git("clone", "-q", f"{self.remotes}/{owner}/{name}.git", str(path))
        git("checkout", "-q", "-B", "main", cwd=path)
        return path

    def commit(self, where: Path, name: str, text: str, message: str = "c") -> str:
        target = Path(where) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git("add", "--", name, cwd=where)
        git("commit", "-q", "-m", message, cwd=where)
        return git("rev-parse", "HEAD", cwd=where)

    def remote_ref(self, repo: str, ref: str) -> str:
        owner, name = repo.split("/")
        return git("rev-parse", ref, cwd=self.remotes / owner / f"{name}.git")


class ProjectReviewSeedTests(GitCase):
    def test_interrupted_commit_retries_and_parallel_branches_create_the_same_blob(self):
        self.make_remote(REPO)
        data = reviewflow.DEFAULT_GATE.read_bytes()
        self.work.fetch(REPO)
        checkout = self.work.worktree(REPO, "first")
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        hook = hooks / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        git("config", "core.hooksPath", str(hooks), cwd=checkout)
        intent = self.tmp / "first-intent"
        with self.assertRaises(WorkError):
            self.work.seed_project_review(REPO, checkout, "origin/main", data, intent)
        hook.unlink()
        self.assertTrue(self.work.seed_project_review(REPO, checkout, "origin/main", data, intent))
        other = self.work.worktree(REPO, "second")
        self.assertTrue(self.work.seed_project_review(REPO, other, "origin/main", data, self.tmp / "second-intent"))
        self.assertEqual(git("rev-parse", "HEAD:docs/review.py", cwd=other),
                         git("rev-parse", "HEAD:docs/review.py", cwd=checkout))

    def test_untracked_or_staged_author_file_is_preserved(self):
        self.make_remote(REPO)
        self.work.fetch(REPO)
        checkout = self.work.worktree(REPO, "author")
        head = self.work.head(checkout)
        gate = checkout / "docs/review.py"
        gate.parent.mkdir()
        gate.write_text("author version")
        for staged in (False, True):
            if staged:
                git("add", "docs/review.py", cwd=checkout)
            with self.assertRaises(ValueError):
                self.work.seed_project_review(REPO, checkout, "origin/main", b"default", self.tmp / "intent")
            self.assertEqual(gate.read_text(), "author version")
            self.assertEqual(self.work.head(checkout), head)


class CloneFetchTests(GitCase):
    def test_clone_creates_once_and_reuses(self) -> None:
        self.make_remote(REPO)
        path = self.work.clone(REPO)
        self.assertEqual(path, self.tmp / "pwork" / "clones" / "Repo")
        self.assertTrue((path / ".git").exists())
        git("branch", "marker", cwd=path)               # a re-clone would lose this local branch
        self.assertEqual(self.work.clone(REPO), path)
        self.assertIn("marker", git("branch", cwd=path))

    def test_clone_url_scheme_and_missing_remote(self) -> None:
        with self.assertRaises(WorkError) as ctx:
            self.work.clone("Org/Missing")
        self.assertIn("Org/Missing.git", str(ctx.exception))
        self.assertIn("clone", ctx.exception.cmd)
        self.assertTrue(ctx.exception.stderr)
        self.assertIsInstance(ctx.exception, RuntimeError)

    def test_bad_repo_names_are_refused(self) -> None:
        for bad in ("Org", "Org/..", "../x", "a/b/c", "Org/Re po"):
            with self.assertRaises(ValueError, msg=bad):
                self.work.clone(bad)

    def test_fetch_clones_first_and_picks_up_new_commits(self) -> None:
        self.make_remote(REPO)
        self.work.fetch(REPO)                           # clones as needed
        path = self.work.clone_path(REPO)
        before = git("rev-parse", "origin/main", cwd=path)
        other = self.other_clone(REPO)
        new = self.commit(other, "b.txt", "b", "second")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)
        self.work.fetch(REPO)
        self.assertEqual(git("rev-parse", "origin/main", cwd=path), new)
        self.assertNotEqual(before, new)

    def test_fetch_prunes_deleted_remote_branches(self) -> None:
        self.make_remote(REPO)
        other = self.other_clone(REPO)
        git("push", "-q", "origin", "HEAD:refs/heads/gone", cwd=other)
        self.work.fetch(REPO)
        path = self.work.clone_path(REPO)
        self.assertIn("origin/gone", git("branch", "-r", cwd=path))
        git("push", "-q", "origin", ":refs/heads/gone", cwd=other)
        self.work.fetch(REPO)
        self.assertNotIn("origin/gone", git("branch", "-r", cwd=path))


class WorktreeTests(GitCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_remote(REPO)

    def test_new_branch_starts_from_origin_main(self) -> None:
        path = self.work.worktree(REPO, "feat/ah02-thing")
        self.assertEqual(path, self.tmp / "pwork" / "wt" / "Repo" / "feat--ah02-thing")
        self.assertTrue((path / "README.md").exists())
        self.assertEqual(self.work.head(path), self.remote_ref(REPO, "main"))
        self.assertEqual(git("branch", "--show-current", cwd=path), "feat/ah02-thing")
        self.assertEqual(self.work.ahead(path), 0)

    def test_base_other_than_main(self) -> None:
        other = self.other_clone(REPO)
        git("checkout", "-q", "-b", "dev", cwd=other)
        sha = self.commit(other, "dev.txt", "d")
        git("push", "-q", "origin", "HEAD:refs/heads/dev", cwd=other)
        self.work.fetch(REPO)
        path = self.work.worktree(REPO, "feat/on-dev", base="dev")
        self.assertEqual(self.work.head(path), sha)

    def test_existing_remote_branch_is_checked_out_as_is(self) -> None:
        other = self.other_clone(REPO)
        git("checkout", "-q", "-b", "feat/remote", cwd=other)
        sha = self.commit(other, "r.txt", "r")
        git("push", "-q", "origin", "HEAD:refs/heads/feat/remote", cwd=other)
        self.work.fetch(REPO)
        path = self.work.worktree(REPO, "feat/remote")
        self.assertEqual(self.work.head(path), sha)
        self.assertEqual(git("branch", "--show-current", cwd=path), "feat/remote")
        self.assertFalse(self.work.unpushed(path, "feat/remote"))
        self.assertFalse(self.work.foreign(path, "feat/remote"))

    def test_reuse_keeps_local_work(self) -> None:
        path = self.work.worktree(REPO, "feat/x")
        local = self.commit(path, "x.txt", "x")
        self.assertEqual(self.work.worktree(REPO, "feat/x"), path)
        self.assertEqual(self.work.head(path), local)

    def test_deleted_directory_is_recreated_from_the_local_branch(self) -> None:
        path = self.work.worktree(REPO, "feat/x")
        local = self.commit(path, "x.txt", "x")
        shutil.rmtree(path)
        again = self.work.worktree(REPO, "feat/x")
        self.assertEqual(again, path)
        self.assertEqual(self.work.head(again), local)      # the branch kept the commit; never reset

    def test_existing_local_branch_is_not_reset(self) -> None:
        clone = self.work.clone(REPO)
        git("branch", "feat/keep", "origin/main", cwd=clone)
        other = self.other_clone(REPO)
        self.commit(other, "n.txt", "n")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)
        self.work.fetch(REPO)
        before = git("rev-parse", "feat/keep", cwd=clone)
        path = self.work.worktree(REPO, "feat/keep")
        self.assertEqual(self.work.head(path), before)

    def test_unknown_base_raises_with_command_and_stderr(self) -> None:
        with self.assertRaises(WorkError) as ctx:
            self.work.worktree(REPO, "feat/y", base="nope")
        self.assertIn("worktree", ctx.exception.cmd)
        self.assertIn("origin/nope", ctx.exception.cmd)
        self.assertTrue(ctx.exception.stderr)

    def test_bad_branch_names_are_refused(self) -> None:
        for bad in ("", "-x", "../evil", "a/../b", "/abs"):
            with self.assertRaises(ValueError, msg=bad):
                self.work.worktree(REPO, bad)


class BranchStateTests(GitCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_remote(REPO)
        self.branch = "feat/work"
        self.path = self.work.worktree(REPO, self.branch)

    def test_ahead_unpushed_push_cycle(self) -> None:
        self.assertFalse(self.work.unpushed(self.path, self.branch))     # nothing local yet
        first = self.commit(self.path, "a.txt", "a")
        self.assertEqual(self.work.ahead(self.path), 1)
        self.assertTrue(self.work.unpushed(self.path, self.branch))       # no origin/<branch> yet, ahead > 0
        self.work.push(self.path, self.branch)
        self.assertEqual(self.remote_ref(REPO, f"refs/heads/{self.branch}"), first)
        self.assertEqual(git("rev-parse", f"origin/{self.branch}", cwd=self.path), first)   # tracking ref is current
        self.assertFalse(self.work.unpushed(self.path, self.branch))
        self.assertFalse(self.work.foreign(self.path, self.branch))
        self.assertEqual(self.work.ahead(self.path), 1)                   # still ahead of origin/main
        second = self.commit(self.path, "b.txt", "b")
        self.assertTrue(self.work.unpushed(self.path, self.branch))       # origin/<branch> is an ancestor of HEAD
        self.work.push(self.path, self.branch)
        self.assertEqual(self.remote_ref(REPO, f"refs/heads/{self.branch}"), second)
        self.assertFalse(self.work.unpushed(self.path, self.branch))

    def test_foreign_push_and_non_forcing_push(self) -> None:
        mine = self.commit(self.path, "a.txt", "a")
        self.work.push(self.path, self.branch)
        other = self.other_clone(REPO)
        git("fetch", "-q", "origin", cwd=other)
        git("checkout", "-q", "-B", self.branch, f"origin/{self.branch}", cwd=other)
        theirs = self.commit(other, "theirs.txt", "t")
        git("push", "-q", "origin", f"HEAD:refs/heads/{self.branch}", cwd=other)
        self.work.fetch(REPO)
        self.assertTrue(self.work.foreign(self.path, self.branch))        # remote moved on without us
        self.assertFalse(self.work.unpushed(self.path, self.branch))
        # we also commit locally: now diverged, and a plain push must be rejected, never forced
        self.commit(self.path, "mine2.txt", "m")
        with self.assertRaises(WorkError):
            self.work.push(self.path, self.branch)
        self.assertEqual(self.remote_ref(REPO, f"refs/heads/{self.branch}"), theirs)
        self.assertNotEqual(mine, theirs)

    def test_is_ancestor(self) -> None:
        base = self.work.head(self.path)
        tip = self.commit(self.path, "a.txt", "a")
        self.assertTrue(self.work.is_ancestor(self.path, base, tip))
        self.assertTrue(self.work.is_ancestor(self.path, tip, tip))
        self.assertFalse(self.work.is_ancestor(self.path, tip, base))
        with self.assertRaises(WorkError):
            self.work.is_ancestor(self.path, "deadbeef" * 5, tip)

    def test_changed_files(self) -> None:
        self.assertEqual(self.work.changed_files(self.path), [])
        self.commit(self.path, "src/a.txt", "a")
        self.commit(self.path, "docs/with space.md", "b")
        self.commit(self.path, "src/a.txt", "a2")
        self.assertEqual(sorted(self.work.changed_files(self.path)), ["docs/with space.md", "src/a.txt"])

    def test_changed_files_ignore_main_moving_on(self) -> None:
        self.commit(self.path, "mine.txt", "m")
        other = self.other_clone(REPO)
        self.commit(other, "main-only.txt", "x")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)
        self.work.fetch(REPO)
        self.assertEqual(self.work.changed_files(self.path), ["mine.txt"])
        self.assertEqual(self.work.ahead(self.path), 1)

    def test_remove_worktree_deletes_directory_and_branch_and_is_idempotent(self) -> None:
        self.commit(self.path, "dirty.txt", "d")
        (self.path / "untracked.txt").write_text("u")
        self.work.remove_worktree(REPO, self.branch)
        self.assertFalse(self.path.exists())
        clone = self.work.clone_path(REPO)
        self.assertEqual(git("branch", "--list", self.branch, cwd=clone), "")
        self.assertNotIn(str(self.path), git("worktree", "list", "--porcelain", cwd=clone))
        self.work.remove_worktree(REPO, self.branch)                      # nothing left: a no-op
        self.work.remove_worktree("Org/Never", "feat/none")               # no clone at all: a no-op

    def test_remove_worktree_when_the_directory_is_already_gone(self) -> None:
        shutil.rmtree(self.path)
        self.work.remove_worktree(REPO, self.branch)
        clone = self.work.clone_path(REPO)
        self.assertEqual(git("branch", "--list", self.branch, cwd=clone), "")
        self.assertNotIn(self.branch.replace("/", "--"), git("worktree", "list", "--porcelain", cwd=clone))


class SpecTests(GitCase):
    def test_spec_main_and_tree(self) -> None:
        self.make_remote(SPEC, {"skills/review/SKILL.md": "v1\n"})
        sha1 = self.work.spec_main(SPEC)
        self.assertEqual(sha1, self.remote_ref(SPEC, "main"))
        tree = self.work.spec_tree(SPEC, sha1)
        self.assertEqual(tree, self.tmp / "pwork" / "spec" / sha1)
        self.assertEqual((tree / "skills" / "review" / "SKILL.md").read_text(), "v1\n")
        self.assertEqual(self.work.head(tree), sha1)
        self.assertEqual(self.work.spec_tree(SPEC, sha1), tree)           # reused

        other = self.other_clone(SPEC)
        self.commit(other, "skills/review/SKILL.md", "v2\n")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)
        sha2 = self.work.spec_main(SPEC)                                  # fetches
        self.assertNotEqual(sha1, sha2)
        tree2 = self.work.spec_tree(SPEC, sha2)
        self.assertEqual((tree2 / "skills" / "review" / "SKILL.md").read_text(), "v2\n")
        self.assertEqual((tree / "skills" / "review" / "SKILL.md").read_text(), "v1\n")   # the old tree stays

    def test_spec_tree_fetches_an_unknown_sha_and_rejects_junk(self) -> None:
        self.make_remote(SPEC)
        self.work.spec_main(SPEC)
        other = self.other_clone(SPEC)
        new = self.commit(other, "new.md", "n")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)
        tree = self.work.spec_tree(SPEC, new)                             # not fetched yet: fetches itself
        self.assertTrue((tree / "new.md").exists())
        for bad in ("../x", "main", "zz" * 10, ""):
            with self.assertRaises(ValueError, msg=bad):
                self.work.spec_tree(SPEC, bad)


class InRepositorySpecTests(GitCase):
    """A Spec kept in a repository's `spec/` (personal `spec_dir`): a copy of that directory and the root's AGENTS.md,
    CLAUDE.md and README.md at one commit, never a checkout of the code."""

    APP = "me/App"

    def setUp(self) -> None:
        super().setUp()
        self.work = Work(self.tmp / "pwork", f"file://{self.remotes}/", qualify_owner=True, partial=False)
        self.make_remote(self.APP, {"README.md": "app\n", "AGENTS.md": "agents\n", "src/app.py": "code\n",
                                    "docs/README.md": "not the root one\n", "spec/roadmap.md": "v1\n",
                                    "spec/contracts/api.md": "api\n", "spec/data.json": "{}\n",
                                    ".gitattributes": "spec/** export-ignore\n"})
        other = self.other_clone(self.APP)
        os.symlink("../src/app.py", other / "spec" / "link.py")
        git("add", "spec/link.py", cwd=other)
        git("commit", "-qm", "a symlink in the Spec", cwd=other)
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)
        self.sha = self.work.spec_main(self.APP)

    def files(self, root: Path) -> list:
        return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() or p.is_symlink())

    def test_copies_the_directory_and_the_root_files_only(self) -> None:
        snap = self.work.spec_snapshot(self.APP, self.sha, "spec/")
        self.assertEqual(snap, self.tmp / "pwork" / "spec" / "me__App" / f"{self.sha}~spec")
        self.assertEqual(self.files(snap), ["AGENTS.md", "README.md", "spec/contracts/api.md", "spec/data.json",
                                            "spec/roadmap.md"])        # no code, no symlink, export-ignore ignored
        self.assertFalse((snap / ".git").exists())
        self.assertEqual(reviewflow.dir_guidance(snap, "spec"),
                         [str(snap / "AGENTS.md"), str(snap / "README.md"), str(snap / "spec/contracts/api.md"),
                          str(snap / "spec/roadmap.md")])
        self.assertEqual(self.work.spec_snapshot(self.APP, self.sha, "spec"), snap)          # made once

    def test_each_commit_has_its_own_copy_and_a_new_one_is_fetched(self) -> None:
        old = self.work.spec_snapshot(self.APP, self.sha, "spec")
        other = self.other_clone(self.APP)
        new = self.commit(other, "spec/roadmap.md", "v2\n")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)
        fresh = self.work.spec_snapshot(self.APP, new, "spec")                 # not fetched yet: fetches itself
        self.assertEqual(((old / "spec/roadmap.md").read_text(), (fresh / "spec/roadmap.md").read_text()),
                         ("v1\n", "v2\n"))
        tree = self.work.spec_tree(self.APP, self.sha)                      # the whole-repository form stays apart
        self.assertNotEqual(tree, old)
        self.assertTrue((tree / "src" / "app.py").exists())

    def test_a_missing_directory_or_a_bad_name_is_refused(self) -> None:
        with self.assertRaisesRegex(WorkError, "has no docs/spec/"):
            self.work.spec_snapshot(self.APP, self.sha, "docs/spec")
        for bad in ("../x", "spec/../src", "", "/", ".git"):
            with self.assertRaises(ValueError, msg=bad):
                self.work.spec_snapshot(self.APP, self.sha, bad)
        with self.assertRaises(ValueError):
            self.work.spec_snapshot(self.APP, "main", "spec")
        self.assertFalse(any(p.name.endswith(".tmp") for p in (self.tmp / "pwork" / "spec").rglob("*")))


class WorkErrorTests(unittest.TestCase):
    def test_only_transient_fetch_errors_are_retried(self) -> None:
        work = Work("/tmp/pworkflow-unused", "https://github.com")
        for command, error, calls in (
            ("fetch", "LibreSSL SSL_connect: SSL_ERROR_SYSCALL", 2),
            ("fetch", "Authentication failed", 1),
            ("push", "LibreSSL SSL_connect: SSL_ERROR_SYSCALL", 1),
        ):
            with self.subTest(command=command, error=error):
                args = [command, "origin"]
                failed = subprocess.CompletedProcess(["git", *args], 128, "", error)
                succeeded = subprocess.CompletedProcess(["git", *args], 0, "", "")
                with mock.patch.object(work, "_run", side_effect=[failed, succeeded]) as run:
                    if calls == 2:
                        self.assertEqual(work._git(args), "")
                    else:
                        with self.assertRaises(WorkError):
                            work._git(args)
                    self.assertEqual(run.call_args_list, [mock.call(args, None)] * calls)

    def test_credentials_in_urls_are_scrubbed(self) -> None:
        err = WorkError(["git", "clone", "http://bot:s3cret@host:3000/O/R.git", "/x"],
                        "fatal: unable to access 'http://bot:s3cret@host:3000/O/R.git/'", 128)
        self.assertNotIn("s3cret", str(err))
        self.assertNotIn("s3cret", err.cmd)
        self.assertNotIn("s3cret", err.stderr)
        self.assertIn("host:3000", str(err))
        self.assertEqual(err.returncode, 128)


class NamespaceAndCollisionTests(GitCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_remote(REPO)

    def test_default_namespace_is_flat_and_ops_load_sets_chain_namespace(self) -> None:
        self.assertEqual(self.work.namespace, "")
        self.assertEqual(self.work.worktree_path(REPO, "feat/x"),
                         self.tmp / "pwork" / "wt" / "Repo" / "feat--x")

        secrets = self.tmp / "secrets.json"
        secrets.write_text(json.dumps({"gitea": {"token": "tok"}}))
        cfg_path = self.tmp / "config.json"
        cfg_path.write_text(json.dumps({"gitea_url": "http://127.0.0.1:3000", "operator": "op",
                                        "secrets_file": str(secrets)}))
        # the active profile is read from HOME/profiles/active.json: use a temp HOME, not this machine's choice
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(ops, "HOME", self.tmp):
            os.environ.pop("PWF_CHAIN", None)
            os.environ.pop("PWF_PROFILE", None)
            ctx_plain = ops.load(str(cfg_path))
            ctx_chain = ops.load(str(cfg_path), "Org/Repo#1475")
        self.assertEqual(ctx_plain.work.namespace, "")
        self.assertEqual(ctx_chain.work.namespace, "chain-1475")
        with mock.patch.dict(os.environ, {"PWF_CHAIN": "Org/Repo#2048"}, clear=False), \
                mock.patch.object(ops, "HOME", self.tmp):
            os.environ.pop("PWF_PROFILE", None)
            ctx_env = ops.load(str(cfg_path))
        self.assertEqual(ctx_env.work.namespace, "chain-2048")

    def test_invalid_namespace_is_rejected(self) -> None:
        for bad in ("..", ".", "../evil", "a/b", "a\\b", "x..y"):
            with self.assertRaises(ValueError, msg=bad):
                Work(self.tmp / "pwork", f"file://{self.remotes}/", namespace=bad)

    def test_namespaced_worktree_reuses_legacy_flat_and_isolates_new_branches(self) -> None:
        # Simulate an already-running chain (#1475) whose worktree was created before namespaces existed
        legacy_wt = self.work.worktree(REPO, "feat/legacy")
        self.assertEqual(legacy_wt, self.tmp / "pwork" / "wt" / "Repo" / "feat--legacy")
        sha = self.commit(legacy_wt, "legacy.txt", "keep me\n")

        restarted = Work(self.tmp / "pwork", f"file://{self.remotes}/", namespace="chain-1475")
        self.assertEqual(restarted.worktree_path(REPO, "feat/legacy"), legacy_wt)
        self.assertEqual(restarted.worktree(REPO, "feat/legacy"), legacy_wt)
        self.assertEqual(restarted.head(legacy_wt), sha)

        # New branches on the restarted chain go under wt/<Repo>/chain-1475/<slug>
        fresh_wt = restarted.worktree(REPO, "feat/fresh")
        self.assertEqual(fresh_wt, self.tmp / "pwork" / "wt" / "Repo" / "chain-1475" / "feat--fresh")
        self.assertTrue((fresh_wt / "README.md").exists())

        # Peer chain (#1600) gets its own namespace directory
        peer = Work(self.tmp / "pwork", f"file://{self.remotes}/", namespace="chain-1600")
        peer_wt = peer.worktree(REPO, "feat/peer")
        self.assertEqual(peer_wt, self.tmp / "pwork" / "wt" / "Repo" / "chain-1600" / "feat--peer")

        # Cleaning up legacy worktree through the namespaced instance removes the legacy dir and branch
        restarted.remove_worktree(REPO, "feat/legacy")
        self.assertFalse(legacy_wt.exists())
        self.assertEqual(git("branch", "--list", "feat/legacy", cwd=self.work.clone_path(REPO)), "")

    def test_worktree_refuses_branch_already_checked_out_by_another_chain(self) -> None:
        w1 = Work(self.tmp / "pwork", f"file://{self.remotes}/", namespace="chain-1")
        w2 = Work(self.tmp / "pwork", f"file://{self.remotes}/", namespace="chain-2")
        wt1 = w1.worktree(REPO, "feat/shared")
        sha1 = self.commit(wt1, "c1.txt", "chain 1\n")

        with self.assertRaises(WorkError) as cm:
            w2.worktree(REPO, "feat/shared")
        self.assertIn("feat/shared", str(cm.exception))
        self.assertFalse(w2.worktree_path(REPO, "feat/shared").exists())
        self.assertEqual(w1.head(wt1), sha1)

    def test_remove_worktree_never_deletes_branch_checked_out_by_another_chain(self) -> None:
        w1 = Work(self.tmp / "pwork", f"file://{self.remotes}/", namespace="chain-1")
        w2 = Work(self.tmp / "pwork", f"file://{self.remotes}/", namespace="chain-2")
        wt1 = w1.worktree(REPO, "feat/shared")
        sha1 = self.commit(wt1, "c1.txt", "chain 1\n")

        # Chain 2 calling remove_worktree for the same branch name must NOT delete Chain 1's worktree or branch ref
        w2.remove_worktree(REPO, "feat/shared")
        self.assertTrue(wt1.exists())
        clone = w1.clone_path(REPO)
        self.assertEqual(git("rev-parse", "refs/heads/feat/shared", cwd=clone), sha1)

        # Chain 1 removing its own worktree removes both directory and branch
        w1.remove_worktree(REPO, "feat/shared")
        self.assertFalse(wt1.exists())
        self.assertEqual(git("branch", "--list", "feat/shared", cwd=clone), "")


class RepoLockAndConcurrencyTests(GitCase):
    def setUp(self) -> None:
        super().setUp()
        self.make_remote(REPO)
        self.make_remote(SPEC, {"skills/review/SKILL.md": "spec v1\n"})

    def test_reentrant_operations_and_lock_files(self) -> None:
        w = Work(self.tmp / "pwork", f"file://{self.remotes}/", namespace="chain-1")
        wt = w.worktree(REPO, "feat/p1")
        self.commit(wt, "p1.txt", "hello\n")
        w.push(wt, "feat/p1")                           # infers repo lock from path under wt/Repo/...
        self.commit(wt, "p1.txt", "hello 2\n")
        w.push(wt, "feat/p1", repo=REPO)                # explicit repo parameter also works
        w.remove_worktree(REPO, "feat/p1")

        spec_sha = w.spec_main(SPEC)
        tree = w.spec_tree(SPEC, spec_sha)
        self.assertTrue((tree / "skills" / "review" / "SKILL.md").exists())
        self.assertTrue((self.tmp / "pwork" / "clones" / ".Repo.lock").exists())
        self.assertTrue((self.tmp / "pwork" / "clones" / ".Spec.lock").exists())

    def test_cross_process_flock_serializes_access(self) -> None:
        self.work.clone(REPO)
        lock_file = self.tmp / "pwork" / "clones" / ".Repo.lock"
        code = (
            "import fcntl, os, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "sys.stdin.read()\n"
        )
        holder = subprocess.Popen([sys.executable, "-c", code, str(lock_file)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.stdin.close)
        self.assertEqual(holder.stdout.readline().strip(), "locked")

        finished = threading.Event()
        errors: list = []

        def run_fetch() -> None:
            try:
                self.work.fetch(REPO)
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()

        t = threading.Thread(target=run_fetch)
        t.start()
        self.assertFalse(finished.wait(0.15), "fetch did not wait for cross-process repo lock")
        holder.stdin.close()
        holder.wait(timeout=5)
        self.assertTrue(finished.wait(5.0), "fetch did not finish after lock release")
        t.join(timeout=2)
        self.assertEqual(errors, [])

    def test_multiprocess_concurrent_repo_and_spec_operations(self) -> None:
        spec_sha1 = self.remote_ref(SPEC, "main")
        other_spec = self.other_clone(SPEC)
        spec_sha2 = self.commit(other_spec, "skills/review/SKILL.md", "spec v2\n")
        git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other_spec)

        worker_code = r"""
import json, subprocess, sys
from pathlib import Path
from pwf.work import Work

cfg = json.loads(sys.argv[1])
wid = cfg["wid"]
w = Work(cfg["root"], cfg["base_url"], namespace=f"chain-{wid}")
for r in range(3):
    branch = f"feat/w{wid}-r{r}"
    w.fetch(cfg["repo"])
    wt = w.worktree(cfg["repo"], branch)
    (Path(wt) / f"f-{wid}-{r}.txt").write_text(f"{wid}:{r}\n")
    subprocess.run(["git", "add", "--", f"f-{wid}-{r}.txt"], cwd=wt, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "-qm", f"c {wid} {r}"], cwd=wt, check=True)
    w.push(wt, branch)
    sha = w.spec_main(cfg["spec"])
    assert sha == cfg["spec_sha2"]
    for s in (cfg["spec_sha1"], cfg["spec_sha2"]):
        st = w.spec_tree(cfg["spec"], s)
        assert (Path(st) / "skills" / "review" / "SKILL.md").exists()
    w.remove_worktree(cfg["repo"], branch)
"""
        repo_root = Path(__file__).resolve().parent.parent
        procs = []
        for wid in range(6):
            payload = json.dumps({
                "wid": wid,
                "root": str(self.tmp / "pwork"),
                "base_url": f"file://{self.remotes}/",
                "repo": REPO,
                "spec": SPEC,
                "spec_sha1": spec_sha1,
                "spec_sha2": spec_sha2,
            })
            procs.append(subprocess.Popen(
                [sys.executable, "-c", worker_code, payload],
                cwd=str(repo_root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env={**os.environ, "PYTHONPATH": str(repo_root)},
            ))
        failures = []
        for wid, proc in enumerate(procs):
            out, err = proc.communicate(timeout=60)
            if proc.returncode != 0:
                failures.append(f"worker {wid} exited {proc.returncode}:\n{out}\n{err}")
        self.assertEqual(failures, [], "\n".join(failures))
        # Shared clones must remain healthy with zero leftover PR branches
        for repo in (REPO, SPEC):
            git("fsck", "--no-dangling", cwd=self.work.clone_path(repo))
        self.assertEqual(git("branch", "--list", "feat/*", cwd=self.work.clone_path(REPO)), "")


if __name__ == "__main__":
    unittest.main()
