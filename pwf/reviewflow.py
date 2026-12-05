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
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple, Union

from . import budget, personal_review
from .work import SPEC_FOLDERS

DEFAULT_GATE = Path(personal_review.__file__)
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
    return _run_script(Path(spec_tree) / SCRIPT, *args)


def _run_script(script: Path, *args: Any, env=None, cwd=None) -> str:
    cmd = [sys.executable or "python3", "-I", str(script)] + [str(a) for a in args]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT,
                              check=False, env=env, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReviewInvalid(f"cannot run {script}: {exc}") from exc
    out = proc.stdout.decode("utf-8", "replace")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise ReviewInvalid(err or out.strip() or f"{script.name} exited with status {proc.returncode}")
    return out


def project_gate(source: bytes, command: str, request: Path, checkout: Path, env: dict, *args: Path) -> str:
    """Execute a fresh trusted copy. The worktree and reviewer-writable files never supply executable code."""
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "review.py"
        script.write_bytes(source)
        result = _run_script(script, command, request, *args, cwd=checkout, env=env)
    if command == "prepare" and not result.strip():
        raise ReviewInvalid("the review script's prepare produced no instructions")
    return result.strip()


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
    list of {"title", "body"} (both non-empty, no other keys) or ReviewInvalid. A title past TITLE_MAX is shortened,
    never rejected: see _shorten_title."""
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
        if not isinstance(title, str) or not title.strip():
            raise ReviewInvalid(f"{where}: title must be a non-empty string")
        if not isinstance(body, str) or not body.strip():
            raise ReviewInvalid(f"{where}: body must be a non-empty string")
        if len(title) > TITLE_MAX:
            title, body = _shorten_title(title, body)
        out.append({"title": title, "body": body})
    return out


def _shorten_title(title: str, body: str) -> Tuple[str, str]:
    """A follow-up title past TITLE_MAX, cut at a word boundary with an ellipsis; the full title opens the body.
    An overlong title costs nothing but its length: it never voids the review it came with."""
    full = title.strip()
    if len(full) <= TITLE_MAX:
        return full, body
    cut = full[:TITLE_MAX - 1]
    space = cut.rfind(" ")
    if space >= TITLE_MAX // 2:
        cut = cut[:space]
    return cut.rstrip() + "…", f"{full}\n\n{body}"


def load_action(path: Any) -> Tuple[str, str]:
    """A failed review's next step and why, from the reviewer's action file: ("fix", "") when it is absent or unusable,
    so a malformed file costs a repair and never a whole review."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "fix", ""
    if not isinstance(value, dict) or value.get("action") not in budget.ACTIONS:
        return "fix", ""
    reason = value.get("reason")
    return value["action"], " ".join(reason.split())[:600] if isinstance(reason, str) else ""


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


GUIDANCE = ("AGENTS.md", "CLAUDE.md", "README.md", "docs/collaboration/workflow.md", "skills/review/SKILL.md",
            "skills/start-task/SKILL.md", "skills/fix-bug/SKILL.md", "skills/finish-task/SKILL.md")


def local_request(issue: Union[str, Sequence[str]], spec_repo: str, spec_sha: str, acceptance: str, number: int,
                  base_sha: str, head_sha: str, spec_dir: str = "") -> Dict[str, Any]:
    if not head_sha or not spec_sha:
        raise ReviewInvalid("a local review needs the PR head and the Spec SHA")
    out = {"ISSUE": issue_ref(issue), "SPEC_REPO": spec_repo, "SPEC_SHA": spec_sha, "PR": int(number),
           "BASE_SHA": base_sha, "HEAD_SHA": head_sha, "ACCEPTANCE": acceptance, "PROFILE": "personal", "PURPOSE": "independent"}
    if spec_dir:
        out["SPEC_DIR"] = spec_dir
    return out


def spec_folder(spec_tree: Any, want: str) -> str:
    """The Spec directory the copy at `spec_tree` really holds (work.spec_folder_snapshot copies one)."""
    if want not in SPEC_FOLDERS:
        return want
    return next((f for f in SPEC_FOLDERS if (Path(spec_tree) / f).is_dir()), want)


def review_rules(spec_tree: Any, folder: str) -> str:
    """The project's review rules: `REVIEW.md` of the Spec this work was claimed under, "" without one."""
    path = Path(spec_tree) / folder / "REVIEW.md"
    return path.read_text(encoding="utf-8").strip() if folder and path.is_file() else ""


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


def conclude_local(request_path: Any, report_path: Any) -> Dict[str, Any]:
    """Validate the independent review for its requested head and Spec."""
    req, rep = _load(request_path, "request"), _load(report_path, "report")
    try:
        personal_review.validate(req, rep)
    except ValueError as exc:
        raise ReviewInvalid(str(exc)) from exc
    return {"verdict": rep["verdict"], "report": rep, "blockers": rep["blockers"]}


def local_markdown(request: Dict[str, Any], result: Dict[str, Any]) -> str:
    rep = result["report"]
    lines = ["### Review result", "", f"- Verdict: {result['verdict']}",
             f"- Reviewed head: `{request['HEAD_SHA']}`",
             f"- Spec: `{request.get('SPEC_REPO', '')}` @ `{request['SPEC_SHA']}`",
             "", rep["summary"].strip()]
    lines += ["", "### Blockers"] + ([f"- {b}" for b in result["blockers"]] or ["- None"])
    lines += ["", "### Evidence"] + [f"- {e}" for e in rep["evidence"]]
    return "\n".join(lines) + "\n"
