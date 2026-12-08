# ADR-0012: Short-lived external-system update lifecycles (inventory updates) run as plain Lambdas with a reconciliation sweeper, not durable executions

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** solution-architect (factory: add-inventory-sync, HLD stage)
- **Change:** add-inventory-sync
- **Applies to:** `inventory-sync` now; sets the pattern for `billing-bridge`
  (full-platform change 4, NRM charge start/stop) and any future
  send-and-confirm update against an external system

## Context

AGENTS.md §2.2 rule 3 makes **each plan item** one AWS Lambda Durable Functions
execution — weeks-long, callback-driven, with the 1-year rollover guardrail.
That is the right shape for fulfillment work owned by orchestration.

The inventory-update lifecycle (add-inventory-sync) is a different shape:

1. **Duration.** An inventory update is seconds-to-minutes: dispatch to the
   source of truth, confirmation (sync response, callback, or poll), then done.
   Even the worst scripted scenario (`late-confirm`) resolves within minutes.
   It is not weeks-long work, and the 1-year durable limit is irrelevant.
2. **Ownership.** Board decision m-0301 assigns the lifecycle to
   `inventory-sync`, not to the plan item: the fulfillment step submits an
   instruction over sync REST or the async channel, and inventory-sync owns
   accept → dispatch → confirm/retry/fallout → projection. The instruction is
   **not** a plan item, so the plan-item durable-execution machinery does not
   apply to it.
3. **The hub's callback machinery is built for durable waits.** The
   integration hub's callback receiver completes a *durable callback* — the
   plan-item `wait_for_callback` pattern. A non-durable component waiting on a
   confirmation would have to stand up its own correlation and timeout logic
   anyway.
4. **The same shape is coming again.** billing-bridge (change 4) sends charge
   start/stop to NRM and waits for confirmation with bounded retries and
   fallout — structurally identical. An ad-hoc per-component choice would
   multiply inconsistencies (the same lesson ADR-0008 recorded for simulators).

The open question is **what runtime drives the instruction lifecycle**: a
durable execution per instruction, an SQS delay-queue retry chain, or plain
Lambdas plus a scheduled reconciliation sweeper.

## Decision

**The inventory-update lifecycle runs as plain Lambdas plus a scheduled
reconciliation sweeper — not a durable execution.**

- **Accept** (sync REST or async SQS, one idempotent handler) commits the
  instruction `accepted` + the projection's pending entry + the outbox event in
  one DSQL transaction, then attempts **inline dispatch** through the
  integration hub (bounded by the registry read timeout).
- **Confirm** is a guarded transition (`sent → confirmed`) fed by any of three
  paths: the sync response, the hub's signed internal callback, or the
  sweeper's poll. The projection and the state-change event update in the same
  transaction; redelivery is a no-op by the state guard.
- **A reconciliation sweeper** (EventBridge Scheduler, ~1-minute cadence) scans
  `sent` instructions past the confirmation deadline and, per instruction:
  polls the source of truth first (polling fallback for late confirmations),
  then re-dispatches with the **same idempotency key** while the bounded retry
  policy allows, then marks `failed` + records a fallout item when the policy
  is exhausted. Operator retry resets the attempt count and re-enters the same
  path.
- **Retry ownership stays layered** (AGENTS.md §2.4): inventory-sync owns the
  bounded retry policy; the hub connector does at most one immediate connection
  retry; SQS redrive covers the async intake channel only. Never two layers at
  once.

## Consequences

### Positive

- **Right-sized runtime.** No durable-execution history, no 1-year rollover
  machinery, no callback-completion plumbing for work that finishes in minutes;
  idle cost stays at $0 (Lambda + one Scheduler rule, both usage-based).
- **One uniform failure path.** Timeout, rejection, late confirmation and
  operator retry all converge on the same guarded transition + sweeper logic —
  testable without the durable local runner.
- **Reusable pattern.** billing-bridge (change 4) and any future
  send-and-confirm integration repeat the shape: accept → dispatch → confirm
  (response/callback/poll) → bounded retry → fallout → projection.
- **Layered retry preserved.** The sweeper is the single retry owner for the
  lifecycle; the hub and the queue keep their own, non-overlapping layers.

### Negative / accepted

- **Timeout detection is bounded by the sweeper cadence** (~1 interval +
  backoff), not instant. Accepted at showcase scale; the sync-response and
  callback paths have no such delay, and the cadence is configuration.
- **The sweeper is a second writer** on the instruction table (confirmation vs
  retry vs cancel races). Mitigated by the guarded transitions and py-common's
  bounded OCC retry — a lost race becomes a clean no-op or 409, never a double
  projection change or double event.
- **No per-instruction execution history** for debugging. The instruction row
  (attempts, last error, timestamps) plus structured logs and the outbox
  archive carry the audit trail; accepted for minutes-scale work.

## Alternatives considered

- **A durable execution per instruction.** Rejected: the machinery (callback
  completion, 1-year rollover, execution history) is designed for weeks-long
  plan-item work; for minutes-scale updates it adds cost, complexity and a
  second retry owner (durable step retries would collide with the bounded
  policy) for no benefit.
- **SQS delay-queue retry chain** (re-send on a delay queue per attempt).
  Rejected: retry state scatters across queues; the polling fallback, the
  confirmation deadline and operator retry all become hand-rolled per queue;
  the instruction table would no longer be the single source of lifecycle
  truth.
- **Wait on the hub's durable callback** (treat the instruction like a
  plan-item wait). Rejected: couples a non-plan-item lifecycle to the
  durable-callback machinery, and inventory-sync would own durable-execution
  infrastructure for work the sweeper already handles uniformly.