# Crossglide VPS handoff

Crossglide #5 was paused on December 2, 2026. Its local LaunchAgent was unloaded and disabled, and its worker sessions were stopped. The GitHub Issue carries the `pwf/pause` label. Follow the [current chain plan](https://github.com/nyaaorick/crossglide/issues/5) and the versioned delivery rule in the issue body.

## Resume in release order

- Both owner devices run [personal/v0.1.1](https://github.com/nyaaorick/crossglide/releases/tag/personal/v0.1.1), source commit `3ab0bf0e7758111afa1b9f8fe4b07b33e2f1390f`. The [installation record](https://github.com/nyaaorick/crossglide/issues/40#issuecomment-7357278306) contains the native artifact digests and verification.
- Start with [personal/v0.1.2 acceptance](https://github.com/nyaaorick/crossglide/issues/40). Build a version-only patch from the exact 0.1.1 source. Leave the existing installations, external updater helpers, settings and trust in place. Both active installations must discover and apply the new release automatically. Record the running version, paired reconnection, preferences and login startup on each device before starting the next release.
- Publish and verify each successor in order. Ship GPUI input switching in 0.1.3 ([#2](https://github.com/nyaaorick/crossglide/issues/2)), physical LAN discovery and reconnect in 0.1.4 ([#14](https://github.com/nyaaorick/crossglide/issues/14)), and LAN device selection and Clash Verge TUN direct connection in 0.1.5 ([#8](https://github.com/nyaaorick/crossglide/issues/8)). AirPlay follows the 0.1.5 upgrade, with mirroring in 0.1.6 and separate-display support in 0.1.7.
- Publish eligible native installers and their matching automatic update metadata with the same [Release](https://github.com/nyaaorick/crossglide/issues/7). The existing personal channel uses its approved signed-source releases. Public packaging still needs the build-specific checks. [PR #66](https://github.com/nyaaorick/crossglide/pull/66) preserves the submitted Windows product identity work and its pending native packaging evidence.
- A passing independent review (PASS or CONDITIONAL) carries over to later commits and PR description edits within the same attempt. The runner checks each new head and base with Crossglide’s configured local CI command before merging. A local CI failure goes to the repair worker with the command output. After a failed independent review, the worker records its response to each blocker. The next reviewer receives those findings and the response and reviews the diff from the failed head to the repaired head.
- On the next managed delivery, the personal runner supplies `docs/review.py` if the project lacks it. The review uses
  the committed base version or the shipped default. Required observations from unavailable devices go to the Issue
  under `pwf/attention`.

## Restore the workflow

1. Check out this branch of `nyaaorick/pworkflow` on the VPS. It contains the working copy that ran the local automation, including GitHub profile support and the per-repository review guide integration.
2. Configure the personal profile with a fresh GitHub credential and the intended local Codex login on the VPS. Use `checkpoint.json` for the saved model settings and repository policy. Point `review_guide` at `review.md` with an absolute path. See the [personal profile setup](../../docs/personal-onboarding.md).
3. Configure the local verification command for the VPS. `local-ci-pinned.py` is the exact file that the Mac runner used. Check the reviewed repository version and the VPS toolchain before enabling verification. macOS and Windows packaging and signing run on their native hosts. The preview publisher’s private key remains on the owner’s Mac.
4. Inspect the current plan and open PRs with `python3 -m pwf --profile personal status 'nyaaorick/crossglide#5'`. Start the VPS runner for this chain once the target is ready, then remove `pwf/pause` to admit work. Keep one active runner for the chain.

## Recover local work

- The superseded Windows CI selector changes are committed on [the Crossglide checkpoint branch](https://github.com/nyaaorick/crossglide/tree/handoff/windows-ci-checkpoint-20261202). `p25-replay.tar.gz` preserves the local replay and its results.
- `crossglide-local-commits.bundle` preserves the former macOS package input branch whose commit was absent from remote-tracking branches. Run `git bundle list-heads` to inspect the bundle and fetch its branch into a Crossglide clone if needed.
- The GitHub plan, Issues, and PRs are the workflow record. `checkpoint.json` records the paused state and exact references. Credentials, private signing keys, active session logs, and compiled output stay on their original machines.
