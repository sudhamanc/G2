# Proposal

## Why

Every component in Galaxy emits events and every UI, coordinator and consumer relies on them, but today there is no event backbone: no TMF688 hub/listener registration, no bus with per-consumer delivery guarantees, no outbox recovery and no dead-letter redrive. The roadmap (change 4 of platform-foundations) makes this the last foundation piece, and the order walking skeleton that follows will ride directly on it — so the hub must deliver reliable, idempotent, correlation-preserving event flow before that change starts.

## What Changes

- Introduce the delivered `event-hub` capability, replacing its planned baseline with observable behavior:
  - **TMF688 hub and listener registration:** consumers register a listener with a callback and a query over event types/subjects (`POST /hub` → 201 with subscription id), list registrations, and unregister (`DELETE /hub/{id}`); only matching events are delivered; unregistration stops further delivery. Commands are idempotent (`Idempotency-Key`) and validated against the TMF error model.
  - **Event envelope convention:** every event on the bus is a CloudEvents 1.0 envelope with `type` = `galaxy.<component>.<TmfEventType>`, `source` = publishing component, `subject` = resource id, and the extensions `correlationid` and `orderid`; envelopes missing any of these are rejected at the hub boundary with an error naming the missing field, never silently dropped.
  - **Per-consumer isolated delivery with dead-letter:** each registered consumer gets its own delivery queue; a message that fails processing `maxReceiveCount` 5 times moves to that consumer's dead-letter instead of retrying forever; one consumer's backlog or failures never delay another's delivery.
  - **Outbox sweeper:** events are written to an outbox in the same transaction as the state change that produced them; a scheduled sweeper republishes anything left unpublished after a bounded delay, without causing duplicate effects at consumers.
  - **Idempotent consumption:** consumers deduplicate on the event's `eventId`, so redelivery (queue redelivery, sweeper republish, redrive) never applies an effect twice.
  - **Dead-letter redrive:** an authorized operator can list, inspect and redrive dead-lettered messages back to the consumer's queue; every redrive is recorded with operator, time and message id (the API surface the Studio operations cockpit will use).
  - **Authentication and authorization from day one:** every hub API requires a valid access token (Cognito JWT) and a policy-service decision (Cedar) from the delivered `identity-access` capability — no anonymous endpoints, per the roadmap assumption; decisions fail closed.
- **Demonstration publisher/consumer pair:** a small test publisher and consumer (not the CPQ/Cosmos/OSO/NRM simulators, per the roadmap assumption) that exercises the full path: publish → deliver → fail 5 times → dead-letter → redrive → dedupe.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `event-hub`: the planned baseline at `openspec/specs/event-hub/spec.md` ("refine on delivery") is turned into delivered behavior. The delta MODIFIES its seven requirements with concrete, testable detail (registration resource shape and paging, the exact `maxReceiveCount` of 5, concrete correlation values, redrive 404/403 outcomes) and ADDS two requirements the baseline left open: listener-registration idempotency/validation (TMF error model) and day-one authentication/authorization (Cognito JWT + policy-service decisions, fail closed).
- `identity-access` and `py-common` are consumed as-is: the former's token enforcement and policy-service authorization requirements already cover the hub's APIs; the latter's outbox/event-envelope behavior is unchanged — the hub is its first production consumer.

## Impact

- **TMF APIs:** TMF688 (Event Management) shapes the hub and listener resources (`POST /hub`, `GET /hub`, `DELETE /hub/{id}`, TMF630-conformant: `id`/`href`/`@type`, paging with `X-Total-Count`/`X-Result-Count`, `fields=`, TMF `Error` schema, `Idempotency-Key` on commands).
- **Contracts:** new `contracts/openapi/event-hub.yaml` (hub/listener registration + dead-letter list/inspect/redrive); new `contracts/asyncapi/event-hub.yaml` describing the platform event envelope (CloudEvents 1.0, `galaxy.<component>.<TmfEventType>` naming, `correlationid`/`orderid` extensions) that every component's AsyncAPI contract will reference.
- **Events:** the hub is the bus itself; it carries other components' TMF events (e.g. `ProductOrderStateChangeEvent`) unchanged. The hub emits no events of its own in this change (see Out of scope).
- **Data:** domain-data records for hub subscriptions and dead-letter redrive audit entries; the outbox lives with each publishing component (py-common's outbox contract), the sweeper reads it.
- **Infrastructure:** event bus, per-consumer delivery queues with dead-letters, scheduled sweeper, and the hub's Lambdas provisioned in the dev environment (us-east-2) via the baseline CDK app; no Amazon MQ/MSK/Kinesis (banned, AGENTS.md §2.4).
- **UIs:** none in this change — the dead-letter list/redrive API is the surface the Studio operations cockpit consumes later; the demo drives it via API calls.
- **Agents/MCP tools:** none in this change.
- **Simulators:** none — the demo uses the small test publisher/consumer pair, not the CPQ/Cosmos/OSO/NRM simulators (roadmap assumption).
- **Downstream consumers:** the order walking skeleton and every later component publish through this hub and consume via per-consumer queues.

## Out of scope

- TMF688 subscription-lifecycle events emitted by the hub itself (`EventSubscriptionCreateEvent` and siblings) — not needed for the demo; revisit when the first real consumer registers.
- The Studio operations cockpit UI and Project Portal event views (later initiatives).
- ADK agents, MCP tool exposure for the hub (agents initiative).
- The CPQ/Cosmos/OSO/NRM simulators and any real external system.
- Per-order FIFO grouping policy beyond "group by order id where per-order ordering is required" (AGENTS.md §2.4) — design-stage decision.
- Cross-region anything, and any always-on compute (AGENTS.md §7/§9).

## Assumptions

- Hub/listener registration is sync REST only (TMF688 shape); an async registration entry point is not needed for the foundation demo and can be added when a consumer requires it.
- The delivered `identity-access` capability provides the JWT authorizer and policy-service authorization the hub APIs use; the hub adds its own Cedar policies for hub operations (register, unregister, redrive) restricted to an operator role.
- The demo publisher/consumer pair is sample data owned by this capability (like the py-common sample handler), not a future component's real code.
- The bounded sweeper delay, queue retention windows and redrive audit retention are design-stage decisions, not spec constraints.
- `maxReceiveCount` is exactly 5 per AGENTS.md §2.4; the spec states the number so the demo can show it.

## Demo story

Act 4 of the foundation narrative: an operator registers a listener against the hub with a query for one order's events (TMF688), and a test publisher emits a `galaxy.product-ordering.ProductOrderStateChangeEvent` carrying `correlationid` and `orderid` — the consumer receives it with both extensions intact, and a duplicate delivery is deduplicated by event id with no double effect. The viewer then watches a deliberately failing message exhaust `maxReceiveCount` 5 onto the consumer's dead-letter, an operator redrive it from the operations API after "fixing" the consumer, and the outbox sweeper recover an event whose immediate publish failed. Finally, an unauthenticated call to the hub is rejected with a TMF 401 — the backbone every later component will emit onto, proven secure from day one.