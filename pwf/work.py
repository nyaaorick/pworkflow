"""Git clones, PR worktrees and Spec trees owned by pworkflow, all under one `root`.

    root/clones/<Repo>                                partial clone (blobs on demand) of Owner/Repo
    root/clones/.<Repo>.lock                          cross-process flock serializing shared .git mutations
    root/wt/<Repo>/[<namespace>/]<branch, "/" -> "--"> one worktree per PR branch (reusing legacy flat paths)
    root/spec/<sha>                                   detached worktree of the Spec clone at a pinned commit

With `qualify_owner` (the personal profile) <Repo> is `<Owner>__<Repo>` everywhere and Spec trees live under
`spec/<Owner>__<Repo>/<sha>`, so two repositories with the same name never share a clone, a lock or a worktree.
`env` is added to every Git call (a profile's own credentials); `partial=False` makes full clones, so no blob is
fetched later by a Git call that lacks those credentials.

Every Git call goes through one helper; a failure raises `WorkError` with the command and Git's stderr. Pushes never
force. Nothing here touches a clone the user works in.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shlex
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import size

PROJECT_GATE = "docs/review.py"
GIT_TIMEOUT = 900            # seconds; a hung fetch must not block the loop forever
SPEC_ROOT_FILES = ("AGENTS.md", "CLAUDE.md", "README.md")   # copied beside an in-repository Spec

_REPO = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_URL_AUTH = re.compile(r"(?<=://)[^/@\s]+@")
_FETCH_DISCONNECTS = ("ssl_error_syscall", "unexpected eof", "unexpected disconnect", "connection reset by peer")
_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: Dict[str, "_RepoLock"] = {}


def _scrub(text: str) -> str:
    """Hide `user:token@` in URLs so a token never reaches a log through an error message."""
    return _URL_AUTH.sub("***@", text)


class _RepoLock:
    """Thread-safe, re-entrant cross-process exclusive `flock` on one repository lock file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._rlock = threading.RLock()
        self._depth = 0
        self._fd: Optional[int] = None

    def __enter__(self) -> "_RepoLock":
        self._rlock.acquire()
        try:
            if self._depth == 0:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            self._depth += 1
            return self
        except BaseException:
            self._rlock.release()
            raise

    def __exit__(self, *exc_info) -> None:
        try:
            self._depth -= 1
            if self._depth == 0 and self._fd is not None:
                fd, self._fd = self._fd, None
                os.close(fd)
        finally:
            self._rlock.release()


def _get_repo_lock(lock_file: Path) -> _RepoLock:
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    key = os.path.realpath(lock_file)
    with _LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = _RepoLock(Path(key))
            _REPO_LOCKS[key] = lock
        return lock


class WorkError(RuntimeError):
    """A Git command failed. `cmd` is the command line, `stderr` Git's complaint (credentials in URLs removed)."""

    def __init__(self, cmd: Sequence[str], stderr: str = "", returncode: Optional[int] = None):
        self.cmd = _scrub(shlex.join(str(c) for c in cmd))
        self.stderr = _scrub(stderr or "").strip()
        self.returncode = returncode
        super().__init__(f"{self.cmd} failed ({returncode}): {self.stderr}")


class Work:
    def __init__(self, root, git_base_url: str, namespace: str = "", qualify_owner: bool = False,
                 env: Optional[Dict[str, str]] = None, partial: bool = True):
        if namespace and (namespace in (".", "..") or "/" in namespace or "\\" in namespace or ".." in namespace):
            raise ValueError(f"unusable worktree namespace {namespace!r}")
        self.root = Path(root)
        self.base_url = git_base_url.rstrip("/")
        self.namespace = namespace
        self.qualify_owner = qualify_owner
        self.env = dict(env or {})
        self.partial = partial
        self._sizes: Dict[Tuple[str, str, str], int] = {}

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

    def key(self, repo: str) -> str:
        """The directory name of a repository under clones/ and wt/."""
        owner, name = self._split(repo)
        return f"{owner}__{name}" if self.qualify_owner else name

    def clone_path(self, repo: str) -> Path:
        return self.root / "clones" / self.key(repo)

    def lock_path(self, repo: str) -> Path:
        return self.root / "clones" / f".{self.key(repo)}.lock"

    def _repo_lock(self, repo_name: str) -> _RepoLock:
        return _get_repo_lock(self.root / "clones" / f".{repo_name}.lock")

    def _repo_lock_for(self, repo: str) -> _RepoLock:
        return self._repo_lock(self.key(repo))

    def _infer_repo_name(self, path) -> Optional[str]:
        real = Path(os.path.realpath(path))
        for sub in ("wt", "clones"):
            base = Path(os.path.realpath(self.root / sub))
            try:
                rel = real.relative_to(base)
            except ValueError:
                continue
            if rel.parts and not rel.parts[0].startswith("."):
                return rel.parts[0]
        return None

    def worktree_path(self, repo: str, branch: str) -> Path:
        self._check_branch(branch)
        slug = branch.replace("/", "--")
        repo_wt = self.root / "wt" / self.key(repo)
        legacy = repo_wt / slug
        if not self.namespace:
            return legacy
        namespaced = repo_wt / self.namespace / slug
        if not namespaced.exists() and legacy.exists():
            return legacy
        return namespaced

    # -- git -------------------------------------------------------------------------------------------------------
    def _run(self, args: Sequence[str], cwd=None) -> "subprocess.CompletedProcess[str]":
        cmd = ["git"] + (["-C", str(cwd)] if cwd is not None else []) + [str(a) for a in args]
        try:
            return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=GIT_TIMEOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **self.env})
        except subprocess.TimeoutExpired:
            raise WorkError(cmd, f"timed out after {GIT_TIMEOUT} s") from None
        except OSError as exc:
            raise WorkError(cmd, str(exc)) from None

    def _git(self, args: Sequence[str], cwd=None) -> str:
        done = self._run(args, cwd)
        if done.returncode and args[0] == "fetch" and any(
                error in done.stderr.lower() for error in _FETCH_DISCONNECTS):
            done = self._run(args, cwd)
        if done.returncode != 0:
            raise WorkError(done.args, done.stderr, done.returncode)
        return done.stdout.rstrip("\n")

    def _ref_exists(self, cwd, ref: str) -> bool:
        return self._run(["show-ref", "--verify", "--quiet", ref], cwd).returncode == 0

    def _worktrees(self, clone: Path) -> List[Tuple[str, Optional[str]]]:
        entries: List[Tuple[str, Optional[str]]] = []
        wt_path: Optional[str] = None
        wt_branch: Optional[str] = None
        for line in self._git(["worktree", "list", "--porcelain"], clone).splitlines() + [""]:
            if not line:
                if wt_path is not None:
                    entries.append((wt_path, wt_branch))
                wt_path, wt_branch = None, None
            elif line.startswith("worktree "):
                wt_path = os.path.realpath(line[len("worktree "):])
            elif line.startswith("branch "):
                wt_branch = line[len("branch "):]
        return entries

    def _registered(self, clone: Path, path: Path) -> bool:
        want = os.path.realpath(path)
        return any(wt == want for wt, _ in self._worktrees(clone))

    def _branch_holder(self, clone: Path, branch: str, exclude: Optional[Path] = None) -> Optional[str]:
        ref = f"refs/heads/{branch}"
        skip = os.path.realpath(exclude) if exclude is not None else None
        for wt, br in self._worktrees(clone):
            if br == ref and wt != skip:
                return wt
        return None

    # -- clones ----------------------------------------------------------------------------------------------------
    def clone(self, repo: str) -> Path:
        with self._repo_lock_for(repo):
            path = self.clone_path(repo)
            if not (path / ".git").exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                self._git(["clone"] + (["--filter=blob:none"] if self.partial else [])
                          + [self.remote_url(repo), str(path)])
            return path

    def fetch(self, repo: str) -> None:
        with self._repo_lock_for(repo):
            self._git(["fetch", "--prune", "origin"], self.clone(repo))

    # -- PR worktrees ----------------------------------------------------------------------------------------------
    def worktree(self, repo: str, branch: str, base: str = "main") -> Path:
        """The worktree of `branch`: reused, or added from the local branch, `origin/<branch>` or `origin/<base>`."""
        self._check_branch(branch)
        with self._repo_lock_for(repo):
            path = self.worktree_path(repo, branch)
            clone = self.clone(repo)
            if path.is_dir() and self._registered(clone, path):
                return path
            self._git(["worktree", "prune"], clone)
            holder = self._branch_holder(clone, branch, exclude=path)
            if holder is not None:
                raise WorkError(["git", "-C", str(clone), "worktree", "add", str(path), branch],
                                f"branch {branch!r} is already checked out in worktree {holder}", 128)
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
        self._check_branch(branch)
        if not (self.clone_path(repo) / ".git").exists() and not self.lock_path(repo).exists():
            return
        with self._repo_lock_for(repo):
            clone = self.clone_path(repo)
            if not (clone / ".git").exists():
                return
            path = self.worktree_path(repo, branch)
            if path.exists() and self._registered(clone, path):
                self._git(["worktree", "remove", "--force", str(path)], clone)
            self._git(["worktree", "prune"], clone)
            if self._ref_exists(clone, f"refs/heads/{branch}") and self._branch_holder(clone, branch) is None:
                self._git(["branch", "-D", branch], clone)

    def head(self, path) -> str:
        return self._git(["rev-parse", "HEAD"], path)

    def dirty(self, path) -> bool:
        """Whether the working tree has uncommitted tracked changes, staged changes, or merge conflicts."""
        return bool(self._git(["status", "--porcelain", "--untracked-files=no"], path).strip())

    def ahead(self, path, base: str = "origin/main") -> int:
        return int(self._git(["rev-list", "--count", f"{base}..HEAD"], path))

    def has_commit(self, path, sha: str) -> bool:
        return self._run(["cat-file", "-e", f"{sha}^{{commit}}"], path).returncode == 0

    def same_tree(self, path, old: str, head: str) -> bool:
        return self._git(["rev-parse", f"{old}^{{tree}}"], path) == self._git(["rev-parse", f"{head}^{{tree}}"], path)

    def is_ancestor(self, path, a: str, b: str) -> bool:
        done = self._run(["merge-base", "--is-ancestor", a, b], path)
        if done.returncode not in (0, 1):
            raise WorkError(done.args, done.stderr, done.returncode)
        return done.returncode == 0

    def fast_forward(self, path, sha: str) -> None:
        self._git(["merge", "--ff-only", "--", sha], path)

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

    def code_lines(self, path, base: str = "origin/main") -> int:
        """The size of the branch (size.py): changed lines without tests, documentation, lock and generated files."""
        mine, head = self._git(["merge-base", base, "HEAD"], path), self.head(path)
        key = (str(path), mine, head)
        if key not in self._sizes:
            total, rust = 0, []
            for name, n in size.numstat(self._git(["diff", "--numstat", "-z", "-M", mine, head], path)):
                if size.counts(name) and name != PROJECT_GATE:      # pworkflow adds that file itself
                    total += n
                    if name.endswith(".rs"):
                        rust.append(name)
            if rust:
                diff = self._git(["-c", "core.quotePath=false", "diff", "-U0", "-M", "--no-prefix", "--no-color",
                                  "--no-ext-diff", mine, head], path)

                def read(side: str, name: str) -> str:
                    done = self._run(["show", f"{mine if side == 'old' else head}:{name}"], path)
                    return done.stdout if done.returncode == 0 else ""
                total -= size.rust_test_lines(diff, set(rust), read)
            self._sizes[key] = total
        return self._sizes[key]

    def project_review_source(self, checkout: Path, base: str) -> Optional[bytes]:
        entry = self._git(["ls-tree", base, "--", PROJECT_GATE], checkout)
        if not entry:
            return None
        mode, kind, obj = entry.split("\t", 1)[0].split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ValueError(f"{PROJECT_GATE} at {base} must be a regular Python file")
        return self._cat_blobs(checkout, [obj])[0]

    def seed_project_review(self, repo: str, checkout: Path, base: str, default: bytes, intent: Path) -> bool:
        """Add the same file to concurrent delivery branches; preserve project and author changes."""
        with self._repo_lock_for(repo):
            if self.project_review_source(checkout, base) is not None:
                return False
            if self._git(["ls-tree", "HEAD", "--", PROJECT_GATE], checkout):
                return False
            target = checkout / PROJECT_GATE
            if target.parent.is_symlink() or (target.parent.exists() and not target.parent.is_dir()):
                raise ValueError(f"Cannot add {PROJECT_GATE}: docs is not a regular directory")
            head = self.head(checkout)
            resuming = intent.is_file() and intent.read_text() == head
            index = self._git(["ls-files", "--stage", "--", PROJECT_GATE], checkout)
            if index:
                mode, blob, stage = index.split("\t", 1)[0].split()
                if not (resuming and mode == "100644" and stage == "0" and
                        self._cat_blobs(checkout, [blob])[0] == default):
                    raise ValueError(f"Preserve the staged changes to {PROJECT_GATE} before review")
            if target.exists() or target.is_symlink():
                if not (resuming and not target.is_symlink() and target.is_file() and target.read_bytes() == default):
                    raise ValueError(f"Preserve the existing local {PROJECT_GATE} before review")
            if self._git(["status", "--porcelain", "--untracked-files=no", "--", ".", f":(exclude){PROJECT_GATE}"],
                         checkout):
                raise ValueError(f"Preserve the pending worktree changes before adding {PROJECT_GATE}")
            intent.write_text(head)
            target.parent.mkdir(exist_ok=True)
            if not target.exists():
                with target.open("xb") as out:
                    out.write(default)
            self._git(["add", "-f", "--", PROJECT_GATE], checkout)
            self._git(["-c", "user.name=pworkflow", "-c", "user.email=pworkflow@localhost",
                       "commit", "--only", "-m", "Add the personal project review gate", "--", PROJECT_GATE], checkout)
            intent.unlink(missing_ok=True)
            return True

    def push(self, path, branch: str, repo: Optional[str] = None) -> None:
        """Push HEAD to `branch` without forcing (a rejection raises), then refresh `origin/<branch>`."""
        self._check_branch(branch)
        repo_name = self.key(repo) if repo else self._infer_repo_name(path)
        cm = self._repo_lock(repo_name) if repo_name else contextlib.nullcontext()
        with cm:
            self._git(["push", "origin", f"HEAD:refs/heads/{branch}"], path)
            self._git(["fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], path)

    # -- Spec ------------------------------------------------------------------------------------------------------
    def spec_main(self, spec_repo: str, branch: str = "main") -> str:
        """The head of the Spec branch after a fetch (the latest Spec)."""
        self._check_branch(branch)
        with self._repo_lock_for(spec_repo):
            self.fetch(spec_repo)
            return self._git(["rev-parse", f"refs/remotes/origin/{branch}"], self.clone_path(spec_repo))

    def spec_tree(self, spec_repo: str, sha: str) -> Path:
        """A detached worktree of the Spec clone at `sha`, kept for as long as a run needs those skills."""
        if not _SHA.match(sha):
            raise ValueError(f"not a commit sha: {sha!r}")
        with self._repo_lock_for(spec_repo):
            clone = self.clone(spec_repo)
            path = self.root / "spec" / (f"{self.key(spec_repo)}/{sha}" if self.qualify_owner else sha)
            if path.is_dir() and self._registered(clone, path):
                return path
            if self._run(["cat-file", "-e", f"{sha}^{{commit}}"], clone).returncode != 0:
                self.fetch(spec_repo)
            self._git(["worktree", "prune"], clone)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._git(["worktree", "add", "--detach", str(path), sha], clone)
            return path

    def spec_snapshot(self, repo: str, sha: str, spec_dir: str) -> Path:
        """A read-only copy of a Spec kept inside a repository: `spec_dir` and the root's SPEC_ROOT_FILES at `sha`,
        nothing else (no worktree, no checkout of the code). Read from Git's objects, so `export-ignore` attributes
        cannot drop a file; symbolic links and submodules are left out. Made once per (sha, dir)."""
        if not _SHA.match(sha):
            raise ValueError(f"not a commit sha: {sha!r}")
        folder = spec_dir.strip().strip("/")
        if not folder or any(part in ("", ".", "..", ".git") for part in folder.split("/")):
            raise ValueError(f"not a Spec directory: {spec_dir!r}")
        with self._repo_lock_for(repo):
            clone = self.clone(repo)
            path = self.root / "spec" / self.key(repo) / f"{sha}~{folder.replace('/', '~')}"
            if path.is_dir():
                return path
            if self._run(["cat-file", "-e", f"{sha}^{{commit}}"], clone).returncode != 0:
                self.fetch(repo)
            listing = self._git(["ls-tree", "-r", "-z", "--full-tree", sha, "--", *SPEC_ROOT_FILES, folder], clone)
            blobs = []
            for entry in filter(None, listing.split("\0")):
                meta, name = entry.split("\t", 1)
                mode, kind, obj = meta.split()
                parts = name.split("/")
                if kind == "blob" and mode in ("100644", "100755") and not any(
                        x in ("", ".", "..", ".git") for x in parts):
                    blobs.append((name, obj))
            if not any(name.startswith(folder + "/") for name, _ in blobs):
                raise WorkError(["ls-tree", sha, folder], f"{repo} has no {folder}/ at {sha[:12]}")
            data = self._cat_blobs(clone, [obj for _, obj in blobs])
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            shutil.rmtree(tmp, ignore_errors=True)
            for (name, _), content in zip(blobs, data):
                target = tmp / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            tmp.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, path)
            return path

    def _cat_blobs(self, clone: Path, objects: List[str]) -> List[bytes]:
        """The contents of these blobs, through one `git cat-file --batch`."""
        if not objects:
            return []
        cmd = ["git", "-C", str(clone), "cat-file", "--batch"]
        try:
            done = subprocess.run(cmd, input=("\n".join(objects) + "\n").encode(), capture_output=True,
                                  timeout=GIT_TIMEOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **self.env})
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise WorkError(cmd, str(exc)) from None
        if done.returncode != 0:
            raise WorkError(cmd, done.stderr.decode("utf-8", "replace"), done.returncode)
        out, pos, contents = done.stdout, 0, []
        for obj in objects:
            end = out.index(b"\n", pos)
            header = out[pos:end].split()
            if len(header) != 3 or header[1] != b"blob":
                raise WorkError(cmd, f"unexpected object for {obj}: {out[pos:end]!r}")
            size = int(header[2])
            contents.append(out[end + 1:end + 1 + size])
            pos = end + 1 + size + 1
        return contents
