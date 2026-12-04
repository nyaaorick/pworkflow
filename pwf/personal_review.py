"""Project review gate. Run with prepare REQUEST or conclude REQUEST REPORT."""

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path


LOCAL_VERDICTS = ("PASS", "FAIL")
LOCAL_REPORT_KEYS = {"head_sha", "spec_sha", "verdict", "summary", "blockers", "evidence"}

# Markdown code spans and fences, then double-quoted text: what is inside is one name or one command.
QUOTED = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)|\"([^\"\n]+)\"|\u201c([^\u201d\n]+)\u201d", re.S)
COMMAND = re.compile(r"(?:\w+=\S+\s+)*(?:\S*/)?(?:git|python[\d.]*|pytest|uv|cargo|just|make|node|npm|npx|pnpm|bun|go|sh|bash"
                     r"|zsh|env|rg|grep|sed|awk|cat|head|tail|diff|ls|wc|gh)\s")


# What may stand right before a path: nothing, a space, or punctuation that is not part of a path.
BEFORE = r"(?<![^\s:=(\[{<>|'\"`,;\u2018-\u201d\u3000-\u303f\uff00-\uff20])"


def _reference(path):
    """`path` as a whole name: no other path characters touch it. `:13-20` or `#L13` may follow."""
    return BEFORE + r"(?:\./)?" + re.escape(path) + r"(?![\w/\\~@%+-]|\.[\w~])"


def evidence_names_path(path, evidence):
    """Whether an evidence item names the file `path`. In quotes, a space before the path makes it another file's
    name (`archived docs/review.py`) unless the quoted text is a command with the path as one of its words."""
    name = re.compile(_reference(path))

    def quoted_names(text):
        if name.match(text):
            return True
        if not COMMAND.match(text):
            return False
        try:
            lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
            lexer.whitespace_split, lexer.commenters = True, ""
            return any(name.match(word.split("=", 1)[-1]) or name.match(word.split(":", 1)[-1]) for word in lexer)
        except ValueError:                                # unbalanced quotes: not a command
            return False

    for item in evidence:
        for found in QUOTED.finditer(item):
            ticks, code, straight, curly = found.groups()
            text = code or straight or curly
            lines = text.splitlines() if ticks and len(ticks) > 2 else [text]
            if any(quoted_names(line.strip()) for line in lines):
                return True
        if name.search(QUOTED.sub(" | ", item)):
            return True
    return False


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
        print("Review in English. Follow the normal entry point through the one or two highest-risk changed "
              "behaviors or interfaces and their nearest affected callers. Support each finding with a concrete "
              "changed file path and observed behavior or focused check. Scope structural feedback to the changed paths. "
              "Name at least one changed file in the evidence by its full repository path, such as "
              "`path/to/file.py:13-20`.")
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
        if changed and not any(evidence_names_path(path, report["evidence"]) for path in changed):
            raise ValueError("evidence must name a changed file and describe the behavior inspected or check run")
        print(json.dumps({"verdict": report["verdict"]}))
        return
    raise ValueError("usage: review.py prepare REQUEST | conclude REQUEST REPORT")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, IndexError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
