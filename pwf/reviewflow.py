"""Bridge to the Spec `review` skill (plan decision D3), and the personal profile's local review.

The skill's own script does the validating: `prepare` renders the reviewer's instructions from a request file,
`conclude` checks a reviewer's report against that request. This module only builds the request, runs the script
and turns its failures into `ReviewInvalid`. `spec_tree` is a checkout of Spec at one sha; `SCRIPT` lives under it.

What `review.py` demands of a `development` request (its `load_request`): `ISSUE` a non-empty string, `SPEC_SHA`
40 lowercase hex, `VERSIONS` non-empty without duplicates (each exactly repository, number >= 0, base_sha, head_sha),
`ACCEPTANCE` non-empty. `ISSUE` is free text; for a PR that delivers several Issues it is their refs joined by ", ".
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

SCRIPT = "skills/review/scripts/review.py"
TITLE_MAX = 100
TIMEOUT = 120                      # seconds; the script only reads small files
_VERSION_KEYS = ("repository", "number", "base_sha", "head_sha")


class ReviewInvalid(Exception):
    """The request, the report or the review script was refused; the message is the script's own diagnostic."""


def issue_ref(refs: Union[str, Sequence[str]]) -> str:
    """The ISSUE field for one Issue ("Owner/Repo#n") or several (joined by ", ")."""
    items = [refs] if isinstance(refs, str) else list(refs)
    if not items or not all(isinstance(r, str) and r.strip() for r in items):
        raise ReviewInvalid("ISSUE needs at least one non-empty Issue reference")
    return ", ".join(r.strip() for r in items)


def build_request(issue: Union[str, Sequence[str]], spec_sha: str, acceptance: str,
                  versions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The request file content for an independent `development` review. `versions` keep their order (dependency
    order for a chain); only the four schema keys are copied, because the schema refuses any other."""
    try:
        legs = [{key: leg[key] for key in _VERSION_KEYS} for leg in versions]
    except (KeyError, TypeError) as exc:
        raise ReviewInvalid("each version needs " + ", ".join(_VERSION_KEYS)) from exc
    return {"ISSUE": issue_ref(issue), "SPEC_SHA": spec_sha, "ACCEPTANCE": acceptance, "VERSIONS": legs,
            "PROFILE": "development", "PURPOSE": "independent"}


def _run(spec_tree: Any, *args: Any) -> str:
    script = Path(spec_tree) / SCRIPT
    cmd = [sys.executable or "python3", "-I", str(script)] + [str(a) for a in args]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReviewInvalid(f"cannot run {script}: {exc}") from exc
    out = proc.stdout.decode("utf-8", "replace")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise ReviewInvalid(err or out.strip() or f"{script.name} exited with status {proc.returncode}")
    return out


def prepare(spec_tree: Any, request_path: Any) -> str:
    """The reviewer's instructions for the request file."""
    return _run(spec_tree, "prepare", request_path)


def conclude(spec_tree: Any, request_path: Any, report_path: Any) -> Dict[str, Any]:
    """Validate the report against the request; the envelope is {"purpose", "profile", "report"}."""
    out = _run(spec_tree, "conclude", request_path, report_path)
    try:
        value = json.loads(out)
    except ValueError as exc:
        raise ReviewInvalid(f"conclude printed no JSON: {out[:200]!r}") from exc
    if not isinstance(value, dict):
        raise ReviewInvalid(f"conclude printed no JSON object: {out[:200]!r}")
    return value


def markdown(spec_tree: Any, request_path: Any, report_path: Any) -> str:
    """The validated conclusion as Markdown, for posting."""
    return _run(spec_tree, "conclude", request_path, report_path, "--format", "markdown")


def load_conditions(path: Any) -> List[Dict[str, str]]:
    """Non-blocking follow-ups from the reviewer's conditions file: [] when the file is absent, otherwise a JSON
    list of {"title", "body"} (title <= 100 characters, both non-empty, no other keys) or ReviewInvalid."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise ReviewInvalid(f"cannot read conditions file {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ReviewInvalid(f"conditions file is not JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ReviewInvalid("conditions file must hold a JSON list")
    out = []
    for i, item in enumerate(data):
        where = f"condition {i}"
        if not isinstance(item, dict) or set(item) != {"title", "body"}:
            raise ReviewInvalid(f"{where}: must be an object with exactly title and body")
        title, body = item["title"], item["body"]
        if not isinstance(title, str) or not title.strip() or len(title) > TITLE_MAX:
            raise ReviewInvalid(f"{where}: title must be a non-empty string of at most {TITLE_MAX} characters")
        if not isinstance(body, str) or not body.strip():
            raise ReviewInvalid(f"{where}: body must be a non-empty string")
        out.append({"title": title, "body": body})
    return out


def verdict(report: Dict[str, Any], conditions: List[Dict[str, str]]) -> str:
    """PASS, CONDITIONAL or FAIL for a validated report and the reviewer's conditions. Accepts the `conclude`
    envelope as well as the bare report."""
    if "acceptance" not in report and isinstance(report.get("report"), dict):
        report = report["report"]
    blockers = report.get("blockers")
    if report.get("acceptance") != "met" or not isinstance(blockers, list) or blockers:
        return "FAIL"
    return "CONDITIONAL" if conditions else "PASS"


# ---- personal profile: local verification and an independent review against the personal Spec ------------------
#
# The personal Spec need not ship Spec's review skill, so pworkflow owns this schema. The request names the reviewed
# head and Spec SHA; the report must repeat both, so a report is bound to exactly one PR head and one Spec version.
# verify.json (written by verify.py before the reviewer starts) gates a PASS when the repository names commands.

LOCAL_VERDICTS = ("PASS", "FAIL")
LOCAL_REPORT_KEYS = {"head_sha", "spec_sha", "verdict", "summary", "blockers", "evidence"}
GUIDANCE = ("AGENTS.md", "CLAUDE.md", "README.md", "docs/collaboration/workflow.md", "skills/review/SKILL.md",
            "skills/start-task/SKILL.md", "skills/fix-bug/SKILL.md", "skills/finish-task/SKILL.md")


def local_request(issue: Union[str, Sequence[str]], spec_repo: str, spec_sha: str, acceptance: str, number: int,
                  base_sha: str, head_sha: str, verify: Sequence[str], verify_timeout: float = 1800,
                  spec_dir: str = "") -> Dict[str, Any]:
    if not head_sha or not spec_sha:
        raise ReviewInvalid("a local review needs the PR head and the Spec SHA")
    out = {"ISSUE": issue_ref(issue), "SPEC_REPO": spec_repo, "SPEC_SHA": spec_sha, "PR": int(number),
           "BASE_SHA": base_sha, "HEAD_SHA": head_sha, "ACCEPTANCE": acceptance, "VERIFY": list(verify),
           "VERIFY_TIMEOUT": verify_timeout, "PROFILE": "personal", "PURPOSE": "independent"}
    if spec_dir:
        out["SPEC_DIR"] = spec_dir
    return out


def dir_guidance(spec_tree: Any, spec_dir: str) -> List[str]:
    """A Spec kept in a repository's `spec_dir` (work.spec_snapshot): the root's AGENTS.md, CLAUDE.md and README.md
    as they were at that commit, then every Markdown file of the directory, in path order."""
    root = Path(spec_tree)
    found = [str(root / rel) for rel in ("AGENTS.md", "CLAUDE.md", "README.md") if (root / rel).is_file()]
    return found + sorted(str(p) for p in (root / spec_dir).rglob("*.md") if p.is_file())


def local_guidance(spec_tree: Any) -> List[str]:
    """The guidance files the personal Spec at `spec_tree` has, in reading order, plus every other skill."""
    root = Path(spec_tree)
    found = [str(root / rel) for rel in GUIDANCE if (root / rel).is_file()]
    found += sorted(str(p) for p in root.glob("skills/*/SKILL.md") if str(p) not in found)
    return found


def _load(path: Any, what: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ReviewInvalid(f"{what} missing: {path}") from None
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ReviewInvalid(f"{what} unreadable: {exc}") from None


def conclude_local(request_path: Any, report_path: Any, verify_path: Any,
                   expected_verify: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Validate a local report against its request and the verification record. Returns {"verdict", "report",
    "verify", "blockers"}; a PASS whose verification is not clean for the reviewed head, or did not run exactly the
    configured commands (`expected_verify`, from the config, not from the review directory), becomes a FAIL."""
    req, rep = _load(request_path, "request"), _load(report_path, "report")
    if not isinstance(rep, dict) or set(rep) != LOCAL_REPORT_KEYS:
        raise ReviewInvalid(f"report must have exactly the fields {sorted(LOCAL_REPORT_KEYS)}")
    if rep["head_sha"] != req.get("HEAD_SHA"):
        raise ReviewInvalid(f"report is for head {rep['head_sha']!r}, the request for {req.get('HEAD_SHA')!r}")
    if rep["spec_sha"] != req.get("SPEC_SHA"):
        raise ReviewInvalid(f"report is for Spec {rep['spec_sha']!r}, the request for {req.get('SPEC_SHA')!r}")
    if rep["verdict"] not in LOCAL_VERDICTS:
        raise ReviewInvalid(f"verdict must be one of {LOCAL_VERDICTS}")
    if not isinstance(rep["summary"], str) or not rep["summary"].strip():
        raise ReviewInvalid("summary must be a non-empty string")
    for key in ("blockers", "evidence"):
        if not isinstance(rep[key], list) or not all(isinstance(x, str) and x.strip() for x in rep[key]):
            raise ReviewInvalid(f"{key} must be a list of non-empty strings")
    if not rep["evidence"]:
        raise ReviewInvalid("evidence needs at least one item")
    if rep["verdict"] == "FAIL" and not rep["blockers"]:
        raise ReviewInvalid("a FAIL needs at least one blocker")
    if rep["verdict"] == "PASS" and rep["blockers"]:
        raise ReviewInvalid("a PASS has no blockers")
    blockers = list(rep["blockers"])
    try:
        ver = _load(verify_path, "verification record")
    except ReviewInvalid as exc:
        ver = {"ok": False, "error": str(exc)}
    if not isinstance(ver, dict) or ver.get("head_sha") != req["HEAD_SHA"]:
        blockers.append(f"Local verification did not run on the reviewed head `{str(req['HEAD_SHA'])[:12]}`")
    elif ver.get("dirty"):
        blockers.append("The worktree contained uncommitted changes during local verification")
    else:
        results = ver.get("results") or []
        blockers += [f"Local verification command failed: `{r.get('command')}` (exit {r.get('exit_code')})"
                     for r in results if r.get("exit_code") != 0]
        ran = [r.get("command") for r in results]
        if expected_verify is not None and ran != list(expected_verify):
            blockers.append("The commands run during local verification did not match the configuration")
        if ver.get("ok") is not True and not blockers:
            blockers.append("The local verification record did not indicate success")
    verdict = "PASS" if rep["verdict"] == "PASS" and not blockers else "FAIL"
    return {"verdict": verdict, "report": rep, "verify": ver, "blockers": blockers}


def local_markdown(request: Dict[str, Any], result: Dict[str, Any]) -> str:
    rep, ver = result["report"], result["verify"] if isinstance(result.get("verify"), dict) else {}
    lines = ["### Review result", "", f"- Verdict: {result['verdict']}",
             f"- Reviewed head: `{request['HEAD_SHA']}`",
             f"- Spec: `{request.get('SPEC_REPO', '')}` @ `{request['SPEC_SHA']}`",
             "", rep["summary"].strip(), "", "### Local verification"]
    results = ver.get("results") or []
    lines += [f"- `{r.get('command')}`: exit {r.get('exit_code')} ({r.get('seconds')} s)" for r in results] or \
        ["- The repository has no configured verification commands. See the review evidence."]
    lines += ["", "### Blockers"] + ([f"- {b}" for b in result["blockers"]] or ["- None"])
    lines += ["", "### Evidence"] + [f"- {e}" for e in rep["evidence"]]
    return "\n".join(lines) + "\n"
