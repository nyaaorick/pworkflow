"""Work: clones, worktrees and Spec trees against local bare "remotes" (no network)."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


class WorkErrorTests(unittest.TestCase):
    def test_credentials_in_urls_are_scrubbed(self) -> None:
        err = WorkError(["git", "clone", "http://bot:s3cret@host:3000/O/R.git", "/x"],
                        "fatal: unable to access 'http://bot:s3cret@host:3000/O/R.git/'", 128)
        self.assertNotIn("s3cret", str(err))
        self.assertNotIn("s3cret", err.cmd)
        self.assertNotIn("s3cret", err.stderr)
        self.assertIn("host:3000", str(err))
        self.assertEqual(err.returncode, 128)


if __name__ == "__main__":
    unittest.main()
