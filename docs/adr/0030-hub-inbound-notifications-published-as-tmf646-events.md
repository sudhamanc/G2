# ADR-0030: Integration-hub inbound notifications — a distinct ingress route, published as TMF646 events under the hub source

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-appointment-flowback)
- **Change:** `add-appointment-flowback` (OM-PM-51, roadmap row 20)

## Context

OM-PM-51 requires that an appointment scheduled in an external fulfillment
tool flows back as events into the single PM view. The delivered
integration hub (`2026-12-08-add-integration-hub`) has exactly one inbound
surface — the callback receiver at `POST /callbacks/{systemId}` — whose job
is to *resolve waiting work*: it authenticates with the per-entry callback
config (HMAC timestamped with a 5-minute replay window, or OAuth bearer),
looks the delivery up in the `systemId#externalRef` correlation store, and
completes a durable wait (or answers 202-and-audit when nothing waits). That
design also decided explicitly that **the hub emits no bus events** (its D13)
and holds no outbox table.

An appointment notification is a different kind of inbound traffic: it is
unsolicited — nothing in Galaxy waits on it — and it must reach
`project-management` as a platform event. Routing it through the callback
receiver would (a) force an unmatched external reference down the delivered
202-audit path where it would never publish, and (b) overload one route with
two incompatible lifecycles. Publishing new events requires the hub to become
a producer for the first time, which drags in the platform's publish
machinery: the enforced envelope contract
(`source = urn:galaxy:<component>`, `type = galaxy.<component>.<EventType>` —
regex-enforced in `services/event-hub/src/event_hub/publish.py`), the Cedar
`publishEvent` permit bound to the claimed source component, and the
transactional-outbox + sweeper guarantee for at-least-once publication.

The change's spec deltas require: a per-system inbound notification endpoint
authenticated with the delivered callback rules; mapping through the
system's *active* mapping with no redeploy; exactly one event per accepted
notification (`AppointmentCreateEvent` / `AppointmentStateChangeEvent`) with
the hub as source and `systemid` / `externalid` / `correlationid`
extensions; rejection of unregistered systems (404) and mapping failures
(4xx + audit) without publishing; and no second event on re-delivery of an
identical notification.

## Decision

1. **A distinct ingress route.** Inbound appointment notifications arrive at
   `POST /notifications/{systemId}` on the hub API — authenticated with the
   entry's existing callback verification config (same helper, same replay
   window), but with **no correlation lookup**: the notification announces a
   fact, it does not complete a wait. Unregistered system → 404; bad or stale
   signature → error; both logged with the correlation id, nothing mapped,
   nothing published.
2. **Additive registry declaration + `notification` mapping direction.** A
   registry entry gains an optional inbound-notification declaration naming
   its mapping (one channel per system in v1); `hub_mapping.direction` gains
   the value `notification` via the delivered enum-extension precedent
   (hub migrations 0013–0015 dropped and recreated the kind CHECK to add
   `agreement`). The delivered mapping lifecycle (`proposed → active →
   retired`, activation without redeploy) is reused unchanged. Existing
   entries stay valid; this deviates from the proposal's "no registry model
   change is needed" assumption, which the delivered operation vocabulary
   (calls the hub *makes*, completion modes `callback|sync|poll`) cannot
   satisfy.
3. **The hub becomes an event producer, scoped to flowback.** A `hub_outbox`
   table (delivered outbox schema) is registered in `GALAXY_OUTBOX_TABLES`
   (event-hub code unchanged; per-table containment tolerates it pre-deploy);
   the hub publishes through the delivered boundary (`POST /publish`, M2M)
   under a new publisher binding — an M2M client for `integration-hub` plus a
   Cedar `publishEvent` permit with `sourceComponent=integration-hub`.
   Envelope: `type = galaxy.integration-hub.AppointmentCreateEvent |
   AppointmentStateChangeEvent`, **`source = urn:galaxy:integration-hub`**
   (the boundary regex rejects the proposal's literal `galaxy.integration-hub`;
   the enforced form preserves the decision's intent — hub-as-source
   disambiguates from project-management's own events), `subject` = the
   external appointment reference, extensions `systemid`, `externalid`,
   `correlationid`; no `orderid` (the event names contain no `Order`).
4. **Exactly-once publication.** The hub records every notification in an
   append-only `hub_notification` audit table whose unique key is the
   dedupe triple `(system_id, external_ref, notification_id)` — the
   notification id is extracted by the active mapping — committed in the same
   DSQL transaction as the `hub_outbox` row. Re-delivery of an identical
   notification hits the unique key and is acknowledged without a second
   event; acceptance with a failed immediate publish answers retryable 5xx
   and converges on exactly one event (dedupe row exists, outbox row awaits
   the retry path or the sweeper). Mapping failures are audited
   (`outcome=rejected_mapping`) and never produce an outbox row.

## Consequences

- **Positive:** the delivered callback receiver and its scenarios are
  untouched — two ingress lifecycles, two routes, one auth helper. The hub's
  first publish reuses every delivered platform guarantee (envelope
  validation, Cedar-bound source, outbox + sweeper, consumer `eventId`
  dedupe), so at-least-once delivery and effect-once consumption need no new
  machinery. Mapping edits (including dropping/keeping fields) take effect
  with no deploy, as the spec requires.
- **Positive:** the audit table doubles as the operations record of every
  notification received, with outcomes — the spec's audit requirements fall
  out of the dedupe mechanism rather than a parallel store.
- **Negative:** the hub now has producer responsibilities (outbox, publisher
  secret, publish wiring) that its delivered design deliberately avoided.
  Accepted: the flowback requirement cannot be met without publishing, and
  the publisher identity pattern is the delivered one (ADR-0003/0004), so the
  added surface is small and conventional.
- **Negative:** `subject` is the external reference, not a Galaxy resource
  id — two id spaces coexist (the Galaxy appointment id exists only
  downstream). Accepted: the `externalid` + `systemid` extensions and the
  carried `correlationid` tie them, and the PM's announcements use the
  Galaxy id as subject per the delivered convention.
- **Risk:** an external system that sends no stable notification id could
  defeat the dedupe triple by re-sending with a fresh id. Mitigation: the
  mapping contract requires a stable identity (derive one when the vendor
  sends none — LLD), and the PM side remains effect-idempotent on the
  (system, external ref) match even if a duplicate event slips through.

## Alternatives considered

1. **Reuse `POST /callbacks/{systemId}` with a payload discriminator.**
   Rejected: overloads complete-a-wait with announce-a-fact in one route;
   unmatched refs would take the delivered 202-audit path and never publish;
   the delivered callback scenarios would become harder to reason about.
2. **Bespoke non-TMF event names for the hub leg (e.g.
   `ExternalAppointmentBookedEvent`).** Rejected (board m-1484, adopted):
   breaks the TMF event-name convention (AGENTS.md §8.1) and forces new
   consumer contract names for what is semantically the TMF646 lifecycle.
3. **Hub forwards the raw vendor payload and project-management maps it.**
   Rejected (board m-1484, adopted): mapping ownership belongs to the hub
   per AGENTS.md §2.3; per-system vendor shapes would leak into the PM
   component and defeat the no-redeploy mapping lifecycle.
4. **Direct `PutEvents` from the hub, bypassing the publish boundary.**
   Rejected: the boundary is where envelope validation and the
   source-component authorization live; bypassing it would create a second,
   unvalidated publication path and weaken the platform contract.
5. **No registry change — express the channel as an operation with
   completion mode `callback`.** Rejected: the operation vocabulary describes
   calls the hub makes; an unsolicited inbound channel is not one, and the
   contract's completion-mode enum has no value for it.