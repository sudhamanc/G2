# ADR-0002: Per-registration delivery provisioning (dynamic bus rules + per-consumer queues)

- **Status:** Accepted
- **Date:** 2026-12-04
- **Deciders:** solution-architect (factory: add-event-hub)
- **Change:** add-event-hub

## Context

AGENTS.md §2.4 decides that "each consumer gets its own SQS queue + DLQ
(`maxReceiveCount` 5)" and that consumers are isolated (one consumer's backlog or failures
never delay another's). The `add-event-hub` spec requires that a TMF688 listener
registration with a query over event types/subjects receives **only matching** events, that
unregistration stops delivery, and that each consumer has an isolated delivery queue with a
dead-letter.

The open question is the **mechanism** that binds a registration's query to a per-consumer
queue: create delivery infrastructure per registration, or run a static fan-out component
that routes every event to every consumer and filters in code.

## Decision

A listener registration **provisions its own delivery pipeline**:

- an SQS delivery queue + a dead-letter queue (`maxReceiveCount` 5), and
- an EventBridge bus rule whose event pattern is derived from the registration query
  (event type + subject/`orderid`), targeting that queue.

Unregistration disables the rule (stopping further delivery) and retires the queue. The
consumer processes from its queue via an event source mapping to its consumer function.
Filtering is therefore done natively by EventBridge, and each consumer's queue is
physically isolated.

## Consequences

### Positive

- Native, scale-to-zero filtering — no router compute, no shared failure point, lowest
  delivery latency.
- Physical isolation per consumer satisfies the "one consumer never delays another"
  requirement by construction.
- The registration query maps directly onto an EventBridge rule pattern; no custom
  filtering logic to build, test or drift.
- Unregistration is a clean rule-disable; delivery stops immediately.

### Negative / trade-offs

- The hub mutates AWS state (creates queues/rules) on a user command. Mitigations:
  least-privilege IAM scoped to the hub's own queue/rule namespace, idempotent
  provisioning, explicit retirement on unregister.
- EventBridge custom-bus rule quota is bounded. The showcase has a handful of consumers,
  far below the limit; a future high-consumer scenario would revisit this.
- Queue/rule lifecycle (drain vs. delete on unregister, retention) needs a detailed-design
  decision; the HLD leaves the exact retirement policy to the technical designer.

## Alternatives considered

- **Static fan-out router Lambda.** One rule per event-type pattern routes to a router
  Lambda that reads all subscriptions from DSQL and routes to per-consumer queues. Rejected:
  adds a compute hop and a shared single point of failure, duplicates filtering EventBridge
  already does natively, and makes per-consumer isolation a code concern instead of a
  structural one.
- **One shared queue with per-consumer filters.** Rejected: violates the spec's per-consumer
  isolated-queue requirement and the "a slow consumer does not block others" scenario.
- **FIFO queues grouped by order id by default.** Rejected for this change: AGENTS.md §2.4
  allows FIFO "only where per-order ordering is required," and no consumer here requires it.
  Standard queues by default; a FIFO registration attribute is a later, additive change
  (design decision D6 in the change's design.md).