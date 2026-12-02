"""Run the personal repository's local CI against a pinned candidate."""

import os
import subprocess
import time
from pathlib import Path
from typing import Sequence

PLACEHOLDER = '#!/bin/sh\nexec git diff --check "$BASE_SHA...$HEAD_SHA"\n'


def local_environment(unset: Sequence[str]) -> dict:
    excluded = set(unset) | {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                             "GIT_ASKPASS", "SSH_ASKPASS", "PWF_GITHUB_TOKEN"}
    return {k: v for k, v in os.environ.items() if k not in excluded}


def run(directory: Path, checkout: Path, request: dict, unset: Sequence[str]) -> dict:
    env = local_environment(unset)
    env.update(PWF_REVIEW_DIR=str(directory), BASE_SHA=request["BASE_SHA"], HEAD_SHA=request["HEAD_SHA"],
               GIT_TERMINAL_PROMPT="0")
    result = {"request": request, "results": [], "ok": False}

    def clean_candidate():
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, env=env, text=True).strip()
        status = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"],
                                         cwd=checkout, env=env, text=True)
        return head == request["HEAD_SHA"] and not status

    try:
        if not clean_candidate():
            result["error"] = "The checkout does not match the clean candidate head."
            return result
        for command in request["VERIFY"]:
            start = time.monotonic()
            try:
                done = subprocess.run(["/bin/sh", "-c", command], cwd=checkout, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, errors="replace", stdin=subprocess.DEVNULL,
                                      timeout=request["VERIFY_TIMEOUT"])
                code, output = done.returncode, done.stdout
            except subprocess.TimeoutExpired as exc:
                code, output = 124, (exc.stdout or b"").decode(errors="replace") + "\nCommand timed out."
            result["results"].append({"command": command, "exit_code": code, "tail": output[-4000:],
                                      "seconds": round(time.monotonic() - start, 1)})
        if not clean_candidate():
            result["error"] = "Local CI changed the candidate checkout."
        else:
            result["ok"] = bool(result["results"]) and all(r["exit_code"] == 0 for r in result["results"])
    except (OSError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc)
    return result


def failure_details(result: dict) -> str:
    lines = [result["error"]] if result.get("error") else []
    for record in result.get("results", []):
        if record["exit_code"]:
            lines.append(f"{record['command']} (exit {record['exit_code']})\n{record['tail']}")
    return "\n".join(lines)
