# Proposal

## Why

Operations today cannot maintain the operational vocabulary the platform runs on — vendors, access providers, reason codes, milestone codes and jeopardy codes — without a code release, and nothing stops a catch-all value ("Generic", "Unknown") from leaking into orders, fallout and jeopardy handling, where it destroys traceability (requirement OM-CAT-19). Downstream changes (capability routing by vendor, jeopardy reporting, fallout reasons) need a governed registry of these values to reference, so this registry must exist before they build on it.

## What Changes

- A **reference-data registry** in the two catalog components, exposing one TMF630-style resource family (`referenceData`) per component, scoped by a fixed `type`:
  - `product-catalog` owns the types `vendor`, `accessProvider` and `reasonCode`;
  - `service-catalog` owns the types `milestoneCode` and `jeopardyCode`.
- Full entry lifecycle without any code release: operations creates, reads, updates (name/description/typed attributes) and retires entries through the REST API and the Galaxy Studio reference-data screens. Entries take effect for every reader immediately; no deployment is involved in adding a value.
- **No catch-all values (OM-CAT-19):** an entry whose `code` or `name` is a reserved catch-all placeholder (case-insensitive: `Generic`, `Unknown`, `N/A`, `None`, `Other`, `Misc`, `TBD`, `Various`, `Multiple`, `All`, `Default`) is rejected with a TMF-shaped 400. A `code` is unique within its type; a duplicate is rejected with a TMF-shaped 409. An unknown `type` is rejected with a TMF-shaped 400.
- Entry status is `active` or `retired`. Retirement is the only deactivation (no hard delete, so history stays readable); a retired entry remains readable with its status exposed so consumers can enforce active-only references; a retired entry cannot be reactivated (TMF-shaped 409).
- Every successful create or retirement publishes exactly one `ReferenceDataStateChangeEvent` (`galaxy.product-catalog.ReferenceDataStateChangeEvent` / `galaxy.service-catalog.ReferenceDataStateChangeEvent`) through the transactional outbox; a rejected change publishes nothing.
- Role-gated mutations: creating, updating and retiring entries require the `order-operations` or `admin` role (TMF-shaped 403/401 otherwise); any authenticated caller may read. Creation is idempotent via `Idempotency-Key`.
- All deltas are strictly **additive** to the `product-catalog` and `service-catalog` specs: no existing requirement is modified or removed, so this change coexists with the concurrently running `add-catalog-effective-dates-and-promotion` (#21) and `allow-retired-versions-for-lifecycle-orders` (#28) changes.

## Capabilities

### New Capabilities

(none)

### Modified Capabilities

- `product-catalog`: ADDED requirements only — the `vendor`, `accessProvider` and `reasonCode` reference-data registry: TMF630-style resource behavior, catch-all rejection, uniqueness, active/retired status, events, role gating and idempotent creation.
- `service-catalog`: ADDED requirements only — the `milestoneCode` and `jeopardyCode` reference-data registry with the same behavior, under the service-catalog API.

## Impact

- **TMF APIs touched:** no published TMF API changes. The reference-data resources are a Galaxy extension in TMF630 style (`id`, `href`, `@type`, `offset`/`limit` with `X-Total-Count`/`X-Result-Count`, `fields=`, `application/merge-patch+json`, TMF `Error` model) served under the existing product-catalog and service-catalog API bases.
- **Contracts:** one new `contracts/openapi/` fragment per component for the `referenceData` operations; one new `contracts/asyncapi/` channel per component for `ReferenceDataStateChangeEvent`.
- **Events:** publishes `galaxy.product-catalog.ReferenceDataStateChangeEvent` and `galaxy.service-catalog.ReferenceDataStateChangeEvent` (subject = entry id, `correlationid` extension, no `orderid` — not order-scoped) on the platform event bus; no consumer is required by this change.
- **Data:** new Aurora DSQL tables for reference-data entries (unique constraint on `(type, code)`) and reuse of the existing component-prefixed outbox tables; no existing table changes.
- **Auth:** Cedar policies granting reference-data mutations to the `order-operations` and `admin` roles (delivered identity-access policies).
- **UIs:** Galaxy Studio gains a reference-data screen per component area where operations maintains entries (create, edit, retire, filter by type/status); no Project Portal change.
- **Agents/MCP tools:** none in this change; the registry is readable through the delivered API surface and can be exposed to agents later.
- **Simulators:** none.

## Out of scope

- Enforcement of reference-data codes by consumers — product-ordering rejection reasons, orchestration jeopardy reasons, integration-hub vendor routing and any "reference an active code only" check at the point of use. This change delivers and governs the registry; consumers are separate future changes (e.g. roadmap #6 capability registry, #14 KPI foundation).
- Catalog version effective dates, environment promotion and catalog audit consolidation (roadmap #21, `add-catalog-effective-dates-and-promotion`).
- Adding new reference-data *types* (the type set is fixed per component; only entries within a type are data-maintained).
- Bulk import/export of reference data (roadmap #25–26 bulk engine).
- Multi-language labels for entry names and descriptions.

## Assumptions

- The `order-operations` and `admin` roles already exist in the delivered identity-access policies; requiring them for mutations follows the inventory-sync precedent and needs no new role.
- The set of reserved catch-all tokens listed above is the enforcement rule for OM-CAT-19; the requirement's intent is "no meaningless placeholder may be stored", and the token list is the observable, testable form of that intent.
- Per AGENTS.md §8.2 every command API supports sync and async entry; reference-data maintenance is a low-volume, human-driven admin operation, so this change delivers the sync REST entry only, with async command entry deferred unless a reviewer challenges it (recorded as a board decision).
- "Without a code release" is satisfied by pure data maintenance through the exposed API/UI; no dynamic type registration is required.
- The concurrent catalog-cluster changes (#21, #28) touch specification lifecycle behavior only; reference data is a separate resource family, so additive deltas here do not collide with them.

## Demo story

An operations user opens Galaxy Studio's reference-data screens and adds a new reason code (`SITE_ACCESS_DENIED`) and a new jeopardy code (`UNDERLAY_SLIP`) — no code release, no ticket to engineering; both appear immediately in the collections and are selectable by any reader. The same user tries to create a vendor named "Generic" and is refused with a TMF-shaped error explaining that catch-all values are not permitted, and a duplicate code within a type is refused as a conflict. A listener registered on the event hub receives the `ReferenceDataStateChangeEvent` for each approved entry. The payoff: the vocabulary that ordering, jeopardy and fallout will consume is governed, traceable, and maintained by operations alone.