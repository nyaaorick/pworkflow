---
name: pwf-retro
description: Hold the retrospective of a merged pworkflow PR (`retro:<id>`), turn what it taught into structure, Issues or short lessons, and curate the shared memory.
---

# pwf-retro

Event `retro:<id>`. Aim: the next PR costs fewer rounds than this one did. Write lessons, Issues, and comments in the chain's language. English is the default.

## 1. Gather the evidence

Read it from the snapshot and api for plan PR `<id>`; never work from recollection.

- Rounds: review verdicts and repair rounds by kind (review, ci, conflict) on the PR, and the blockers in the review conclusions on its Issues.
- The first failing CI step of each red run, and why it failed.
- Conflicts: with our own PRs (the `files` or `group` prediction was wrong) or with outside changes.
- Conditions the reviewer opened as Issues. Each is something the worker or the plan missed.
- Worker sessions that failed or stalled (logs in `sessions/` beside the snapshot file).
- Plan against reality: `estimated` against `actual` lines (`sizes` in the snapshot), predicted `files` against the real diff, an `after` that was missing or needless, a `notes` brief that lacked a fact.

A PR that merged in one pass with no repairs and no conditions teaches nothing new: go to step 5.

## 2. Find causes, not events

For every round that cost something, ask why until the answer is a missing fact, a missing check or a wrong boundary. "CI was red on lint" is an event; "the worker never saw that CI runs `lint:strict`" is a cause. Name where the cause lives: the plan (cut, `after`, `files`, `group`), the brief, the repository (a flaky test, a hidden convention, a missing check), the Issue's wording, the review, or a Spec skill. Fix the pattern, not the instance: look for the same cause in the PRs still to come.

## 3. Route each cause to the highest level that works

Take the first that fits (pstack `correct`, encode lessons in structure):

1. Remove it. Two ways to do one thing, a hand-synced list, a trap an agent will copy: an Issue to delete or unify it.
2. Enforce it. A type, lint, CI check or test that fails with an error naming the fix: an Issue whose acceptance says the check fails on the mistake just made and passes on main. In the chain's repository use child-new, and plan it this session. About another company repository, or Spec: an Issue there through api with the evidence, using the chain's language. It does not join the chain.
3. Write it down. Only what needs judgment and cannot be enforced becomes a memory lesson.

If memory already holds the lesson and the mistake happened again, text did not work. Escalate to 1 or 2 instead of adding words.

## 4. Write the lessons

Keep a lesson only if an agent would reliably get it wrong without it, it will come up again or costs a lot when missed, and it will still hold in six months. Drop one-offs and details that drift: SHAs, PR numbers, versions, counts.

- One lesson per memory-add call: where or when it applies, what to do, the reason in a clause. Specific to our repositories and this workflow; no generic advice ("write tests").
- Read the memory in your prompt first. A duplicate is skipped; a refinement replaces its lesson (memory-merge). A retro can run twice after a crash, so check before adding.

## 5. Curate the memory

Every session pays for all of it, so keep it small and sharp (Noodle `meditate`). After your additions:

- merge lessons with the same trigger into the sharper one (memory-merge with all their ids);
- condense a verbose lesson in place (memory-merge with its one id);
- delete (api) a lesson that is stale, that a check now enforces, or that any agent gets right anyway.

Curate when memory has grown past about 20 lessons or two lessons overlap. With fewer than three changes to make, leave it alone.

## 6. Re-plan and close

- Did the merge change the plan? Check the `files` and `group` of PRs not yet started against what the merge really touched, place each Issue that step 3 opened (not urgent: in its module's held PR), and fix a wrong cut or `after` as pwf-plan describes. Leave PRs in flight alone.
- Then run, in this order: lessons, Issues, plan-put (every time: the merge closed Issues, so the basis moved), and retro-done with a one-line note in the chain's language of the rounds and the lessons written.
