"""Minimal GitHub client with the interface of `forge.Forge`, standard library only. `repo` is "Owner/Repo".

Every helper returns the Gitea-shaped dicts the rest of pworkflow reads (`chain.py`, `ops.py`, `loop.py`):
Issues carry `repository.full_name`, pull requests carry `merged`, `mergeable`, `head`/`base` refs and shas, and
`combined_status` folds commit statuses and check runs into one `{"state", "statuses"}`; a commit with neither has
the state "" (no CI). GitHub-only facts ride along: `mergeable_state`, `approval_needed`, `merge_pr`, `commit_pulls`.

GETs are conditional (ETag): an unchanged answer is a 304, which GitHub does not count against the rate limit.
Redirects are never followed with the token (job logs redirect to blob storage). Requests reuse one connection per
thread (`_KeepAlive`): through a TLS-terminating VPN a new connection costs ~2 s of handshake, a kept one ~0.5 s. The API version is pinned to the
latest calendar version, so a GitHub release cannot change the shapes read here. 2026-03-10 has no merge commit on
pull requests (`merge_commit_sha` is gone); whether main's head came from one of our PRs is asked the other way
round, `commit_pulls(main head)`, and only while main is red.
"""
from __future__ import annotations

import http.client
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .forge import ForgeError, repo_of
from .model import LABEL_COLORS

API_VERSION = "2026-03-10"
GhTransport = Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, Dict[str, str], bytes]]

_MAX_PAGES = 1000
_ETAG_LIMIT = 4000
_REPO_URL = re.compile(r"/repos/([^/]+/[^/]+)/?$")
_REDIRECTS = (301, 302, 303, 307, 308)
_READ_METHODS = ("GET", "HEAD")
MERGEABLE_STATES = ("clean", "unstable", "has_hooks")   # GitHub would merge now, its rules satisfied


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None                                       # surfaces as an HTTPError carrying the Location


_OPENER = urllib.request.build_opener(_NoRedirect)


def _disconnected(error: BaseException) -> bool:
    reason = getattr(error, "reason", None) or error
    return isinstance(reason, (ConnectionError, http.client.IncompleteRead, ssl.SSLEOFError))


def _urllib_transport(method: str, url: str, headers: Dict[str, str], data: Optional[bytes],
                      timeout: float) -> Tuple[int, Dict[str, str], bytes]:
    for retry in (False, True):
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            try:
                response = _OPENER.open(request, timeout=timeout)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                return response.getcode(), {k.lower(): v for k, v in (response.headers or {}).items()}, response.read()
        except (OSError, http.client.HTTPException) as exc:
            if not retry and method in _READ_METHODS and _disconnected(exc):
                continue
            raise ForgeError(0, str(getattr(exc, "reason", None) or exc) or type(exc).__name__) from None
    raise AssertionError("unreachable")


class _KeepAlive:
    """A transport that keeps one HTTPS connection per thread and host. A connection idle for IDLE seconds is replaced
    before use (servers close idle ones). A disconnect retries GET and HEAD once on a new connection. Writes are
    sent once. http.client never follows redirects. With a proxy configured for the
    URL (environment or system settings) it hands the request to urllib, which honours the proxy."""
    IDLE = 20.0

    def __init__(self, clock: Callable[[], float] = time.monotonic, fallback: GhTransport = _urllib_transport) -> None:
        self._clock, self._fallback, self._local = clock, fallback, threading.local()

    def _proxied(self, scheme: str, host: str) -> bool:
        return bool(urllib.request.getproxies().get(scheme)) and not urllib.request.proxy_bypass(host)

    def _drop(self) -> None:
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            conn.close()

    def _connection(self, scheme: str, netloc: str, timeout: float) -> Tuple[http.client.HTTPConnection, bool]:
        conn, key = getattr(self._local, "conn", None), (scheme, netloc)
        if conn is not None and (self._local.key != key or self._clock() - self._local.used > self.IDLE):
            self._drop()
            conn = None
        if conn is None:
            kind = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
            self._local.conn, self._local.key = kind(netloc, timeout=timeout), key
            return self._local.conn, True
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        return conn, False

    def __call__(self, method: str, url: str, headers: Dict[str, str], data: Optional[bytes],
                 timeout: float) -> Tuple[int, Dict[str, str], bytes]:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or self._proxied(parts.scheme, parts.hostname or ""):
            return self._fallback(method, url, headers, data, timeout)
        target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        for retry in (False, True):
            conn, fresh = self._connection(parts.scheme, parts.netloc, timeout)
            try:
                conn.request(method, target, body=data, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
            except (OSError, http.client.HTTPException) as exc:
                self._drop()
                if not retry and method in _READ_METHODS and (not fresh or _disconnected(exc)):
                    continue
                raise ForgeError(0, str(getattr(exc, "reason", None) or exc) or type(exc).__name__) from None
            self._local.used = self._clock()
            if resp.will_close:
                self._drop()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
        raise AssertionError("unreachable")


def _q(text: str, safe: str = "/") -> str:
    return urllib.parse.quote(text, safe=safe)


def _check_state(run: Dict[str, Any]) -> str:
    if run.get("status") != "completed":
        return "pending"
    conclusion = run.get("conclusion") or ""
    if conclusion in ("success", "neutral", "skipped"):
        return "success"
    return "error" if conclusion in ("cancelled", "stale") else "failure"


class GitHub:
    platform = "github"

    def __init__(self, api_url: str, token: str, transport: Optional[GhTransport] = None, timeout: float = 30) -> None:
        self.api = api_url.rstrip("/")
        self.timeout = timeout
        self._token = token
        self._transport = transport or _KeepAlive()
        self._etags: Dict[str, Tuple[str, str]] = {}
        self._labels: Dict[str, Set[str]] = {}
        self._ids: Dict[Tuple[str, int], int] = {}

    # -- core ------------------------------------------------------------------------------------------------------

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": "Bearer " + self._token, "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION, "User-Agent": "pworkflow"}

    def _scrub(self, raw: bytes) -> str:
        text = raw.decode("utf-8", "replace") if raw else ""
        return text.replace(self._token, "***") if self._token else text

    def request(self, method: str, path: str, body: Any = None, params: Optional[Dict[str, Any]] = None,
                ok404: bool = False) -> Any:
        url = self.api + path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = self._headers()
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        cached = self._etags.get(url) if method == "GET" else None
        if cached:
            headers["If-None-Match"] = cached[0]
        status, resp_headers, raw = self._transport(method, url, headers, data, self.timeout)
        if status == 304 and cached:
            text = cached[1]
        else:
            text = self._scrub(raw)
            if status == 404 and ok404:
                return None
            if status >= 300:
                wanted = resp_headers.get("x-accepted-github-permissions") if status in (403, 404) else ""
                if wanted:                               # the permission the token lacks, first so it is never cut
                    text = f"token needs {wanted}: {text}"
                raise ForgeError(status, text, f"{method} {path}")
            etag = resp_headers.get("etag")
            if method == "GET" and etag:
                if len(self._etags) >= _ETAG_LIMIT:
                    self._etags.clear()
                self._etags[url] = (etag, text)
        if not text.strip():
            return None
        try:
            return json.loads(text)                       # a fresh object each time: callers may change it
        except ValueError:
            raise ForgeError(status, text, f"{method} {path}: not JSON") from None

    def get_all(self, path: str, params: Optional[Dict[str, Any]] = None, limit: int = 100) -> List[Any]:
        out: List[Any] = []
        for page in range(1, _MAX_PAGES + 1):
            chunk = self.request("GET", path, params=dict(params or {}, per_page=limit, page=page))
            chunk = [] if chunk is None else chunk
            if not isinstance(chunk, list):
                raise ForgeError(200, repr(chunk)[:200], f"GET {path}: expected a list")
            out.extend(chunk)
            if len(chunk) < limit:
                return out
        raise ForgeError(0, "too many pages", f"GET {path}")

    # -- server and repository -------------------------------------------------------------------------------------

    def version(self) -> str:
        core = ((self.request("GET", "/rate_limit") or {}).get("resources") or {}).get("core") or {}
        return f"GitHub API {API_VERSION} (core quota {core.get('remaining', '?')}/{core.get('limit', '?')})"

    def me(self) -> str:
        return self.request("GET", "/user")["login"]

    def default_branch(self, repo: str) -> str:
        return self.request("GET", f"/repos/{repo}")["default_branch"]

    def branch_head(self, repo: str, branch: str) -> str:
        return self.request("GET", f"/repos/{repo}/branches/{_q(branch)}")["commit"]["sha"]

    # -- issues and comments ---------------------------------------------------------------------------------------

    @staticmethod
    def _issue(d: Any, repo: str = "") -> Any:
        if isinstance(d, dict) and not (d.get("repository") or {}).get("full_name"):
            m = _REPO_URL.search(d.get("repository_url") or "")
            full = m.group(1) if m else repo
            if full:
                d["repository"] = {**(d.get("repository") or {}), "full_name": full}
        return d

    def issue(self, repo: str, n: int) -> Dict[str, Any]:
        return self._issue(self.request("GET", f"/repos/{repo}/issues/{n}"), repo)

    def comments(self, repo: str, n: int) -> List[Dict[str, Any]]:
        return self.get_all(f"/repos/{repo}/issues/{n}/comments")

    def comment(self, repo: str, n: int, body: str) -> Dict[str, Any]:
        return self.request("POST", f"/repos/{repo}/issues/{n}/comments", {"body": body})

    def edit_comment(self, repo: str, comment_id: int, body: str) -> Dict[str, Any]:
        return self.request("PATCH", f"/repos/{repo}/issues/comments/{comment_id}", {"body": body})

    def delete_comment(self, repo: str, comment_id: int) -> None:
        self.request("DELETE", f"/repos/{repo}/issues/comments/{comment_id}", ok404=True)

    def create_issue(self, repo: str, title: str, body: str, labels: Sequence[str] = ()) -> Dict[str, Any]:
        self.ensure_labels(repo, labels)
        return self._issue(self.request("POST", f"/repos/{repo}/issues",
                                        {"title": title, "body": body, "labels": list(labels)}), repo)

    def edit_issue(self, repo: str, n: int, **fields: Any) -> Dict[str, Any]:
        if fields.get("state") == "closed":
            fields.setdefault("state_reason", "completed")
        return self._issue(self.request("PATCH", f"/repos/{repo}/issues/{n}", fields), repo)

    def search_issues(self, repo: str, labels: Sequence[str], state: str = "all") -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"state": state}
        if labels:
            params["labels"] = ",".join(labels)
        want = set(labels)
        return [self._issue(i, repo) for i in self.get_all(f"/repos/{repo}/issues", params)
                if not i.get("pull_request") and want <= {lab.get("name") for lab in i.get("labels") or []}]

    # -- native dependencies ("blocked by") ------------------------------------------------------------------------

    def dependencies(self, repo: str, n: int) -> List[Dict[str, Any]]:
        """The Issues that block `n`."""
        return [self._issue(d, repo) for d in self.get_all(f"/repos/{repo}/issues/{n}/dependencies/blocked_by")]

    def _issue_id(self, repo: str, n: int) -> int:
        key = (repo.lower(), n)
        if key not in self._ids:
            self._ids[key] = int(self.issue(repo, n)["id"])
        return self._ids[key]

    def add_dependency(self, repo: str, n: int, dep_repo: str, dep_n: int) -> None:
        """`dep_repo#dep_n` blocks `repo#n`. Safe to repeat."""
        if any(d.get("number") == dep_n and repo_of(d, repo).lower() == dep_repo.lower()
               for d in self.dependencies(repo, n)):
            return
        self.request("POST", f"/repos/{repo}/issues/{n}/dependencies/blocked_by",
                     {"issue_id": self._issue_id(dep_repo, dep_n)})

    # -- labels ----------------------------------------------------------------------------------------------------

    def _load_labels(self, repo: str) -> Set[str]:
        self._labels[repo] = {lab["name"] for lab in self.get_all(f"/repos/{repo}/labels")}
        return self._labels[repo]

    def ensure_labels(self, repo: str, names: Sequence[str]) -> Dict[str, str]:
        if not names:
            return {}
        have = self._labels.get(repo)
        if have is None or any(n not in have for n in names):
            have = self._load_labels(repo)
        for n in names:
            if n not in have:
                try:
                    self.request("POST", f"/repos/{repo}/labels", {
                        "name": n, "color": LABEL_COLORS.get(n, "#cccccc").lstrip("#"), "description": "pwf"})
                except ForgeError as exc:
                    if exc.status != 422:                 # 422: another process created it first
                        raise
                have.add(n)
        return {n: n for n in names}

    def add_labels(self, repo: str, n: int, names: Sequence[str]) -> None:
        if names:
            self.ensure_labels(repo, names)
            self.request("POST", f"/repos/{repo}/issues/{n}/labels", {"labels": list(names)})

    def remove_label(self, repo: str, n: int, name: str) -> None:
        self.request("DELETE", f"/repos/{repo}/issues/{n}/labels/{_q(name, safe='')}", ok404=True)

    # -- pull requests ---------------------------------------------------------------------------------------------

    @staticmethod
    def _pr(d: Dict[str, Any]) -> Dict[str, Any]:
        merged = bool(d.get("merged") or d.get("merged_at"))
        head, base = d.get("head") or {}, d.get("base") or {}
        return {"number": d["number"], "title": d.get("title") or "", "body": d.get("body") or "",
                "state": d.get("state") or "open", "merged": merged, "merged_at": d.get("merged_at") or "",
                "mergeable": d.get("mergeable"), "mergeable_state": d.get("mergeable_state") or "",
                "draft": bool(d.get("draft")),
                "head": {"ref": head.get("ref") or "", "sha": head.get("sha") or ""},
                "base": {"ref": base.get("ref") or "", "sha": base.get("sha") or ""},
                "user": {"login": (d.get("user") or {}).get("login") or ""}, "updated_at": d.get("updated_at") or "",
                "comments": d.get("comments"), "html_url": d.get("html_url") or "",
                "pull_request": {"merged": merged}}

    def pull(self, repo: str, n: int) -> Dict[str, Any]:
        """One PR, read fresh (mergeability, head)."""
        return self._pr(self.request("GET", f"/repos/{repo}/pulls/{n}"))

    def pr_by_branch(self, repo: str, base: str, branch: str) -> Optional[Dict[str, Any]]:
        """The newest PR from `branch` into `base`, in any state."""
        owner = repo.split("/", 1)[0]
        hits = [h for h in self.get_all(f"/repos/{repo}/pulls", {"state": "all", "head": f"{owner}:{branch}",
                                                                  "base": base})
                if (h.get("head") or {}).get("ref") == branch]
        return self.pull(repo, max(h["number"] for h in hits)) if hits else None

    def prs_by_branch(self, repo: str, base: str, branches: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Find planned branches on the same list page, then read each match's live merge details."""
        owner = repo.split("/", 1)[0].lower()
        wanted = set(branches)
        limit = 100
        route = f"/repos/{repo}/pulls"
        recent = self.request("GET", route, params={"state": "all", "base": base, "sort": "created",
                                                    "direction": "desc", "per_page": limit, "page": 1}) or []
        if not isinstance(recent, list):
            raise ForgeError(200, repr(recent)[:200], f"GET {route}: expected a list")
        latest: Dict[str, int] = {}
        needs_exact_lookup: Set[str] = set()
        for pr in recent:
            head = pr.get("head") or {}
            branch = head.get("ref")
            if branch not in wanted:
                continue
            label_owner, separator, label_branch = (head.get("label") or "").partition(":")
            if not separator or label_branch != branch:
                needs_exact_lookup.add(branch)
            elif label_owner.lower() == owner:
                latest[branch] = max(pr["number"], latest.get(branch, 0))
        if len(recent) >= limit:                     # the first page cannot prove the complete branch history
            needs_exact_lookup.update(wanted)
        result = {branch: self.pull(repo, number) for branch, number in latest.items()
                  if branch not in needs_exact_lookup}
        for branch in branches:
            if branch in needs_exact_lookup:
                pr = self.pr_by_branch(repo, base, branch)
                if pr:
                    result[branch] = pr
        return result

    def create_pr(self, repo: str, head: str, base: str, title: str, body: str) -> Dict[str, Any]:
        try:
            return self._pr(self.request("POST", f"/repos/{repo}/pulls",
                                         {"head": head, "base": base, "title": title, "body": body}))
        except ForgeError as exc:
            if exc.status != 422:
                raise
            found = self.pr_by_branch(repo, base, head)   # 422 "A pull request already exists"
            if not found or found.get("state") != "open":
                raise
            return found

    def commit_pulls(self, repo: str, sha: str) -> List[Dict[str, Any]]:
        """The pull requests that brought commit `sha` in. For a commit on the default branch GitHub lists "the merged
        pull request that introduced the commit"; elsewhere merged and open ones."""
        return self.get_all(f"/repos/{repo}/commits/{sha}/pulls")

    def set_pr_state(self, repo: str, n: int, state: str) -> Dict[str, Any]:
        return self._pr(self.request("PATCH", f"/repos/{repo}/pulls/{n}", {"state": state}))

    def approval_needed(self, repo: str, number: int, base: str, author: str) -> bool:
        """Whether the base branch's rules (rulesets or classic protection) want more approving reviews than the PR
        has. Only approvals by someone other than the author count; pworkflow never approves its own PR."""
        required = 0
        try:
            for rule in self.request("GET", f"/repos/{repo}/rules/branches/{_q(base)}", ok404=True) or []:
                if isinstance(rule, dict) and rule.get("type") == "pull_request":
                    params = rule.get("parameters") or {}
                    required = max(required, int(params.get("required_approving_review_count") or 0))
        except ForgeError as exc:
            if exc.status != 403:
                raise
        try:
            prot = self.request("GET", f"/repos/{repo}/branches/{_q(base)}/protection/required_pull_request_reviews",
                                ok404=True)
            if isinstance(prot, dict):
                required = max(required, int(prot.get("required_approving_review_count") or 0))
        except ForgeError as exc:
            if exc.status != 403:                         # classic protection is readable by admins only
                raise
        if required <= 0:
            return False
        latest: Dict[str, str] = {}
        for review in self.get_all(f"/repos/{repo}/pulls/{number}/reviews"):
            who = (review.get("user") or {}).get("login") or ""
            if who and who != author and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[who] = review["state"]
        return sum(1 for state in latest.values() if state == "APPROVED") < required

    def merge_pr(self, repo: str, n: int, sha: str, method: str = "squash", title: str = "") -> Tuple[bool, str]:
        """Merge only if the head is still `sha` (GitHub answers 409 otherwise)."""
        body: Dict[str, Any] = {"sha": sha, "merge_method": method}
        if title:
            body["commit_title"] = title
        try:
            res = self.request("PUT", f"/repos/{repo}/pulls/{n}/merge", body) or {}
        except ForgeError as exc:
            return False, f"HTTP {exc.status}: {exc.body}"
        return bool(res.get("merged")), json.dumps(res, ensure_ascii=False)[:500]

    # -- CI --------------------------------------------------------------------------------------------------------

    def _pages(self, path: str, key: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Every item under `key` of a paged object answer (statuses, check runs), and the first page."""
        items: List[Dict[str, Any]] = []
        first: Dict[str, Any] = {}
        for page in range(1, _MAX_PAGES + 1):
            res = self.request("GET", path, params={"per_page": 100, "page": page}) or {}
            first = first or res
            chunk = res.get(key) or []
            items.extend(chunk)
            if len(chunk) != 100:                         # a short page, or a server that ignored paging
                return items, first
        raise ForgeError(0, "too many pages", f"GET {path}")

    def combined_status(self, repo: str, sha: str) -> Dict[str, Any]:
        statuses, status = self._pages(f"/repos/{repo}/commits/{sha}/status", "statuses")
        entries = [{"status": s.get("state") or "", "context": s.get("context") or "",
                    "target_url": s.get("target_url") or "", "updated_at": s.get("updated_at") or ""}
                   for s in statuses]
        if statuses and status.get("state") in ("failure", "error", "pending"):   # GitHub's own verdict counts
            entries.append({"status": status["state"], "context": "combined status", "target_url": "",
                            "updated_at": ""})
        runs, _ = self._pages(f"/repos/{repo}/commits/{sha}/check-runs", "check_runs")
        for run in runs:
            entries.append({"status": _check_state(run), "context": run.get("name") or "",
                            "target_url": run.get("details_url") or run.get("html_url") or "",
                            "updated_at": run.get("completed_at") or run.get("started_at") or ""})
        states = {e["status"] for e in entries}
        state = ("" if not entries else "failure" if "failure" in states else "error" if "error" in states
                 else "pending" if "pending" in states else "success")
        return {"state": state, "statuses": entries}

    def run_jobs(self, repo: str, run_id: int) -> List[Dict[str, Any]]:
        res = self.request("GET", f"/repos/{repo}/actions/runs/{run_id}/jobs", params={"per_page": 100})
        return list((res or {}).get("jobs") or [])

    def rerun_run(self, repo: str, run_id: int) -> Any:
        return self.request("POST", f"/repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs")

    def runner_assignment_failure(self, repo: str, job: Dict[str, Any]) -> str:
        """GitHub records an unassigned hosted job on its check run, without a job log."""
        if job.get("status") != "completed" or job.get("runner_id") != 0 or job.get("steps"):
            return ""
        check = re.search(r"/check-runs/(\d+)$", job.get("check_run_url") or "")
        if not check:
            return ""
        annotations = self.request("GET", f"/repos/{repo}/check-runs/{check[1]}/annotations",
                                   params={"per_page": 100}) or []
        for annotation in annotations:
            message = annotation.get("message") or ""
            if (annotation.get("annotation_level") == "failure" and annotation.get("path") == ".github"
                    and message.rstrip(".") == "The job was not acquired by Runner of type hosted even after multiple attempts"):
                return message
        return ""

    def job_log(self, repo: str, job_id: int) -> str:
        path = f"/repos/{repo}/actions/jobs/{job_id}/logs"
        status, headers, raw = self._transport("GET", self.api + path, self._headers(), None, self.timeout)
        if status in _REDIRECTS and headers.get("location"):     # signed blob URL: never send the token there
            status, headers, raw = self._transport("GET", headers["location"], {"User-Agent": "pworkflow"}, None,
                                                   self.timeout)
        text = self._scrub(raw)
        if status >= 300:
            raise ForgeError(status, text[:500], f"GET {path}")
        return text
