# ADR-0010: party-account holds read-only reference projections synced by pull from the systems of truth

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** solution-architect (factory: add-party-account, HLD stage)
- **Change:** add-party-account
- **Applies to:** `party-account` now; sets the pattern for every future
  reference/projection component (inventory-sync local projection,
  billing-bridge account references, project-management attribution)

## Context

AGENTS.md §1.1 decides that Galaxy **updates** the sources of truth (customer/
party, inventories) and **does not own them**. The `party-account` component
(TM629 Customer, TMF632 Party, TMF666 Account) must nevertheless make
customers, party roles and billing accounts **resolvable** — orders carry
`relatedParty` and `billingAccount` references that no component can look up
today, and billing-bridge (roadmap change 4), project-management (change 6)
and the UIs need a customer registry to resolve against.

Three questions had to be decided before the component could be built:

1. **Ownership model.** Does Galaxy author party data (full TMF629/632/666
   CRUD), or hold references to the systems of record? Full CRUD would
   contradict §1.1 and make the "Galaxy does not own sources of truth" claim
   false; the board (m-0301) already scoped the component as read-only, but
   the *mechanism* — how references enter and stay current — was undecided.
2. **Sync mechanism and failure semantics.** Party data must stay current
   with the source of truth, but a source-of-truth outage must never corrupt
   or drop references, and staleness must be detectable. No delivered
   component has a sync mechanism to reuse.
3. **Event policy.** TMF632 publishes standard party-role event names;
   TMF629/TMF666 publish no standard event names in the versions used. Which
   changes announce themselves on the hub, and which stay observable through
   data?

Getting these wrong is costly later: inventory-sync (change 3) and
billing-bridge (change 4) will face the same projection questions, and an
ad-hoc per-component choice would multiply inconsistencies.

## Decision

1. **Read-only projection; sync is the only write path.** The component
   exposes TMF629 `customer`, TMF632 `partyRole` and TMF666 `account`
   resources as **list/get only** — no create, patch or delete. Every
   projected reference carries its `external_id` (the system-of-record
   identifier, unique per system of record), its `system_of_record`
   identifier, and a `last_synced_at` timestamp. Galaxy never authors party
   data; all data enters through sync.
2. **Pull-based sync, scheduled + on-demand, one routine.** A scheduled
   EventBridge Scheduler sweep (interval = deployment configuration) pulls the
   full source listing and upserts the projection; an on-demand refresh
   (sync REST + async queue entries sharing one idempotent handler,
   admin-gated) runs the same routine scoped to one customer or all,
   synchronously within the request. The source-of-truth endpoint is
   environment configuration (a fixed base URL from stack config) until the
   integration hub delivers the system registry — swapping the party
   simulator for a live system is then a configuration change.
3. **Failure isolation via sync-run records.** Every sync run writes a
   `party_sync_run` record (trigger, scope, status, reason, counts). A failed
   run leaves **all** references untouched — last-known-good survives — and
   records the failure; the next scheduled run retries. Sync upserts only: a
   reference absent from a later source listing is never deleted or dropped.
   Staleness is observable through `last_synced_at`.
4. **Event policy: TMF632 party-role events only.** A sync that introduces a
   new party role publishes `PartyRoleCreateEvent`; a sync that changes an
   existing party role's attributes publishes
   `PartyRoleAttributeValueChangeEvent` — each written to the component's
   transactional outbox in the same DSQL transaction as the projection write
   (the m-0027/D9 component-prefixed-table convention). Customer and account
   reference changes publish **no** hub event (TMF629/TMF666 publish no
   standard event names in the versions used); they are observable through
   the reference's `last_synced_at` and the sync-run record.

## Consequences

- **Positive:**
  - The component is consistent with §1.1: Galaxy holds references, never
    ownership; the live-system swap stays configuration-only, which is the
    showcase's core claim.
  - The sync-run ledger makes failure and staleness **observable**, which is
    exactly what the spec scenarios require (failed sync keeps last-known-
    good; staleness detectable; retry on next schedule).
  - The pattern is reusable: inventory-sync's local projection and any future
    reference component repeat the shape (projection tables + sync-run
    records + pull sync + outbox for whatever the TMF spec names events for).
  - No durable executions, no new platform machinery; idle cost stays ≈ $0.
- **Negative / accepted:**
  - The pull is a full listing at showcase scale (≤ a few hundred customers);
    a real enterprise source with change-tracking would need an incremental
    pull — a connector concern for the integration-hub era, visible through
    the sync-run record, not a spec concern.
  - Customer/account changes are not event-visible; consumers that need
    change notification for them must poll or wait for a future spec that
    names such events.
  - Scheduled and on-demand syncs can overlap; upserts are idempotent and
    events dedupe on `eventId`, so overlap is effect-free.

## Alternatives

- **Full TMF629/632/666 CRUD ownership.** Rejected: contradicts AGENTS.md
  §1.1 ("Galaxy updates them and does not own them") and the board's scope
  resolution (m-0301); it would also make the simulator→live swap a data
  migration instead of a configuration change.
- **Event-driven sync (the source of truth pushes changes).** Rejected: the
  party simulator (and most real party systems) do not push; pull is the only
  transport both simulator and a live system can share without new machinery.
  The integration hub's callback transport can be added later behind the same
  sync routine.
- **A durable execution per sync run.** Rejected: sync is seconds-long,
  single-shot work; a plain Lambda with a run-record ledger is simpler and
  adds no durable-execution surface (the 1-year rollover and callback
  machinery exist for plan items, not for this).
- **Deleting references that disappear from the source listing.** Rejected:
  a transient source failure or a partial listing would silently drop
  resolvable references mid-order; last-known-good retention with visible
  staleness is the safer failure mode for a reference layer.
- **Publishing hub events for customer/account changes too.** Rejected:
  TMF629/TMF666 publish no standard event names in the versions used, and
  inventing event names would drift from TMF conformance; the spec explicitly
  requires the timestamp/sync-run observability instead.