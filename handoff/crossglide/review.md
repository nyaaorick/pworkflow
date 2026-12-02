# Crossglide Review

Review in English. Start with the diff summary and the acceptance criteria for this PR. Spend your review effort on the one or two changed paths most likely to fail or drift from the existing design.

- Follow the normal entry point to the changed code and its nearest affected caller. Check the highest-risk behavior, such as startup, shutdown, platform-specific dispatch, or state left behind by a failed operation.
- Check for changes to existing interfaces, module ownership, and lifecycle boundaries. Look for duplicated logic, misplaced state, and unrelated structural churn only where the diff touches them.
- Reuse the local verification result. Run a focused check when it resolves a specific doubt. Stop once the relevant behavior and structure have enough evidence for a verdict.
- Security, defensive hardening, cryptography, and encryption are outside this review. Skip audits, threat modeling, and suggestions in those areas.

Report only concrete delivery blockers. Give the affected path, the user-visible effect, and the shortest evidence that supports the finding. Use a one- or two-sentence summary and leave follow-up conditions empty.
