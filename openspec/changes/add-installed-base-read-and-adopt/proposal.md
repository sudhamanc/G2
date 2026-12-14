# Proposal

## Why

The platform can write the installed base on activation (OM-INV-02), but it is blind to what is already live: change, move, suspend/resume and disconnect orders cannot be validated against reality (OM-INV-03), and there is no way to bring an enterprise's pre-existing services under management (OM-INT-08). Without an installed-base read, lifecycle orders are accepted on trust and the "changes to live services are new orders against inventory, never edits to the original order" rule (OM-INV-04) has nothing to bind to. Adopt-existing is also the on-ramp for migrations and platform transitions, a launch-scope question already flagged in the baseline (Open Question 10).

## What Changes

- **Installed-base read (OM-INV-03):** the inventory-sync component gains a read surface over the assigned product/service/resource inventory source of truth (TMF637/638/639), filterable by customer, site, product-specification reference and state, following TMF630 conventions. Reads are resolved against the currently assigned source of truth, never hard-coded, and fail cleanly (TMF-shaped 503) when the source is unavailable — the local projection is never substituted for a live read.
- **Lifecycle order validation against the installed base (OM-INV-03, OM-INV-04):** product-ordering validates TMF622 orders whose items carry `action: modify | delete` (change, move, suspend/resume, disconnect expressed as modify/delete against existing entries) at intake, over both sync and async entry: each such item must reference an installed-base entry that exists and is in an actionable state, or the order is rejected with a TMF-shaped error naming the item and reason. The read is part of intake: if the installed base cannot be read, intake fails cleanly with 503 and a retry with the same idempotency key creates exactly one order.
- **"New orders, never edits" rule (OM-INV-04):** changes to live services MUST arrive as new lifecycle orders; the platform rejects attempts to amend a final-state order to alter a live service, so the original order is never edited after completion.
- **Adopt-existing bulk load (OM-INT-08):** a bulk-load (adoption) surface in inventory-sync loads existing services into the installed base as a lifecycle action that creates inventory only — no product order, service order, orchestration plan or fulfillment work is created. It reports per-entry results (adopted / rejected / failed with fallout), is idempotent on resubmission, is cancellable before dispatch, and publishes batch and per-entry state events. Adopted entries become readable through the installed-base read and valid targets for later lifecycle orders.
- **Hub invoke seam gains query-parameter substitution (ADR-0025):** the filtered, paginated collection reads required by the installed-base read surface are inexpressible through the delivered hub invoke seam (path-parameter substitution only), so the integration hub gains an additive, backward-compatible query-parameter declaration and substitution — mirroring the ADR-0018 precedent for read-by-id — with the SSRF guard validating the fully-built URL.
- **Inventory simulator read surface (demo mechanism only):** the inventory simulator gains the TMF637/638/639 read endpoints (seeded entries, filters, scripted read failure) so the read, validation and adoption behaviors can be demonstrated identically against a live system later.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `inventory-sync`: ADDED requirements — installed-base read from the assigned source of truth; clean read-failure behavior; bulk adopt-existing load with per-entry results, idempotency, pre-dispatch cancellation and events; adopted entries visible to subsequent reads.
- `product-ordering`: ADDED requirements only (strictly additive; a concurrent change is refining this capability) — lifecycle orders (`action: modify | delete`) are validated against installed-base references at intake on both entries; changes to live services are new orders, never edits to the original order.
- `integration-hub`: ADDED requirements only (additive; resolves HLD issue hld-1, board m-1517, per ADR-0025) — invoke query-parameter substitution makes filtered, paginated collection reads expressible (optional parameters omitted when absent, URL-encoded, SSRF guard on the fully-built URL), with save-time validation and backward compatibility for operations without declared query parameters.
- `simulators`: ADDED requirement only — the inventory simulator serves installed-base reads (seeded and filterable TMF637/638/639 reads, scripted read failure) so platform behavior holds against the simulator and a live system alike.

## Impact

- **Contracts:** new/extended OpenAPI in `contracts/openapi/` — inventory-sync installed-base read endpoints and the bulk-adoption resource; a declared installed-base reference on TMF622 order items (`action: modify | delete` payloads) in the product-ordering contract; the integration-hub registry contract gains the optional `queryParams` operation declaration (ADR-0025). New AsyncAPI events in `contracts/asyncapi/`: `InventoryAdoptionStateChangeEvent` (galaxy envelope) alongside the existing per-type `ProductStateChangeEvent` / `ServiceStateChangeEvent` / `ResourceStateChangeEvent` emitted on adoption confirmation.
- **Data:** new inventory-sync storage for adoption batches and per-entry results (DSQL); no change to existing instruction or projection tables.
- **Events:** consumers of `InventoryAdoptionStateChangeEvent` and the per-type inventory state events (order views, Studio operations) see adopted entries without new subscriptions beyond standard hub/listener registration (TMF688).
- **UIs:** none new. Existing order and project views can surface installed-base state through the existing projection/read APIs; any new Studio screens are out of scope here.
- **Agents / MCP tools:** the new read and adoption endpoints are exposed automatically through the component's MCP tool surface (AgentCore Gateway); no new agent.
- **Simulators:** the inventory simulator's published API description gains the read surface; platform code must not depend on simulator-specific behavior.
- **Dependencies:** requires the delivered inventory-sync write path and product-ordering intake (done). Does not require the release-driven hierarchy; adopted entries are keyed by customer/site, not by the hierarchy model.

## Out of scope

- The full lifecycle action set — move coordination (delete-at-old + add-at-new), suspend/resume as distinct actions, soft disconnect, post-activation resource updates and the per-item allowed-action matrix (OM-LIF-02/03/04/11, OM-INV-07) — is roadmap change 12 `add-lifecycle-action-set`, which builds on this change's read and reference rules.
- Orchestration behavior for executing modify/delete plans against live services (change-item decomposition, PONR handling for amendments to live plans) — roadmap change 12 with `orchestration`.
- Accepting retired catalog versions for lifecycle orders (OM-CAT-18 / D2) — roadmap change 28.
- The first-class bulk-operations job engine (OM-BLK-01/02/03) — roadmap changes 25–26. The adoption surface here is a bounded, dedicated bulk load, not the generic engine.
- Requote loops for price-impacting changes (OM-LIF-06/07/08) — roadmap change 27.
- New UI screens for installed base or adoption; the adoption surface is API- and event-observable only.

## Assumptions

- **Adopt-existing is not a TMF622 order.** OM-INT-08 calls adoption a "lifecycle action that creates inventory without fulfillment work"; modeling it as a dedicated bulk-load surface in inventory-sync keeps it out of the order state machine and the orchestration engine while still creating installed-base inventory. If stakeholders require adoption to travel as a TMF622 order, that is a scope change (it would pull in orchestration) and must be raised before design.
- Lifecycle intent is expressed with the TMF622 `productOrderItem.action` values `modify` and `delete`, which cover change, move (as a modify pair), suspend/resume (as a modify) and disconnect (as a delete) at the reference-validation level. Distinct lifecycle-action semantics and enforcement belong to change 12.
- The installed base is read **live** from the assigned source of truth at intake and on demand; the local projection is a status view, never a validation fallback.
- Adoption reuses the delivered instruction/fallout semantics (idempotent writes, retry, operator retry of failures) but is modelled as its own resource with per-entry results, because a migration batch needs partial success, not whole-instruction failure.
- Simulators are a demonstration mechanism, not a requirement; the inventory simulator extension exists so the demo and the contract tests can run without a live system.
- No new PII classes: adoption entries carry the same TMF637/638/639 field set already flowing through the write path.

## Demo story

A customer submits a TMF622 change order to upgrade a DIA circuit at one of their sites. Before the order is accepted, the platform reads the live installed base for that customer and site, finds the circuit `active`, and accepts the order with the installed-base reference recorded — then, in a second run, the same order against a circuit that is already `terminated` is rejected with a named reason, and against an unreachable inventory system fails cleanly with 503 and succeeds on retry. The migration act follows: an operator bulk-loads 50 pre-existing services into the installed base; the batch runs with per-entry results, no orders or fulfillment work are created, progress and confirmations stream as events, and a freshly submitted change order then references one of the adopted services and passes intake validation — the migrated estate is now manageable like any other.