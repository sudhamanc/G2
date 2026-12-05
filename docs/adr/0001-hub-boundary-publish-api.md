# ADR-0001: Publishing goes through a hub-boundary publish API, not direct PutEvents

- **Status:** Accepted
- **Date:** 2026-12-04
- **Deciders:** solution-architect (factory: add-event-hub)
- **Change:** add-event-hub

## Context

AGENTS.md §2.4 decides that an Amazon EventBridge custom bus is the TMF688 event hub and
that events are written to the transactional outbox and "published right after commit."
The `add-event-hub` spec delta additionally requires that an event envelope missing a
required field (`type`, `source`, `subject`, `correlationid`, `orderid`) "MUST be rejected
**at the hub boundary** with an error naming the missing field," and the planned baseline
adds that the rejection is "reported to the publisher, not silently dropped."

EventBridge accepts any well-formed `PutEvents` call. It does **not** validate the
CloudEvents envelope semantics Galaxy requires (naming convention, required extensions),
and it has no mechanism to reject an event and return a named-field error to the caller.
So there must be a component in the publish path that validates and can reject.

## Decision

Components publish by calling an **internal hub publish API** (an event-hub endpoint,
authenticated with M2M client credentials). That endpoint validates the CloudEvents 1.0
envelope — naming convention and required extensions — and only then performs `PutEvents`
on the custom bus. On validation failure it returns a TMF-shaped 400 naming the missing
field, and the event is never put on the bus. The outbox sweeper republishes through the
same validated path.

This is the **only** write path to the bus. `py-common`'s `Publisher` protocol is backed
by this hub publish implementation (the "EventBridge impl arrives in change 4" stub).

## Consequences

### Positive

- A single, enforceable validation point for the platform envelope contract; malformed
  events can never reach any listener.
- The rejection is reported to the publisher with a named missing field, satisfying the
  spec exactly.
- The outbox sweeper and the immediate publish share one code path, so recovery behaves
  identically to the first attempt.
- Keeps the bus write path auditable and rate-limitable in one place.

### Negative / trade-offs

- Every publish adds one synchronous HTTP hop before `PutEvents`. Accepted: it is off the
  critical path (the outbox row is already committed) and failures are absorbed by the
  sweeper (at-least-once delivery + consumer dedupe).
- The hub becomes a dependency of the publish path. Mitigated by the outbox + sweeper: a
  hub outage delays, never loses, an event.

## Alternatives considered

- **Publishers call `PutEvents` directly; validation lives in `py-common`.** Rejected: the
  error would originate in the library, not the hub, so the spec's "rejected at the hub
  boundary" would not hold, and the hub could not reject anything.
- **EventBridge schema enforcement on the bus.** Rejected: schema enforcement validates
  the event `Detail` payload against a registered schema; it cannot enforce the CloudEvents
  envelope extensions (`correlationid`/`orderid`) or return a named-field rejection to the
  publisher.
- **A validation rule/route that dead-letters bad events after the fact.** Rejected: the
  event would already be on the bus and possibly delivered before rejection; the spec
  requires rejection **before** delivery.