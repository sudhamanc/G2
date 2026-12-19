# ADR-0026: A shared `notifications` component as a pure hub-event consumer with rules-as-data

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-notification-service, HLD stage)
- **Change:** add-notification-service

## Context

OM-PM-80/81 asks internal users (order operations, project managers, program
managers) to be *pushed* attention signals — jeopardy, milestone reached, PO
sent, task due/overdue, at risk — instead of hunting dashboards. The platform
already guarantees the substrate: every state change is published on the
event-hub (TMF688, delivered change `2026-12-05-add-event-hub`) with per-consumer
SQS + DLQ isolation, a transactional outbox with sweeper, and the
idempotent-consumption contract (dedup on `eventId`). No §2.1 baseline
capability exists for notifications; the consolidation roadmap (row 17)
authorizes the new component.

Two constraints shape the shape:

- The platform's ethos is **catalog/rule-driven behavior, not code** (§2.2:
  "New products need catalog data and patterns, not code"). A notification
  registry that needs a deploy per new signal would violate it.
- AGENTS.md §5/§7: fully serverless, scale-to-zero, no VPC, no always-on
  compute, idle cost near zero.

## Decision

Add **`services/notifications/`** as a new shared component (capability
`notifications`) with this shape:

1. **Pure consumer.** The service consumes hub events as a registered TMF688
   listener and modifies no other component's behavior. It never writes to
   other components' stores.
2. **Rules are data.** A `notification_rule` resource (event type or
   deadline-sweep trigger, optional payload filter, channels, recipient
   resolution specifiers, severity, template, enabled flag) lives in Aurora
   DSQL and is managed through a TMF630-style REST API with `Idempotency-Key`.
   Adding or changing a notification is configuration, not code.
3. **Consumer mechanics.** One SQS queue + DLQ (`maxReceiveCount` 5) fed by a
   hub delivery rule; a plain event-driven Lambda (Powertools event handler) —
   no durable execution, because processing is short and stateless. Dedup on
   event id has two layers: a DynamoDB consumed-event marker as the fast-path
   skip, and a DSQL unique key `(source_event_id, recipient_user_id, channel)`
   on the notification row as the authoritative guarantee (a redelivery after
   a partial commit can never create a second notification).
4. **Listener registration is reconciled, not static.** Deploy-time
   registration (CDK custom resource, the pattern orchestration established)
   covers the seeded event types; the service also reconciles the hub listener
   query at runtime whenever an enabled rule references an event type not yet
   covered, so "new event type → enable a rule" stays config-only.
5. **Fan-out on write.** Each recipient gets their own notification row. This
   makes per-user list/unread/mark-read scoping a simple owner-keyed query and
   keeps "a user MUST NOT read another user's notifications" enforceable at the
   data layer (the endpoint derives the recipient from the token subject;
   another user's id is a 404).
6. **Recipient resolution reads live, with no local projection.** Task owner,
   project PM, role holders and user email addresses are read synchronously
   from project-management and identity-access REST APIs over the component's
   M2M identity (client credentials). Showcase volumes make the reads cheap;
   a projection would only add drift risk. Unresolved specifiers produce no
   notification and are recorded for operations diagnosis.
7. **Announcements go on the hub** (`NotificationCreateEvent`,
   `NotificationStateChangeEvent`, through the transactional outbox and the
   shared sweeper) so live UI updates, audit and any future external listener
   ride the same guaranteed path.

## Consequences

- A new component means a new CDK stack, a new M2M client (ADR-0003/0004
  pattern, added to the hub's audience list), new DSQL/DynamoDB tables and one
  new SQS queue + DLQ. All scale-to-zero; idle cost stays ~$0.
- The every-component convention (§2.1: REST + events + MCP tools + ADK
  agent) is honored for REST, events and MCP tools; the component's *own*
  dedicated ADK agent is deferred — the read-only `list_my_notifications` tool
  is consumed by the project-status agent and `galaxy-copilot`, and an agent
  with no persona or chat surface would be dead weight. Recorded here so the
  deviation is visible and challengeable.
- Rule changes take effect without a deploy only if the listener query is
  covered — hence decision 4. If reconciliation fails, rule activation for a
  *new* event type is delayed but nothing is corrupted (registration is
  idempotent and re-attempted).
- Fan-out multiplies rows (one per recipient per channel-source) — bounded at
  showcase scale and by the retention policy set in the detailed design.

## Alternatives considered

- **Fold notifications into event-hub or project-management.** Rejected: it is
  a cross-cutting consumer of events from four components; folding it in
  couples delivery policy to their release trains and blurs ownership.
- **Static CDK listener registration only.** Rejected: adding a rule for a new
  event type would require a deploy, contradicting rules-as-data.
- **One notification row per event with a recipient list.** Rejected: per-user
  scoping, unread counts and the "never another user's data" rule become
  join-and-filter problems; fan-out keeps every read owner-keyed.
- **Local projection of tasks/users for resolution.** Rejected: drift risk for
  a read performed at most a few times per event; live reads fail closed and
  retry through the queue instead.