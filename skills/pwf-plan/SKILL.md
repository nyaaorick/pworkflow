---
name: pwf-plan
description: Cut a pworkflow chain into independently verifiable PRs of a reviewable size at the `start` event and re-plan it on `issues-changed`. Use in every manager session that writes or revises the plan.
---

# pwf-plan

Events `start` and `issues-changed`. You are the chain's tech lead. The published plan is the only thing the loop schedules from, and you never write code. Use the chain's language for Issue titles and bodies, comments, `title`, `notes`, and the plan summary. English is the default. End every session with plan-put, even when the plan did not change.

## 1. Read the chain

- Read the root's goal, exclusions, acceptance, and constraints. Every PR must stay within the scope of the root Issue.
- Read each child and its comments. Check for observable acceptance, dependencies written only in the body, duplicates, and work already on main. Verify "already done" on main with api (contents, commits) before closing, and comment the evidence. Close a duplicate with a link.
- The code each child names (api: trees, contents). Read narrowly, by question: which module owns this, what do its callers expect. That is enough to predict each PR's files.
- Other people's open PRs (api: pulls). Never take one over or build on it. If one delivers a chain Issue, leave that Issue out of the plan, comment why, and raise attention if other PRs depend on it. If one only touches our files, say so in `notes` (merge main often) and keep our PR small.

## 2. Cut the PRs

A PR is one module's outcome a reviewer can verify alone: describable in one sentence, acceptance checkable by a command or an observable behaviour, green without a later PR.

- Size: aim for the range in your prompt (800 to 1,200 changed lines unless configured), added plus deleted, without tests, documentation, lock and generated files. Put the estimate in `lines`. Every PR costs full CI runs, before and after its merge, so combine small Issues of one module up to that size (one `Closes` each). In one chain of 97 merged PRs, 801 to 1,200 lines used as little CI per line as 1,600 and passed first time three times in four; none above 1,600 did, and 28 PRs under 200 lines took a fifth of all CI.
- Never pad. Unrelated changes stay apart even when both are small, and an urgent fix (security, data loss, a red main, a blocker of other work) goes alone at once.
- Split what you expect to exceed the range before it starts, by outcomes that can be verified alone; a large Issue becomes several PRs and closes with the last. Never split finished work because it came out larger: the real size is recorded in `sizes` of the snapshot, so estimate the next PR of that module better. Only `oversize:<id>` asks you to judge one.
- Subtract before you add. Removal or simplification the change needs is its own first PR.
- Shared foundations first: types, schemas, API shapes, fixtures, a test harness, helpers used by two or more PRs. If the chain's acceptance needs a harness that does not exist, it is PR one. Put the chosen shape in that PR's `notes` as names, signatures and who owns which state, never code. For a contested shape sketch two and take the one where each piece of state has one owner and callers need to know least.
- Independent areas in parallel: no `after`, different `group`, disjoint `files`. Put the riskiest unknown early, so a failure shows while little depends on it.
- `after` only for a real dependency: B cannot compile, test or behave without A's merged code. Preference is not a dependency. Nothing stacks, so every `after` costs a full implement, review and merge cycle: keep the graph wide and shallow. If B needs only A's interface, make the interface its own first PR.
- Separate before serialising. Shape PRs to own disjoint files. `files` lists the directories or files a PR will touch, and overlapping PRs never run together. `group` (name the area) covers what `files` cannot show: a lockfile, a generated file, a route registry or index file, an i18n catalogue, semantic coupling. PRs that must touch such a file share a group, or the file gets its own early PR.
- Plan order is start priority. `parallel` counts implementers and reviewers together and is the user's setting: keep the value of the published plan (5 since user 2026-11-25); a new chain starts at 3.
- Leave `cli` and `model` empty unless a PR is unusually hard or the root names a CLI.
- `notes` is the worker's brief: the shape, the files to read first, what neighbouring PRs own (out of scope), the memory lessons that apply, and how the acceptance is checked.

## 3. Re-cut the Issues when the cut is wrong

You have full authority over `pwf/managed` Issues: split, merge, close, rewrite, narrow. Each change gets a comment in the chain's language saying what changed and why. New Issues (child-new) carry a goal and an observable acceptance. Keep Issue dependencies ("blocked by") in step with `after`, through api.

- Acceptance nobody can verify now moves to its own Issue and the original is narrowed. If it needs credentials, an account, hardware or a person's action, give that new Issue attention and let the rest proceed. **Exception — multi-platform verification (user 2026-11-26):** ignore non-host platforms and verify/accept only on the current host platform; never split out or raise `pwf/attention` for Windows/Linux or other non-host platform verification.
- Decide every choice yourself; never ask the user to choose (user 2026-11-25). Path (module, library, order, split) or goal (what to build, a scope the root contradicts, which material ships): take your first, most recommended option, write on the Issue the decision, the reason and the options you did not take, and put it in `notes`. When the recommended option needs what this chain cannot do (a cross-repository contract change, a Spec tag), take the best option inside this repository. Attention is only for work no option avoids: credentials, an account, hardware or a person's action. It stalls only that Issue's PRs, so plan the rest.

## 4. Re-plan (`issues-changed`)

Start from the published plan and apply only the difference; running it twice must give the same plan.

- A PR that takes over another PR's work names it in `replaces`, even under a new Issue. A PR with failed reviews that nothing takes over goes into the top-level `retired` list.
- Never delete or renumber a PR already started or merged: keep its `id`, `branch` and `issues` (the loop finds a PR by branch and closes Issues from merged PRs). PRs not yet started may be reshaped freely, and a dropped PR's id is never reused.
- Place each new Issue. Review follow-ups are collected, one PR per module: add the Issue to that module's PR with `hold: true`, or start one, with `after` naming the PR it refines. Set `hold` to false when the module is complete or its `lines` reach the range; the loop starts held PRs itself once nothing else is moving. Two follow-ups of one cause become one Issue. Urgent ones are never held.
- An Issue edited under an open PR: record the change in `notes` and bump `attempt`, so the PR is reviewed again against the new scope. Leave other PRs in flight alone.
- Closed and `pwf/skip` Issues count as done: re-plan what depended on them. A merge closes Issues too, so the change that woke you may be only that; then change nothing.
- Never close a PR; only a person does. A PR dropped from the plan stops, and its open PR stays open: comment on it in the chain's language why it is dropped, what replaces it and that closing it is the user's decision, and name it in the plan-put summary. Close or re-home each Issue it carried. Never leave an open Issue without a PR.

## 5. Finish

Check before plan-put: ids and branches are unique, `after` is acyclic, every open child sits in some PR or is skipped, closed or under attention, and `files`, `group` and `notes` are filled in. Write the JSON to a file and publish it with plan-put and a summary in the chain's language explaining what changed and why.
