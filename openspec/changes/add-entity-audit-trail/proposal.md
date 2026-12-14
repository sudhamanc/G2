# Proposal

## Why

Stakeholder requirement OM-PM-95 asks for a full audit trail and history at order, item, site and task level, and OM-NFR-52 asks for an audit trail over orders, tasks, configuration and user actions. Today the platform audits only scattered slices: security-relevant operations (`identity-access`), integration-registry changes (`integration-hub`), model-profile changes (`model-registry`) and a few "recorded for audit" notes in `orchestration`. An auditor who asks "who changed this order item's date, and when?" gets no answer at the business-entity level — the four levels a real audit is asked about (order, item, site, task). This change closes that gap with a homogeneous, queryable entity audit trail across the entities the platform owns.

## What Changes

- Product ordering records an immutable audit entry for every change to a product order and its items: creation (sync and async entry), field updates, state transitions (including the full TMF622 cancellation flow), revisions/amendments, and rejections — with actor (identity plus actor type: human, system or agent), timestamp, changed fields with old and new values, and the request's correlation id.
- Product ordering exposes read-only audit-history collections (TMF630 conventions) per order and per order item, filterable by entity, action, actor and time window, paged with `offset`/`limit` and `X-Total-Count`/`X-Result-Count`, supporting `fields=` selection.
- Project management records and exposes the same trail for the two project-side levels: **site** (attribute changes, readiness/state changes, milestone date changes) and **task** (creation, assignment, status transitions, closure) — plus RAID-item changes — with project scoping (a caller sees only history for entities under customers assigned to them).
- Orchestration records and exposes the trail for the **plan**: plan and plan-item state transitions, operator fallout actions (retry, skip, compensate) with the acting operator, jeopardy raised/cleared, amendment diffs against the running plan (making the existing "the diff MUST be auditable" requirement concrete), and PONR rejections.
- One shared audit-record shape across the three components (entity type and id, action, actor id and type, timestamp, old/new field values, correlation id, order id where applicable) so any trail reads the same way; entries are append-only — no update or delete operation exists anywhere.
- Audit entries are written in the same transaction as the state change they describe (outbox-consistent), are idempotent (a duplicate submission or event redelivery never produces a duplicate entry), and never contain secrets or PII values (values are redacted, e.g. contact phone numbers, recorded as `[redacted]`).

## Capabilities

### New Capabilities

_None — the trail attaches to the capabilities that own the audited entities._

### Modified Capabilities

Strictly additive deltas (ADDED Requirements only); no existing requirement in these capabilities is changed or removed (parallel changes #11, #15, #16, #20 touch `product-ordering` and `project-management` concurrently):

- `product-ordering`: ADDED — audit recording of order and order-item changes (TMF622), and read-only TMF630 audit-history queries for orders and items.
- `project-management`: ADDED — audit recording for sites, tasks and RAID items, and read-only TMF630 audit-history queries scoped to assigned customers.
- `orchestration`: ADDED — audit recording for plans and plan items (state transitions, fallout operator actions, jeopardy, amendment diffs, PONR rejections), and read-only TMF630 audit-history queries for plans and plan items.

## Impact

- **TMF APIs:** TMF622 (product-ordering — audit entries reference ProductOrder/ProductOrderItem; history collections are Galaxy-internal TMF630-style resources), TMF701 (orchestration — plan/plan-item history), TMF646/TMF630 project resources (project-management — site, task, RAID history). New read-only history endpoints follow TMF630 conventions on each component's existing API; no existing resource shape changes.
- **Contracts:** new OpenAPI 3.1 paths under `contracts/openapi/` for the three components' history collections. No AsyncAPI changes — the trail is written transactionally with state changes and needs no new events (see Out of scope).
- **Data:** one new append-only audit-records store per component group (DSQL), written in the same transaction as the audited state change; typed columns for every filter field (entity type/id, action, actor, time) since jsonb is not indexable.
- **UIs:** none changed by this delta. The Studio spec already requires an "audit trail of order and plan changes" in the order-operations cockpit; this change supplies the data and API behind it. A dedicated audit UI is a later showcase polish, not part of this change.
- **Agents/MCP tools:** the project-status and orchestration/fallout agents may expose history reads through their existing MCP tool surface (read-only, same authorization); no new agent.
- **Simulators:** none.
- **Cross-references (unchanged, deliberately):** `identity-access` continues to own security-operation audit (roles, users, denials); `integration-hub` continues to own registry-change audit; `model-registry` continues to own profile audit. This change does not duplicate or replace them.

## Out of scope

- Audit UI screens (Studio cockpit audit tab is already specified in `studio`; a purpose-built auditor view is a follow-up).
- Retention and archival policy (OM-NFR-53, 7-year target, pending legal validation) — entries here are append-only; retention is an operational concern for a later change.
- Publishing audit entries as hub events for external subscribers (no consumer exists yet; the notification service #17 consumes domain events, not audit entries).
- Audit of catalog, integration-registry and model-profile changes — already owned by `product-catalog`/`service-catalog` promotion work (#21), `integration-hub` and `model-registry`.
- Back-filling history for data that existed before this change.

## Assumptions

- The four audited levels in OM-PM-95 map to platform entities as: **order/item** → ProductOrder and ProductOrderItem (product-ordering); **site** → the site entity aggregated under customer projects (project-management); **task** → project tasks and RAID items (project-management), with plan-item history covered by orchestration as the fulfillment-side equivalent of "item".
- Actor identity is the authenticated caller (user id from the access token, or the registered system/agent identity for machine and agent calls); unauthenticated internal steps record the component as actor with type `system`.
- "Site" is the project-management site entity; order `place[]` references the same sites, so item history in product-ordering and site history in project-management join on the site id.
- Redaction list (which characteristic/value fields count as PII) is defined by the field classifications delivered by party-enrichment work (#9); until then a conservative built-in list covers contact and identity fields. This is an implementation detail, not a spec-level unknown.
- History reads inherit each component's existing authorization model (order-intake, orchestration, project scoping); the history endpoints add no new role.

## Demo story

An auditor joins the demo and asks: "who changed the completion date on item 2 of order PO-1001, and when?" The presenter opens the order's audit history: creation by the CPQ system, a revision by the CPM that changed the item date (old and new values, timestamp, correlation id), the PONR-blocked amendment that was rejected, and the cancellation request — each row naming actor, action and time. Drilling to the site level shows the address change the PM made last week; drilling to the task level shows who assigned and closed the site-survey task; the orchestration trail shows the operator who retried the failed plan item and the amendment diff. One question, four levels, one consistent answer format.