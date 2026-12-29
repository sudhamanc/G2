# ADR-0020: Plan-item durable execution lifecycle — named-execution idempotency, one control/result callback per wait, generation rollover

- **Status:** Accepted
- **Date:** 2026-12-11
- **Deciders:** solution-architect (factory: add-orchestration, HLD stage)
- **Change:** add-orchestration
- **Applies to:** `services/orchestration` plan-item durable executions and the
  plan coordinator; reuses the delivered hub durable-completion primitive
  (ADR-0017)

## Context

Orchestration is the first component in Galaxy to use AWS Lambda Durable
Functions (AGENTS.md §2.2 rule 3, §5, §8.3). The decided architecture: **one
execution per plan item** — never one at order level, so orders can stay open
past 12 months — and a plain event-driven coordinator that starts newly
eligible items. Three mechanics are new to the repository and irreversible once
simulators and UIs are built against them:

1. **Duplicate starts.** The coordinator marks an item eligible and invokes the
   durable function; a crash, a redelivered event or a reconciliation pass can
   invoke twice. The execution must be idempotent per (item, attempt), and the
   SDK's mechanics for that are not yet pinned anywhere in the repo.
2. **Two completion sources on one wait.** A plan item waits for an external
   system (completed by the integration hub through the delivered durable
   primitive, ADR-0017) **and** for human/control commands from the coordinator
   or Studio (cancel, amend, retry, skip — fallout actions). Both must be able
   to complete the same wait, and the result must be unambiguous.
3. **The 1-year limit.** A plan item's wait can approach the durable-execution
   limit; the item must persist its state and restart as a fresh execution
   without losing its place in the plan, while the plan's **revision**
   generation (board decision m-1100: one plan per service order = one product
   order revision, each accepted revision increments the generation) is a
   different counter with a different meaning.

## Decision

**1. Named-execution idempotency, with the coordinator's state guard as the
primary defense.** The coordinator starts an item by marking it `running` in
the same DSQL transaction that writes its outbox row (a state guard: an item
already `running` for the current generation/attempt is never started again),
then — after commit — asynchronously invokes the plan-item function (qualified
alias `live`) with **execution name
`<planItemId>-g<executionGeneration>-a<attempt>`**, so a duplicate invoke is a
no-op at the Lambda layer. If a crash leaves an item `running`-unconfirmed, the
scheduled sweeper re-invokes it; the name and the state guard make the
re-invoke safe. The exact named-execution mechanics are pinned in the LLD
against the current SDK docs (Context7) before any SDK call is written.

**2. Two generation counters.** `orchestration_plan.generation` is the
**revision** generation (incremented on each accepted revision; audit row per
revision). `orchestration_plan_item.execution_generation` counts execution
restarts of that item (rollover and restarts) and is what the execution name
uses. Conflating them would let a revision re-open an already-started item or
let a rollover collide with a revision's name.

**3. One active callback per wait point, carrying result or control.** Each
wait exposes exactly one callback. Its payload is
`{kind: "result", …}` — delivered by the integration hub completing the
durable wait via the `callbackId` passed on `/invoke` (ADR-0017 durable mode,
exactly-once through the hub's correlation store) — or
`{kind: "control", command: "cancel|amend|retry|skip"}` — delivered by the
coordinator or a fallout action through
`SendDurableExecutionCallbackSuccess/Failure` (the item row carries the current
execution ARN and callback identifier, written by the execution itself).
**First completion wins**; a late or duplicate completion is a no-op (the hub
already guarantees this for system callbacks; the coordinator checks item state
before sending a control command and treats a lost race as a no-op).

**4. The 1-year rollover guard.** Before each wait, the execution caps it at
`365d − elapsed − 7d margin`. If the cap would be reached, the execution
persists its state on the item row, invokes itself at
`execution_generation + 1` (fresh execution name), and finishes as
`rolled_over`. The coordinator treats `rolled_over` as continuation: no
dependent start, no upstream report, no re-publish — the plan shows the item
still running with no duplicated work.

**5. Layered retries, never doubled.** Durable step retries live inside the
execution (the pattern's retry policy); SQS redelivery covers consumer-side
transient failures only; when step retries are exhausted the item goes
**straight to fallout** (task row + `PlanItemFalloutEvent` in one transaction,
then a wait for the operator's control callback). A given failure is therefore
always retried in exactly one layer.

## Consequences

### Positive

- **Orders past 12 months keep progressing** — no execution and no coordinator
  state is tied to an order's age; the plan is data, the coordinator is
  event-driven, and items roll over their waits.
- **Duplicate starts are structurally impossible to double-execute** — state
  guard + execution name + hub idempotency keys (`<planItemId>-a<attempt>`)
  each independently prevent it.
- **One completion primitive for machines and humans** — the hub and Studio
  reuse the same wait; no second notification channel, no polling for control.
- **Self-healing** — a lost start is recovered by the sweeper; a lost publish
  by the outbox sweeper; a lost callback by the polling fallback.

### Negative / trade-offs

- The execution-name idempotency assumption must be verified against the
  current SDK before build (LLD, Context7). Accepted: the state guard is the
  primary defense, so a wrong assumption degrades to a recovered duplicate, not
  a lost or doubled item.
- `rolled_over` items add an internal state and a self-invoke permission.
  Accepted: it is the only way to honor the 1-year limit without losing an
  item's position.
- The coordinator must hold `SendDurableExecutionCallback*` on the plan-item
  function. Accepted: least privilege scoped to that one function ARN; the
  alternative (a relay Lambda) adds a component for no security gain.

## Alternatives considered

- **Order-level coordinator execution** (one durable execution per order
  driving all items). Rejected: banned by AGENTS.md §2.2 — orders stay open
  past 12 months, and a single execution couples every item's lifetime to the
  order's.
- **Step Functions instead of Lambda Durable Functions.** Rejected: the stack
  is decided (AGENTS.md §5) and the per-item execution model with
  `wait_for_callback` is the decided pattern.
- **One shared execution with child executions per item.** Rejected: replay
  coupling and a shared 1-year horizon; a child's failure would replay the
  parent, and the parent's rollover would restart every child.
- **Polling-only completion** (no callbacks; the coordinator polls item state).
  Rejected: breaks the callback promise of the integration-hub spec and the
  demo, and adds latency equal to the poll cadence.
- **Control commands via a queue per item.** Rejected: per-item queue
  provisioning at runtime, and the same exactly-once semantics the single
  callback already gives with the state guard.

## Addendum (LLD fix cycle, add-orchestration threat model TM-ORCH-02)

Decision 3's phrase "the coordinator checks item state before sending a
control command and treats a lost race as a no-op" described an **optimization
only**: between that check and the callback landing, the item can complete and
cross PONR — a TOCTOU the monotonic `past_ponr` fact exists to prevent, and
one that would otherwise let a cancel/amend saga run past the point of no
return. The guarantee therefore lives in the **execution**, not the
coordinator: on receipt of **any** control callback the execution
re-validates it against its own current phase and PONR position (loaded in
`load-context`) before acting — `cancel`/`compensate`/`amend` rejected when
the item is at/past PONR or already completed; `retry`/`skip` accepted only in
their applicable wait phase; an invalid command is a **no-op + audit, never a
state change** (the execution re-enters the same wait with a fresh callback
id). The coordinator pre-check stays as written — an optimization that makes
the rejection path rare. The full rule table is pinned in
`openspec/changes/archive/2026-12-12-add-orchestration/design.md` › Detailed design › Workflows ›
Control-callback validation. No other decision of this ADR changes.