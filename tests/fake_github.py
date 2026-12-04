"""An in-memory GitHub REST API for the endpoints pworkflow uses, as a transport for `pwf.github.GitHub`.

Issues and pull requests share one number sequence per repository, as on GitHub. Branch heads come from `heads`
(a callable reading real bare Git remotes in end-to-end tests) or from `branches`. A merge checks the `sha` it is
given against the live head (409 otherwise) and GitHub's rules (`mergeable_state`), merges through `squash` when
given, and closes the Issues named by `Closes #n` in the PR body, as GitHub does on the default branch. Payloads
follow API version 2026-03-10: no `merge_commit_sha` on pull requests; `GET /commits/{sha}/pulls` answers for a
commit on the default branch with the merged PR that introduced it.
GETs answer with an ETag and 304 for a matching If-None-Match. Every call is kept in `calls`.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

API = "https://api.github.test"


class FakeGitHub:
    def __init__(self, login: str = "op", heads: Optional[Callable[[str, str], Optional[str]]] = None,
                 squash: Optional[Callable[[str, dict], str]] = None) -> None:
        self.login = login
        self.heads = heads
        self.squash = squash
        self.repos: Dict[str, dict] = {}
        self.calls: List[Tuple[str, str, Dict[str, str], Any]] = []
        self.seq = 5000
        self.clock = 0
        self.not_modified = 0
        self.versions: set = set()
        self.deny: Dict[str, str] = {}                    # path regex -> permission a fine-grained token lacks

    # -- world -----------------------------------------------------------------------------------------------------

    def repo(self, full: str, default: str = "main") -> dict:
        if full not in self.repos:
            self.repos[full] = {"default": default, "items": {}, "comments": {}, "labels": {}, "deps": {},
                                "branches": {}, "statuses": {}, "checks": {}, "rules": {}, "protection": {},
                                "reviews": {}, "paths": set(), "n": 0}
        return self.repos[full]

    def _ts(self) -> str:
        self.clock += 1
        return (datetime.datetime(2026, 11, 29) + datetime.timedelta(seconds=self.clock)).isoformat() + "Z"

    def _id(self) -> int:
        self.seq += 1
        return self.seq

    def head(self, repo: str, branch: str) -> Optional[str]:
        if self.heads is not None:
            return self.heads(repo, branch)
        return self.repo(repo)["branches"].get(branch)

    def add_issue(self, repo: str, title: str, body: str = "", labels=(), user: str = "") -> dict:
        r = self.repo(repo)
        r["n"] += 1
        for name in labels:
            r["labels"].setdefault(name, {"name": name, "color": "cccccc"})
        it = {"id": self._id(), "number": r["n"], "title": title, "body": body, "state": "open",
              "labels": [{"name": n} for n in labels], "assignees": [], "updated_at": self._ts(),
              "user": {"login": user or self.login}, "repository_url": f"{API}/repos/{repo}"}
        r["items"][r["n"]] = it
        return it

    def comment_as(self, repo: str, n: int, user: str, body: str) -> dict:
        c = {"id": self._id(), "user": {"login": user}, "body": body, "created_at": self._ts()}
        self.repo(repo)["comments"].setdefault(n, []).append(c)
        self.repo(repo)["items"][n]["updated_at"] = self._ts()
        return c

    def issue_view(self, repo: str, it: dict) -> dict:
        view = {k: v for k, v in it.items() if not k.startswith("_") and k not in ("head", "base", "merged",
                                                                                   "merged_at", "mergeable",
                                                                                   "merge_commit_sha", "draft")}
        view["comments"] = len(self.repo(repo)["comments"].get(it["number"], []))
        if "head" in it:
            view["pull_request"] = {"url": f"{API}/repos/{repo}/pulls/{it['number']}"}
        return view

    def pr_view(self, repo: str, it: dict) -> dict:
        r = self.repo(repo)
        if it["state"] == "open":
            it["head"]["sha"] = self.head(repo, it["head"]["ref"]) or it["head"]["sha"]
            it["base"]["sha"] = self.head(repo, it["base"]["ref"]) or it["base"]["sha"]
        view = {k: v for k, v in it.items() if not k.startswith("_") and k not in ("labels", "assignees")}
        # API 2026-03-10: pull request payloads carry no merge_commit_sha (the merge sha lives in `_merge_sha`)
        view["comments"] = len(r["comments"].get(it["number"], []))
        view["mergeable"] = it.get("_mergeable", True) if it["state"] == "open" else None
        view["mergeable_state"] = self.merge_state(repo, it) if it["state"] == "open" else "unknown"
        return view

    def required_approvals(self, repo: str, base: str) -> int:
        r = self.repo(repo)
        need = [int((x.get("parameters") or {}).get("required_approving_review_count") or 0)
                for x in r["rules"].get(base, []) if x.get("type") == "pull_request"]
        prot = r["protection"].get(base) or {}
        return max(need + [int(prot.get("required_approving_review_count") or 0)])

    def merge_state(self, repo: str, it: dict) -> str:
        if it.get("_state"):
            return it["_state"]
        if it.get("_mergeable") is False:
            return "dirty"
        need = self.required_approvals(repo, it["base"]["ref"])
        if need:
            latest = {}
            for rv in self.repo(repo)["reviews"].get(it["number"], []):
                latest[rv["user"]["login"]] = rv["state"]
            if sum(1 for who, st in latest.items() if st == "APPROVED" and who != it["user"]["login"]) < need:
                return "blocked"
        return "clean"

    def approve(self, repo: str, n: int, user: str) -> None:
        self.repo(repo)["reviews"].setdefault(n, []).append({"id": self._id(), "user": {"login": user},
                                                            "state": "APPROVED"})

    # -- transport -------------------------------------------------------------------------------------------------

    def __call__(self, method: str, url: str, headers: Dict[str, str], data: Optional[bytes],
                 timeout: float) -> Tuple[int, Dict[str, str], bytes]:
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        body = json.loads(data) if data else None
        path = urllib.parse.unquote(parts.path)
        self.calls.append((method, path, query, body))
        self.versions.add(headers.get("X-GitHub-Api-Version"))
        if headers.get("Authorization") != "Bearer tok":
            return 401, {}, b'{"message": "Bad credentials"}'
        for pattern, wanted in self.deny.items():
            if re.search(pattern, path):
                return 403, {"x-accepted-github-permissions": wanted}, \
                    b'{"message": "Resource not accessible by personal access token"}'
        status, value = self.route(method, path, query, body)
        if method == "GET" and "per_page" in query:
            per, page = int(query["per_page"]), int(query.get("page", 1))
            if isinstance(value, list):
                value = value[(page - 1) * per: page * per]
            elif isinstance(value, dict):                 # statuses and check runs page inside an object
                for key in ("statuses", "check_runs"):
                    if isinstance(value.get(key), list):
                        value = {**value, key: value[key][(page - 1) * per: page * per]}
        text = "" if value is None else json.dumps(value)
        if method != "GET" or status != 200:
            return status, {}, text.encode()
        etag = '"' + hashlib.sha1(text.encode()).hexdigest() + '"'
        if headers.get("If-None-Match") == etag:
            self.not_modified += 1
            return 304, {"etag": etag}, b""
        return 200, {"etag": etag}, text.encode()

    def route(self, method: str, path: str, q: Dict[str, str], body: Any) -> Tuple[int, Any]:
        if path == "/rate_limit":
            return 200, {"resources": {"core": {"limit": 5000, "remaining": 4990}}}
        if path == "/user":
            return 200, {"login": self.login}
        m = re.match(r"^/repos/([^/]+/[^/]+)(/.*)?$", path)
        if not m or m.group(1) not in self.repos:
            return 404, {"message": "Not Found"}
        repo, rest, r = m.group(1), m.group(2) or "", self.repos[m.group(1)]
        items = r["items"]

        def hit(pattern: str):
            return re.match("^" + pattern + "$", rest)

        if rest == "" and method == "GET":
            return 200, {"full_name": repo, "default_branch": r["default"]}
        if (x := hit(r"/branches/(.+)/protection/required_pull_request_reviews")):
            prot = r["protection"].get(x.group(1))
            return (200, prot) if prot else (404, {"message": "Branch not protected"})
        if (x := hit(r"/branches/(.+)")):
            sha = self.head(repo, x.group(1))
            if not sha:
                return 404, {"message": "Branch not found"}
            return 200, {"name": x.group(1), "commit": {"sha": sha}}
        if (x := hit(r"/contents/(.+)")) and method == "GET":            # read only: which paths exist
            want = x.group(1).strip("/")
            under = sorted(f for f in r["paths"] if f == want or f.startswith(want + "/"))
            if not under:
                return 404, {"message": "Not Found"}
            return 200, [{"path": f, "type": "file"} for f in under]
        if (x := hit(r"/rules/branches/(.+)")):
            return 200, list(r["rules"].get(x.group(1), []))
        if rest == "/labels":
            if method == "POST":
                if body["name"] in r["labels"]:
                    return 422, {"message": "already_exists"}
                r["labels"][body["name"]] = {"name": body["name"], "color": body.get("color")}
                return 201, r["labels"][body["name"]]
            return 200, list(r["labels"].values())
        if rest == "/issues":
            if method == "POST":
                missing = [n for n in body.get("labels") or [] if n not in r["labels"]]
                if missing:
                    return 422, {"message": f"labels missing: {missing}"}
                return 201, self.issue_view(repo, self.add_issue(repo, body["title"], body.get("body", ""),
                                                                 body.get("labels") or ()))
            out = [self.issue_view(repo, it) for it in items.values()
                   if q.get("state", "open") in ("all", it["state"])]
            want = set(filter(None, q.get("labels", "").split(",")))
            return 200, [i for i in out if want <= {lab["name"] for lab in i["labels"]}]
        if (x := hit(r"/issues/(\d+)")):
            it = items.get(int(x.group(1)))
            if not it:
                return 404, {"message": "Not Found"}
            if method == "PATCH":
                if "assignees" in body:
                    it["assignees"] = [{"login": a} for a in body.pop("assignees")]
                body.pop("state_reason", None)
                it.update(body)
                it["updated_at"] = self._ts()
            return 200, self.issue_view(repo, it)
        if (x := hit(r"/issues/(\d+)/comments")):
            n = int(x.group(1))
            if method == "POST":
                return 201, self.comment_as(repo, n, self.login, body["body"])
            return 200, list(r["comments"].get(n, []))
        if (x := hit(r"/issues/comments/(\d+)")) and method == "PATCH":
            for c in (c for lst in r["comments"].values() for c in lst if c["id"] == int(x.group(1))):
                c["body"] = body["body"]
                return 200, c
            return 404, {"message": "Not Found"}
        if (x := hit(r"/issues/comments/(\d+)")) and method == "DELETE":
            for lst in r["comments"].values():
                lst[:] = [c for c in lst if c["id"] != int(x.group(1))]
            return 204, None
        if (x := hit(r"/issues/(\d+)/labels")) and method == "POST":
            it = items[int(x.group(1))]
            for name in body["labels"]:
                r["labels"].setdefault(name, {"name": name})
                if name not in {lab["name"] for lab in it["labels"]}:
                    it["labels"].append({"name": name})
            it["updated_at"] = self._ts()
            return 200, it["labels"]
        if (x := hit(r"/issues/(\d+)/labels/(.+)")) and method == "DELETE":
            it = items[int(x.group(1))]
            before = len(it["labels"])
            it["labels"] = [lab for lab in it["labels"] if lab["name"] != x.group(2)]
            it["updated_at"] = self._ts()
            return (200, it["labels"]) if len(it["labels"]) < before else (404, {"message": "Label does not exist"})
        if (x := hit(r"/issues/(\d+)/dependencies/blocked_by")):
            n = int(x.group(1))
            if method == "POST":
                dep = next(it for it in items.values() if it["id"] == body["issue_id"])
                r["deps"].setdefault(n, [])
                if dep["number"] in r["deps"][n]:
                    return 422, {"message": "already blocked by"}
                r["deps"][n].append(dep["number"])
                return 201, self.issue_view(repo, dep)
            return 200, [self.issue_view(repo, items[d]) for d in r["deps"].get(n, [])]
        if rest == "/pulls":
            if method == "POST":
                if any(it.get("head", {}).get("ref") == body["head"] and it["state"] == "open"
                       for it in items.values()):
                    return 422, {"message": "A pull request already exists"}
                it = self.add_issue(repo, body["title"], body.get("body", ""))
                it.update(head={"ref": body["head"], "sha": self.head(repo, body["head"])},
                          base={"ref": body["base"], "sha": self.head(repo, body["base"])},
                          merged=False, merged_at=None, draft=False,
                          html_url=f"https://github.test/{repo}/pull/{it['number']}")
                return 201, self.pr_view(repo, it)
            head_filter = q.get("head", "")
            head_owner, sep, branch = head_filter.partition(":")
            if not sep:
                branch, head_owner = head_owner, ""
            owner = repo.split("/", 1)[0]
            out = [it for it in items.values() if "head" in it
                   and (not branch or it["head"]["ref"] == branch)
                   and (not head_owner or it["head"].get("label", f"{owner}:{it['head']['ref']}").split(":", 1)[0].lower()
                        == head_owner.lower())
                   and (not q.get("base") or it["base"]["ref"] == q["base"])
                   and q.get("state", "open") in ("all", it["state"])]
            if q.get("sort") == "created":
                out.sort(key=lambda it: it["number"], reverse=q.get("direction", "desc") == "desc")
            return 200, [{"number": it["number"], "head": {"label": f"{owner}:{it['head']['ref']}", **it["head"]},
                          "state": it["state"]}
                         for it in out]
        if (x := hit(r"/pulls/(\d+)")):
            it = items.get(int(x.group(1)))
            if not it or "head" not in it:
                return 404, {"message": "Not Found"}
            if method == "PATCH":
                it.update(body)
                it["updated_at"] = self._ts()
            return 200, self.pr_view(repo, it)
        if (x := hit(r"/pulls/(\d+)/reviews")):
            return 200, list(r["reviews"].get(int(x.group(1)), []))
        if (x := hit(r"/pulls/(\d+)/merge")) and method == "PUT":
            it = items[int(x.group(1))]
            view = self.pr_view(repo, it)
            if it["state"] != "open":
                return 405, {"message": "Pull Request is not mergeable"}
            if body.get("sha") and body["sha"] != view["head"]["sha"]:
                return 409, {"message": "Head branch was modified. Review and try the merge again."}
            if view["mergeable_state"] not in ("clean", "unstable", "has_hooks"):
                return 405, {"message": f"Repository rule violations found ({view['mergeable_state']})"}
            sha = self.squash(repo, it) if self.squash else hashlib.sha1(view["head"]["sha"].encode()).hexdigest()
            it.update(state="closed", merged=True, merged_at=self._ts(), _merge_sha=sha,
                      _merge_method=body.get("merge_method"), _commit_title=body.get("commit_title"))
            for ref in re.findall(r"(?im)^\s*closes\s+#(\d+)\s*$", it.get("body") or ""):
                if int(ref) in items:
                    items[int(ref)]["state"] = "closed"
            return 200, {"sha": sha, "merged": True, "message": "Pull Request successfully merged"}
        if (x := hit(r"/commits/([^/]+)/pulls")):
            sha, default = x.group(1), r["default"]
            on_default = self._on_branch(repo, default, sha)
            out = [it for it in items.values() if "head" in it and (
                it.get("_merge_sha") == sha if on_default
                else (it.get("_merge_sha") == sha or it["head"]["sha"] == sha))]
            return 200, [{"number": it["number"], "state": it["state"], "merged_at": it.get("merged_at"),
                          "head": {"ref": it["head"]["ref"], "sha": it["head"]["sha"]},
                          "base": {"ref": it["base"]["ref"], "sha": it["base"]["sha"]}} for it in out]
        if (x := hit(r"/commits/([^/]+)/status")):
            statuses = r["statuses"].get(x.group(1), [])
            states = {s["state"] for s in statuses}
            state = "failure" if "failure" in states or "error" in states else "pending" if (
                "pending" in states or not statuses) else "success"
            return 200, {"state": state, "total_count": len(statuses), "statuses": statuses}
        if (x := hit(r"/commits/([^/]+)/check-runs")):
            runs = r["checks"].get(x.group(1), [])
            return 200, {"total_count": len(runs), "check_runs": runs}
        return 404, {"message": f"no fake route for {method} {path}"}

    def _on_branch(self, repo: str, branch: str, sha: str) -> bool:
        """Whether `sha` is on `branch`: its head, or a merge we made into it (enough for these tests)."""
        return self.head(repo, branch) == sha or any(it.get("_merge_sha") == sha
                                                     for it in self.repo(repo)["items"].values())

    # -- assertions helpers ----------------------------------------------------------------------------------------

    def writes(self, method: str, pattern: str) -> List[Tuple[str, str, Dict[str, str], Any]]:
        return [c for c in self.calls if c[0] == method and re.search(pattern, c[1])]
