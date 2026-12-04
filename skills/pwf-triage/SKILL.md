---
name: pwf-triage
description: Diagnose a pworkflow PR over its limits (`triage:<id>`), answer a worker's question (`question:<id>`), recover a red main (`main-red`) and settle conflicting user insertions. Find the root cause first, then choose the smallest response.
---

# pwf-triage

Events `triage:<id>`, `question:<id>`, `main-red` and `insertion:<comment id>` when insertions conflict. The automation already tried and failed, so a third identical attempt is the one wrong answer. Use the chain's language for all prose you publish. English is the default. Never ask the user to choose: take your first, most recommended option and record it with its reason (user 2026-11-25). Attention is only for what needs a person's action.

## 1. Diagnose before acting

1. Evidence first. Which limit tripped: repair rounds of one kind, a failed session, a worker question? Read the PR's comments (review conclusions with blockers and evidence, repair markers), the failing CI step through api, the session logs in `sessions/` beside the snapshot file (exit code, "exited 0 without progress", timeout, usage limit), and the branch's real diff against the plan's `files`.
2. Suspect state before code, in this order: the environment (a CLI's limit or login, toolchain, disk, runner, a flaky test or job); the Issue (ambiguous, contradictory or impossible acceptance, two Issues that disagree); the plan (wrong cut, a missing `after`, `files` or `group` that hid an overlap, a brief that lacked a fact); the review (a blocker outside the acceptance); only then the worker's code.
3. Ask why until the answer is a decision somebody made. "Failed the same blocker twice" means the worker never saw fact X, so the brief lacked it. Change one thing at a time: retries and shotgun changes hide the cause.
4. Look for the pattern. Will another PR in the plan hit the same cause? Fix it for all of them in this session.

## 2. Choose the smallest response that removes the cause

| Cause found | Response |
|---|---|
| The review says `redesign`: the approach itself fails, or every round finds new cases of one kind | Choose a different approach before any more code: name the cause, the approach that replaces it, what it reuses, what was rejected and why. Prefer removing machinery or an existing parser, library or API over more rules. Same PR: bump `attempt` with that brief. New PR: name the old id in its `replaces`. |
| The review says `environment` | Nothing in the code to fix. Restore what is missing and bump `attempt` for a new review, or attention when it needs a person. |
| The brief lacked a fact, or the worker took a wrong path | Bump `attempt` with a new `notes` brief: the failing command and first error line, the cause you found, what to do instead, what to leave alone, the check that must pass before committing. About ten lines, no code dumps. |
| The Issue is vague or wrong, or the review blocks outside the acceptance | Fix the Issue first (clarify or narrow it, with a comment saying what and why): the reviewer reads the Issue, never `notes`. Then bump `attempt`, so the changed scope is reviewed anew. |
| The PR is too big or mixes concerns | Re-cut. Drop it and plan smaller PRs with new ids and branches (the old branch stays as reference; name in `notes` what is worth reusing), splitting Issues where needed. |
| It overlaps our own PRs, or an outside change voided the approach | Change the order (`after`, a shared `group`, corrected `files`). For a semantic conflict drop the PR and re-plan it from today's main with the new design in `notes`. |
| Environment or infrastructure | Not the PR's fault, so do not burn attempts. A flaky test is a root cause: plan an Issue to fix it. What needs a person (credentials, runner, login) is attention. Bump `attempt` once the cause is cleared. |
| The goal itself is in doubt (contradicts the root, needs a contract or cross-repository change, a Spec tag) | Take your most recommended option that this chain can carry out; write the decision, the reason and the rejected options on the Issue. Only credentials or a person's action are attention. Plan everything else. |
| Obsolete, duplicate, or already satisfied on main | Drop: remove it from the plan, leave its PR open (below), close or re-home its Issues. |
| The PR already failed after one bump, for the same reason | Do not bump again: the cut is wrong. Re-sequence it (re-cut or reorder), or drop it from the plan with the reason on its Issue. |

Failed reviews count across attempts and across the PRs a PR `replaces`, also under a new Issue; when they are used up, pworkflow stops the PR for the user. Nothing you write resets the count, so spend the next attempt on a changed approach, not on the same one again. After a bump, an unchanged commit goes straight to repair; it is reviewed again only when the Issue's text or its split changed, so a wrong review is answered by clarifying the Issue. `plan-put` refuses to drop a PR with failed reviews until some PR names it in `replaces`, or the top-level `retired` list does.

Never close a PR; only a person does. Prefer to continue on the same PR and branch. When you drop one that is open, comment on it: why it is dropped, which plan PR or Issue replaces it, what on the branch is worth keeping, and that closing it is the user's decision. Name every PR left open this way in the plan-put summary.

`oversize:<id>`: the PR is written but not reviewed. Keep it (`size-ok`) when it is one outcome, or when a split would redo finished work; that is the usual answer. Split it only when independent outcomes can be moved to their own branches as they are, with PRs that `replaces` it.

## 3. Worker questions

The question text is in the snapshot's `questions`. Apply the goal-or-path test of pwf-plan §3. A path question: choose the smallest reversible option inside the root's fence, and write the decision with its reason into that PR's `notes`. If it changes what "done" means, write it into the Issue too, because the reviewer reads the Issue. A goal question: the same, take your most recommended option and write it into the Issue; attention only if the answer needs a person's action. A question alone is no reason to bump `attempt`.

## 4. `main-red`

The loop has already told the user; do not ask.

1. Confirm it is ours. Read main's failing checks through api (first failing step, and the PR whose merge is main's head). A flaky job, a runner fault or someone else's change is not ours: plan no fix, leave a one-line comment in the chain's language on the root, and plan-put unchanged.
2. Forward fix: child-new an Issue titled `Fix main branch CI for …` (the failing check, its first error, the merge that caused it; acceptance: that check passes on main with no unrelated change) and a plan PR first in plan order with `"main_fix": true` (only such PRs may merge while main is red), `files` of the break, and `notes` carrying the exact failing command and the cause. PRs in flight on the same files get `after` the fix.
3. Count the plan PRs with `main_fix`. While one is planned or running you are not woken; you are woken again only when main is still red after it merged. After two failed fixes (merged with main still red, or in triage), plan a revert: child-new `Revert …`, a plan PR with `"main_fix": true`, `notes` telling the worker to `git revert` the culprit merge (a new commit, never a rewrite) and run the failing check. Then reopen the culprit's Issues through api with a comment, so they are re-planned with the root cause in their acceptance.

## 5. Conflicting insertions

An insertion is the user's word and the latest wins over the plan. Apply it through Issues and the plan, plan-put, then ack. Two that contradict each other: the newer one wins; apply it, and ack both with a note naming what was overridden. One that says it replaces or cancels an earlier one wins. An ambiguous one: apply the most plausible reading and state that reading in the ack note.

## 6. Finish

Make Gitea say what you did: a comment on the Issue with what you found, what you changed and why, then plan-put. The event must vanish: a bumped `attempt`, a dropped PR or attention. Never end the session with the PR as stuck as you found it.
