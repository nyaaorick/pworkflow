"""Minimal Gitea client, standard library only. `repo` is "Owner/Repo" throughout.

Every helper is a thin call on `Forge.request`; reads are plain, writes are safe to repeat where Gitea allows it
(label/branch/PR/dependency "already exists" answers are folded into success). The token never appears in an error.
"""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .model import LABEL_COLORS

Transport = Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, bytes]]

_LOOPBACK = ("localhost", "127.0.0.1", "::1")
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # loopback Gitea must bypass system proxies
_MAX_PAGES = 1000


class ForgeError(Exception):
    """`status` is the HTTP status, 0 for a transport failure; `body` is at most 500 characters."""

    def __init__(self, status: int, body: str = "", where: str = "") -> None:
        self.status = status
        self.body = (body or "")[:500]
        what = f"HTTP {status}" if status else "transport failure"
        super().__init__(f"{where + ': ' if where else ''}{what}: {self.body[:200]}")


def _urllib_transport(method: str, url: str, headers: Dict[str, str], data: Optional[bytes],
                      timeout: float) -> Tuple[int, bytes]:
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    open_ = _DIRECT.open if urllib.parse.urlsplit(url).hostname in _LOOPBACK else urllib.request.urlopen
    try:
        with open_(request, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read()
        finally:
            exc.close()
    except (OSError, http.client.HTTPException) as exc:         # URLError is an OSError
        raise ForgeError(0, str(getattr(exc, "reason", None) or exc)) from None


def _q(text: str) -> str:
    return urllib.parse.quote(text, safe="/")


def repo_of(issue_json: Dict[str, Any], default: str) -> str:
    """Repository full name of an Issue object from the API; `default` when the object does not say."""
    return (issue_json.get("repository") or {}).get("full_name") or default


_READ_RETRIES = 2          # extra tries of a GET after a transport failure (a slow or dropped link)


class Forge:
    def __init__(self, base_url: str, token: str, transport: Optional[Transport] = None, timeout: float = 120) -> None:
        self.api = base_url.rstrip("/") + "/api/v1"
        self.timeout = timeout
        self._token = token
        self._transport = transport or _urllib_transport
        self._labels: Dict[str, Dict[str, int]] = {}

    # -- core ------------------------------------------------------------------------------------------------------

    def request(self, method: str, path: str, body: Any = None, params: Optional[Dict[str, Any]] = None,
                ok404: bool = False) -> Any:
        url = self.api + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {"Authorization": "token " + self._token, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        for attempt in range(1 + (_READ_RETRIES if method == "GET" else 0)):   # a write is never sent twice
            try:
                status, raw = self._transport(method, url, headers, data, self.timeout)
                break
            except ForgeError as exc:
                if exc.status or method != "GET" or attempt == _READ_RETRIES:
                    raise
                time.sleep(2 * (attempt + 1))
        text = raw.decode("utf-8", "replace") if raw else ""
        if self._token:
            text = text.replace(self._token, "***")
        if status == 404 and ok404:
            return None
        if status >= 300:
            raise ForgeError(status, text, f"{method} {path}")
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except ValueError:
            raise ForgeError(status, text, f"{method} {path}: not JSON") from None

    def get_all(self, path: str, params: Optional[Dict[str, Any]] = None, limit: int = 50) -> List[Any]:
        out: List[Any] = []
        prev: Optional[List[Any]] = None
        seen_ids: Set[Any] = set()
        for page in range(1, _MAX_PAGES + 1):
            chunk = self.request("GET", path, params=dict(params or {}, page=page, limit=limit))
            if chunk is None:
                chunk = []
            if not isinstance(chunk, list):
                raise ForgeError(200, repr(chunk), f"GET {path}: expected a list")
            # Gitea endpoints such as /issues/{index}/comments ignore page & limit and return every item each time.
            if len(chunk) > limit:
                if not out:
                    return chunk
                if seen_ids and all(isinstance(x, dict) and "id" in x for x in chunk):
                    out.extend(x for x in chunk if x["id"] not in seen_ids)
                    return out
                return chunk
            if prev is not None:
                if chunk == prev:
                    return out
                if chunk and seen_ids and all(isinstance(x, dict) and "id" in x and x["id"] in seen_ids for x in chunk):
                    return out
            out.extend(chunk)
            for x in chunk:
                if isinstance(x, dict) and "id" in x:
                    seen_ids.add(x["id"])
            if len(chunk) < limit:
                return out
            prev = chunk
        raise ForgeError(0, "too many pages", f"GET {path}")

    # -- server and repository -------------------------------------------------------------------------------------

    def version(self) -> str:
        return self.request("GET", "/version")["version"]

    def me(self) -> str:
        return self.request("GET", "/user")["login"]

    def default_branch(self, repo: str) -> str:
        return self.request("GET", f"/repos/{repo}")["default_branch"]

    def branch_head(self, repo: str, branch: str) -> str:
        return self.request("GET", f"/repos/{repo}/branches/{_q(branch)}")["commit"]["id"]

    # -- issues and comments ---------------------------------------------------------------------------------------

    def issue(self, repo: str, n: int) -> Dict[str, Any]:
        return self.request("GET", f"/repos/{repo}/issues/{n}")

    def comments(self, repo: str, n: int) -> List[Dict[str, Any]]:
        return self.get_all(f"/repos/{repo}/issues/{n}/comments")

    def comment(self, repo: str, n: int, body: str) -> Dict[str, Any]:
        return self.request("POST", f"/repos/{repo}/issues/{n}/comments", {"body": body})

    def delete_comment(self, repo: str, comment_id: int) -> None:
        self.request("DELETE", f"/repos/{repo}/issues/comments/{comment_id}", ok404=True)

    def create_issue(self, repo: str, title: str, body: str, labels: Sequence[str] = ()) -> Dict[str, Any]:
        ids = self.ensure_labels(repo, labels)
        return self.request("POST", f"/repos/{repo}/issues",
                            {"title": title, "body": body, "labels": [ids[n] for n in labels]})

    def edit_comment(self, repo: str, comment_id: int, body: str) -> Dict[str, Any]:
        return self.request("PATCH", f"/repos/{repo}/issues/comments/{comment_id}", {"body": body})

    def edit_issue(self, repo: str, n: int, **fields: Any) -> Dict[str, Any]:
        return self.request("PATCH", f"/repos/{repo}/issues/{n}", fields)

    def search_issues(self, repo: str, labels: Sequence[str], state: str = "all") -> List[Dict[str, Any]]:
        params = {"type": "issues", "state": state}
        if labels:
            params["labels"] = ",".join(labels)
        want = set(labels)
        # Gitea ignores a filter naming a label the repo lacks and returns every Issue: filter here as well.
        return [i for i in self.get_all(f"/repos/{repo}/issues", params)
                if want <= {lab.get("name") for lab in i.get("labels") or []}]

    # -- dependencies ----------------------------------------------------------------------------------------------

    def dependencies(self, repo: str, n: int) -> List[Dict[str, Any]]:
        """The Issues that block `n`, as full Issue objects."""
        return self.get_all(f"/repos/{repo}/issues/{n}/dependencies")

    def add_dependency(self, repo: str, n: int, dep_repo: str, dep_n: int) -> None:
        owner, name = dep_repo.split("/", 1)
        try:
            self.request("POST", f"/repos/{repo}/issues/{n}/dependencies", {"owner": owner, "repo": name, "index": dep_n})
        except ForgeError as exc:
            have = exc.status == 409 and any(
                d.get("number") == dep_n and repo_of(d, repo).lower() == dep_repo.lower()
                for d in self.dependencies(repo, n))
            if not have:                                        # 409 "already exists" is success
                raise

    # -- labels ----------------------------------------------------------------------------------------------------

    def _load_labels(self, repo: str) -> Dict[str, int]:
        self._labels[repo] = {lab["name"]: lab["id"] for lab in self.get_all(f"/repos/{repo}/labels")}
        return self._labels[repo]

    def ensure_labels(self, repo: str, names: Sequence[str]) -> Dict[str, int]:
        if not names:
            return {}
        have = self._labels.get(repo)
        if have is None or any(n not in have for n in names):   # the cache may predate another process's labels
            have = self._load_labels(repo)
        for n in names:
            if n not in have:
                made = self.request("POST", f"/repos/{repo}/labels",
                                    {"name": n, "color": LABEL_COLORS.get(n, "#cccccc"), "description": "pwf"})
                have[n] = made["id"]
        return {n: have[n] for n in names}

    def add_labels(self, repo: str, n: int, names: Sequence[str]) -> None:
        ids = list(self.ensure_labels(repo, names).values())
        if ids:
            self.request("POST", f"/repos/{repo}/issues/{n}/labels", {"labels": ids})

    def remove_label(self, repo: str, n: int, name: str) -> None:
        have = self._labels.get(repo)
        if have is None or name not in have:
            have = self._load_labels(repo)
        if name in have:
            self.request("DELETE", f"/repos/{repo}/issues/{n}/labels/{have[name]}", ok404=True)

    # -- pull requests and CI --------------------------------------------------------------------------------------

    def pr_by_branch(self, repo: str, base: str, branch: str) -> Optional[Dict[str, Any]]:
        """The PR for `branch` into `base` in any state; after a merge with the branch deleted head.ref is
        "refs/pull/N/head"."""
        return self.request("GET", f"/repos/{repo}/pulls/{_q(base)}/{_q(branch)}", ok404=True)

    def create_pr(self, repo: str, head: str, base: str, title: str, body: str) -> Dict[str, Any]:
        try:
            return self.request("POST", f"/repos/{repo}/pulls",
                                {"head": head, "base": base, "title": title, "body": body})
        except ForgeError as exc:
            if exc.status != 409:
                raise
            found = self.pr_by_branch(repo, base, head)         # already open: return it
            if not found or found.get("state") != "open":
                raise
            return found

    def set_pr_state(self, repo: str, n: int, state: str) -> Dict[str, Any]:
        return self.request("PATCH", f"/repos/{repo}/pulls/{n}", {"state": state})

    def combined_status(self, repo: str, sha: str) -> Dict[str, Any]:
        return self.request("GET", f"/repos/{repo}/commits/{sha}/status")

    def actions_run(self, repo: str, run_id: int) -> Dict[str, Any]:
        """Metadata for one Actions workflow run (path, head_branch, event, status, conclusion)."""
        return self.request("GET", f"/repos/{repo}/actions/runs/{run_id}")

    def run_jobs(self, repo: str, run_id: int) -> List[Dict[str, Any]]:
        """Jobs (with their steps) belonging to an Actions workflow run."""
        res = self.request("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs")
        if isinstance(res, list):
            return res
        return list((res or {}).get("jobs") or [])

    def rerun_run(self, repo: str, run_id: int) -> Any:
        """Ask Gitea Actions to rerun workflow run `run_id`."""
        return self.request("POST", f"/repos/{repo}/actions/runs/{run_id}/rerun")

    def job_log(self, repo: str, job_id: int) -> str:
        """The plain-text log of an Actions job (the id in a status target_url `.../actions/runs/R/jobs/J`)."""
        path = f"/repos/{repo}/actions/jobs/{job_id}/logs"
        status, raw = self._transport("GET", self.api + path, {"Authorization": "token " + self._token}, None,
                                      self.timeout)
        text = raw.decode("utf-8", "replace") if raw else ""
        if self._token:
            text = text.replace(self._token, "***")
        if status >= 300:
            raise ForgeError(status, text[:500], f"GET {path}")
        return text
