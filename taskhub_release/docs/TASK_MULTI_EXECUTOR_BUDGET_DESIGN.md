# Multi-executor tasks and task-level budget limits

## Goal

Allow one room task to be completed by multiple independent executors without sharing submissions, reviews, earnings, disputes, or payout confirmations. Preserve the existing single-executor workflow as the default.

## Budget hierarchy

1. **Room cap** is the hard ceiling across all room tasks.
2. **Task cap** is the hard ceiling for one task, reserved from the room (and its project/stage allocation) when the task is published.
3. **Unit rate** is the amount paid for one accepted unit of output. A task may define a unit label (for example: video, image, translation page, delivered item) and a per-unit rate.
4. **Fixed rate** remains supported. For multi-executor fixed tasks, the task cap still bounds total accepted payouts.

All money is stored as integer kopecks. The backend must enforce caps transactionally; UI-only checks are insufficient.

## Assignment and review model

- A task has a configurable maximum number of executors; default is 1 for backward compatibility.
- Each executor gets an independent assignment record and lifecycle: claimed, in progress, submitted, revision, accepted/rejected, payout confirmation, and dispute.
- The task's overall state is derived from its assignments; one executor's submission or review must not block other active assignments.
- The task creator reviews each assignment independently.
- For piece-rate tasks, the executor submits a requested quantity. The creator approves the payable quantity when accepting the submission.
- Payable amount = approved quantity × unit rate × applicable quality factor, rounded using the existing monetary rounding rules.
- For fixed-rate tasks, the payable amount is the agreed fixed reward per accepted assignment, subject to the remaining task cap.

## Budget invariants

- At publication, reserve the task cap (not an unbounded sum of possible executor claims) from the room and applicable project/stage budget.
- Every accepted payout atomically checks: cumulative task spending + this payout <= task cap; and room/project/stage caps remain valid.
- A claim cannot promise funds beyond the task's remaining cap. If remaining capacity is exhausted, no further claims are allowed.
- When a task is closed/cancelled, release unused task reserve back to the room and project/stage scope; preserve already spent amounts.
- Do not release the entire task reserve on the first accepted executor. Partial acceptances must retain enough reserve for remaining assignments.
- Payout confirmation/dispute is per assignment, not per task.

## Data migration and compatibility

- Additive migration only; do not rewrite or discard existing task/submission/ledger history.
- Backfill one assignment for each legacy task with an assignee, preserving its current status and submission references.
- Legacy tasks without an assignee remain claimable; default executor limit is 1.
- Preserve existing task endpoints as compatibility wrappers where practical; add assignment-specific endpoints for new flows.
- Do not change the production database or run the migration in production as part of this feature.

## Required tests

- Two executors can claim one task when capacity and budget allow.
- Third executor is rejected when capacity is full.
- Each executor submits and receives an independent review decision.
- Accepting one executor does not close the task or release all remaining reserve.
- Unit quantity is validated and creator-approved quantity determines payout.
- Concurrent acceptances cannot exceed the task cap or room/project/stage budget.
- Unused reserve is returned on task close/cancellation.
- Payout receipt confirmation and disputes are isolated per executor.
- Existing one-executor tasks and PR #23 payout flows remain compatible.
