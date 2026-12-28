# ADR-0037: Time-driven date/status transitions come from each owner's scheduled evaluation

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-four-date-model, HLD stage)
- **Change:** add-four-date-model
- **Applies to:** `orchestration` (existing sweeper) and `project-management` (new evaluator Lambda)

## Context

At-Risk and Overdue are derived from the clock as well as from events: a basis date passes, an item enters or leaves the at-risk window, or the at-risk window configuration changes. These transitions have **no upstream event** — the date did not change; the clock did. The specs require that Overdue is derived (never entered), that an Overdue item clears At-Risk and slippage jeopardy on transition, that a derived status change is announced once, and that reads are accurate.

Constraints: no execution lives at order level (§2.2); per-item durable timers for a date property would be the wrong tool (ADR-0027 rejected that pattern for task due dates); a component must never read another component's tables (DSQL skill); the platform already runs `orchestration`'s sweeper on EventBridge Scheduler every 5 minutes; `project-management` has no scheduled job yet; EventBridge Scheduler and a scale-to-zero Lambda add no idle cost.

## Decision

Each component evaluates its own rows on a **5-minute schedule**:

1. **`orchestration`** extends its existing sweeper (`orchestration.sweeper`, rate 5 min) with a derived-date pass over in-flight plan items: evaluate At-Risk, Overdue and jeopardy sources with the shared pure rules, persist only changed values, write outbox events in the same transaction. The same pass **reconciles** the committed/requested dates and the acceptance/lead-time snapshot of active plans by reading the product order once per active order — the safety net for a missed date-change event and the lazy backfill for plans built before this model.
2. **`project-management`** adds a new scheduled Lambda (`project-management` evaluator, rate 5 min, in its own stack with its own least-privilege role: DSQL connect, scoped SSM read, publisher secret read) that evaluates incomplete site services and milestones, persists changes and writes outbox `SiteStateChangeEvent` / `MilestoneStateChangeEvent` on transitions only.
3. **Both are pure diffs** — evaluation is idempotent, overlapping or restarted runs converge, and events are emitted only when a stored value changes.
4. **Reads recompute the same rules** at request time from stored facts and the current clock/config, so a single-resource read is exact and writes nothing; the persisted columns back the collection filters (milestone `derivedStatus` filter) and the announcement trail, bounded to ≤ one interval of staleness.

## Consequences

- **Positive:** no durable-execution proliferation; owners keep their data; both sweeps scale to zero (no hourly charge); EventBridge Scheduler invocations and SSM reads are free-tier; the orchestration reconciliation also repairs missed events and pre-existing orders without a data migration.
- **Negative / risk:** stored derived status, filters and announcements can lag a boundary by up to the 5-minute interval (reads stay exact; stated in the NFRs); the orchestration sweep gains one order read per active order per pass (bounded by showcase volumes); a widened at-risk window can produce a burst of transition events (one per affected item, bounded by the order's items).
- **Neutral:** no contract or schema change beyond the columns; the delivered sweeper's schedule and target shape are reused; the existing orchestration sweeper behaviour (jeopardy threshold, re-invoke) is preserved with its date reference moved to the SLA basis.

## Alternatives considered

- **A single shared sweeper reading both components' tables** — rejected: violates per-component data ownership and couples two stacks.
- **Per-item durable timers or waits** — rejected: weeks-long executions per date property, and the order-level durable execution is forbidden.
- **project-management exposing an evaluator endpoint that orchestration's sweeper calls** — rejected: an extra hop, a new cross-component write path and unclear failure ownership.
- **Recompute only on read (no scheduled evaluation)** — rejected: events cannot be emitted on transitions and the derived-status filter could not be a stored column.
- **Recompute only on events (no schedule)** — rejected: clock-driven transitions have no event trigger; Overdue would never be derived.
