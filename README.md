# pworkflow v2

Unattended delivery of Gitea Issue chains: a manager (AI) plans the PRs, workers implement them, an independent
reviewer runs the Spec review, and a deterministic loop pushes, opens, merges through `gitea.py bot-review --merge` and
closes the Issues. Gitea is the only source of truth. Design: [docs/design.md](docs/design.md); build plan:
[docs/plan.md](docs/plan.md).

Python 3.9+, standard library only.

## Setup

```sh
cp config.example.json config.json        # adjust paths, CLIs and role models
python3 -m pwf doctor                     # read-only checks (--live also runs each CLI once)
python3 -m unittest discover -s tests -t .  # tests (no network)
```

## Running a chain

```sh
python3 -m pwf adopt Calculation-Studio/CalcStudio-Client --title "【Agent Hub】…" --issues 1124-1138
python3 -m pwf status Calculation-Studio/CalcStudio-Client#ROOT        # read-only preview
# add the label pwf/go to the root on Gitea, then:
python3 -m pwf run Calculation-Studio/CalcStudio-Client#ROOT --shadow  # dry run: privileged writes recorded in
                                                                       # run/<chain>/actions.jsonl, not sent; each PR
                                                                       # stops at its first one (the review decision)
python3 -m pwf run Calculation-Studio/CalcStudio-Client#ROOT
python3 -m pwf web Calculation-Studio/CalcStudio-Client#ROOT [--port 8765]  # read-only status panel at http://127.0.0.1:8765
python3 -m pwf launchd Calculation-Studio/CalcStudio-Client#ROOT --write   # unattended: one LaunchAgent per chain
```

Control from Gitea: `pwf/pause` on the root pauses, removing `pwf/go` stops, `pwf/skip` on a child skips it, removing
`pwf/managed` hands an Issue back. Insert instructions with `python3 -m pwf say <ref> "…"` or a comment starting with
`/pwf` written by the operator account.

## Layout

| Path | What |
|---|---|
| `pwf/` | the code: `loop.py` (tick), `state.py` (pure decisions), `chain.py` + `forge.py` (Gitea), `sessions.py` (CLIs), `work.py` (Git), `reviewflow.py` (Spec review), `act.py` (privileged exit), `ops.py` + `cli.py` (commands) |
| `skills/` | pworkflow's own skills (placeholders) |
| `work/` | pworkflow-owned clones, PR worktrees and Spec trees (ignored) |
| `run/<chain>/` | session table, logs, review files, `actions.jsonl` (ignored) |
| `archive/`, `upstream/` | v1 archive and read-only reference upstreams (ignored) |
