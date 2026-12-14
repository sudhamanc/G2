# Proposal

## Why

The delivered catalogs version product and service specifications, but a version has no effective date (OM-CAT-13), there is no governed path for moving catalog configuration from dev to test to prod (OM-CAT-15), and catalog configuration changes are not audited (OM-CAT-17). Without these, a catalog manager cannot say *when* a version becomes sellable, a mis-edited configuration can reach production with no approval and no way back, and an auditor cannot answer "who changed what, when, and what was the prior value". This is roadmap change 21 of the consolidation initiative: early, cheap catalog governance that changes 23 (characteristic governance) and the operational story depend on.

## What Changes

- **Effective dates on catalog versions (OM-CAT-13).** Product specification versions and service specification versions gain optional `validFrom` / `validTo` effective dates, validated at authoring time (`validTo` must be after `validFrom`), immutable once the version is active, and exposed and filterable on the TMF620/TMF633 resources.
- **Effective dates gate the lifecycle.** A version whose `validFrom` is in the future cannot transition to `active` until that moment (rejected with a TMF-shaped 409); an active version whose `validTo` has passed is retired by scheduled maintenance without human action, publishing the same state-change event as a manual retirement. Because versions are immutable and referenced versions are never deleted, in-flight orders remain on the version they started with.
- **Environments scope catalog configuration (OM-CAT-15).** Every product specification version, service specification version and decomposition rule version belongs to an environment — `dev`, `test` or `prod`. Configuration is authored directly only in `dev`; `test` and `prod` receive content exclusively through approved promotions. The environment is assigned at creation, immutable, and filterable on collections.
- **Promotion requests with approval.** A catalog manager (product specs) or service designer (service specs, decomposition rules) raises a promotion request for a version in `dev` or `test` to the *next* environment only (dev → test, test → prod). The request starts `pendingApproval`; an approver holding the platform-admin role — who must not be the requester — approves or rejects it. On approval the configuration is copied into the target environment as a new version of the same family, immediately `active` (a future `validFrom` blocks approval with a 409), and the previously active version of that family in the target environment, if any, is retired and recorded as the rollback point.
- **Rollback.** The most recent promotion per family and target environment can be rolled back: the previous version is restored to `active` and the promoted version retired; if the promotion was the family's first in that environment, rollback retires the promoted version, leaving none active. Rollback requires a reason, is audited, and is refused once per promotion or out of order.
- **Catalog configuration-change audit (OM-CAT-17).** Every successful catalog configuration change — create, update, lifecycle transition, deletion where allowed, promotion apply, rollback, and promotion approval/rejection/cancellation — writes an immutable audit record carrying actor, timestamp, action, target resource and version, environment, field-level prior and new values for updates, and the correlation id. A read-only, TMF630-style audit trail API exposes the records with filtering and paging; there is no way to update or delete them. Rejected operations write no audit record, mirroring the event rule.
- **Events.** Promotion lifecycle publishes `PromotionStateChangeEvent` (one per component, subject = promotion request id) through the transactional outbox; expiry retirement reuses the existing `ProductSpecificationStateChangeEvent` / `ServiceSpecificationStateChangeEvent`.

## Capabilities

### New Capabilities

(none)

### Modified Capabilities

- `product-catalog`: ADDED requirements only — effective dates on product specification versions, effective-date gating of activation and expiry retirement, environment scoping with dev-only authoring, promotion requests with approval, rollback, and the configuration-change audit trail for product catalog resources.
- `service-catalog`: ADDED requirements only — the same six behaviors for service specification versions and decomposition rules.

No existing requirement in either capability is MODIFIED or REMOVED. The deltas are strictly additive so they compose with the concurrently running catalog-cluster changes (`add-reference-data-management`, `allow-retired-versions-for-lifecycle-orders`).

## Impact

- **TMF APIs:** TMF620 (product-catalog) and TMF633 (service-catalog) gain the `validFrom`/`validTo`/`environment` attributes and filter support, plus two Galaxy-extension resource families in TMF630 style: promotion requests and the audit trail. Internal-only extensions still follow TMF630 conventions.
- **Contracts:** new/updated OpenAPI schemas under `contracts/openapi/` for both catalogs; new AsyncAPI channels under `contracts/asyncapi/` for `PromotionStateChangeEvent` (product-catalog and service-catalog sources).
- **Events:** publishes `galaxy.product-catalog.PromotionStateChangeEvent` and `galaxy.service-catalog.PromotionStateChangeEvent` (subject = promotion request id, `correlationid` extension, no `orderid`) via the outbox; expiry retirement publishes the existing state-change events. No new consumer is required; hub-registered listeners receive them.
- **Data:** new columns/tables in both catalogs' stores for effective dates, environment, promotion requests (with rollback points) and audit records (component-prefixed, DSQL conventions); no existing table semantics change.
- **Auth:** promotion approval and rejection require the platform-admin role (delivered identity-access policies); rollback and promotion creation keep the existing catalog-manager / service-designer roles; audit reads require a valid access token.
- **Scheduled behavior:** one maintenance sweep per catalog retires versions past `validTo` (no human action).
- **UIs:** none required in this change — the Studio catalog designer and operations cockpit expose promotion/audit views later; the APIs and events are the deliverable here.
- **Agents/MCP tools:** none in this change.
- **Simulators:** none.

## Out of scope

- Effective dates on decomposition rules and fulfillment patterns (rules inherit effective behavior via promotion; pattern promotion is deferred).
- Fulfillment-pattern promotion and any change to the `fulfillment-patterns` capability.
- Changes to product-ordering intake: order acceptance keeps validating `lifecycleStatus = active` as delivered; the effective-date window reaches orders through the activation gate and expiry retirement, not through new intake checks.
- Enterprise-catalog sync (divergence D1) and reference-data management (change 22) and retired-version acceptance (change 28) — those own their own deltas.
- Promotion of data between *deployments* of Galaxy; environments are a catalog data dimension inside one deployment.
- Studio/Portal screens for promotion approval and audit browsing.

## Assumptions

- The environment dimension (`dev`, `test`, `prod`) is catalog data, not separate Galaxy deployments; the showcase runs one deployment.
- Dev-only direct authoring is deliberate governance: it makes promotion the single audited, approvable path into `test`/`prod`. If product owners want hotfix authoring in `test`, that is a later change.
- The platform-admin role (already a persona in AGENTS.md §1.2) is the approver role; a dedicated catalog-approver role is unnecessary for the showcase.
- Approval applies the promotion synchronously, so there is no approved-but-not-applied gap to cancel through.
- `validFrom`/`validTo` are ISO 8601 date-times; absence means unbounded on that side.
- Expiry maintenance retiring versions is compatible with change 28 (`allow-retired-versions-for-lifecycle-orders`): expired versions become `retired` like any other, and that change decides which orders may reference them.
- The audit trail is per component (each catalog audits its own resources); a cross-component audit query is not required.

## Demo story

A catalog manager authors a product specification version in `dev` with `validFrom` one week out; walking it to `active` early is refused with a TMF 409 naming the date. They raise a promotion request dev → test; a second admin cannot approve their own request, but the platform admin can — and the configuration lands active in `test` while a listener receives the `PromotionStateChangeEvent`. Promoted to `prod`, the manager discovers a wrong characteristic default and rolls the promotion back: the previous version is active again in one call. Finally the auditor queries the audit trail and sees, field by field, who promoted what, when, and the prior values — and an order started before a version's `validTo` passed still validates against the exact version content it started with.