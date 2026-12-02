"""Project review gate. Run with prepare REQUEST or conclude REQUEST REPORT."""

import json
import subprocess
import sys
from pathlib import Path


LOCAL_VERDICTS = ("PASS", "FAIL")
LOCAL_REPORT_KEYS = {"head_sha", "spec_sha", "verdict", "summary", "blockers", "evidence"}


def validate(req, rep):
    if not isinstance(rep, dict) or set(rep) != LOCAL_REPORT_KEYS:
        raise ValueError(f"report must have exactly the fields {sorted(LOCAL_REPORT_KEYS)}")
    if rep["head_sha"] != req.get("HEAD_SHA"):
        raise ValueError(f"report is for head {rep['head_sha']!r}, the request for {req.get('HEAD_SHA')!r}")
    if rep["spec_sha"] != req.get("SPEC_SHA"):
        raise ValueError(f"report is for Spec {rep['spec_sha']!r}, the request for {req.get('SPEC_SHA')!r}")
    if rep["verdict"] not in LOCAL_VERDICTS:
        raise ValueError(f"verdict must be one of {LOCAL_VERDICTS}")
    if not isinstance(rep["summary"], str) or not rep["summary"].strip():
        raise ValueError("summary must be a non-empty string")
    for key in ("blockers", "evidence"):
        if not isinstance(rep[key], list) or not all(isinstance(x, str) and x.strip() for x in rep[key]):
            raise ValueError(f"{key} must be a list of non-empty strings")
    if not rep["evidence"]:
        raise ValueError("evidence needs at least one item")
    if rep["verdict"] == "FAIL" and not rep["blockers"]:
        raise ValueError("a FAIL needs at least one blocker")
    if rep["verdict"] == "PASS" and rep["blockers"]:
        raise ValueError("a PASS has no blockers")


def main(args):
    request = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    if args[0] == "prepare" and len(args) == 2:
        if "MINIMAL_REVIEW" in request:
            repair = request.get("REPAIR") or {}
            head = request["HEAD_SHA"]
            diff = (f"{repair['previous_head']} {head}" if repair else f"{request['BASE_SHA']}...{head}")
            directory = Path(args[1]).parent
            print(f"Read-only review: {request['MINIMAL_REVIEW']}. Inspect the relevant change with git diff {diff}. "
                  "PASS unless the diff shows a concrete functional blocker. Skip style, scope policing, repeat tests "
                  "and unavailable device checks. For repairs focus on the previous blocker. "
                  f"Read {args[1]} only if needed for acceptance or repair details. "
                  f"Write {directory / 'report.json'} as JSON: head_sha={head}, spec_sha={request['SPEC_SHA']}, "
                  "verdict=PASS or FAIL, summary=one short sentence, blockers=[] or a specific defect, "
                  "evidence=[one changed path and brief observation]. Both lists contain strings. Exit.")
            return
        print("Review in English. Follow the normal entry point through the one or two highest-risk changed "
              "behaviors or interfaces and their nearest affected callers. Support each finding with a concrete "
              "changed file path and observed behavior or focused check. Scope structural feedback to the changed paths.")
        if request.get("REPAIR"):
            print("Use the two repair endpoints and previously reported findings in the review instructions.")
        if request.get("QUESTION_FILE"):
            print("If required evidence depends on unavailable devices, platform access, or another person, "
                  "record the missing observation and what would resolve it in " + request["QUESTION_FILE"] +
                  ". Stop there without a report so the runner can mark the issue for attention.")
        return
    if args[0] == "conclude" and len(args) == 3:
        report = json.loads(Path(args[2]).read_text(encoding="utf-8"))
        validate(request, report)
        # Read committed paths in the review range, including deleted paths. Untracked checkout files are irrelevant.
        base = (request["REPAIR"]["previous_head"] if request.get("REPAIR") else
                subprocess.check_output(["git", "merge-base", request["BASE_SHA"], request["HEAD_SHA"]],
                                        text=True).strip())
        paths = subprocess.check_output(["git", "diff", "--name-only", "-z", base, request["HEAD_SHA"], "--"])
        changed = [name.decode("utf-8", "replace") for name in paths.split(b"\0") if name]
        if changed and not any(path in evidence for evidence in report["evidence"] for path in changed):
            raise ValueError("evidence must name a changed file and describe the behavior inspected or check run")
        print(json.dumps({"verdict": report["verdict"]}))
        return
    raise ValueError("usage: review.py prepare REQUEST | conclude REQUEST REPORT")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, IndexError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
