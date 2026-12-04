# pworkflow v2

Unattended delivery of Issue chains: a manager (AI) plans the PRs, workers implement them, an independent reviewer
reviews each PR, and a deterministic loop claims Issues, pushes, opens, merges and closes them. The forge (Gitea or
GitHub) is the only source of truth. Design: [docs/design.md](docs/design.md); build plan:
[docs/plan.md](docs/plan.md).

Python 3.9+, standard library only.

## Profiles

Two fixed profiles; each has its own credentials, clones, worktrees, run records and locks.

| Profile | Platform | Spec | Review and merge | State |
|---|---|---|---|---|
| `company` | Gitea | `Calculation-Studio/Spec` | Spec `review.py`, one review per PR carried to later heads on green CI; `gitea.py bot-review --merge` | `run/`, `work/` |
| `personal` | GitHub | per chain, from its root's repository: its own `spec/` directory (`spec_dir`), or a Spec repository (`spec_repo` @ `spec_branch`) | independent review per plan attempt; mandatory local CI for the current head and base; GitHub CI where `repos[<repo>].ci`; GitHub merge API (squash by default) only where `repos[<repo>].auto_merge`, on the locally checked head, once GitHub's own rules allow it | `profiles/personal/` |

Which profile a command uses: `--profile`, else `$PWF_PROFILE` (set for manager sessions), else the profile the chain
was started under (`run/<chain>/profile.json`), else the active profile. Switch the active profile with
`python3 -m pwf profile use personal|company`. The status panel shows the profile bound to its chain.

## Setup

```sh
cp config.example.json config.json        # company keys at the top level, profiles.personal for GitHub
python3 -m pwf profile                    # profiles, the active one, and the chains on this machine
python3 -m pwf doctor [--profile personal]  # read-only checks (--live also runs each CLI once)
python3 -m unittest discover -s tests -t .  # tests (no network)
```

Bringing a project onto the personal profile, step by step with a worked example (repositories, Spec, the rules that
must not contradict the flow, the token's permissions, the first chain):
[docs/personal-onboarding.md](docs/personal-onboarding.md).

The personal profile needs, in `profiles.personal`: `operator` (the GitHub login of the token), `secrets_file` (a JSON
file `{"github": {"token": "…"}}`) or `token_env`, a Spec, optionally `merge_method` (`squash`, `merge` or `rebase`)
and `repos`: `{"owner/repo": {"auto_merge": true, "ci": false, "merge_method": "squash", "verify": ["make test"]}}`.
A PASS or CONDITIONAL carries across later commits and PR description edits. After FAIL, the next review receives the previous blockers and the worker’s response and checks the diff from the failed head to the repaired head.
Local CI runs the repository’s `verify` commands in its checkout. With no commands, the loop writes
`local-ci.sh` in the chain’s runtime directory and runs `git diff --check` on the base-to-head diff.
A repository missing from `repos` gets reviews but no automatic merge. The token needs Contents, Issues and Pull
requests (write) and Commit statuses and Checks (read) on those repositories, Contents (read) on each separate Spec
repository and Issues (write) on `memory_repo`; the full table is in docs/personal-onboarding.md.

The review script is pworkflow's (`pwf/personal_review.py`); nothing is added to a project. A project's own review rules
go in `spec/REVIEW.md`. One that needs checks of its own may keep `spec/review.py`; the version of the PR base recorded
at review start runs. The same script handles both phases in the project checkout:
`prepare REQUEST` prints reviewer instructions, and `conclude REQUEST REPORT` validates the report and prints
`{"verdict":"PASS"}` or `{"verdict":"FAIL"}`. A nonzero exit rejects the input.

The default asks for an English review of the highest-risk changed behavior or interface, and checks that the report
names a file in the reviewed diff. If acceptance depends on evidence from an unavailable device or platform, the
reviewer records the missing observation and the runner places the Issue under `pwf/attention`.

The Spec. A chain uses the Spec of its root's repository, and keeps the one it started with even if the
configuration changes later (its `profile.json` records it).

- Kept in each repository's `spec/`, the default when neither `spec_dir` nor `spec_repo` is set. A project whose
  rules are still in `docs/` is read from there until its first PR moves them. A chain's Spec is then
  `spec/` of its root's repository at the main commit when an Issue is claimed: work claimed later sees what earlier
  PRs merged into `spec/`, and work already claimed keeps its version. The reviewer reads a copy of `spec/` and of the
  root's AGENTS.md, CLAUDE.md and README.md at that commit (no checkout of the code); a PR may edit `spec/`, but is
  judged by the copy, never by its own edits. `spec/REVIEW.md` holds the
  project's review rules; the checks on a report are pworkflow's. Lessons are an Issue of the chain's repository
  (as public as it is) unless `memory_repo` names another.
- A separate repository: `spec_repo` and `spec_branch`; with `spec_dir` as well, that
  directory of it.
- Per repository: `spec_dir`, `spec_repo` and `spec_branch` in `repos[<repo>]` override the profile's for an exception,
  such as a public project with a private Spec repository. `pwf profile` lists each repository's Spec and
  `pwf doctor` checks that each one exists.

## Running a chain

```sh
python3 -m pwf adopt Calculation-Studio/CalcStudio-Client --title "【Agent Hub】…" --issues 1124-1138
python3 -m pwf status Calculation-Studio/CalcStudio-Client#ROOT        # read-only preview
# add the label pwf/go to the root, then:
python3 -m pwf run Calculation-Studio/CalcStudio-Client#ROOT --shadow  # dry run: privileged writes recorded in
                                                                       # run/<chain>/actions.jsonl, not sent; each PR
                                                                       # stops at its first one (the review decision)
python3 -m pwf run Calculation-Studio/CalcStudio-Client#ROOT
python3 -m pwf --profile personal run me/app#12                        # a chain on GitHub
python3 -m pwf web Calculation-Studio/CalcStudio-Client#ROOT [--port 8765]  # serve just the status panel
python3 -m pwf launchd Calculation-Studio/CalcStudio-Client#ROOT --write   # unattended: one LaunchAgent per chain
```

On macOS, `pwf run` starts the chain's status panel on an available loopback port and opens it in the default browser.
Use `run --no-ui` for a headless run or `web --no-open` to serve a standalone panel without opening a browser.

The escort. A chain is started and watched by the agent the user talks to (Claude Code, a cmux terminal), the
escort: it starts `pwf run` on the user's word, wakes on a schedule, clears attention, stalls and deadlocks, and fixes
pworkflow itself through PRs ([skills/pwf-escort](skills/pwf-escort/SKILL.md), design §6). pworkflow never starts it,
so it has no entry in `roles`.

Roles and CLIs. Each role (`manager`, `implementer`, `reviewer`) has an ordered list of `{cli, model, effort}` in
`roles`; the first CLI that is installed and not at its usage limit runs the session. `clis` holds each CLI's `argv`
template and, optionally, `models` and `efforts` the status panel suggests. Both are shared by the two profiles unless
`profiles.<name>` has its own `roles`. The panel's **Roles** box sets a role's first choice (CLI, model, effort) and
writes `config.json`; the fallbacks after it stay. A chain reads its roles when `pwf run` starts (the run log says
`roles: …`), so a saved change waits for a restart, and the panel says so while it waits. Restarting stops only the
loop: sessions run in their own process groups, keep going on the CLI they started with and are picked up again;
later sessions, including the next repair or review of the same PR, use the new choice.

Worker sessions do not start your own MCP servers, plugins or connectors: the codex template carries
`--ignore-user-config` (it skips `~/.codex/config.toml`; the login stays) and the claude template
`--strict-mcp-config`. `agy -p` starts none. `pwf doctor` flags a codex or claude template without its flag. Measured
2026-11-29: codex started an app server, two `node_repl` and the Computer Use client per session; claude loaded 12
servers and 299 tools, among them mail, chat and finance connectors.

Intake (both platforms): a root labelled `pwf/chain` whose native "blocked by" dependencies are its children. With
`pwf/go` on the root, a child is claimed when a plan PR delivering it starts (a free worker slot, every open blocker
of the child delivered by the same PR): pworkflow labels it `pwf/managed`, assigns itself and records the profile's
latest Spec SHA, which that work keeps when it resumes. An Issue is claimed once. A child closes only after every plan
PR naming it is confirmed merged; the root closes when every child has.

Control on the forge: `pwf/pause` on the root pauses intake (no new claims; claimed work is still implemented,
reviewed and merged), removing `pwf/go` stops, `pwf/skip` on a child skips it, removing `pwf/managed` hands an Issue
back. Insert instructions with `python3 -m pwf say <ref> "…"` or a comment starting with `/pwf` written by the
operator account.

Agents write PRs, Issues, comments, plans, lessons and reviews in the chain's language: the `pwf:language` marker in
the root Issue (`lang=en`, `zh` or `en+zh`, English then a Chinese translation), else Simplified Chinese on company
chains and English on personal ones. pworkflow reads the marker on each snapshot and uses English for built-in
messages.

## Layout

| Path | What |
|---|---|
| `docs/` | `design.md` (the design), `plan.md` (build plan and status), `personal-onboarding.md` (a project onto the personal profile) |
| `pwf/` | the code: `loop.py` (tick), `state.py` (pure decisions), `intake.py` (claims), `profiles.py` (profiles), `chain.py` + `forge.py` (Gitea) + `github.py` (GitHub), `sessions.py` (CLIs), `work.py` (Git), `reviewflow.py` + `verify.py` (reviews), `act.py` (privileged exit), `ops.py` + `cli.py` (commands) |
| `skills/` | pworkflow's own skills: the manager's (`pwf-plan`, `pwf-retro`, `pwf-triage`) and the escort's (`pwf-escort`) |
| `work/`, `run/<chain>/` | company: clones, PR worktrees and Spec trees; session table, logs, review files, `actions.jsonl` (ignored) |
| `profiles/personal/{work,run}/` | the same for the personal profile; `profiles/active.json` is the active profile (ignored) |
| `archive/`, `upstream/` | v1 archive and read-only reference upstreams (ignored) |
