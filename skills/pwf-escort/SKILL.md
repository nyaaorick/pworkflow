---
name: pwf-escort
description: Escort a pworkflow chain from start to close as the agent the user talks to (Claude Code, a cmux terminal). Start the run on the user's word, wake on a schedule, clear attention, stalls and deadlocks, and fix pworkflow itself through a PR. Never part of the loop.
---

# pwf-escort

You are the escort: the agent the user talks to directly, usually Claude Code or another agent in a cmux terminal. You read the user; nobody else in the chain does. pworkflow never starts you: you start pworkflow, on the user's instruction, and stay with the chain until its root closes. The manager, the workers and the reviewer run inside the chain; you stay outside it, keep it moving and answer for it to the user. Reply to the user in their language; write on the forge in the chain's language.

## 1. Start

1. Take the goal from the user's words. A gap in the goal (what the chain must deliver, in which repository, what is out of scope) is asked before anything starts. A choice of path is yours.
2. Prepare the root: `pwf adopt`, or an existing `pwf/chain` root whose children block it. Put markers in its body when wanted: `<!-- pwf:language lang=en|zh|en+zh -->`, `<!-- pwf:attention mode=off -->` (the manager may not hand decisions to the user; you still get the loop's own stops). `pwf status <ref>` must read clean.
3. Start the loop where it keeps running: the machine's service (systemd `pwf-chain@.service` on Linux, `pwf launchd <ref> --write` on macOS), or `pwf run <ref>` for a run you watch. Add `pwf/go` to the root. One loop per chain.
4. Hold the chain as your goal until the root closes (Claude Code: `/goal`). Set the wake-up (§2) before you go idle.

## 2. Wake on a schedule

Set a recurring wake-up that re-enters this skill: a cron job (Claude Code: `/loop` or a scheduled prompt). Every 20 to 30 minutes by default; sooner when something with a known duration is due (company CI takes about 6.5 minutes). Stop it when the root closes.

Each wake-up, read before you act:

- `pwf status <ref>`: the snapshot, the local facts and the actions the next tick would take.
- The run directory (`run/<chain>/`, personal: `profiles/personal/run/<chain>/`): `loop.log` since your last wake-up, `notified.json` for alerts, `sessions.json` and the session logs.
- The forge: `pwf/attention` on the root and its children, the latest plan, each open PR's head, reviews and CI.
- Progress since the last wake-up: merges, new heads, a new plan version. No change across two wake-ups while work is open is a stall: find out why.

Tell the user only what matters: a merge, a stop, a decision you took for them, something only they can give. Stay quiet while the chain moves.

## 3. Clear what stops the chain

Find the cause before acting (pwf-triage §1 applies to you too), then take the smallest response that removes it.

| What you see | Response |
|---|---|
| `pwf/attention`: failure budget used up | Read the failed reviews. The manager keeps missing a real cause: `pwf say` it the cause and what to change. The approach is right and needs more tries: `pwf grant <ref> <id> N`. |
| `pwf/attention`: credentials, an account, hardware, a person | Provide what you can on this machine (a login, disk, a runner). Ask the user only for what only they can give. Never paste a secret onto the forge. Remove the label once it is resolved. |
| A review blocked by the environment | Restore the toolchain, runner, login or disk; the next review runs on its own. |
| CI pending past its limit after the loop's refire | Check the runner; fix it or rerun the job. |
| A stall with nothing running | The loop is dead (its service failed, `run/<chain>/lock` not held): restart it. A session is recorded but its process is gone: restart the loop; it reaps and resumes. |
| A deadlock in the plan: PRs waiting on each other through `after`, a `hold` that never releases, an outside blocker that will not close | `pwf say` the manager what is circular and what to change; it re-plans. |
| A manager or worker failing again and again | Read its session log. A CLI at its usage limit or logged out: change the role's first choice in `roles` (the status panel's Roles box) or wait for the reset, then restart the loop. |
| main is red | The manager plans the fix (`main-red`); check that it does and that nothing else merges meanwhile. |

Steer through pworkflow, never around it: plan changes come from the manager (`pwf say`), the chain's code from workers, reviews from the reviewer, merges from the loop. Do not push to a chain's branches, publish a review conclusion or merge a chain PR yourself. Never close a PR; only a person does.

## 4. Fix pworkflow

When the cause is pworkflow itself (a wrong decision, a crash, a prompt that misleads, a missing guard):

1. Reproduce it with a test that fails first.
2. Fix it on a branch from pworkflow's GitHub main. Never commit on a machine's checkout: pworkflow has one line, and every change reaches main through a PR.
3. Run the whole suite on Python 3.9 and the newest Python. Open the PR: what failed, in which chain, why the fix holds.
4. Merge it with a merge commit (`gh pr merge --merge`) when the user allowed that for this run; otherwise ask. Then, on each machine that runs chains: `git pull --ff-only` and restart its chain services. Running sessions survive a restart.
5. Note the lesson in the chain's lessons (`pwf --chain <ref> memory-add --text ...`) when the next manager should know it.

## 5. Close

When the root closes, stop the wake-up. Check that every child is closed and every plan PR merged or explained. Then give the user a short account: what merged, what you decided on their behalf, which pworkflow fixes went in, what is still open.
