"""`pwf` command line. Instance: run, status, web, doctor, say, adopt, profile. Manager commands (PWF_CHAIN from the
environment or --chain): snapshot, api, plan-put, ack, child-new, child-add, attention, memory-add, memory-merge,
size-ok, retro-done.

Profiles: `company` (Gitea) and `personal` (GitHub). `--profile` picks one for this command; otherwise $PWF_PROFILE,
then the profile a chain was started under, then the active profile (`pwf profile use NAME`)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional

from . import memory, ops, profiles, size
from .model import Policy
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
    ap.add_argument("--profile", choices=sorted(profiles.PLATFORMS),
                    help="company (Gitea) or personal (GitHub); default: the chain's own profile, else the active one")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="run one chain instance until its root closes")
    run.add_argument("ref")
    run.add_argument("--shadow", action="store_true", help="record privileged writes instead of sending them")
    run.add_argument("--once", action="store_true", help="one tick, then exit")
    run.add_argument("--no-ui", action="store_true", help="skip starting and opening the macOS status panel")
    sub.add_parser("status", help="read-only: snapshot, local facts, the actions a tick would take").add_argument("ref")
    web = sub.add_parser("web", help="status panel on 127.0.0.1: topology, sessions, pause/resume button")
    web.add_argument("ref")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--no-open", action="store_true", help="serve without opening the macOS browser")
    prof = sub.add_parser("profile", help="show the profiles, or `use NAME` to switch the active one")
    prof.add_argument("action", nargs="?", choices=("show", "use"), default="show")
    prof.add_argument("name", nargs="?", choices=sorted(profiles.PLATFORMS))
    sub.add_parser("doctor", help="environment checks (read-only)").add_argument(
        "--live", action="store_true", help="also run each configured CLI and model once with a one-line prompt")
    say = sub.add_parser("say", help="user insertion: a /pwf comment on the chain root")
    say.add_argument("ref")
    say.add_argument("text")
    grant = sub.add_parser("grant", help="allow a plan PR more failed reviews (the user's or the escort's decision, never the manager's)")
    grant.add_argument("ref")
    grant.add_argument("pr", help="plan PR id, such as P3")
    grant.add_argument("n", type=int, help="how many more failed reviews")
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
    so = sub.add_parser("size-ok", help="accept an oversized plan PR as it is, so its review starts")
    so.add_argument("pr_id")
    so.add_argument("--note", default="")
    rd = sub.add_parser("retro-done", help="mark a merged plan PR's retrospective done")
    rd.add_argument("pr_id")
    rd.add_argument("--note", default="")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    if args.cmd == "profile":
        return profile_cmd(args)
    ref = getattr(args, "ref", None) if args.cmd in ("run", "status", "web", "say", "grant", "launchd") else args.chain
    shadow = bool(getattr(args, "shadow", False) or os.environ.get("PWF_SHADOW"))
    ctx = ops.load(args.config, ref, shadow, profile=args.profile)
    cmd = args.cmd

    if cmd == "doctor":
        return 1 if ops.doctor(ctx, live=args.live) else 0
    if cmd == "adopt":
        body = ops.read_text_arg(args.body_file) if args.body_file else ""
        print(ops.adopt(ctx, args.repo, args.title, _issue_list(args.issues), body))
        return 0
    if cmd == "memory-add":
        number = ops.memory_issue(ctx)
        print(memory.add(ctx.forge, ctx.cfg["memory_repo"], number, args.text))
        return 0
    if cmd == "memory-merge":
        number = ops.memory_issue(ctx)
        print(memory.merge(ctx.forge, ctx.cfg["memory_repo"], number, args.ids, args.text))
        return 0
    if cmd == "api":
        body = json.loads(ops.read_text_arg(args.data)) if args.data else None
        ops.check_api(ctx, args.method, args.path, body)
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
        serve(ctx, args.port, open_ui=sys.platform == "darwin" and not args.no_open)
        return 0
    if cmd in ("run", "status"):
        from .loop import Loop
        loop = Loop(ctx)
        if cmd == "status":
            snap, local, actions = loop.preview()
            plan = snap.plan
            print(f"{snap.root.ref} {snap.root.title} [{snap.root.state}] labels={snap.root.labels} "
                  f"profile={ctx.profile} ({ctx.forge_name})")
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
                loop.bind()
                loop.tick()
            return 0
        loop.run_forever(open_ui=sys.platform == "darwin" and not args.no_ui)
        return 0
    if cmd == "grant":
        ops.grant(ctx, args.pr, args.n)
        return 0
    if cmd == "say":
        ops.say(ctx, args.text)
    elif cmd == "snapshot":
        print(ops.snapshot_json(ctx))
    elif cmd == "plan-put":
        plan = ops.plan_put(ctx, ops.read_text_arg(args.file), args.summary, basis=args.basis or "")
        print(f"plan v{plan.v} posted ({len(plan.prs)} PRs)")
        policy = Policy(**{k: v for k, v in (ctx.cfg.get("policy") or {}).items() if k in Policy.__dataclass_fields__})
        for note in size.notes(plan.prs, policy.pr_lines_min, policy.pr_lines_max):
            print(f"size: {note}")
    elif cmd == "ack":
        ops.ack(ctx, args.comment_id, args.note)
    elif cmd == "child-new":
        print(ops.child_new(ctx, args.title, ops.read_text_arg(args.body_file)))
    elif cmd == "child-add":
        ops.child_add(ctx, args.number)
    elif cmd == "attention":
        ops.manager_attention(ctx, args.number, args.text)
    elif cmd == "size-ok":
        ops.size_ok(ctx, args.pr_id, args.note)
    elif cmd == "retro-done":
        ops.retro_done(ctx, args.pr_id, args.note)
    return 0


def profile_cmd(args) -> int:
    """`pwf profile [show]`: the active profile, each configured profile and its local chains. `pwf profile use
    NAME`: switch the active profile; running chains keep theirs."""
    path, cfg = ops.read_config(args.config)
    try:
        if args.action == "use":
            if not args.name:
                raise SystemExit("pwf profile use: name company or personal")
            profiles.set_active(ops.HOME, args.name, cfg)
            print(f"active profile: {args.name} (chains already started keep their own profile)")
            return 0
    except profiles.ProfileError as exc:
        raise SystemExit(f"pwf: {exc}") from None
    current = profiles.active(ops.HOME, cfg)
    print(f"active profile: {current}  (config {path})")
    for name in profiles.PLATFORMS:
        try:
            eff = profiles.effective(cfg, name)
            default = profiles.spec_of(eff, "")
            detail = (f"{eff['platform']}, Spec {profiles.spec_label(default)}, "
                      f"state {profiles.state_dir(ops.HOME, eff)}")
            own = {r: profiles.spec_of(eff, r) for r in sorted(eff.get("repos") or {})}
            detail += "".join(f"\n    Spec for {r}: {profiles.spec_label(s)}" for r, s in own.items()
                              if s != default)
        except profiles.ProfileError as exc:
            detail = f"not usable: {exc}"
        print(f"{'*' if name == current else ' '} {name}: {detail}")
        for c in profiles.local_chains(cfg, ops.HOME, name):
            print(f"    {c['ref']}{' (running)' if c['running'] else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
