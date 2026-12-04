"""The one exit for privileged writes (design §6): publishing a review conclusion, the merge, closing Issues. Shadow
mode records instead of sending. Every call is appended to run/<chain>/actions.jsonl.

Company (Gitea): shijunyao-bot approves and merges through `gitea.py bot-review --merge`. Personal (GitHub): the PR is
read again and merged through the API only while its head is still the reviewed SHA and GitHub's own rules let it
merge (`github.MERGEABLE_STATES`); the merge call carries that SHA, so a head that moves in between is refused."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Callable, List, Tuple

PENDING = "pending: "          # a merge that is not refused, only not possible yet: no backoff, no alert

from . import markers, profiles

VERDICT_LABELS = {"PASS": "Passed", "CONDITIONAL": "Passed with follow-ups", "FAIL": "Failed"}


class Privileged:
    def __init__(self, forge, cfg: dict, rundir: Path, shadow: bool = False, run: Callable = subprocess.run,
                 sleep: Callable[[float], None] = time.sleep):
        self.forge, self.cfg, self.rundir, self.shadow, self.run = forge, cfg, Path(rundir), shadow, run
        self.platform = cfg.get("platform", "gitea")
        self.sleep = sleep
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
                       verdict: str, attempt: int, conclusion_md: str, spec: str = "", reviewed: str = "",
                       action: str = "", scope: str = "") -> None:
        """Conclusion on each delivered Issue first, then on the PR with the marker (the marker is the commit point).
        `spec`: the Spec SHA the decision was made under; `action`: a FAIL's next step when it is not a plain fix;
        `scope`: budget.scope of the Issues it was judged against."""
        conclusion_md = markers.inert(conclusion_md)
        conclusion_md = (markers.gitea_refs(conclusion_md) if self.platform == "gitea"
                         else markers.no_mentions(conclusion_md))
        spec_note = f", Spec `{spec[:10]}`" if spec else ""
        head = f"**pworkflow review: {VERDICT_LABELS[verdict]}** (PR #{pr_number}, head `{sha[:10]}`{spec_note})\n\n"
        self._record("publish_review", repo=repo, pr=pr_number, plan_id=plan_id, sha=sha, verdict=verdict,
                     attempt=attempt, **({"spec": spec} if spec else {}), **({"reviewed": reviewed} if reviewed else {}),
                     **({"action": action} if action else {}))
        if self.shadow:
            return
        for n in issues:
            self.forge.comment(repo, n, head + conclusion_md)
        fields = {"pr": plan_id, "sha": sha, "verdict": verdict, "attempt": attempt}
        if spec:
            fields["spec"] = spec
        if reviewed:
            fields["reviewed"] = reviewed
        if action:
            fields["action"] = action
        if scope:
            fields["scope"] = scope
        mark = markers.fmt("review", **fields)
        self.forge.comment(repo, pr_number, f"{mark}\n{head}{conclusion_md}")

    def merge(self, repo: str, pr_number: int, sha: str, conclusion_file: str = "",
              title: str = "", base_sha: str = "") -> Tuple[bool, str]:
        """Passing decision (and green CI where required) → merge. Company: gitea.py bot-review --merge."""
        if self.platform == "github":
            return self._merge_github(repo, pr_number, sha, title, base_sha)
        cmd = ["python3", "-I", self.cfg["gitea_py"], "bot-review", repo, str(pr_number), "--sha", sha,
               "--merge", "--language", "en", "--reason", "Gitea CI passed. Use the workflow's recorded review decision."]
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

    def _merge_github(self, repo: str, pr_number: int, sha: str, title: str, base_sha: str) -> Tuple[bool, str]:
        if not profiles.policy(self.cfg, repo)["auto_merge"]:      # the allow-list, checked again at the exit
            return False, f"{repo} is not allowed to auto-merge (repos[{repo!r}].auto_merge)"
        method = profiles.merge_method(self.cfg, repo)
        self._record("merge", repo=repo, pr=pr_number, sha=sha, method=method)
        if self.shadow:
            return True, "shadow"
        from .github import MERGEABLE_STATES
        now = self.forge.pull(repo, pr_number)               # the head and the rules as they are right now
        for _ in range(5):                                   # GitHub recomputes mergeability after the base moved
            if now.get("mergeable") is not None and now.get("mergeable_state") not in ("", "unknown"):
                break
            self.sleep(2)
            now = self.forge.pull(repo, pr_number)
        if now.get("merged"):
            return True, "already merged"
        if now.get("state") != "open":
            return False, f"PR #{pr_number} is {now.get('state')}"
        if now["head"]["sha"] != sha or (base_sha and now["base"]["sha"] != base_sha):
            return False, f"{PENDING}the merge candidate changed; local CI needs to verify it"
        if now.get("mergeable") is None or now.get("mergeable_state") in ("", "unknown"):
            return False, f"{PENDING}GitHub is still computing whether PR #{pr_number} can merge"
        if now.get("mergeable_state") not in MERGEABLE_STATES:
            return False, f"GitHub does not allow the merge yet (mergeable_state={now.get('mergeable_state')!r})"
        subject = f"{title or now.get('title') or ''} (#{pr_number})".strip()
        ok, out = self.forge.merge_pr(repo, pr_number, sha, method, subject)
        if ok and not self.forge.pull(repo, pr_number).get("merged"):
            return False, "merge answered but the PR is not merged"
        return ok, out

    def close_issue(self, repo: str, number: int, note: str) -> None:
        self._record("close_issue", repo=repo, issue=number)
        if self.shadow:
            return
        if self.forge.issue(repo, number).get("state") == "closed":
            return
        self.forge.comment(repo, number, note)
        self.forge.edit_issue(repo, number, state="closed")
