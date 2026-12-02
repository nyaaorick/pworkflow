"""Local verification before a personal review: `python3 -I verify.py <review dir>`, run in the PR worktree by the
reviewer session's wrapper (sessions.spawn `pre`), before the reviewer CLI starts.

It reads `request.json` (HEAD_SHA, VERIFY, VERIFY_TIMEOUT), checks that the worktree is at HEAD_SHA with no tracked
change, runs each VERIFY command with `/bin/sh -c`, and writes `verify.json`:
    {"head_sha": <HEAD of the worktree>, "expected": HEAD_SHA, "dirty": bool,
     "results": [{"command", "exit_code", "seconds", "tail"}], "ok": bool, "at": epoch}
`ok` is true only when the head matches, the tree is clean and every command exited 0. The loop refuses a PASS
whose verify.json is not ok for that head (reviewflow.conclude_local). Standard library only, no pworkflow import:
it must run under `-I`. It always exits 0; the verdict gate decides.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

TAIL = 4000


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True, timeout=120)
    return done.stdout.strip() if done.returncode == 0 else ""


def run(review_dir: Path) -> dict:
    request = json.loads((review_dir / "request.json").read_text(encoding="utf-8"))
    expected = str(request.get("HEAD_SHA") or "")
    timeout = float(request.get("VERIFY_TIMEOUT") or 1800)
    head = _git("rev-parse", "HEAD")
    status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True,
                            timeout=120)
    dirty = status.returncode != 0 or bool(status.stdout.strip())
    results = []
    if head == expected and not dirty:
        for command in request.get("VERIFY") or []:
            start = time.time()
            try:
                done = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, errors="replace",
                                      timeout=timeout, stdin=subprocess.DEVNULL)
                code, out = done.returncode, done.stdout + done.stderr
            except subprocess.TimeoutExpired as exc:
                code, out = 124, f"timed out after {timeout:.0f} s\n{exc.stdout or ''}{exc.stderr or ''}"
            results.append({"command": command, "exit_code": code, "seconds": round(time.time() - start, 1),
                            "tail": out[-TAIL:]})
            print(f"[pwf verify] {command}: exit {code}", flush=True)
    ok = head == expected and not dirty and all(r["exit_code"] == 0 for r in results)
    return {"head_sha": head, "expected": expected, "dirty": dirty, "results": results, "ok": ok, "at": time.time()}


def main(argv: list) -> int:
    review_dir = Path(argv[1])
    try:
        result = run(review_dir)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result = {"head_sha": "", "expected": "", "dirty": True, "results": [], "ok": False, "at": time.time(),
                  "error": str(exc)[:500]}
    tmp = review_dir / f"verify.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, review_dir / "verify.json")
    print(f"[pwf verify] head {result['head_sha'][:12]} ok={result['ok']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
