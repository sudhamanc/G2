# ADR-0043: Plan-item jeopardy is the OR of persisted reason sources

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-four-date-model, HLD stage)
- **Change:** add-four-date-model
- **Applies to:** `orchestration` (plan item, coordinator, sweeper, item execution)

## Context

The delivered `orchestration_plan_item.jeopardy` is a single boolean raised by the durable execution's step timer and by the 5-minute sweeper threshold (`due_date − 0.2 × window`), cleared when `due_date` passes and on completion. The new requirement raises jeopardy on **three more conditions** — forecast later than the SLA basis while not Overdue (slippage), a held order, and an item in fallout — and requires jeopardy to clear when *the condition* ends: forecast on or before the basis, the SLA basis date arriving (the item becomes Overdue), hold released, or the item recovered/completed. It also requires **at most one** event per transition: a timer-raised item must not get a second raise when its forecast slips.

A single boolean cannot answer "which condition is still true" — clearing a hold would wrongly clear slippage jeopardy, and the sweeper could re-raise or never clear.

## Decision

Keep `jeopardy` as the **effective flag** the API, projections and events expose, and derive it as the OR of **persisted reason sources** on the plan item:

- `stepTimer` — the delivered timer / risk-threshold source, its threshold reference moved from `due_date` to `sla_basis_date`;
- `slippage` — computed: `forecast > basis` while the item is not Overdue and not final;
- `hold` — the order (plan) is held;
- `fallout` — the item state is `fallout`.

Rules:

1. `PlanJeopardyRaisedEvent` / `PlanJeopardyClearedEvent` are emitted **only when the effective flag flips**, so a timer-raised item whose forecast slips publishes no second raise; the event reason names the source that caused the flip (`forecast-slippage`, `order-held`, `fallout`, `recovered`, `overdue-basis-arrived`, …).
2. **Time-derived sources** (`stepTimer`, `slippage`) clear when the SLA basis date arrives (the item becomes Overdue) and on completion/recovery; `hold` clears when the hold is released; `fallout` clears when the item recovers or completes.
3. The source set is evaluated inside the same transaction as any other plan-item change (date refresh, completion, hold/release, fallout, sweep), using the shared derivation rules; only transitions write events.
4. The delivered scenarios are preserved: timer raise, clear on due date arrival, clear on completion within the date.

## Consequences

- **Positive:** exactly one event per transition by construction; clearing one condition never cancels another's jeopardy; the effective boolean and the existing API/event shapes stay backward compatible; the model is deterministic and testable.
- **Negative / risk:** one extra set of typed columns (or an opaque source set) on plan items; the delivered sweeper's raise/clear logic and its tests change (threshold keyed to the SLA basis, clears only time-derived sources) — covered by re-pointed tests and new scenarios; `hold` and `fallout` sources couple the evaluation to the plan/order state, which the coordinator already loads in its transaction.
- **Neutral:** no contract change to the jeopardy event types (the reason vocabulary grows); no new durable execution step.

## Alternatives considered

- **A single boolean with no source tracking** — rejected: cannot clear the right condition; would re-raise or fail the "no second event" scenario.
- **Per-source event types** — rejected: duplicative for consumers; the effective-flag transition is the observable behaviour the specs and notifications consume.
- **Keep `due_date` as the jeopardy reference and add slippage separately** — rejected: the requested date is no longer the SLA basis; the delivered sweeper would raise jeopardy against a date the platform no longer measures against.
