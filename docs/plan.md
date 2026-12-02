# pworkflow v2 build plan

Source: [design.md](design.md) (decisions of 2026-11-24). This plan turns it into code; where it changes a design
detail the change is listed under "Implementation decisions" and design.md is updated to match.

## Scope of this build

- Everything phase 1 needs to run one chain unattended: `pwf run <Owner/Repo#root>`.
- Verification: unit tests with fakes (no network, no AI), plus read-only checks against the real Gitea
  (`pwf doctor`, `pwf status`). A live run that writes to company Gitea or spends AI sessions is **not** part of this
  build; it starts on the user's word.
- Not built: `pwf supervise`; several chains run as several LaunchAgents (`pwf launchd`) instead.

## Implementation decisions

| # | Decision | Why |
|---|---|---|
| D1 | Spec skills are read from a detached worktree of pworkflow's own Spec clone at the chosen sha (`work/spec/<sha>`); prompts name the `SKILL.md` paths. Nothing is installed into company worktrees. | The installer writes `.claude/`, `.agents/`, `.spec-skills/` into the target project, which would pollute PR diffs. Path-in-prompt works for every CLI. |
| D2 | The loop, not the worker, pushes the branch and opens the PR. The worker commits and writes `pr.md` (first line title, rest body). | Success is judged from Git; workers need no Gitea access; push/open is idempotent on restart. |
| D3 | The reviewer writes `report.json` (Spec four-field schema) and `conditions.json` (non-blocking follow-ups). The loop validates with Spec `review.py conclude` and opens one Issue per condition. | The development schema forbids extra fields; deterministic Issue creation with a dedupe marker cannot double-open. |
| D4 | No stacked PRs in phase 1: a PR starts once every PR in its `after` list has merged. | Removes retarget handling (situation 45) from the pilot. |
| D5 | Children of a chain are the root's native dependencies ("root is blocked by every child"). | One API call lists the chain; new Issues join by adding the dependency. |
| D6 | Repair and review rounds are counted from markers per plan `attempt`. A triage is answered by the manager bumping `attempt`, removing the PR or raising attention. | Counts stay on Gitea; no local counter decides anything. |
| D8 | A plan PR with `main_fix: true` (forward fix or revert) may merge while main is red; no `main-red` event fires while one is in flight. | Otherwise the fix for a red main could never merge, and the manager would be re-woken until its retry budget ran out. |
| D7 | The manager's Gitea writes go through `python3 -m pwf …` subcommands (`api`, `plan-put`, `ack`, `child-new`, `child-add`, `attention`, `memory-add`, `memory-merge`, `retro-done`). | One client, CLI-independent, `plan-put` stamps the basis fingerprint. |
| D10 | Profiles (2026-11-29): `company` = Gitea (unchanged flow), `personal` = GitHub. One `Ctx` per profile; `profiles.effective` builds personal from `profiles.personal` plus shared keys only; state under the profile's directory; chain binding in `run/<chain>/profile.json`; `PWF_PROFILE` for managers, `--profile` in plists. | Isolation by construction: a profile's forge, token, Git env and paths come from one place. |
| D13 | A Spec kept in the repository on personal (2026-11-29): `spec_dir` (profile-wide or per repository, no `spec_repo`) = that directory of the chain's root repository; Spec SHA = its main at the claim; `work.spec_snapshot` copies the directory and the root's AGENTS.md, CLAUDE.md and README.md from Git's objects; the reviewer judges a PR's own `spec/` edits against the claimed copy. `memory_repo` required then. Company refuses `spec_dir` and never reads it. | Most personal projects keep `spec/` beside the code; a worktree per claimed SHA would check out the whole code each time, and `git archive` would honour `export-ignore`. |
| D12 | One Spec per project on personal (2026-11-29): `repos[<repo>].spec_repo` / `spec_branch`; a chain uses its root repository's Spec, resolved in `make_ctx` (`profiles.for_chain`) and recorded in its binding, which wins over a later config change. Memory stays per profile; company refuses the keys. | A personal Spec is a project's own docs, not a process shared by every repository; the recorded SHAs must stay commits of the repository the chain reads. |
| D11 | Intake at start (2026-11-29): no bulk take-over; `start_impl` carries `claim`, the loop claims under a lock with a Spec SHA; `pwf/pause` freezes claims only; per-claim Spec replaces the drain. Passing personal decisions apply to the plan attempt under its claimed Spec, with mandatory local CI on each merge candidate, CI and auto-merge per repository (`require_ci`, `auto_merge`), GitHub's `mergeable_state` and required approvals gate the merge. | Same rule on both platforms; merge safety does not depend on the AI's report alone (verify.json, fresh head check, `sha` on the merge call). |
| D9 | Multi-chain parallel (Mode ① cross-repo, Mode ② same-repo): per-repo re-entrant `fcntl.flock` (`work/clones/.<Repo>.lock`), chain-namespaced worktrees (`work/wt/<Repo>/chain-<root>/<branch>`) with legacy flat reuse and branch-holder guards, and live-peer `run/<chain>/inflight.json` gated by `is_chain_locked` (`LocalFacts.peer_files` / `peer_branches`, `peer_chains` in `snapshot.json`); separate `pwf web <chain> --port` per chain. | Safe concurrent clones/Spec trees and same-repo chains with zero extra Gitea calls and kernel-guaranteed crash cleanup. |

## Gitea conventions

- Marker: `<!-- pwf:KIND k=v k=v -->` on its own line in a comment (values without spaces).
  | Kind | Where | Fields | Meaning |
  |---|---|---|---|
  | `plan` | root comment, followed by a ```json block | `v` | The plan; the newest wins. |
  | `taken` | child comment | `root` `spec` `profile` | Claimed (「由 pwf 接单」) with the Spec SHA read then; the operator's first one owns the Issue. Older ones carry `root` only. |
  | `review` | PR comment (the conclusion is also posted on each delivered Issue) | `pr` `sha` `verdict` `attempt` `spec` | PASS, CONDITIONAL or FAIL, made on `sha` under Spec `spec`. |
  | `repair` | PR comment | `pr` `kind` (`review`/`ci`/`conflict`) `sha` `attempt` | A repair session started. |
  | `rerun` | PR comment | `pr` `sha` `run` `jobs` `attempt` | Infra/runner CI failure auto-rerun (does not consume `repair` count). |
  | `refire` | PR comment | `sha` | CI re-fired once by close/reopen. |
  | `retro` | PR comment | `pr` | Retrospective done. |
  | `ack` | root comment | `id` | Operator comment `id` handled. |
  | `condition` | Issue body | `pr` `n` | Opened from review condition n of PR pr. |
  | `operator` | comment written by `pwf say` | — | User insertion. |
- Plan JSON: `{"v":1,"parallel":3,"basis":"<fingerprint>","prs":[{"id":"P1","repo":"O/R","issues":[1124],
  "branch":"feat/ah02-…","title":"…","after":[],"group":"","files":["src/…"],"cli":"","model":"","attempt":1,
  "notes":"brief"}]}`.
- Fingerprint: SHA-256 over the root's title and body and, per child, number, state, labels (minus
  `pwf/attention`) and the hash of title and body.
- Operator comments: comments by the configured operator login whose body starts with `/pwf`; handled once an `ack`
  marker names them.

## Layout

```
pworkflow/
  pwf/__init__.py  __main__.py  cli.py        entry points (me)
  pwf/model.py  markers.py                    contracts (me, first)
  pwf/forge.py  chain.py                      Gitea client, snapshot reader (agent A)
  pwf/state.py                                pure decision function (agent B)
  pwf/sessions.py  work.py                    CLI sessions, Git clones/worktrees, Spec trees (agent C)
  pwf/reviewflow.py  prompts.py               Spec review bridge, prompt texts (agent D)
  pwf/act.py  notify.py  memory.py  ops.py  loop.py   privileged exit, notifications, memory, manager commands, tick (me)
  skills/pwf-plan|pwf-retro|pwf-triage/SKILL.md, skills/NOTICE   placeholders (agent D)
  tests/test_*.py                              unittest, stdlib only
  config.example.json  README.md
  work/  run/                                  clones/worktrees, per-chain run state (ignored)
```

## Interfaces (binding for every module)

- `model.py`: `Comment`, `Issue`, `PullRequest`, `PlanPR`, `Plan` (`from_json`, `to_json`, `validate`), `Snapshot`,
  `Session`, `LocalFacts`, `Policy`, `Action`, `ACTION_KINDS`.
- `markers.py`: `fmt(kind, **fields) -> str`, `parse(text) -> list[(kind, dict)]`, `find(comments, kind, **match)`.
- `forge.py`: `Forge(base_url, token, transport=None)` with `request`, `get_all` and the helpers listed in the module
  docstring; `ForgeError`.
- `chain.py`: `parse_ref`, `fingerprint(root, children)`, `latest_plan(comments)`, `read_snapshot(forge, root_ref,
  operator, now) -> Snapshot`.
- `state.py`: `decide(snap, running, local, policy) -> list[Action]` — pure, no I/O.
- `sessions.py`: `Sessions(rundir, clis, roles, clock)` with `running`, `spawn`, `poll`, `stop`, `stop_all`,
  `failures`, `held`; `chain_lock(rundir)`, `is_chain_locked(rundir)`.
- `work.py`: `Work(root, git_base_url, namespace="")` with `clone`, `fetch`, `worktree`, `head`, `ahead`, `unpushed`,
  `changed_files`, `push`, `is_ancestor`, `remove_worktree`, `spec_main`, `spec_tree`.
- `reviewflow.py`: `build_request`, `prepare`, `conclude`, `markdown`, `verdict`, `load_conditions`; `ReviewInvalid`.
- `prompts.py`: `implementer(ctx)`, `repair(ctx, kind, details)`, `reviewer(ctx, instructions, report_path,
  conditions_path)`, `manager(ctx, events)`.

## Decision rules (`state.decide`)

Order per tick; the first matching rule per plan PR wins.

1. Root closed or `pwf/go` missing → `stop_all`, nothing else.
2. Manager events (only when no manager session runs): no plan → `start`; basis ≠ fingerprint → `issues-changed`;
   a merged plan PR without `retro` → `retro:<id>`; an unacked operator comment → `insertion:<comment id>`; a PR over
   its limits at its current attempt → `triage:<id>`; a worker question file → `question:<id>`; main red after our
   merge → `main-red`. Events that already failed twice in a manager session → `attention` + `notify` instead.
3. Without a plan, stop here. With `pwf/pause` on the root, no new sessions (merges continue).
4. Per plan PR, in plan order:
   - every Issue closed or `pwf/skip`, or the PR merged → done; merged PRs close their Issues once every plan PR
     naming that Issue has merged (`close_issues`).
   - an Issue of the PR carries `pwf/attention` → wait.
   - a session runs for it → busy.
   - no PR, local commits ahead → `push_open_pr`.
   - no PR, all `after` merged, group free, predicted files disjoint from in-flight PRs, worker slots free
     (`plan.parallel`) → `start_impl`.
   - PR closed unmerged, or a foreign push on its branch → `handback` + `notify`.
   - PR open, no review marker at the current attempt → `review`.
   - latest review FAIL on the current head → `repair(review)` while FAIL count ≤ 2, else triage event.
   - latest review FAIL on an older head → `review`.
   - PASS/CONDITIONAL: not mergeable → `repair(conflict)`; CI failure → `repair(ci)` (each ≤ 2, else triage); CI
     pending beyond `ci_stuck_minutes` → `refire_ci` once, then `notify`; CI success, mergeable, main green →
     `merge`; main red → `notify` (hold).

## Work breakdown

| Step | Owner | Output |
|---|---|---|
| 1 | main session | `model.py`, `markers.py`, `config.example.json`, package skeleton, `.gitignore`, this plan |
| 2a | agent A (Sonnet 5.5, xhigh) | `forge.py`, `chain.py`, `tests/test_forge.py`, `tests/test_chain.py` |
| 2b | agent B (Sonnet 5.5, xhigh) | `state.py`, `tests/test_state.py` |
| 2c | agent C (Sonnet 5.5, xhigh) | `sessions.py`, `work.py`, `tests/test_sessions.py`, `tests/test_work.py` |
| 2d | agent D (Sonnet 5.5, xhigh) | `reviewflow.py`, `prompts.py`, skill placeholders + NOTICE, `tests/test_reviewflow.py`, `tests/test_prompts.py` |
| 3 | main session | `act.py`, `notify.py`, `memory.py`, `ops.py`, `loop.py`, `cli.py`, `README.md`, `tests/test_loop.py` (fake forge, fake CLIs end to end) |
| 4 | main session | full test run; single-lens review (ECC `python-reviewer`), findings verified and fixed |
| 5 | main session | `pwf doctor` and `pwf status` read-only against real Gitea; design.md synced; report |

Agents own disjoint files, write tests first (ECC `tdd-workflow`), use only the standard library and never touch Gitea
or the network.

## Done when

- `python3 -m unittest discover -s tests` passes.
- `pwf doctor` reports Gitea, token user, Spec clone, `gitea.py` and CLIs correctly (no Feishu/`lead_dm.py` dependency); `pwf status` on a
  real Issue prints a snapshot and the decided actions without writing anything.
- The end-to-end loop test drives a fake chain from `start` to `merge` and `close_issues` with fake CLIs.

## Status (2026-11-24)

Built: every module above; four Sonnet 5.5 agents wrote forge/chain, state, sessions/work and reviewflow/prompts in
parallel, the main session wrote the contracts, act/notify/memory/ops/loop/cli and the end-to-end tests.

| Check | Result |
|---|---|
| Unit and end-to-end tests | 307 tests, `python3 -m unittest discover -s tests -t .`, pass on Python 3.15 and 3.9.6 |
| End to end | fake Gitea + local bare remotes + fake CLIs + the real pinned Spec `review.py`: two-PR chain from `start` to the root closed; conditional pass opens one Issue per condition; shadow mode reviews once and records once; a worker exiting 0 without progress is counted and triaged |
| Real Gitea, read-only | `pwf doctor` all ✓ (Gitea 1.27.3, token user, paths, claude and codex on PATH); `pwf status` on CalcStudio-Client #1124 reads the Issue and decides nothing (no `pwf/go`) |
| Real CLIs | `pwf doctor --live`: claude Opus 5.5 high, claude Sonnet 5.5 high, codex gpt-6.2-sol high each ran detached through `sessions.py`, prompt on stdin, exit 0 |
| Roles on `agy` (user 2026-11-25) | every role on `agy` `gemini-4-neon-high`, effort high; `agy -p` takes the prompt only as an argument, so its template uses the `{prompt}` token, which the session shell fills from the prompt file; `pwf doctor --live` exit 0; 309 tests pass on 3.15 and 3.9.6 |
| Live run (user 2026-11-25) | AH chain Client #1475 out of shadow; first live merges P1 #1496 and P7 #1491 through `bot-review --merge`. P7 was refused once: the workspace `gitea.py` rejects a body whose `#n` Gitea would not link (`AI#72`, `#1462）`); `markers.gitea_refs` now spaces such references or defuses them as `＃n` in review comments and merge bodies, and a refused merge is logged in `run.log` |
| CI repair briefs (user 2026-11-25) | a `ci` repair brief carries an excerpt of each failing job's log (`forge.job_log`, `loop.ci_excerpt`: `not ok`/`##[error]`/`npm ERR!`/traceback blocks plus the last 25 lines, ≤ 12 000 chars); on P2's 1.4 MB log it is 3.5 KB and names the failing test |
| Red main (2026-11-25) | P29 #1502 turned main red (`beforePack` now requires a built knowledge pack; `prepareCalcStudioArtifacts.test.mjs` had none) and every open PR's CI with it, so CI repairs chased main's failure. `state.decide` now holds `ci` repairs while main is red, except for a `main_fix` PR; the manager marked P30 #1522 (already fixed the test, CI green) as `main_fix` and it merged |
| Recurring `issues-changed` (2026-11-26) | manager runs were counted per event name and forgotten only in a tick with no manager running; with back-to-back retros two successful re-plans added up to "keeps failing" and the loop stopped waking the manager for Issue changes (Client #1552 sat unplanned). Runs of `issues-changed` now count per chain fingerprint (`Loop.run_key`), older states are dropped |
| Phase 4 resilience (2026-11-26) | (1) Infra/runner CI failures (`is_infra_ci_failure`: Docker daemon/subnet errors, step-0 all-cancelled/skipped, abrupt mid-run truncation with no failed step conclusion or code-failure markers) auto-rerun via `forge.run_jobs` / `forge.rerun_run` up to `Policy.max_infra_reruns` (default 2) with cooldown (`infra_rerun_cooldown_seconds=300`), `ForgeError` fallback/backoff, and a `<!-- pwf:rerun -->` marker carrying `jobs` instead of spawning AI repair; (2) `Snapshot.main_sha` + per-SHA `main-red@<sha>` manager-run keys auto-cleared when `main` moves or turns green, plus `Loop.maybe_rerun_main_infra` (atomic `main-reruns.json` with `sha`/`count`/`at`/`jobs`) refreshing `snap` to unblock green PRs; (3) same-tick `close_issues` runs before `manager` + refreshes `snap`, `start_manager` exports `PWF_SNAPSHOT_BASIS`, and `plan-put` (`--basis`) stamps it to prevent missed condition Issues opened mid-manager run (#1564); (4) ENOSPC-safe `Loop.log()`, `Policy.min_free_gb` (default 5 GB) low-disk guard suppressing `start_impl` with per-episode `low-disk:<ts>` DM resetting on recovery while merges/cleanups continue, `Work.dirty` (`--untracked-files=no`) holding unpushed open-PR pushes on tracked edits/conflicts while ignoring untracked artifacts, and optional `Policy.max_merges_per_tick` (default 0) skipping `LocalFacts.merge_held` PRs |
| Multi-chain parallel (2026-11-26) | Mode ① (cross-repo) and Mode ② (same-repo) parallel instances: per-repo thread-safe re-entrant `fcntl.flock` (`work/clones/.<Repo>.lock`) across `clone`/`fetch`/`worktree`/`remove_worktree`/`spec_main`/`spec_tree`/`push`, chain-namespaced worktrees (`work/wt/<Repo>/chain-<root>/<branch>`) with legacy flat reuse and branch-holder collision guards, live-peer `run/<chain>/inflight.json` gated by `is_chain_locked` (`LocalFacts.peer_files` / `peer_branches` deferring overlapping `start_impl`, `peer_chains` in `snapshot.json` / `pwf snapshot`, zero writes in `preview()`/`pwf web`), and separate `pwf web --port`; 396 tests pass on Python 3.15 and 3.9.6 |
| Drop Feishu / `lead_dm.py` (2026-11-26) | Completely removed Feishu / `lead_dm.py` / `lark-cli` dependency from `pwf/notify.py`, `pwf/ops.py` (`doctor()`), `pwf/cli.py`, `pwf/model.py`, `pwf/prompts.py`, `config.example.json`, `config.json`, and tests; `Notifier` records deduplicated local alert entries (`notified.json` + stdout) only |
| Independent review | ECC `python-reviewer` (single lens), 16 findings; fixed 1–10, 12, 13, 16; kept 11 (duplicate Issue comment if the PR marker post fails after them), 14 (orphan window between spawn and table write), 15 (one session-failure budget per role and attempt) |
| Profiles + intake (2026-11-29) | `profiles.py`, `github.py`, `intake.py`, `verify.py`; company flow unchanged (fingerprints of the live chains #1475, #1709, #1739 match the code before the change); new isolated tests: both-platform intake (dependencies, slots, pause, Spec SHA kept on resume, once-only across chains and under concurrent claims), same-name repositories under both profiles and two owners, a running chain keeping its profile after the panel switches the active one, a personal chain without CI merged with squash on the reviewed head, the original per-head review behavior (superseded by D11), an approval rule holding the merge; GitHub REST API 2026-03-10 (no `merge_commit_sha`: main red after our merge is found through `commits/{main head}/pulls`); 476 tests pass on Python 3.15 and 3.9.6; `pwf status` on the five live company chains decides exactly as the code before the change. Independent review (ECC `python-reviewer`): no high findings; fixed: a merge GitHub is still computing waits instead of backing off, the allow-list is checked again at the exit, `pwf api` refuses merge/approve/push writes on GitHub and workers do not inherit a `token_env` token, `launchd` refuses a `token_env`-only profile, skipped blockers count as met and held PRs notify (blocker outside the chain, Issue owned by another chain), closed children keep their real labels in the fingerprint, a Spec fetch failure no longer stops the tick, `conclude_local` checks the request against the review and the commands against the config, repository rules are type-checked, every status and check run is read, agent text posted on GitHub never `@`-mentions; the original head binding was superseded by D11 |
| One Spec per project (2026-11-29) | D12: `profiles.spec_of` / `for_chain`, the binding records the chain's Spec, `pwf doctor` and `pwf profile` list each repository's Spec; tests: the Spec follows the root's repository, Spec keys validated and personal only, a started chain keeps its Spec after the config changes, an older binding gets its Spec once, doctor checks each Spec, and end to end a repository with its own Spec is claimed, reviewed (request `SPEC_REPO`, marker `spec`) and bound under it without fetching the profile's Spec; 482 tests pass on Python 3.15 and 3.9.6 |
| Spec kept in the repository (2026-11-29) | D13: `spec_dir`, `work.spec_snapshot`, `reviewflow.dir_guidance`, the reviewer's rule for a PR's own `spec/` edits, `pwf doctor` checks each repository's directory; tests: the Spec follows `spec_dir` profile-wide and per repository (with a Spec repository, a branch alone), directory and `memory_repo` validation, company untouched (its config, binding and Spec worktree; `spec_dir` refused), a started chain keeps its directory, doctor; the copy holds only the directory and the root files (no code, no symlink, `export-ignore` ignored), one per commit; end to end a chain with `spec/` in the repository whose first PR edits `spec/` is reviewed against the copy it was claimed under while the second PR is claimed and reviewed under the merged rules, and the profile's Spec repository is never fetched. Company prompts are byte for byte those before the change and `pwf status` on the live company chains matches the code before it; 493 tests pass on Python 3.15 and 3.9.6 |
| Doctor reads CI (2026-11-29) | Personal only: `pwf doctor` reads the combined status of main of the chain's repository, or of each repository in `repos` (every tick reads it, `ci` or not, so a token without Commit statuses or Checks read would fail the first tick); a GitHub 403/404 error starts with the permission from `X-Accepted-GitHub-Permissions`. Company's doctor is unchanged. Onboarding checklist and worked example in `personal-onboarding.md` |
| Roles in the panel, MCP-free workers (2026-11-29) | The status panel's Roles box sets each role's CLI, model and effort (`POST /api/roles`, `ops.set_role`: atomic rewrite of `config.json`, fallbacks kept). Roles are read when `pwf run` starts (user's call: restart to apply); the loop records them in `run/<chain>/roles.json` and the panel shows a saved change as waiting for a restart. A restart was checked to leave running sessions alive and collected by the new loop. codex runs with `--ignore-user-config`, claude with `--strict-mcp-config` (measured: codex 4 extra processes and 8.6k → 3.9k prompt tokens; claude 12 MCP servers / 299 tools → 0); `agy -p` starts none; `pwf doctor` flags a template without its flag. Panel: `loading` until the forge part arrives, the topology refits when its shape or area changes until the user zooms or pans, no favicon 404. GitHub requests reuse one connection per thread (`github._KeepAlive`; GET-only resend, urllib when a proxy is set): the panel's first load of a closed 5-PR chain fell from 78 s to 17.5 s. Company status output byte-identical on 4 chains |

Found by the real-Gitea check: Gitea ignores a `labels=` filter naming a label the repository lacks and returns every
Issue; `search_issues` now filters client-side too (otherwise the memory step would have reopened Spec #31).

Skills: `pwf-plan`, `pwf-retro` and `pwf-triage` have content (48–57 lines each), adapted from Noodle `schedule`,
`plan`, `reflect`, `meditate`, `oops`, `debugging` and pstack `architect`, `reflect`, `correct`, `figure-it-out` and
principles; `skills/NOTICE` keeps both MIT texts. pstack 0.15.48 has no `multi-phase-plan`, `autopilot-full` or `babysit`.

Next, on the user's word: `pwf adopt` the AH chain, `pwf run --shadow`, then a live run.
