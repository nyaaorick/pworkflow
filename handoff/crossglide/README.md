# Crossglide VPS handoff

Crossglide #5 was paused on December 2, 2026. Its local LaunchAgent was unloaded and disabled, and its worker sessions were stopped. The GitHub Issue carries the `pwf/pause` label. Follow the [current chain plan](https://github.com/nyaaorick/crossglide/issues/5) and the versioned delivery rule in the issue body.

## Resume from the published baseline

- Both owner devices run [personal/v0.1.1](https://github.com/nyaaorick/crossglide/releases/tag/personal/v0.1.1), source commit `3ab0bf0e7758111afa1b9f8fe4b07b33e2f1390f`. The [installation record](https://github.com/nyaaorick/crossglide/issues/40#issuecomment-7357278306) contains the native artifact digests and verification.
- Assign every follow-up to an explicit release version before delivery. Use `personal/v0.1.2` for the first follow-up unless a higher patch version has already been published. Keep the first change small so both devices can verify the transition from 0.1.1 through their normal updater.
- [PR #66](https://github.com/nyaaorick/crossglide/pull/66) contains the submitted Windows product identity work. The latest review still asks for native Windows packaging evidence. The checkpoint records its head and blocker.
- The incremental review request is pending. On a repair, carry the previous findings and the worker’s repair response into the reviewer prompt. Scope the comparison to the previous reviewed commit and the new head when the prior review remains applicable.

## Restore the workflow

1. Check out this branch of `nyaaorick/pworkflow` on the VPS. It contains the working copy that ran the local automation, including GitHub profile support and the per-repository review guide integration.
2. Configure the personal profile with a fresh GitHub credential and the intended local Codex login on the VPS. Use `checkpoint.json` for the saved model settings and repository policy. Point `review_guide` at `review.md` with an absolute path. See the [personal profile setup](../../docs/personal-onboarding.md).
3. Configure the local verification command for the VPS. `local-ci-pinned.py` is the exact file that the Mac runner used. Check the reviewed repository version and the VPS toolchain before enabling verification. macOS and Windows packaging and signing run on their native hosts. The preview publisher’s private key remains on the owner’s Mac.
4. Inspect the current plan and open PRs with `python3 -m pwf --profile personal status 'nyaaorick/crossglide#5'`. Start the VPS runner for this chain once the target is ready, then remove `pwf/pause` to admit work. Keep one active runner for the chain.

## Recover local work

- The superseded Windows CI selector changes are committed on [the Crossglide checkpoint branch](https://github.com/nyaaorick/crossglide/tree/handoff/windows-ci-checkpoint-20261202). `p25-replay.tar.gz` preserves the local replay and its results.
- `crossglide-local-commits.bundle` preserves the former macOS package input branch whose commit was absent from remote-tracking branches. Run `git bundle list-heads` to inspect the bundle and fetch its branch into a Crossglide clone if needed.
- The GitHub plan, Issues, and PRs are the workflow record. `checkpoint.json` records the paused state and exact references. Credentials, private signing keys, active session logs, and compiled output stay on their original machines.
