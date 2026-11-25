"""The one exit for privileged writes (design §6): publishing a review conclusion, bot approval + merge, closing
Issues. Shadow mode records instead of sending. Every call is appended to run/<chain>/actions.jsonl."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Callable, List, Tuple

from . import markers

VERDICT_CN = {"PASS": "通过", "CONDITIONAL": "有条件通过", "FAIL": "不通过"}


class Privileged:
    def __init__(self, forge, cfg: dict, rundir: Path, shadow: bool = False, run: Callable = subprocess.run):
        self.forge, self.cfg, self.rundir, self.shadow, self.run = forge, cfg, Path(rundir), shadow, run
        self._seen: set = set()

    def _record(self, kind: str, **data) -> None:
        key = json.dumps([kind, data], sort_keys=True)
        if self.shadow and key in self._seen:     # shadow repeats the same write every tick; record it once
            return
        self._seen.add(key)
        entry = {"at": time.time(), "kind": kind, "shadow": self.shadow, **data}
        with open(self.rundir / "actions.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def publish_review(self, repo: str, pr_number: int, issues: List[int], plan_id: str, sha: str,
                       verdict: str, attempt: int, conclusion_md: str) -> None:
        """Conclusion on each delivered Issue first, then on the PR with the marker (the marker is the commit point)."""
        conclusion_md = markers.gitea_refs(markers.inert(conclusion_md))
        head = f"**pworkflow 审查结论: {VERDICT_CN[verdict]}** (PR #{pr_number} , head `{sha[:10]}`)\n\n"
        self._record("publish_review", repo=repo, pr=pr_number, plan_id=plan_id, sha=sha, verdict=verdict)
        if self.shadow:
            return
        for n in issues:
            self.forge.comment(repo, n, head + conclusion_md)
        mark = markers.fmt("review", pr=plan_id, sha=sha, verdict=verdict, attempt=attempt)
        self.forge.comment(repo, pr_number, f"{mark}\n{head}{conclusion_md}")

    def merge(self, repo: str, pr_number: int, sha: str, conclusion_file: str = "") -> Tuple[bool, str]:
        """CI green + passing decision → shijunyao-bot approves and the PR merges (gitea.py bot-review --merge)."""
        cmd = ["python3", "-I", self.cfg["gitea_py"], "bot-review", repo, str(pr_number), "--sha", sha, "--merge"]
        if conclusion_file:                       # gitea.py refuses a body whose #n Gitea would not link
            body = Path(conclusion_file).with_suffix(".gitea.md")
            body.write_text(markers.gitea_refs(Path(conclusion_file).read_text()))
            cmd += ["--body-file", str(body)]
        self._record("merge", repo=repo, pr=pr_number, sha=sha)
        if self.shadow:
            return True, "shadow"
        try:
            res = self.run(cmd, cwd=self.cfg["workspace"], capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        return res.returncode == 0, (res.stdout + res.stderr)[-1500:]

    def close_issue(self, repo: str, number: int, note: str) -> None:
        self._record("close_issue", repo=repo, issue=number)
        if self.shadow:
            return
        if self.forge.issue(repo, number).get("state") == "closed":
            return
        self.forge.comment(repo, number, note)
        self.forge.edit_issue(repo, number, state="closed")
