"""Git clones, PR worktrees and Spec trees owned by pworkflow, all under one `root`.

    root/clones/<Repo>                    partial clone (blobs on demand) of Owner/Repo
    root/wt/<Repo>/<branch, "/" -> "--">  one worktree per PR branch
    root/spec/<sha>                       detached worktree of the Spec clone at a pinned commit

Every Git call goes through one helper; a failure raises `WorkError` with the command and Git's stderr. Pushes never
force. Nothing here touches a clone the user works in.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

GIT_TIMEOUT = 900            # seconds; a hung fetch must not block the loop forever

_REPO = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_URL_AUTH = re.compile(r"(?<=://)[^/@\s]+@")


def _scrub(text: str) -> str:
    """Hide `user:token@` in URLs so a token never reaches a log through an error message."""
    return _URL_AUTH.sub("***@", text)


class WorkError(RuntimeError):
    """A Git command failed. `cmd` is the command line, `stderr` Git's complaint (credentials in URLs removed)."""

    def __init__(self, cmd: Sequence[str], stderr: str = "", returncode: Optional[int] = None):
        self.cmd = _scrub(shlex.join(str(c) for c in cmd))
        self.stderr = _scrub(stderr or "").strip()
        self.returncode = returncode
        super().__init__(f"{self.cmd} failed ({returncode}): {self.stderr}")


class Work:
    def __init__(self, root, git_base_url: str):
        self.root = Path(root)
        self.base_url = git_base_url.rstrip("/")

    # -- paths -----------------------------------------------------------------------------------------------------
    @staticmethod
    def _split(repo: str) -> Tuple[str, str]:
        match = _REPO.match(repo)
        if not match or {".", ".."} & set(match.groups()):
            raise ValueError(f"repo must be Owner/Repo, got {repo!r}")
        return match.group(1), match.group(2)

    @staticmethod
    def _check_branch(branch: str) -> None:
        if not branch or branch.startswith(("-", "/")) or ".." in branch:
            raise ValueError(f"unusable branch name {branch!r}")

    def remote_url(self, repo: str) -> str:
        owner, name = self._split(repo)
        return f"{self.base_url}/{owner}/{name}.git"

    def clone_path(self, repo: str) -> Path:
        return self.root / "clones" / self._split(repo)[1]

    def worktree_path(self, repo: str, branch: str) -> Path:
        self._check_branch(branch)
        return self.root / "wt" / self._split(repo)[1] / branch.replace("/", "--")

    # -- git -------------------------------------------------------------------------------------------------------
    @staticmethod
    def _run(args: Sequence[str], cwd=None) -> "subprocess.CompletedProcess[str]":
        cmd = ["git"] + (["-C", str(cwd)] if cwd is not None else []) + [str(a) for a in args]
        try:
            return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=GIT_TIMEOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except subprocess.TimeoutExpired:
            raise WorkError(cmd, f"timed out after {GIT_TIMEOUT} s") from None
        except OSError as exc:
            raise WorkError(cmd, str(exc)) from None

    def _git(self, args: Sequence[str], cwd=None) -> str:
        done = self._run(args, cwd)
        if done.returncode != 0:
            raise WorkError(done.args, done.stderr, done.returncode)
        return done.stdout.rstrip("\n")

    def _ref_exists(self, cwd, ref: str) -> bool:
        return self._run(["show-ref", "--verify", "--quiet", ref], cwd).returncode == 0

    def _registered(self, clone: Path, path: Path) -> bool:
        listing = self._git(["worktree", "list", "--porcelain"], clone)
        want = os.path.realpath(path)
        return any(line.startswith("worktree ") and os.path.realpath(line[len("worktree "):]) == want
                   for line in listing.splitlines())

    # -- clones ----------------------------------------------------------------------------------------------------
    def clone(self, repo: str) -> Path:
        path = self.clone_path(repo)
        if not (path / ".git").exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            self._git(["clone", "--filter=blob:none", self.remote_url(repo), str(path)])
        return path

    def fetch(self, repo: str) -> None:
        self._git(["fetch", "--prune", "origin"], self.clone(repo))

    # -- PR worktrees ----------------------------------------------------------------------------------------------
    def worktree(self, repo: str, branch: str, base: str = "main") -> Path:
        """The worktree of `branch`: reused, or added from the local branch, `origin/<branch>` or `origin/<base>`."""
        path = self.worktree_path(repo, branch)
        clone = self.clone(repo)
        if path.is_dir() and self._registered(clone, path):
            return path
        self._git(["worktree", "prune"], clone)
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._ref_exists(clone, f"refs/heads/{branch}"):
            args = ["worktree", "add", str(path), branch]
        elif self._ref_exists(clone, f"refs/remotes/origin/{branch}"):
            args = ["worktree", "add", "-b", branch, str(path), f"origin/{branch}"]
        else:
            args = ["worktree", "add", "--no-track", "-b", branch, str(path), f"origin/{base}"]
        self._git(args, clone)
        return path

    def remove_worktree(self, repo: str, branch: str) -> None:
        clone = self.clone_path(repo)
        if not (clone / ".git").exists():
            return
        path = self.worktree_path(repo, branch)
        if path.exists() and self._registered(clone, path):
            self._git(["worktree", "remove", "--force", str(path)], clone)
        self._git(["worktree", "prune"], clone)
        if self._ref_exists(clone, f"refs/heads/{branch}"):
            self._git(["branch", "-D", branch], clone)

    def head(self, path) -> str:
        return self._git(["rev-parse", "HEAD"], path)

    def dirty(self, path) -> bool:
        """Whether the working tree has uncommitted tracked changes, staged changes, or merge conflicts."""
        return bool(self._git(["status", "--porcelain", "--untracked-files=no"], path).strip())

    def ahead(self, path, base: str = "origin/main") -> int:
        return int(self._git(["rev-list", "--count", f"{base}..HEAD"], path))

    def is_ancestor(self, path, a: str, b: str) -> bool:
        done = self._run(["merge-base", "--is-ancestor", a, b], path)
        if done.returncode not in (0, 1):
            raise WorkError(done.args, done.stderr, done.returncode)
        return done.returncode == 0

    def unpushed(self, path, branch: str) -> bool:
        """Local commits the remote branch lacks (and could take as a fast-forward)."""
        remote = f"refs/remotes/origin/{branch}"
        if not self._ref_exists(path, remote):
            return self.ahead(path) > 0
        head, theirs = self.head(path), self._git(["rev-parse", remote], path)
        return head != theirs and self.is_ancestor(path, theirs, head)

    def foreign(self, path, branch: str) -> bool:
        """The remote branch holds commits that are not ours: someone else pushed."""
        remote = f"refs/remotes/origin/{branch}"
        return self._ref_exists(path, remote) and not self.is_ancestor(path, remote, "HEAD")

    def changed_files(self, path, base: str = "origin/main") -> List[str]:
        mine = self._git(["merge-base", base, "HEAD"], path)
        names = self._git(["diff", "--name-only", "-z", mine, "HEAD"], path)
        return [name for name in names.split("\0") if name]

    def push(self, path, branch: str) -> None:
        """Push HEAD to `branch` without forcing (a rejection raises), then refresh `origin/<branch>`."""
        self._check_branch(branch)
        self._git(["push", "origin", f"HEAD:refs/heads/{branch}"], path)
        self._git(["fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], path)

    # -- Spec ------------------------------------------------------------------------------------------------------
    def spec_main(self, spec_repo: str) -> str:
        self.fetch(spec_repo)
        return self._git(["rev-parse", "refs/remotes/origin/main"], self.clone_path(spec_repo))

    def spec_tree(self, spec_repo: str, sha: str) -> Path:
        """A detached worktree of the Spec clone at `sha`, kept for as long as a run needs those skills."""
        if not _SHA.match(sha):
            raise ValueError(f"not a commit sha: {sha!r}")
        clone = self.clone(spec_repo)
        path = self.root / "spec" / sha
        if path.is_dir() and self._registered(clone, path):
            return path
        if self._run(["cat-file", "-e", f"{sha}^{{commit}}"], clone).returncode != 0:
            self.fetch(spec_repo)
        self._git(["worktree", "prune"], clone)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._git(["worktree", "add", "--detach", str(path), sha], clone)
        return path
