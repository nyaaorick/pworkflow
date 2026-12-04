"""Detached CLI sessions on any CLI, tracked in `rundir/sessions.json`.

A session is `/bin/sh -c '<argv> < prompt > log 2>&1; echo $? > exitfile'` started in its own process group, so it
survives the pworkflow process. A CLI that takes the prompt only as an argument (`agy -p <prompt>`) puts the token
`{prompt}` in its template; the shell fills it from the prompt file when the session starts. The table (running sessions, a history of the last 300 ends, per-CLI usage holds) is
rewritten atomically after every change; a new `Sessions` on the same rundir picks the running sessions up again from
the pid and the exit file. Success is judged by the caller from the exit code, Git and Gitea; this module only starts,
watches and stops processes.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from .model import Session

HISTORY_LIMIT = 300
LIMIT_HOLD_SECONDS = 1800
LOG_TAIL_CHARS = 4000
TERM_GRACE_SECONDS = 5.0
EXIT_TIMEOUT = 124
EXIT_VANISHED = -1
EXIT_STOPPED = -15

_MARKER = "pwf-session"                      # $0 of the wrapper shell; lets us recognise our own processes
_SCRIPT = '{cmd} < "$1" > "$2" 2>&1; echo $? > "$3"'
_SCRIPT_PRE = '{pre} > "$2" 2>&1 < /dev/null; {cmd} < "$1" >> "$2" 2>&1; echo $? > "$3"'   # a fixed step first
_PROMPT_ARG = '"$(cat "$1")"'                 # the `{prompt}` template token: the prompt file's text
MAX_PROMPT_ARG = 120_000                     # bytes; Linux refuses one argument over 128 KiB ("Argument list too long", exit 126)
_PROMPT_FILE = ("Your complete task is in the file {path} . It is too long for the command line. Read the whole file first, "
                "from the first to the last line, in parts if needed. Then follow it exactly as if it were written here.")
_PLACEHOLDER = re.compile(r"\{(?:model|effort)\}")
_RESET_AT = re.compile(r"try again at ([A-Z][a-z]{2})[a-z]* (\d{1,2})(?:st|nd|rd|th)?,? (\d{4}),? (\d{1,2}):(\d{2}) ?([AP]M)")
_RESETS = re.compile(r"(?i)resets? (?:at )?(\d{1,2})(?::(\d{2}))? ?([ap]m)")


def limit_reset(tail: str, now: float) -> Optional[float]:
    """The reset time a CLI names in its usage-limit message (local time), or None.
    codex: "try again at Nov 28th, 2026 5:41 PM"; claude: "resets 5pm" (the next such hour)."""
    import datetime
    m = _RESET_AT.search(tail)
    if m:
        mon, day, year, hour, minute, ampm = m.groups()
        try:
            when = datetime.datetime.strptime(f"{mon} {day} {year} {hour}:{minute} {ampm}", "%b %d %Y %I:%M %p")
        except ValueError:
            return None
        return when.timestamp() if when.timestamp() > now else None
    m = _RESETS.search(tail)
    if m:
        hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        minute = int(m.group(2) or 0)
        base = datetime.datetime.fromtimestamp(now)
        when = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when.timestamp() <= now:
            when += datetime.timedelta(days=1)
        return when.timestamp()
    return None
_SESSION_FIELDS = frozenset(Session.__dataclass_fields__)


class Locked(RuntimeError):
    """Another process already runs this chain."""


@contextlib.contextmanager
def chain_lock(rundir) -> Iterator[None]:
    """Exclusive, non-blocking lock on `rundir/lock`; released when the block ends or the process dies."""
    rundir = Path(rundir)
    rundir.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(rundir / "lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise Locked(f"another pwf process holds {rundir / 'lock'}") from None
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(fd)                         # closing the descriptor drops the flock


def is_chain_locked(rundir) -> bool:
    """Whether a live process holds `chain_lock(rundir)` (`rundir/lock`). Read-only when unlocked or absent."""
    lock_path = Path(rundir) / "lock"
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
    except FileNotFoundError:
        return False
    except PermissionError:
        try:
            fd = os.open(str(lock_path), os.O_RDONLY)
        except OSError:
            return False
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                return True
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _empty_state() -> Dict[str, Any]:
    return {"running": {}, "history": [], "held": {}}


def _session(raw: Dict[str, Any]) -> Session:
    return Session(**{k: v for k, v in raw.items() if k in _SESSION_FIELDS})


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _signal_group(pgid: int, sig: int) -> None:
    if pgid <= 1 or pgid == os.getpgrp():    # never signal init or ourselves
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _ours(pid: int) -> bool:
    """Whether `pid` is a live session wrapper of ours (group leader whose command line carries the marker).

    Guards against signalling a stranger that inherited a recycled pid, e.g. after a reboot.
    """
    try:
        if os.getpgid(pid) != pid:
            return False
    except (ProcessLookupError, PermissionError):
        return False
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return True                          # no ps to ask: the group-leader test has to do
    return _MARKER in out


def _read_exit(path: str) -> Optional[int]:
    try:
        return int(Path(path).read_text().strip())
    except (OSError, ValueError):
        return None


def _tail(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 4 * LOG_TAIL_CHARS))
            data = fh.read()
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")[-LOG_TAIL_CHARS:]


class Sessions:
    term_grace = TERM_GRACE_SECONDS          # seconds between SIGTERM and SIGKILL in stop()

    def __init__(self, rundir, clis: Dict[str, Any], roles: Dict[str, Any],
                 clock: Callable[[], float] = time.time, which: Callable[[str], Optional[str]] = shutil.which):
        self.rundir = Path(rundir)
        self.clis = clis
        self.roles = roles
        self._clock = clock
        self._which = which
        self._procs: Dict[str, subprocess.Popen] = {}        # kept only to reap our own children
        self._path = self.rundir / "sessions.json"
        self.rundir.mkdir(parents=True, exist_ok=True)
        if not self._path.exists():
            self._save(_empty_state())

    # -- state -----------------------------------------------------------------------------------------------------
    def _load(self) -> Dict[str, Any]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _empty_state()
        state = _empty_state()
        for name, default in state.items():
            if isinstance(raw.get(name), type(default)):
                state[name] = raw[name]
        return state

    def _save(self, state: Dict[str, Any]) -> None:
        now = self._clock()
        state["held"] = {cli: until for cli, until in state["held"].items() if until > now}
        state["history"] = state["history"][-HISTORY_LIMIT:]
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._path)

    def _record_end(self, state: Dict[str, Any], s: Session, code: int, limit: bool = False,
                    stopped: bool = False) -> None:
        state["running"].pop(s.key, None)
        state["history"].append({"key": s.key, "role": s.role, "pr": s.pr, "attempt": s.attempt, "cli": s.cli,
                                 "kind": s.kind, "code": code, "ended": self._clock(), "limit": limit,
                                 "stopped": stopped})
        proc = self._procs.pop(s.key, None)
        if proc is not None:
            proc.poll()

    # -- queries ---------------------------------------------------------------------------------------------------
    def running(self) -> Dict[str, Session]:
        return {key: _session(raw) for key, raw in self._load()["running"].items()}

    def held(self) -> Dict[str, float]:
        now = self._clock()
        return {cli: until for cli, until in self._load()["held"].items() if until > now}

    def failures(self, role: str, pr: str, attempt: int) -> int:
        return sum(1 for e in self._load()["history"]
                   if e.get("role") == role and e.get("pr") == pr and e.get("attempt") == attempt
                   and e.get("code") != 0 and not e.get("limit") and not e.get("stopped"))

    def manager_failures(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for e in self._load()["history"]:
            if e.get("role") != "manager" or e.get("code") == 0 or e.get("limit") or e.get("stopped"):
                continue
            for event in str(e.get("kind", "")).split(","):
                event = event.strip()
                if event:
                    counts[event] = counts.get(event, 0) + 1
        return counts

    # -- choosing and building the command -------------------------------------------------------------------------
    def pick(self, role: str, cli: str = "", model: str = "") -> Optional[Dict[str, str]]:
        entries = [dict(e) for e in self.roles.get(role, [])]
        if cli:
            mine = [e for e in entries if e.get("cli") == cli] or [{"cli": cli, "model": "", "effort": ""}]
            if model:
                for e in mine:
                    e["model"] = model
            entries = mine + [e for e in entries if e.get("cli") != cli]
        held = self.held()
        for entry in entries:
            name = entry.get("cli", "")
            spec = self.clis.get(name)
            if not spec or name in held:
                continue
            argv = spec.get("argv") or []
            if not argv or not self._which(argv[0]):
                continue
            return {"cli": name, "model": entry.get("model") or "", "effort": entry.get("effort") or ""}
        return None

    def argv(self, cli: str, model: str, effort: str) -> List[str]:
        """Fill `{model}` and `{effort}` in the CLI's template; an empty value drops its token and a flag before it."""
        values = {"{model}": model or "", "{effort}": effort or ""}
        out: List[str] = []
        for token in self.clis[cli]["argv"]:
            holes = _PLACEHOLDER.findall(token)
            if holes and any(not values[h] for h in holes):
                # `-c` + `key={effort}` or `--model` + `{model}`: the flag is useless without its value. A token that
                # is itself a flag (`--model={model}`) stands alone and leaves the previous flag alone.
                if out and out[-1].startswith("-") and not token.startswith("-"):
                    out.pop()
                continue
            out.append(_PLACEHOLDER.sub(lambda m: values[m.group(0)], token))
        return out

    # -- life cycle ------------------------------------------------------------------------------------------------
    def spawn(self, key: str, role: str, pr: str, attempt: int, cwd, prompt: str, timeout: float, cli: str = "",
              model: str = "", kind: str = "", env: Optional[Dict[str, str]] = None,
              pre: Optional[List[str]] = None, unset: Sequence[str] = ()) -> Optional[Session]:
        """`pre`: a command run in `cwd` before the CLI, inside the same session (timeout and stop cover both);
        its exit code is ignored, its output starts the log. `unset`: variables the session must not inherit."""
        state = self._load()
        if key in state["running"]:
            raise ValueError(f"session {key!r} is already running")
        choice = self.pick(role, cli, model)
        if choice is None:
            return None
        argv = self.argv(choice["cli"], choice["model"], choice["effort"])
        started = self._clock()
        folder = self.rundir / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        stem = folder / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', key)}-{int(started)}"
        prompt_file, log_file, exit_file = (Path(f"{stem}{ext}") for ext in (".prompt", ".log", ".exit"))
        prompt_file.write_text(prompt, encoding="utf-8")
        with contextlib.suppress(FileNotFoundError):
            exit_file.unlink()                                   # a leftover would end the new session at once
        long = len(prompt.encode("utf-8")) > MAX_PROMPT_ARG
        arg = shlex.quote(_PROMPT_FILE.format(path=prompt_file.resolve())) if long else _PROMPT_ARG
        cmd = " ".join(arg if token == "{prompt}" else shlex.quote(token) for token in argv)
        script = (_SCRIPT_PRE.format(pre=" ".join(shlex.quote(str(t)) for t in pre), cmd=cmd) if pre
                  else _SCRIPT.format(cmd=cmd))
        proc = subprocess.Popen(
            ["/bin/sh", "-c", script, _MARKER,
             str(prompt_file), str(log_file), str(exit_file)],
            cwd=str(cwd), start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**{k: v for k, v in os.environ.items() if k not in set(unset)}, **(env or {}), "PWF_SESSION": key})
        session = Session(key=key, role=role, pr=pr, attempt=attempt, cli=choice["cli"], model=choice["model"],
                          pid=proc.pid, started=started, timeout=float(timeout), log=str(log_file),
                          exitfile=str(exit_file), cwd=str(cwd), kind=kind)
        state["running"][key] = asdict(session)
        self._save(state)
        self._procs[key] = proc
        return session

    def poll(self) -> List[Tuple[Session, int, str]]:
        """Return `(session, exit code, log tail)` for every session that ended since the last call."""
        state = self._load()
        finished: List[Tuple[Session, int, str]] = []
        for raw in list(state["running"].values()):
            s = _session(raw)
            alive = self._alive(s)                    # asked first: an exit file written later is then complete
            code = _read_exit(s.exitfile)
            if code is None:
                if not alive:
                    code = EXIT_VANISHED
                elif self._clock() > s.started + s.timeout:
                    code = EXIT_TIMEOUT
                else:
                    continue
            self._terminate(s)                        # a timeout dies here; a session that ended loses its strays
            tail = _tail(s.log)
            limit = code not in (0, 124, -1) and self._hit_limit(s.cli, tail)   # a timeout is never a limit
            if limit:
                state["held"][s.cli] = limit_reset(tail, self._clock()) or self._clock() + LIMIT_HOLD_SECONDS
            self._record_end(state, s, code, limit=limit)
            finished.append((s, code, tail))
        if finished:
            self._save(state)
        return finished

    def stop(self, key: str) -> None:
        state = self._load()
        raw = state["running"].get(key)
        if raw is None:
            return
        s = _session(raw)
        self._terminate(s)
        self._record_end(state, s, EXIT_STOPPED, stopped=True)
        self._save(state)

    def stop_all(self) -> None:
        for key in list(self._load()["running"]):
            self.stop(key)

    # -- processes -------------------------------------------------------------------------------------------------
    def _hit_limit(self, cli: str, tail: str) -> bool:
        pattern = (self.clis.get(cli) or {}).get("limit")
        if not pattern:
            return False
        try:
            return re.search(pattern, tail) is not None
        except re.error:
            return False

    def _alive(self, s: Session) -> bool:
        proc = self._procs.get(s.key)
        if proc is not None and proc.pid == s.pid:
            return proc.poll() is None
        try:                                          # a child of this process whose Popen we no longer hold
            done, _status = os.waitpid(s.pid, os.WNOHANG)
            return done == 0                          # reaped: gone (zombies never count as alive)
        except ChildProcessError:
            pass                                      # not our child: started by an earlier pworkflow process
        try:
            os.kill(s.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return _ours(s.pid)

    def _reap(self, s: Session) -> None:
        proc = self._procs.get(s.key)
        if proc is not None:
            proc.poll()
            return
        with contextlib.suppress(ChildProcessError):
            os.waitpid(s.pid, os.WNOHANG)

    def _terminate(self, s: Session) -> None:
        """SIGTERM the session's process group, then SIGKILL what is left after `term_grace` seconds.

        Harmless on a group that is already empty. A pid that is not provably ours (a stranger that inherited it) is
        never signalled.
        """
        if s.key not in self._procs and not _ours(s.pid):
            return                                    # gone already, or the pid is somebody else's now
        _signal_group(s.pid, signal.SIGTERM)
        deadline = time.monotonic() + self.term_grace
        while True:
            self._reap(s)
            if not _group_exists(s.pid):
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        _signal_group(s.pid, signal.SIGKILL)
        for _ in range(50):                           # let the kernel finish and reap the leader
            self._reap(s)
            if not _group_exists(s.pid):
                return
            time.sleep(0.02)
