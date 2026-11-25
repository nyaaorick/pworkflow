"""Status panel for one chain: `python3 -m pwf web <chain> [--port 8765]`, served on 127.0.0.1 only.

`GET /` is web.html; `GET /api/state` the chain as JSON (the Gitea part is cached for CACHE_SECONDS, local files are read
on every request); `POST /api/control` {"action": "pause"|"resume"} adds or removes the label pwf/pause on the chain root
and needs the header `X-PWF-Control: 1`. It never runs `git fetch` and never writes to the run directory."""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, List, Optional

from . import ops
from .forge import ForgeError
from .loop import Loop

PAGE = Path(__file__).with_name("web.html")
CACHE_SECONDS = 30
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _tail(path: Path, limit: int = 65536) -> List[str]:
    """The lines in the last `limit` bytes of a text file, ANSI codes removed; [] when it cannot be read."""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - limit))
            data = fh.read()
    except OSError:
        return []
    return _ANSI.sub("", data.decode("utf-8", "replace")).splitlines()


def _records(path: Path) -> List[dict]:
    out = []
    for line in _tail(path, 1 << 20):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return [r for r in out if isinstance(r, dict)]


def phase(p: dict, live: dict, merged: set) -> str:
    """waiting | implementing | reviewing | repairing | in review decision | merged | closed | no PR"""
    pr, v, impl = p["pr"], p.get("verdict"), live.get(f"impl:{p['id']}")
    if pr and pr["merged"]:
        return "merged"
    if impl:
        return "implementing" if impl.get("kind") == "new" else "repairing"
    if f"review:{p['id']}" in live:
        return "reviewing"
    if pr and pr["state"] != "open":
        return "closed"
    if pr and v and v["current"]:
        return "in review decision"
    return "waiting" if pr or any(d not in merged for d in p["after"]) else "no PR"


class Panel:
    def __init__(self, ctx: ops.Ctx, clock=time.time, ttl: float = CACHE_SECONDS):
        self.ctx, self.clock, self.ttl = ctx, clock, ttl
        work = copy.copy(ctx.work)
        work.fetch = lambda repo: None                    # local facts from the refs the live loop fetched last
        self.loop = Loop(dataclasses.replace(ctx, work=work), clock=clock)
        self.loop.log = lambda msg: None                  # never write into the live loop's log
        self.cached: Optional[dict] = None
        self.fetched, self.error, self.busy = 0.0, "", threading.Lock()

    def gitea(self) -> dict:
        """The Gitea part, through the read-only path of `pwf status`."""
        snap, _local, actions = self.loop.preview()
        plan, root = snap.plan, snap.root
        pr_json = lambda r: r and {"number": r.number, "state": r.state, "merged": r.merged, "ci": r.ci_state,
                                   "mergeable": r.mergeable, "head": r.head_sha}
        return {"root": {"ref": root.ref, "number": root.number, "title": root.title, "state": root.state,
                         "labels": root.labels},
                "paused": root.has("pwf/pause"), "main_ci": snap.main_ci,
                "plan": plan and {"v": plan.v, "parallel": plan.parallel,
                                  "basis": "current" if plan.basis == snap.fingerprint else "stale"},
                "prs": [{"id": p.id, "title": p.title, "issues": p.issues, "after": p.after, "group": p.group,
                         "branch": p.branch, "pr": pr_json(snap.prs.get(p.id))} for p in (plan.prs if plan else [])],
                "actions": [{"kind": a.kind, "pr": a.pr, "reason": a.reason, "data": a.data} for a in actions],
                "attention": [{"number": n, "title": i.title} for n, i in snap.children.items()
                              if i.state == "open" and i.has("pwf/attention")]}

    def remote(self) -> dict:
        """Refresh when older than the TTL; while one request refreshes, the others get the stale copy."""
        if self.clock() - self.fetched >= self.ttl and self.busy.acquire(blocking=False):
            try:
                self.cached, self.error, self.fetched = self.gitea(), "", self.clock()
            except Exception as exc:                      # keep the stale copy, say why, retry in 10 s
                self.error, self.fetched = f"{type(exc).__name__}: {exc}"[:300], self.clock() - self.ttl + 10
            finally:
                self.busy.release()
        return self.cached or {}

    def state(self) -> dict:
        ctx, now, g = self.ctx, self.clock(), self.remote()
        rundir = ctx.rundir
        try:
            table = json.loads((rundir / "sessions.json").read_text())
        except (OSError, ValueError):
            table = {}
        running = [{**{k: s.get(k) for k in ("key", "role", "pr", "cli", "model", "kind", "started")},
                    "elapsed": int(now - float(s.get("started") or now)),
                    "tail": _tail(rundir / "sessions" / Path(str(s.get("log"))).name, 16384)[-30:]}
                   for s in (table.get("running") or {}).values()]
        ended = [{**{k: e.get(k) for k in ("key", "cli", "kind", "code", "limit", "stopped")},
                  "ago": int(now - float(e.get("ended") or now))} for e in (table.get("history") or [])[-15:][::-1]]
        records = _records(rundir / "actions.jsonl")      # shadow mode records its publish_review too
        vs = {str(r.get("plan_id")): r for r in records if r.get("kind") == "publish_review" and r.get("verdict")}
        live = {s["key"]: s for s in running}
        prs = [dict(p) for p in g.get("prs", [])]
        merged = {p["id"] for p in prs if p["pr"] and p["pr"]["merged"]}
        for p in prs:
            v, head = vs.get(p["id"]), (p["pr"] or {}).get("head") or ""
            sha = str((v or {}).get("sha") or "")
            p["verdict"] = {"verdict": v["verdict"], "sha": sha, "current": bool(head and sha) and head.startswith(sha[:12])} if v else None
            p["phase"] = phase(p, live, merged)
        log = _tail(rundir / "run.log") or _tail(rundir / "loop.log")
        starts = [line for line in log if "pwf run " in line]       # shadow: the instance's start line, else its records
        shadow = ("(shadow)" in starts[-1]) if starts else (bool(records[-1].get("shadow")) if records else None)
        root = {"ref": ctx.chain, "number": ctx.root, "title": "", "state": "", "labels": [], **g.get("root", {})}
        status = ("closed" if root["state"] == "closed" else "paused" if g.get("paused") else
                  "running" if "pwf/go" in root["labels"] else "stopped")
        return {"chain": {**root, "paused": bool(g.get("paused")), "status": status, "shadow": shadow,
                          "main_ci": g.get("main_ci")},
                "plan": g.get("plan"), "prs": prs, "running": running, "ended": ended, "log": log[-50:],
                "actions": g.get("actions", []), "attention": g.get("attention", []), "now": now,
                "gitea": {"at": self.fetched, "error": self.error, "loaded": bool(g)}}

    def control(self, action: str) -> dict:
        if action not in ("pause", "resume"):
            raise ValueError(f"unknown action {action!r}")
        forge, repo, root = self.ctx.forge, self.ctx.repo, self.ctx.root
        if action == "pause":
            forge.add_labels(repo, root, ["pwf/pause"])
        else:
            forge.remove_label(repo, root, "pwf/pause")
        self.fetched = 0.0                                # the next state read goes to Gitea
        return {"ok": True, "action": action}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def reply(self, code: int, value: Any, kind: str = "application/json") -> None:
        body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def local_host(self) -> bool:                         # a DNS name rebound to 127.0.0.1 must not reach us
        return (self.headers.get("Host") or "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost")

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if not self.local_host():
            self.reply(403, {"error": "unexpected Host"})
        elif path == "/":
            self.reply(200, PAGE.read_bytes(), "text/html")
        elif path == "/api/state":
            self.reply(200, self.server.panel.state())
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] != "/api/control":
            return self.reply(404, {"error": "not found"})
        if not self.local_host() or self.headers.get("X-PWF-Control") != "1":
            return self.reply(403, {"error": "X-PWF-Control: 1 required"})
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
            self.reply(200, self.server.panel.control(body.get("action")))
        except (ValueError, AttributeError) as exc:
            self.reply(400, {"error": str(exc)})
        except ForgeError as exc:
            self.reply(502, {"error": str(exc)})


def make_server(panel: Panel, port: int = 8765) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.panel = panel                                  # type: ignore[attr-defined]
    return server


def serve(ctx: ops.Ctx, port: int = 8765) -> None:
    server = make_server(Panel(ctx), port)
    print(f"pwf web {ctx.chain}: http://127.0.0.1:{server.server_address[1]}/  (Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
