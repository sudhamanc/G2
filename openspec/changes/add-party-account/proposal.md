# Proposal

## Why

Every order Galaxy accepts names a customer, parties (ordering contact, site contacts) and a billing account, and every downstream view — billing activation, project attribution, PM visibility — must attribute work to the right customer. Today nothing in the platform can resolve those references: orders carry `relatedParty` and `billingAccount` refs that no component can look up, and the delivered PM-to-customer assignment machinery has no customer registry to point at. This is change 2 of the full-platform roadmap: it delivers the `party-account` component (TMF629 Customer, TMF632 Party, TMF666 Account references) and the party simulator that stands in for the customer source of truth, so billing-bridge (change 4), project-management (change 6) and the UIs that follow have a customer registry to resolve against.

## What Changes

- New `party-account` component exposing read-only TMF630-conformant reference resources — `Customer` (TMF629), `PartyRole` (TMF632) and `Account` (TMF666, billing accounts) — projected from registered systems of truth. Galaxy never owns or authors party data: every reference identifies its system of record, and all data enters through sync.
- Reference resolution: lookup by platform id and by external identifier as registered in the source of truth, with TMF630 collection conventions (paging, `X-Total-Count`/`X-Result-Count`, `fields=` selection, filtering). An unknown external id is reported as a TMF-shaped 404 naming the id; no reference is ever invented.
- Order party-context resolution: a resolution operation accepts an order's party references (`relatedParty` entries and `billingAccount`) over sync REST and an async channel sharing one idempotent handler, and returns the resolved context — resolved references plus an explicit list of unresolvable references with reasons. Enforcement at order acceptance (rejecting an order with an unresolvable billing account) stays with `product-ordering`; wiring resolution into acceptance is a later `product-ordering` refinement, not this change.
- Projection sync from the sources of truth: scheduled sync plus on-demand refresh (sync REST trigger and async trigger sharing one idempotent handler, admin-gated). Every projected reference carries a last-synced timestamp so staleness is detectable. A source-of-truth failure leaves the last-known-good reference intact, records the failed sync run, and retries on the next schedule — references are never corrupted or dropped by a failed sync.
- Party interactions: interactions relevant to order handling (for example a site-access appointment request or a clarification query) are recordable against a party and linkable to an order, over sync and async entries with `Idempotency-Key` idempotency, and retrievable per party and per order. Recording is gated to admin and order-operations callers.
- PM visibility scoping on party-account collections: a customer-project-manager caller sees only assigned customers' customers, party roles and accounts; a direct request for an unassigned customer's record is rejected with a TMF-shaped 403. Assignment management itself stays with the delivered `identity-access` capability.
- Party projection changes are announced as TMF632 events on the platform event hub through the transactional outbox: `PartyRoleCreateEvent` when a sync introduces a new party role, `PartyRoleAttributeValueChangeEvent` when a sync changes an existing party role's attributes. Customer and account reference changes publish no hub event (TMF629/TMF666 publish no standard event names in the versions used); they are observable through the last-synced timestamp and the sync-run record.
- New **party simulator** (`simulators` capability): the customer source of truth stand-in. It holds seeded customers, party roles and billing accounts in a vendor-style API with a published description, supports lookup by id and external id, mutation (create, rename) so sync pickup is demonstrable, configurable latency/failure/scenarios without redeployment, and an admin-protected control API.
- Refines the planned-baseline `party-account` spec into delivered behavior. Two baseline requirements move out with reason: "Customer-to-project assignment is authoritative for visibility" — assignment management and visibility enforcement are owned by the delivered `identity-access` capability ("Admins manage PM-to-customer assignments with immediate effect", "A customer project manager sees only assigned customers' data"); this change's obligation is the customer registry those assignments reference and the PM scoping applied to party-account's own collections. And "Orders carry resolved party context" — its acceptance-enforcement scenario ("unresolvable billing account blocks acceptance") is order-intake behavior owned by `product-ordering`; this change re-adds the resolution side (resolved references plus explicit unresolvable reporting) and acceptance enforcement will be baselined under `product-ordering` when it integrates resolution.

## Capabilities

### New Capabilities

(none — `party-account` and `simulators` already exist as planned baselines)

### Modified Capabilities

- `party-account`: refine the planned baseline into delivered behavior — TMF629/632/666 read-only reference resources with system-of-record identification, TMF630 collection conventions, order party-context resolution over sync and async entries, scheduled and on-demand projection sync with detectable staleness and failure isolation, interaction recording with idempotency and role gating, PM visibility scoping on party-account collections, TMF632 party-role events, and removal of the assignment-ownership requirement in favor of the delivered `identity-access` behavior.
- `simulators`: add the party simulator requirements — customer source of truth with seeded and mutable party data, configurable behavior and scripted scenarios without redeployment, admin-protected control API, published API description.

## Impact

- **Code:** new service workspace `services/party-account` (Python, on `galaxy_common`); new simulator workspace `simulators/party`. No changes to existing services.
- **Contracts:** new `contracts/openapi/party-account.yaml` (TMF629 Customer Management, TMF632 Party Management, TMF666 Account Management, TMF630 conventions); new `contracts/openapi/simulators/party.yaml` (vendor-style party simulator API); new `contracts/asyncapi/party-account.yaml` for the party-role event channels.
- **Events:** publishes `galaxy.party-account.PartyRoleCreateEvent` and `galaxy.party-account.PartyRoleAttributeValueChangeEvent` on the platform event bus (subject = party role id, `correlationid` extension, no `orderid` — not order-scoped), committed in the same transaction as the projection write via the component-prefixed outbox table (per the board resolution on m-0027).
- **Data:** new Aurora DSQL tables for projected customer, party-role and account references (with last-synced timestamps and system-of-record ids), sync-run records, party interactions, and a component-prefixed outbox table; no existing table changes.
- **Auth:** new Cedar policy set — reads for authenticated callers with PM customer-scoping, interaction recording for admin and order-operations, sync triggers for admin (delivered identity-access policies).
- **UIs:** none in this change — the Studio party screens and the Project Portal customer views arrive with their own changes.
- **Agents/MCP tools:** none in this change — the party/account agent is roadmap change 12 and needs these APIs first.
- **Simulators:** new `simulators/party` (party simulator), registered as the customer source of truth.

## Out of scope

- Sites and geographic addresses (TMF673/TMF674): deferred; project sites arrive with project-management (roadmap change 6), and orders carry `place` references that party-account does not resolve in this change.
- Enforcement of party resolution at order acceptance (a `product-ordering` refinement once this API exists); this change exposes the resolution operation and proves it against the party simulator.
- PM-to-customer assignment management and audit (delivered `identity-access`).
- Studio UI screens, party/account agent and MCP tool exposure (roadmap changes 12 and 15+).
- Billing activation and charge start/stop (roadmap change 4, `billing-bridge`), inventory updates (roadmap change 3, `inventory-sync`).
- Owning or authoring party data: Galaxy never creates, updates or deletes customers, parties or accounts — sync only.
- Integration-hub registration and the onboarding wizard for the party system (integration-hub is not yet delivered; the source-of-truth endpoint is configured per environment until then).

## Assumptions

- Galaxy holds read-only projections; every customer, party role and account originates from a registered system of truth — the party simulator until a live party system is onboarded.
- Only TMF632 publishes standard party-role event names in the versions used; customer and account reference changes are observable through the last-synced timestamp and sync-run record rather than hub events.
- The `order-operations` role is created through the delivered TMF672 role management (admin) before interaction recording is exercised; until then admin is the only recording caller.
- The source-of-truth endpoint is configured per environment (environment configuration) until the integration hub delivers the system registry; swapping the party simulator for a live system later is a configuration change, matching the platform's live-onboarding goal.
- The delivered event hub, policy service and `galaxy_common` (outbox, idempotency, TMF error model) are consumed as-is; this change adds no platform machinery.
- Scheduled sync interval is a deployment configuration; the scheduling mechanism is a design concern, not a spec concern.

## Demo story

An operator seeds the party simulator — the customer's source of truth — with an enterprise customer, a site-contact party role and a billing account, then triggers Galaxy's sync: the references appear in the registry, each identifying the party simulator as its system of record, and a lookup resolves billing account `ba-77` by external id. The operator renames the customer in the simulator and runs an on-demand refresh; the new name appears and the reference reports its refresh timestamp — and no hub event fires, because customer and account reference changes publish none (they are observable only through the timestamp and the sync-run record). The operator then changes the site-contact party role's email characteristic and refreshes again; this time a listener on the event hub receives the `PartyRoleAttributeValueChangeEvent`, carrying the changed characteristic. A customer project manager sees only their assigned customers' records, and a direct request for an unassigned customer is refused with a TMF 403. Flipping the simulator to its down scenario makes the next sync fail cleanly: last-known-good references stay intact, the failed sync run is recorded, and the following scheduled sync recovers — proving the reference layer never corrupts party data on a downstream failure.