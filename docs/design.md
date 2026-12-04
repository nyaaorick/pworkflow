# pworkflow v2 design

Status: decisions from the design discussion with the user on 2026-11-24; phase 1 is built per [plan.md](plan.md),
whose implementation decisions D1–D7 are folded in below.
v1 is archived at [`../archive/2026-11-24-pworkflow-v1/`](../archive/2026-11-24-pworkflow-v1/README.md); reference
upstreams are in [`../upstream/`](../upstream/README.md).

## 1. Goal

- **Need.** Plans and their Issue chains are written elsewhere and published on Gitea. pworkflow then delivers them
  unattended into the company repositories: planning the PRs, implementing, reviewing, merging and closing.
- **Motive.** Coordinating the work by hand (a main session plus sub-agents, as for the Ester P3/P4/P7 lanes) costs the
  user's attention; v1 was too heavy to keep changing.
- **Done when.** A real chain of at least three dependent Issues goes from published to every PR merged and every Issue
  closed, with the user only answering questions the system raises. Each PR carries a Spec review decision and green
  CI and is merged by the bot. Each merged PR leaves its lessons in shared memory.
- **Phases.** Phase 1 runs independently in `Developer/pworkflow` and follows the latest company Spec. Phase 2 moves
  it into Spec and fuses it with the Spec skills.

## 2. Principles

Every choice below is checked against these four.

| Principle | Meaning |
|---|---|
| Minimal | As little code as possible. Use what exists first: Spec skills, `gitea.py`, Gitea features. |
| Stable and robust | Every step can repeat without harm; privileged writes have one exit; retries are bounded; unsure → stop, never guess. |
| Reliable | All state is on Gitea; a restart loses nothing; no hidden state. |
| Zero-touch | Once started, nobody needs to watch it. Failures recover or fall back to a safe state; only real decisions reach the user. |

## 3. Not doing

- A per-tick AI scheduler (v1 spent 52–79 % of a line's cost on one that re-decided settled facts).
- A local merge queue: Gitea PRs, CI and branch protection are the merge gate.
- A sandbox or tool guard: agents run natively on the host.
- Budgets, cost caps or cost accounting.
- Handling other people's comments on PRs or Issues (the workspace brief covers the lead's comments).
- A disclosure note in PR bodies.
- Spec version pinning machinery, an evidence system of its own, or a UI (Gitea is the board).
- In phase 1: cross-repository chains and contract changes (they wait on the lead's Spec tags), and self-modification
  of pworkflow's own skills.

## 4. Sources of truth

- **Gitea is the only persisted source.** Every decision any agent makes counts only once written back to Gitea
  (Issue body, comment, label, dependency).
- **The user's insertions are the second input.** The manager records each insertion on Gitea first (a comment with a
  hidden `<!-- pwf:operator -->` marker on the chain root or the affected Issue) and then acts on it. The latest insertion
  wins over the plan; two insertions that contradict each other go back to the user.
- **Insertion channels:** a local command (`pwf say …` or a conversation with the manager), and the user's own Gitea
  comments starting with `/pwf`. Every other comment is ignored.
- **Local state** is only the table of running sessions (process, Issue, role), kept to avoid double starts. It is
  never a fact.

## 5. The chain on Gitea

Verified 2026-11-24: Gitea 1.27.3, `enable_issue_dependencies: true` on CalcStudio-Client. Dependencies use Gitea's
native "blocked by"; cross-repository dependencies are not used in phase 1 (§18).

| Item | Form |
|---|---|
| Chain root | A tracking-only parent Issue, title `【Chain ID】…`, label `pwf/chain`. The body covers the goal, scope, acceptance, and constraints. All children block the root. |
| Child | An independently deliverable and testable outcome, title `【Chain ID-NN】…`, goal and observable acceptance, native dependencies on its predecessors. |
| Start / pause | The user adds `pwf/go` / `pwf/pause` to the root. `pwf/pause` pauses intake only: no new claims; claimed work is still implemented, reviewed and merged (user 2026-11-29). |
| Take-over (intake, §19) | A child is claimed when a plan PR delivering it starts: a free worker slot and every open native blocker of the child delivered by the same PR. The loop adds `pwf/managed`, assigns the operator and posts a claim comment with a `taken` marker naming the root, the profile and the Spec SHA read at that moment. An Issue is claimed once (the operator's first `taken` marker owns it). Removing the label hands the Issue back and stops its sessions. |
| Skip | The user adds `pwf/skip` to a child. |
| Memory | One Spec Issue labelled `pwf/memory` holds the lessons (§13). |
| Needs the user | Only work no option avoids: credentials, an account, hardware or a person's action. pworkflow adds `pwf/attention` and records a local alert log entry (`notified.json` + stdout; Feishu / `lead_dm.py` completely dropped 2026-11-26). Choices are never put to the user: the manager takes its most recommended option and records it (user 2026-11-25). Multi-platform verification is ignored for non-host platforms: verify and accept only on the current host platform, never raise `pwf/attention` for other platforms (user 2026-11-26). |

Labels `pwf/chain`, `pwf/go`, `pwf/pause`, `pwf/managed`, `pwf/skip`, `pwf/attention` and `pwf/memory`. No status labels: implementation, review and merge state are read from the PR and CI. The instance creates
missing labels on its first start (§18). The chain's children are the root's native dependencies (plan D5).

## 6. Architecture

```
user insertions ─┐
                 ├─→ manager (AI, event-driven) ──writes──→ Gitea ──reads──→ pwf loop (deterministic) ──→ worker sessions
Gitea events ────┘        ↑                                                       │
                          └──────── failure / merge / question events ←───────────┘
```

| Layer | What it is | Reads | Writes |
|---|---|---|---|
| Manager | One AI session per chain at a time, woken by events; the only writer of the plan | Gitea state and events, user insertions, memory | Gitea: plan, Issue re-cuts, dependencies, labels, comments; control commands to the loop (pause, resume, stop a session) |
| Loop | Deterministic reconciler: each tick reads Gitea, derives each Issue's and PR's state, starts the next step if none runs | Gitea, manager controls | Session starts and stops; privileged writes |
| Workers | Implementer and reviewer sessions on any CLI, using the Spec skills | Issue, comments, plan, memory | Code, commits, ordinary Gitea writes (implementation order on the Issue, opening the PR) |
| Escort | The agent the user talks to (Claude Code, a cmux terminal), outside the loop; it starts the run and wakes on a schedule | The user, `pwf status`, the run log and alerts, the forge | Starting and restarting the loop, root labels and markers, `pwf say`, `pwf grant`, the environment; fixes to pworkflow through PRs |

Privileged writes (publishing the review conclusion, bot approval, merge, closing Issues) happen only in the loop, through
one function. A shadow-mode switch turns that function into "record, do not send" for dry runs against real Gitea.

### The escort (user 2026-12-04)

The escort is the agent the user talks to directly, usually Claude Code or another agent in a cmux terminal, and the
only role that reads the user. It sits outside pworkflow: pworkflow never starts it; it starts pworkflow on the user's
instruction and holds the chain as its goal until the root closes (Claude Code `/goal`). It sets a recurring wake-up (a
cron job; Claude Code `/loop`) and on each one reads `pwf status`, the run log, the alerts and the forge, and clears
what stops the chain: `pwf/attention`, stalls, deadlocks in the plan, a dead loop or session, a broken environment. It
steers through pworkflow, never around it: the manager re-plans on its `pwf say`, workers write the chain's code, the
loop merges, and nobody closes a PR. Acting for the user, it may `pwf grant` and fix the environment. When the cause
is pworkflow itself it fixes pworkflow: a test that fails first, a PR into pworkflow's GitHub main, then each machine
pulls and restarts its chain services. Procedure: `skills/pwf-escort/SKILL.md`.

### Instances

One chain = one independent instance (`pwf run <root>`): its own manager, workers, worktrees and Spec snapshot. A crash
affects one chain only; on restart an instance rebuilds from Gitea. Each instance is its own LaunchAgent
(`pwf launchd <root> --write`), restarted after a crash or reboot and not after a clean exit (root closed); several
chains are several LaunchAgents, and each chain can serve its own status panel on a distinct loopback port
(`pwf web <root> --port <port>`, strictly read-only on `run/` and Git).

Two multi-chain parallel modes are supported (while single-chain cross-repository orchestration stays out of phase 1,
§3):

1. **Mode ① — Cross-repo multi-chain parallel.** Multiple `pwf run` instances run chains on different repositories at
   the same time, safely sharing `work/clones/Spec` and `work/spec/<sha>` through a per-repository cross-process
   exclusive `fcntl.flock` (`work/clones/.<Repo>.lock`, re-entrant and thread-safe within a process).
2. **Mode ② — Same-repo multi-chain parallel.** Multiple `pwf run` instances run independent chains on the same
   repository at the same time:
   - Shared `.git` mutations (`clone`, `fetch`, `worktree`, `remove_worktree`, `spec_main`, `spec_tree`, `push`)
     serialize under `work/clones/.<Repo>.lock`.
   - New PR worktrees are isolated per chain under `work/wt/<Repo>/chain-<root>/<branch>` while reusing any legacy flat
     `work/wt/<Repo>/<branch>` directory already on disk so hot-restarting a live chain never orphans running workers.
     `worktree` refuses a branch already checked out in another worktree, and `remove_worktree` never deletes a local
     branch still checked out elsewhere.
   - Live sibling instances on the same repository avoid blind collisions locally without extra Gitea API calls or
     stale locks: each active loop atomically writes `run/<chain>/inflight.json` (in-flight `branches` and real or
     predicted `files`), and peers include a sibling's `inflight.json` only while its kernel-managed `run/<chain>/lock`
     is actively held (`is_chain_locked`). `state.decide` defers `start_impl` when a candidate's branch or files overlap
     live peers (`LocalFacts.peer_branches` / `peer_files`), and `snapshot.json` / `pwf snapshot` carry `peer_chains`
     so the manager can plan around active sibling chains.

## 7. The manager

The manager plays the tech lead. It is the only AI that makes scheduling decisions, and it runs on events, not ticks.

| Event | Manager's work |
|---|---|
| Chain started | Read the root, children, code and other open PRs. Write the PR plan on the root: which Issues each PR delivers, predicted files or modules, dependencies, conflict groups (PRs that must not run at the same time), suggested CLI and model. Re-cut Issues as needed. Release the first wave of 3–4 PRs; later waves follow automatically when earlier merges succeed. |
| PR merged | Retrospective: what failed, how many rounds, conflicts. Update the remaining plan (comment with `<!-- pwf:replan -->`), write lessons to memory. |
| New or changed Issue in the chain (including Issues a reviewer opened for its conditions) | Re-plan: place the Issue in the plan, add PRs, assign them to workers. |
| Repeated failure, review findings beyond the repair limit, conflict that two repairs did not fix | Triage: re-plan, re-cut, change order, or raise `pwf/attention`. |
| User insertion or answer | Record it on Gitea, then apply it; stop and restart a running session with the new instruction when it cannot wait. |

**Authority.** On `pwf/managed` Issues the manager may redesign everything: split an Issue into several Issues or
several PRs, deliver several Issues in one PR, close, rewrite bodies, narrow acceptance. Every change carries a comment
saying what changed and why. An acceptance condition that cannot be verified moves to its own Issue and the original
is narrowed. New Issues and PRs use English by default. The manager never closes a PR (user 2026-12-02): one dropped
from the plan stays open with a comment saying why and what replaces it, and the user decides. `pwf api` refuses the
writes that would close one (`ops.check_api`); only the loop's CI refire closes a PR, and it reopens it at once.

## 8. Per-PR state machine

All states are derived from Gitea. Markers in PR or Issue comments (for example `<!-- pwf:review sha=… verdict=PASS -->`)
carry the facts Gitea has no field for.

```
blocked → ready → implementing → PR open → reviewing ─pass / conditional pass→ waiting for CI ─green→ merged → retrospective → Issue closed
                                    ↑          │        └ conditional pass: the reviewer opens one Issue per condition → the manager re-plans
                                    ↑          └fail→ repair → company: waiting for CI (no second review, user 2026-12-03); personal: review again
                                    └──── conflict or red CI → repair (no new review, Spec v2.18i) ←─┘
              a choice → the manager takes its recommended option and records it; only a person's action → attention
```

The loop's priority each tick is "finish before starting": merge what is mergeable → repair open PRs → review open
PRs → start new PRs that are ready, outside the conflict groups of running PRs and under the concurrency limit. Conflict
detection uses the plan's predicted files until a branch exists, then its real `git diff --name-only`.

## 9. Conflicts

| Level | Situation | Handling |
|---|---|---|
| Prevention | Planning | Conflict groups, PRs of 800 to 1,200 lines, merge as soon as green. Other people's open PRs on the same files push ours later or around them. |
| Mechanical | Main moved (our merge, another chain, a teammate) | The loop checks each open PR's `mergeable` and CI after main changes. A conflict or red CI starts a repair session on that PR: merge main into the branch (forward only, never force-push), resolve, run the affected checks, push. |
| Semantic or repeated | Two failed repairs, or someone else's change invalidates the PR's approach | Escalate to the manager: re-plan, rebuild on the new design, or attention. |

When our own merge turns main red: the manager opens a forward-fix PR; after two failed fixes it opens a revert PR
through the normal flow. The user is notified, not asked.

## 10. Review and merge

- Spec `review` skill, `development` profile, single lens: `review.py prepare request.json` → reviewer session →
  `review.py conclude request.json report.json`. The request is built from Gitea (Issue, acceptance, `SPEC_SHA`, each
  PR's base and head). The reviewer is a different session from the implementer, preferably another CLI or model.
- The four-field conclusion (versions, acceptance, blockers, evidence) is recorded on the Issue.
- Three outcomes. **Pass**: acceptance `met`, blockers none. **Conditional pass**: acceptance `met`, blockers none, plus
  non-blocking findings; the PR merges on green CI like a pass. The reviewer lists each condition next to its report
  and the loop opens one Issue per condition (plan D3),
  in the chain's language, labelled `pwf/managed` and linked to the chain root, carrying a hidden marker (PR and finding) so a retried
  review never opens it twice. Those new Issues wake the manager, which re-plans and adds PRs. **Fail**: acceptance
  `unmet` or a blocker; the PR goes back for repair. Company (`one_review`, user 2026-12-03): the repaired head is not
  reviewed again, it merges on green CI. Personal: the repaired head is reviewed again.
- PR size (user 2026-12-03, `size.py`): plans aim for 800 to 1,200 changed lines without tests, documentation, lock and
  generated files (`policy.pr_lines_min`, `pr_lines_max`); small Issues of one module share a PR. Estimates (`lines`)
  and real sizes are advice and a record (`run/<chain>/sizes.json`), never a gate. Above `pr_lines_oversize` (2,400) the
  manager judges the PR once before its first review (`oversize:<id>`, `size-ok`); after two unanswered tries it is
  reviewed as it is.
- Review follow-ups are collected: a plan PR with `hold` starts once nothing else is moving, when other work waits for
  it, or when the manager releases it.
- A failed review names its next step (user 2026-12-02): `fix` starts a repair; `redesign` and `environment` wake the
  manager without one. The reviewer writes it to `action.json` beside the report, so report schemas stay as they are;
  a missing or malformed file means `fix`. A second `environment` stop goes to the user.
- Failure budget (`budget.py`): at most `policy.max_failed_reviews` (4; 0 = off) failed heads per PR, counted across
  attempts and across the PRs it `replaces`. `plan-put` stamps the inherited count (`carried`) from the forge and
  refuses to drop a PR with failed reviews that no `replaces` or `retired` names. When it is used up the Issue gets
  `pwf/attention` and the PR stays open; only a person adds to it (`pwf grant`).
- A commit that failed is not reviewed again at a new attempt: it goes straight to repair, unless its Issue's text or
  split changed (`scope` in the review marker) or the environment stopped that review.
- Each PR is reviewed once; later heads keep the decision once the required CI passes (Spec v2.18i). Findings found
  after the decision become new Issues. A change to the Issue's scope needs a new review.
- Merge: CI green on the head and the PR reviewed (a FAIL counts once it is repaired on a newer head) → `gitea.py bot-review <o/r> <n> --sha <head> --merge`
  (shijunyao-bot approves, the PR merges at once). Then verify the merge reached the destination and close the Issue
  after its last PR lands.

## 11. Spec

- The six Spec skills are used as they are (start-task, fix-bug, change-contract, finish-task, review,
  subagent-driven-development). pworkflow writes only what Spec lacks: chain planning, retrospective and memory,
  triage. They are written in Spec's skill format (`SKILL.md`, `scripts/` in Python, `tests/`) so phase 2 can submit them.
- Gaps found in Spec go to Spec as Issues and PRs; pworkflow never edits installed Spec skills.
- **pworkflow's own skills** start as placeholders and get their content last, after the mechanics work. Their content is
  adapted from pstack and Noodle, which are MIT-licensed (Copyright (c) 2026 Lauren Tan); the copied skills keep that
  notice in `skills/NOTICE`.

  | Skill | Woken by | Adapted from |
  |---|---|---|
  | `pwf-plan` | chain start, re-plan | Noodle `schedule` and `plan` (one plan at a time, shared foundations first, independent areas in parallel); pstack `multi-phase-plan`, `architect`, sequence-verifiable-units |
  | `pwf-retro` | PR merged | pstack `reflect` and `correct` (encode a lesson as a test or lint first); Noodle `reflect` and `meditate` (curating memory) |
  | `pwf-triage` | repeated failure, conflict two repairs did not fix, user insertion | pstack `autopilot-full` steps 4–5 (re-verify only what trunk changed; a third rebase goes back to be re-sequenced), `babysit`, `figure-it-out`; Noodle `oops` |
- **Refresh.** Every claim reads the profile's latest Spec (company: Spec main) and records its SHA on the claimed
  Issue; that work (implementation, repairs, reviews) keeps that SHA across restarts and reads the skills from a
  detached worktree of pworkflow's own Spec clone at it; nothing is installed into company worktrees (plan D1). The
  manager, and work claimed before claims recorded a SHA, use the instance's Spec, refreshed while no session runs.
  The 24-hour drain is gone: new claims always take the latest Spec (2026-11-29). The review request's `SPEC_SHA`
  records the version used.
- Every CLI gets the skill file paths in its prompt.
- Spec changes made for pworkflow so far: v2.18i (Spec #478, PR #479: review once per PR, carried to later heads on
  green CI; unverifiable conditions move to their own Issue), v2.18j (Spec #480, PR #481: one PR may deliver and close
  several Issues, one `Closes` each), v2.18k (Spec #482, PR #483: an Issue may be delivered through several PRs or split into
  several Issues). The workspace is pinned to that Spec (39ac8f2).

## 12. Workers and CLIs

- A registry with one entry per CLI: command template, how the prompt is passed, whether sessions resume, how usage is
  read. Each role names a first and a fallback CLI. Success is judged only by the exit code and by what Git and Gitea show.
- Each PR gets its own worktree in clones owned by pworkflow (`Developer/pworkflow/work/<repo>`), never in the user's
  `project/repos`.
- Every session prompt carries the Issue, the plan, the Spec skill paths and the memory.
- The worker commits and writes `pr.md`; the loop pushes the branch and opens the PR (plan D2).
- A worker may dispatch several sub-agents in parallel to speed up its PR (Spec `subagent-driven-development`). Each
  sub-agent writes in its own worktree (Spec 09 §12.6-B); the worker integrates their commits into the PR branch. How
  many to dispatch is the worker's own choice.

## 13. Memory

- Memory is one Gitea Issue in Spec labelled `pwf/memory`; pworkflow opens it on first run if it is missing. Each
  lesson is one comment, append-only, so concurrent instances never collide. A curator step merges duplicates into
  one comment and deletes the merged ones, keeping the set small. Every session gets the memory in its prompt, independent of any CLI's own memory.
- Following pstack's `correct`: a lesson that can become a test or lint becomes an Issue for that; only the rest stays
  as text. Lessons about a company repository become Issues on that repository.
- Phase 1 writes memory only; pworkflow does not change its own skills.

## 14. Failure handling

- A session that times out or stalls is replaced by a fresh session with the same brief; retries back off.
- A CLI that reports its usage limit stops receiving work until its reset (agent-autoloop #356).
- A write whose outcome is unknown is re-read from Gitea before any retry.
- The host stays awake (`caffeinate`) and the Gitea tunnel is checked each tick.
- **Infra/runner CI auto-rerun:** before spawning an AI `ci` repair session, the loop classifies failing job logs and
  step conclusions (`is_infra_ci_failure`: Docker daemon/network startup failures, step-0 all-cancelled/skipped jobs, or
  abrupt mid-run runner truncation with no failed step conclusion or error markers). When all failing jobs are
  infrastructure failures, the loop reruns each failing workflow run via Gitea Actions up to `policy.max_infra_reruns`
  times per `(pr, head_sha, attempt)` (persisted with a `<!-- pwf:rerun pr=... sha=... run=... jobs=... attempt=... -->`
  marker that does not consume `repair` budget, guarded by `policy.infra_rerun_cooldown_seconds` against stale status
  and falling back to AI repair if every `rerun_run` call fails); once exhausted or mixed with a real code failure, it
  falls back to AI repair. The same classifier reruns `main` infra failures (tracked atomically per `main_sha` with
  cooldown and backoff in `main-reruns.json`) and refreshes the snapshot so green PRs unblock immediately.
- **`main-red` per-SHA lifecycle:** manager runs for `main-red` are counted per `main_sha` (`main-red@<sha>`); stale
  entries from earlier SHAs or after `main` turns green are pruned automatically.
- **Snapshot-basis race protection:** the manager receives `PWF_SNAPSHOT_BASIS=<fingerprint>` in its environment (after
  any same-tick `close_issues` actions complete and refresh the snapshot), and `plan-put` stamps `basis` from `--basis`,
  `PWF_SNAPSHOT_BASIS`, or the live fingerprint so concurrent Issue additions (e.g., review condition Issues opened
  while the manager runs) trigger `issues-changed` on the next tick.
- **Host safety guards and merge pacing:** `Loop.log()` catches `OSError` (e.g., `ENOSPC`) instead of crashing
  `run_forever()`; when free space on `rundir` drops below `policy.min_free_gb` (default 5 GB), `start_impl` is
  suppressed and a per-episode `low-disk:<ts>` notification is sent (resetting after recovery) while merges and worktree
  cleanups continue; open-PR worktrees with tracked uncommitted edits, staged changes, or merge conflicts
  (`git status --porcelain --untracked-files=no`) never auto-push unpushed commits until clean (ignoring untracked build
  artifacts); optional `policy.max_merges_per_tick` (default `0`, unlimited) caps merges per tick while skipping PRs in
  `merge_backoff` (`LocalFacts.merge_held`) so backed-off PRs never starve ready ones.

## 15. Implementation

- Python 3.9+ standard library, matching Spec's tooling, so phase 2 can move the code into Spec unchanged. One CLI,
  `pwf`.
- **Gitea access.** pworkflow carries its own small standard-library Gitea client for ordinary writes (Issues, PRs,
  comments, labels, dependencies). It does not use the workspace's `gitea.py` gates or worktree lookup. Merging alone
  goes through `gitea.py bot-review <o/r> <n> --sha <head> --merge`, which holds the bot-approval checks. The
  workspace grants this exception to its `gitea.py`-only rule (user 2026-11-24). Phase 2 brings the client into Spec.
- Phase 1 runs on this Mac. The code is a new Git repository at `Developer/pworkflow` with `archive/` and `upstream/`
  ignored; whether it is also pushed to the user's GitHub is decided when building.
- Every role (manager, implementer, reviewer) runs on the `agy` CLI with Gemini 4 Neon at high effort, set in
  configuration (user 2026-11-25). The review stays independent because the reviewer is a separate session that never
  sees the implementer's conversation.

## 16. Pilot: the Agent Hub chain

CalcStudio-Client #1124–#1138 (AH02–AH16) are open, unassigned and unlabelled; AH01 (#1123) is closed. The batch has no
root Issue and its dependencies are only in body text. The manager creates the root, converts the
dependencies to native ones and takes over the Issues. The leftover v1 worktree
`project/repos/CalcStudio-Client-pworkflow-ah-wt` (branch `feat/1123-agent-hub-operations`, clean) awaits cleanup.

## 17. Situations

✓ decided in this design or by the user (the eight open cases accepted as proposed, 2026-11-24) · ◐ default, stands unless the user objects. "Notify" means one
deduplicated local alert log entry (`notified.json` + stdout; Feishu / `lead_dm.py` completely dropped 2026-11-26), once per situation.

### Inputs from the user and Gitea

| # | Situation | Handling | |
|---|---|---|---|
| 1 | A chain root gets `pwf/go` | The instance starts and the manager plans (§7) | ✓ |
| 2 | `pwf/pause` on the root | Intake paused: no new claims; claimed work goes on (implementation, review, repair, merge, the manager); new claims resume when the label goes (user 2026-11-29) | ✓ |
| 3 | `pwf/go` removed or the root closed | Stop starting work and stop running sessions; open PRs and branches stay as they are | ✓ |
| 4 | A user insertion (`pwf say`, the user's own `/pwf` comment) | Recorded on Gitea, then applied; may interrupt a session (§4, §7) | ✓ |
| 5 | Two insertions contradict each other | Ask the user (§4) | ✓ |
| 6 | The user edits an Issue's body or acceptance directly | Issue-changed event; the manager re-plans (§7) | ✓ |
| 7 | Someone closes a managed Issue | Its sessions stop, its open PRs are left; dependents are re-planned | ◐ |
| 8 | A closed managed Issue is reopened | Treated as a new Issue in the chain | ◐ |
| 9 | `pwf/managed` removed | Handed back: its sessions stop and pworkflow touches it no more (§5) | ✓ |
| 10 | `pwf/skip` on a child | Not started; dependents re-planned | ✓ |
| 11 | Someone else comments | Ignored (§3) | ✓ |
| 12 | Someone else pushes to a pworkflow branch | Stop work on that PR, hand it back (remove `pwf/managed`), notify | ✓ |
| 13 | A human review blocks the merge (request changes, a required approval missing) | The merge stays pending, notify; other work continues | ✓ |
| 14 | A chain Issue depends on an Issue outside the chain | Wait for it to close; notify once if the whole chain is blocked | ◐ |
| 15 | Every child is closed | Close the root; the instance goes idle and exits | ◐ |

### Planning

| # | Situation | Handling | |
|---|---|---|---|
| 16 | An Issue is too big | Split into several PRs or several Issues (§7) | ✓ |
| 17 | Several Issues belong in one PR | One PR, one `Closes` each (§7) | ✓ |
| 18 | An Issue is already done on main | Verify on main, comment the evidence, close | ◐ |
| 19 | Duplicate Issues | Close the duplicate with a link | ◐ |
| 20 | An Issue is unclear | The manager decides and rewrites it, goal questions included: it takes its most recommended option and records the decision on the Issue (user 2026-11-25) | ✓ |
| 21 | Acceptance cannot be verified | The condition moves to its own Issue (§7) | ✓ |
| 22 | Part of an Issue needs credentials, an external account, hardware or a person's action | That part becomes its own Issue with `pwf/attention`; the rest proceeds | ✓ |
| 23 | An Issue needs a cross-repository contract change or a Spec tag | Phase 1: the manager takes the best option inside the repository; `pwf/attention` only when none exists | ✓ |
| 24 | A teammate has an open PR on the same Issue or files | Plan around it; never take over someone else's PR | ◐ |
| 25 | A dependency cycle or an inconsistent plan | The manager re-cuts | ✓ |

### Implementation

| # | Situation | Handling | |
|---|---|---|---|
| 26 | The worker delivers | Push and open the PR in the chain's language with the target's template | ✓ |
| 27 | The worker exits with an error or without commits | A fresh session with the same brief; after two, triage | ◐ |
| 28 | The worker hangs past the timeout | Stopped and replaced; after two, triage (§14) | ✓ |
| 29 | The worker dies with uncommitted work | The next session resumes from the worktree as it was left | ◐ |
| 30 | The worker raises a question | The manager decides it, a goal-level question too, and records the decision | ✓ |
| 31 | The worker changes things outside the plan | The review fails it | ◐ |
| 32 | A CLI hits its usage limit, its login expires or its model API is down | That CLI is held until it recovers; the role's fallback CLI takes over (§12, §14) | ✓ |
| 33 | The environment fails: dependency install, toolchain, full disk, port in use | One retry, then triage; machine-level faults notify | ◐ |
| 34 | A worker's sub-agents collide | Each has its own worktree; the worker integrates (§12) | ✓ |
| 35 | A PR exceeds the size advisory | Advisory only | ✓ |

### Review

| # | Situation | Handling | |
|---|---|---|---|
| 36 | Pass, conditional pass or fail | §10 | ✓ |
| 37 | The reviewer dies or its report fails `conclude` | A fresh reviewer session; after two, triage | ◐ |
| 38 | A failed review whose repair sessions fail twice | Triage (§8) | ✓ |
| 39 | The review shows the Issue's scope must change | The manager changes the scope; a new review (§10) | ✓ |

### CI and merge

| # | Situation | Handling | |
|---|---|---|---|
| 40 | CI green and a passing decision | `bot-review --merge` (§10) | ✓ |
| 41 | CI red because of the PR | Repair (§8) | ✓ |
| 42 | CI red or stuck pending because of infrastructure (runner down, Docker subnet exhaustion, flaky job) | Infra failures auto-rerun via Gitea Actions up to `max_infra_reruns` without spawning AI repair (for both PRs and `main`); stuck pending re-fires once by closing and reopening the PR; still stuck after a while, notify | ✓ |
| 43 | The merge is refused: conflict, stale approval, other protection | Conflict → repair; stale approval → the bot approves the new head; anything else → notify | ◐ |
| 44 | The merge outcome is unknown | Re-read Gitea before any retry (§14) | ✓ |
| 45 | A PR depends on another open PR | No stacking in phase 1: it starts after its predecessor merges (plan D4) | ✓ |
| 46 | A `Closes` keyword did not close its Issue | pworkflow closes it after checking acceptance | ◐ |
| 47 | Our merge turns main red | Forward fix, then a revert PR (§9) | ✓ |
| 48 | Someone else turns main red | No repair of others' code; hold merges into that repository until main is green; notify | ✓ |

### Conflicts

| # | Situation | Handling | |
|---|---|---|---|
| 49 | Main moved and a PR conflicts | Repair (§9) | ✓ |
| 50 | Two repairs fail, or another change invalidates the approach | Manager (§9) | ✓ |
| 51 | Another chain or a teammate touches the same files | Live sibling `pwf run` chains on the same repo defer overlapping `start_impl` via `inflight.json`; teammate PRs and post-merge conflicts follow §6, §9 | ✓ |

### Memory

| # | Situation | Handling | |
|---|---|---|---|
| 52 | A lesson after a merge | One comment on the memory Issue (§13) | ✓ |
| 53 | A lesson that can become a test or lint | A new Issue (§13) | ✓ |
| 54 | Memory grows or repeats | The curator merges (§13) | ✓ |
| 55 | The memory Issue is closed or deleted | Reopened or recreated | ◐ |

### System

| # | Situation | Handling | |
|---|---|---|---|
| 56 | pworkflow dies or the Mac restarts | The chain's LaunchAgent restarts it; it rebuilds from Gitea (§6) | ✓ |
| 57 | The Mac would sleep | `caffeinate` (§14) | ✓ |
| 58 | The tunnel is down or Gitea unreachable | No writes; retry every tick; notify after a while | ◐ |
| 59 | The Gitea token expired or lacks a permission | Stop writing; notify | ◐ |
| 60 | A second instance starts for the same chain | A per-chain lock refuses it | ◐ |
| 61 | Spec moved | Idle refresh and the 24-hour drain (§11) | ✓ |
| 62 | A Spec change breaks pworkflow (review schema, installer) | The failing step stops; notify | ◐ |
| 63 | A CLI binary is missing or moved | Checked each tick; that CLI is held | ◐ |
| 64 | A repository where the bot's approval does not count (e.g. release) | Out of phase 1 | ◐ |
| 65 | Text written by other people in an Issue steers an agent (prompt injection; there is no sandbox) | Only chains the user publishes are taken and others' comments are ignored; edits by others to Issue bodies are not detected | ✓ |

### The user

| # | Situation | Handling | |
|---|---|---|---|
| 66 | An attention item stays unanswered | Other work continues; one notification, no reminders. The escort reads it on its next wake-up and resolves it or asks the user | ◐ |
| 67 | An answer is ambiguous | Ask once more | ◐ |

## 18. Settled questions (2026-11-24)

No question is open.

| # | Question | Ruling |
|---|---|---|
| 1 | Machine-wide concurrency limit for several chains | None (§3: no caps). Each chain's manager sets its own parallelism; a plan usage limit is handled by row 4. |
| 2 | Labels and cross-repository dependencies | shijunyao has push on Client, Spec and AI, which Gitea accepts for creating labels; Client has no labels yet, so the instance creates the `pwf/*` labels on its first start. Issue dependencies are on in all three. Cross-repository dependencies are not needed in phase 1: such Issues get `pwf/attention` (situation 23). |
| 3 | Dev-server port collisions in parallel Client worktrees | No change. Client CI tests bind free ports (31 `listen(0)`); only five manual smoke scripts fix port 5199 with `--strictPort`, and CI does not run them. Workers start dev servers on a free port; a collision is an environment fault (situation 33). |
| 4 | Billing of headless `claude -p` | Signed in with the Claude plan, `claude -p` draws from the plan's 5-hour and weekly limits; Anthropic paused the separate-credit change on 2026-06-15 ([support article](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)). Non-interactive runs do not pause at a limit; they fail. A run that fails on the usage limit is not a task failure: the instance waits until the reset time and resumes. |

## 19. Profiles and intake (user 2026-11-29)

**Profiles.** Two fixed profiles, chosen with `--profile`, `$PWF_PROFILE`, the chain's binding or the active profile
(`pwf profile use`), in that order. The status panel displays the chain's bound profile.

| | `company` | `personal` |
|---|---|---|
| Platform | Gitea (`forge.py`) | GitHub (`github.py`, REST API version 2026-03-10, conditional GETs) |
| Config | top-level keys (unchanged), `profiles.company` may override | `profiles.personal` only; never inherits a company key |
| Credentials | `secrets_file` → `gitea.token`; Git as before | `token_env` or `secrets_file` → `github.token`; Git through an askpass script with every credential helper disabled |
| State | `run/`, `work/` (legacy layout kept for live chains) | `profiles/personal/{run,work}`; clones, worktrees and Spec trees keyed `<Owner>__<Repo>` |
| Spec | `Calculation-Studio/Spec` main, for every repository | per chain, from its root's repository (`profiles.spec_of`): a directory of that repository itself (`spec_dir`, no `spec_repo`), or a Spec repository (`spec_repo` @ `spec_branch`, optionally its `spec_dir`); profile-wide or in `repos[<repo>]`; recorded in the chain's binding and kept |
| Review | Spec `review.py`, once per PR, carried to later heads on green CI (Spec v2.18i) | independent review against the claimed Spec; PASS and CONDITIONAL hold across head and PR description changes within the attempt; FAIL → repair, then review of the diff from the failed head with prior findings and the worker reply. Identical Git trees carry the FAIL forward without starting a reviewer |
| CI | required | mandatory local `repos[<repo>].verify` commands (default: runtime `git diff --check` script); changed head, base, or commands invalidate the result. GitHub CI is additionally required where `repos[<repo>].ci` is true |
| Merge | `gitea.py bot-review --merge` | only where `repos[<repo>].auto_merge` is true: re-read the PR, refuse a moved head or a `mergeable_state` other than clean/unstable/has_hooks, then `PUT …/merge` with `sha` = the locally checked head and `merge_method` (squash by default). Rules that want an approval: wait and notify once; pworkflow never approves its own PR or bypasses a rule. `behind` → a conflict repair (merge the base in) and local CI |

A chain is bound to its profile when it first runs (`run/<chain>/profile.json`; company chains started earlier by their
run lock). Switching the active profile never moves it: its LaunchAgent carries `--profile`, its manager sessions
`PWF_PROFILE`, and a later `pwf status|run|web <chain>` resolves the binding. The same `Owner/Repo#N` on both
platforms is two chains with separate run directories; a command on it then needs `--profile`.

**One Spec per project (user 2026-11-29).** Company's Spec is a process Spec, the same for every repository. A
personal Spec is often a project's own (its roadmap, contracts, rules), so a repository in `profiles.personal.repos`
may name its own `spec_repo` and `spec_branch`. A chain takes the Spec of its root's repository, children in other
repositories included: one chain, one Spec, so every claim and review of it records a SHA of the same repository.
`profiles.for_chain` resolves it when the `Ctx` is made, and the binding records it on the first run (a binding from
before gets it once); from then on the binding wins over the configuration, because the SHAs the chain has recorded
are commits of that repository. Where the configuration has moved since, the run log and `pwf doctor` say so. The
memory Issue stays the profile's (`memory_repo`). Company refuses the Spec keys.

**One place for every personal project (user 2026-12-03): `spec/`.** It is the default and needs no configuration.
`work.spec_folder_snapshot` reads `spec/` once it holds `.md` files, else `docs/`, else the root files alone; the
manager's first PR of a chain creates `spec/` and moves the files that hold rules there, alone. User documentation stays
in `docs/`. `spec/REVIEW.md` holds the review rules; the checks on a report are pworkflow's (`personal_review.py`), and
nothing is added to a project's branches any more (four PRs lost two repairs each to that); a project with checks of its
own may keep `spec/review.py`. Lessons are an Issue of the chain's own repository.

**A Spec kept in the repository (`spec_dir`, user 2026-11-29).** Most personal projects keep their Spec in their own
`spec/`, beside the code. Then the Spec is (root repository, its branch, `spec/`) and its SHA is that repository's
main when an Issue is claimed, so work claimed after a PR merged a change to `spec/` follows it, and work claimed
before keeps the version it started under. The reviewer and the implementer read `work.spec_snapshot`: `spec/` and
the root's AGENTS.md, CLAUDE.md and README.md at that commit, copied from Git's objects (no worktree, no code; an
`export-ignore` attribute cannot drop a file; symbolic links and submodules are left out). A PR may change `spec/`,
since recording a status or a decision there is ordinary work; it is reviewed against the copy at its claim, never
its own edits, and the reviewer is told that a change to `spec/` stands only when an Issue asks for it or it records
truthfully what the PR did, and that relaxing a rule the PR would otherwise break is a blocker. With no Spec
repository there is no default for `memory_repo`: it must be named (the memory Issue's comments are as public as that
repository). Company: `spec_dir` anywhere in its configuration is refused; its code path never reads it, so its
prompts, Spec worktrees and bindings are what they were (checked byte for byte against the code before the change).

Onboarding a personal project (the checklist, the token's permissions, Agent Heron as the worked example):
[personal-onboarding.md](personal-onboarding.md).

**Intake.** One rule on both platforms (`intake.py`). Claim states by the operator's `taken` markers and the label:
free, legacy (ours but no Spec SHA recorded, or the label alone), ours, handed back (label removed), elsewhere (another
root's marker came first). `state.decide` starts a plan PR whose Issues are not all claimed only when intake is open
and their open blockers are delivered by that PR; `start_impl` carries the Issues and the loop claims them first,
under a per-profile, per-repository lock, re-reading each Issue; all or nothing; after writing, the first marker
decides even across machines. The fingerprint counts an unclaimed child as `pwf/managed`, so claims never wake the
manager while a hand-back still does. Closing: `close_issues` re-reads every plan PR naming the Issue and closes it
only when all have merged; the root closes when every child is closed.

**Main red after our merge on GitHub.** API 2026-03-10 removed `merge_commit_sha` from pull requests, with no
replacement field. The snapshot asks the other way round, only while main's CI is red:
`GET /repos/{o}/{r}/commits/{main head}/pulls`, which for a commit on the default branch lists "the merged pull request
that introduced the commit"; main's head is ours when that PR is one of the chain's merged plan PRs. This also covers
a PR a person merged by hand. That a squash commit lists its PR follows from that wording; GitHub does not say so
explicitly.
