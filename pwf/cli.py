"""`pwf` command line. Instance: run, status, web, doctor, say, adopt. Manager commands (PWF_CHAIN from the
environment or --chain): snapshot, api, plan-put, ack, child-new, child-add, attention, memory-add, memory-merge,
retro-done."""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

from . import memory, ops
from .sessions import chain_lock


def _issue_list(text: str) -> List[int]:
    out: List[int] = []
    for part in text.replace(" ", "").split(","):
        if "-" in part:
            lo, hi = (int(x) for x in part.split("-", 1))
            out.extend(range(lo, hi + 1))
        elif part:
            out.append(int(part))
    return out


def plistlib_label(plist: bytes) -> str:
    import plistlib
    return plistlib.loads(plist)["Label"]


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pwf", description=__doc__)
    ap.add_argument("--config", help="config file (default: $PWF_CONFIG or <pworkflow>/config.json)")
    ap.add_argument("--chain", help="Owner/Repo#N (default: $PWF_CHAIN)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="run one chain instance until its root closes")
    run.add_argument("ref")
    run.add_argument("--shadow", action="store_true", help="record privileged writes instead of sending them")
    run.add_argument("--once", action="store_true", help="one tick, then exit")
    sub.add_parser("status", help="read-only: snapshot, local facts, the actions a tick would take").add_argument("ref")
    web = sub.add_parser("web", help="status panel on 127.0.0.1: topology, sessions, pause/resume button")
    web.add_argument("ref")
    web.add_argument("--port", type=int, default=8765)
    sub.add_parser("doctor", help="environment checks (read-only)").add_argument(
        "--live", action="store_true", help="also run each configured CLI and model once with a one-line prompt")
    say = sub.add_parser("say", help="user insertion: a /pwf comment on the chain root")
    say.add_argument("ref")
    say.add_argument("text")
    adopt = sub.add_parser("adopt", help="create a chain root blocked by existing Issues (then add pwf/go)")
    adopt.add_argument("repo")
    adopt.add_argument("--title", required=True)
    adopt.add_argument("--issues", required=True, help="e.g. 1124-1138,1140")
    adopt.add_argument("--body-file")

    ld = sub.add_parser("launchd", help="print (or --write) a LaunchAgent plist that keeps this chain's instance alive")
    ld.add_argument("ref")
    ld.add_argument("--write", action="store_true", help="save it under ~/Library/LaunchAgents (it is not loaded)")
    sub.add_parser("snapshot", help="the chain as JSON")
    api = sub.add_parser("api", help="raw Gitea API call")
    api.add_argument("method")
    api.add_argument("path")
    api.add_argument("--data", help="JSON body file, '-' for stdin")
    put = sub.add_parser("plan-put", help="validate and publish a plan (always last)")
    put.add_argument("file")
    put.add_argument("--summary", default="")
    put.add_argument("--basis", default=None, help="override snapshot basis fingerprint")
    ack = sub.add_parser("ack", help="mark an operator comment handled")
    ack.add_argument("comment_id", type=int)
    ack.add_argument("--note", default="")
    new = sub.add_parser("child-new", help="open a new Issue in the chain")
    new.add_argument("--title", required=True)
    new.add_argument("--body-file", required=True)
    sub.add_parser("child-add", help="take an existing Issue into the chain").add_argument("number", type=int)
    att = sub.add_parser("attention", help="ask the user (Gitea label + local alert log)")
    att.add_argument("number", type=int)
    att.add_argument("--text", required=True)
    sub.add_parser("memory-add", help="add one lesson").add_argument("--text", required=True)
    mm = sub.add_parser("memory-merge", help="replace several lessons by one")
    mm.add_argument("ids", type=int, nargs="+")
    mm.add_argument("--text", required=True)
    rd = sub.add_parser("retro-done", help="mark a merged plan PR's retrospective done")
    rd.add_argument("pr_id")
    rd.add_argument("--note", default="")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    ref = getattr(args, "ref", None) if args.cmd in ("run", "status", "web", "say", "launchd") else args.chain
    shadow = bool(getattr(args, "shadow", False) or os.environ.get("PWF_SHADOW"))
    ctx = ops.load(args.config, ref, shadow)
    cmd = args.cmd

    if cmd == "doctor":
        return 1 if ops.doctor(ctx, live=args.live) else 0
    if cmd == "adopt":
        body = ops.read_text_arg(args.body_file) if args.body_file else ""
        print(ops.adopt(ctx, args.repo, args.title, _issue_list(args.issues), body))
        return 0
    if cmd == "memory-add":
        print(memory.add(ctx.forge, ctx.cfg["memory_repo"], ops.memory_issue(ctx), args.text))
        return 0
    if cmd == "memory-merge":
        print(memory.merge(ctx.forge, ctx.cfg["memory_repo"], ops.memory_issue(ctx), args.ids, args.text))
        return 0
    if cmd == "api":
        body = json.loads(ops.read_text_arg(args.data)) if args.data else None
        print(json.dumps(ctx.forge.request(args.method.upper(), args.path, body), ensure_ascii=False, indent=1))
        return 0

    ops.need_chain(ctx)
    if cmd == "launchd":
        plist = ops.launchd_plist(ctx)
        if not args.write:
            sys.stdout.write(plist.decode())
            return 0
        from pathlib import Path
        label = plistlib_label(plist)
        path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        path.write_bytes(plist)
        print(f"wrote {path}\nstart: launchctl bootstrap gui/{os.getuid()} {path}\n"
              f"stop:  launchctl bootout gui/{os.getuid()}/{label}")
        return 0
    if cmd == "web":
        from .web import serve
        serve(ctx, args.port)
        return 0
    if cmd in ("run", "status"):
        from .loop import Loop
        loop = Loop(ctx)
        if cmd == "status":
            snap, local, actions = loop.preview()
            plan = snap.plan
            print(f"{snap.root.ref} {snap.root.title} [{snap.root.state}] labels={snap.root.labels}")
            print(f"children: {', '.join(f'#{n}({i.state})' for n, i in sorted(snap.children.items())) or '-'}")
            print(f"plan: v{plan.v}, {len(plan.prs)} PRs, basis {'current' if plan.basis == snap.fingerprint else 'stale'}"
                  if plan else "plan: none")
            for pid, pr in snap.prs.items():
                print(f"  {pid}: PR #{pr.number} {pr.state}{' merged' if pr.merged else ''} ci={pr.ci_state or '-'} "
                      f"mergeable={pr.mergeable}")
            print(f"running: {', '.join(loop.sessions.running()) or '-'}  main_ci={snap.main_ci or '-'}")
            print("actions:" + ("".join(f"\n  {a.kind} {a.pr} {a.reason} {a.data or ''}" for a in actions) or " none"))
            return 0
        if args.once:
            with chain_lock(loop.rundir):
                loop.tick()
            return 0
        loop.run_forever()
        return 0
    if cmd == "say":
        ops.say(ctx, args.text)
    elif cmd == "snapshot":
        print(ops.snapshot_json(ctx))
    elif cmd == "plan-put":
        plan = ops.plan_put(ctx, ops.read_text_arg(args.file), args.summary, basis=args.basis or "")
        print(f"plan v{plan.v} posted ({len(plan.prs)} PRs)")
    elif cmd == "ack":
        ops.ack(ctx, args.comment_id, args.note)
    elif cmd == "child-new":
        print(ops.child_new(ctx, args.title, ops.read_text_arg(args.body_file)))
    elif cmd == "child-add":
        ops.child_add(ctx, args.number)
    elif cmd == "attention":
        ops.manager_attention(ctx, args.number, args.text)
    elif cmd == "retro-done":
        ops.retro_done(ctx, args.pr_id, args.note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
