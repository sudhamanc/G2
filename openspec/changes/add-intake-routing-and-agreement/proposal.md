# Proposal

## Why

Complex managed enterprise orders must not enter the platform as transactional orders. Today every TMF622 submission is accepted on the transactional path regardless of its complexity, so a 50-site custom build can walk the same chain as a 3-site standard order, and nothing enforces the business rule that complex orders originate from an agreement (TMF651) with contracted values the order must honor. The consolidated baseline (OM-INT-02/03/03a/03b/09) requires complexity-first, configurable intake routing that rejects mis-routed orders with a reason, and an agreement path that reads contracted values from the agreement system and validates ordered values against them.

## What Changes

- **Configurable intake routing rules (product-ordering).** A rule set maintained by product ops decides the intake path (transactional vs agreement) of a submitted TMF622 ProductOrder. Rules are conditions over the order's product specification references, item characteristics, site (`place`) count and site requested dates, mapped to a required path; they are created, updated, enabled/disabled and reordered through TMF630-style APIs, take effect for subsequent submissions without redeployment, and never alter orders already accepted. The platform ships a default rule set implementing the baseline's complexity-first routing: agreement path for custom product, custom SOW, build-required dedicated connectivity, and staggered or customer-driven site dates; site count is a secondary rule with a configurable threshold (default 10).
- **Rejection of mis-routed orders (product-ordering).** Every submission — sync REST, async channel, and revisions — is evaluated against the active routing rules before acceptance. A transactional order (no agreement reference) that matches a rule requiring the agreement path is rejected with a TMF-shaped 400 naming the rule(s) that fired and the reason; no order is created. Re-submission with the same idempotency key or `externalId` returns the original result, including the original rejection.
- **Agreement path: TMF651 read at intake (product-ordering).** An agreement-path order carries a TMF651 Agreement reference (id + href) as a declared extension on the ProductOrder (TMF622 has no native agreement field). At intake the platform reads the agreement from the registered agreement system over TMF651 and verifies it exists, is in an active state, and names the order's customer as a party. Unknown agreement, non-active agreement, or customer-not-a-party each reject the order with a TMF-shaped 400 and a reason. Agreement-system unavailability fails intake cleanly with a TMF-shaped 503 and stores no order; a retry with the same idempotency key creates exactly one order. The accepted order carries the agreement reference, retrievable with it, and its `ProductOrderCreateEvent` carries it too.
- **Contracted-value validation (product-ordering).** For agreement-path orders the platform reads the agreement's term, pricing and contracted values from TMF651 and validates ordered values (item quantities, item characteristics, requested dates) against them using configurable validation rules maintained by product ops. A violation rejects the order with a TMF-shaped 400 enumerating each violation (item, ordered value, contracted value); a passing order is accepted with the validation results recorded on the order and retrievable with it.
- **Agreement surface in the CPQ simulator (simulators).** The CPQ simulator additionally stands in for the external agreement system by exposing a TMF651-conformant Agreement read surface (read by id and paginated collection, TMF630 conventions) over seeded agreements carrying agreement items with contracted values; agreements are seedable and state-changeable without redeployment, and the registry entry can be repointed to a live agreement system with no deploy. Order templates can carry an agreement reference so agreement-path and mis-routed submissions are demoable and recordable.

## Capabilities

### New Capabilities

(none — both capabilities exist)

### Modified Capabilities

- `product-ordering`: adds configurable intake routing rules, rejection of mis-routed transactional orders with a reason, agreement-path intake with a TMF651 agreement read and verification, and contracted-value validation of ordered values against the agreement.
- `simulators`: the CPQ simulator gains a TMF651 agreement surface (seeded agreements with contracted values, configurable state, registry-repointable) and order templates that carry an agreement reference, so the agreement path and routing rejections are demonstrable and testable.

## Impact

- **TMF APIs touched:** TMF622 (ProductOrder intake — routing validation, agreement reference as a declared extension), TMF651 (Agreement read — the platform's integration with the external agreement system; v5 shapes), TMF630 conventions for the new routing-rule and validation-rule configuration APIs and the simulator's agreement collection. TMF688 events: no new event types — accepted agreement-path orders emit the existing `ProductOrderCreateEvent` / `ProductOrderStateChangeEvent` carrying the agreement reference.
- **Components:** `product-ordering` (routing evaluation at intake, agreement read, contracted-value validation), `simulators` (CPQ simulator agreement surface). The agreement system is reached through the delivered integration-hub registry/connector mechanism (a registered system, repointable from simulator to live URL with no deploy); no new connector type.
- **Contracts:** `contracts/openapi/` — the product-ordering contract gains the routing-rule and validation-rule configuration resources and the agreement reference / validation-result fields on ProductOrder; the CPQ simulator contract gains the TMF651 agreement surface and agreement-seeding endpoints. AsyncAPI: no new channels.
- **Events:** none new. `ProductOrderCreateEvent` payloads for agreement-path orders carry the agreement reference; rejected orders emit no event (the rejection is observable in the TMF-shaped 400 and in the CPQ simulator's submission record).
- **Data:** new stored routing rules and contracted-value validation rules (product-ops configuration); accepted orders store the agreement reference and the contracted-value validation results. No new external system of truth — the agreement is owned by the external agreement system.
- **UIs:** no new screens. The order representation read by Studio's order-operations cockpit carries the agreement reference and validation results; rule configuration is an API surface this change (a Studio screen for it is a later change).
- **Agents / MCP tools:** no new agents. The order-intake agent's tools surface the new rejection reasons (mis-routed order, agreement not active, contracted-value violation) through the same TMF-shaped errors its tools already return.
- **Simulators:** CPQ simulator — TMF651 agreement surface, agreement seeding/state control, agreement-reference order templates.
- **Forward dependencies (deliberately not built here):** the agreement path's project creation, scope decomposition into site records, and release of sites as child TMF622 orders (OM-INT-02's full shape) belong to roadmap changes 4 (`add-project-hierarchy-model`) and 5 (`add-site-release-execution`); this change records the agreement reference and validation results on the order at the intake boundary. Reading fulfilled values from inventory (TMF637) — the third clause of OM-INT-09 — belongs to roadmap change 11 (`add-installed-base-read-and-adopt`).

## Out of scope

- Release execution: generating child TMF622 orders per released site, rollout groups, umbrella-order status roll-up (roadmap changes 4–5).
- Project creation and site-record decomposition from agreement scope (roadmap changes 4–5).
- Reading fulfilled values from inventory (TMF637) for lifecycle actions (roadmap change 11).
- Agreement management itself (creation, amendment, termination of agreements) — the agreement system owns it; the platform only reads.
- Pricing and quoting (TMF648) and the requote loop (roadmap change 27).
- Archetypes and modifiers as catalog data (roadmap change 1); routing conditions here work over existing catalog references and characteristics.
- Warning-only (non-rejecting) validation severity and tolerance bands on contracted values.

## Assumptions

- "Product ops" maps to the existing `catalog-manager` role for configuring routing rules and validation rules (consistent with OM-CAT-12: product ops configure OM-mastered data through the platform).
- TMF622 v5 has no native agreement field on ProductOrder, so the agreement reference is carried as a declared extension (`@type` / `@schemaLocation`), per the TMF extensibility framework; the exact field name is a design decision.
- Routing-rule conditions are expressed over data that exists at intake today — product specification references, item characteristics, `place` count and site requested dates. The default rule set expresses the baseline's complexity signals (custom product, custom SOW, build-required dedicated connectivity, staggered/customer-driven site dates) via catalog-declared characteristics until archetypes/modifiers (roadmap change 1) land; the design may refine the exact condition vocabulary.
- Revisions are validated like new orders (delivered behavior), so routing validation applies to them: a revision that crosses a routing threshold is rejected and the original order is unaffected.
- All contracted-value validation rules are rejecting (a violation rejects the order); warning severity is out of scope.
- The agreement must be in an active state and must name the order's customer as a party for an agreement-path order to be accepted.
- The agreement system is registered in the integration hub like any external system; the CPQ simulator's agreement surface is a demonstration mechanism, not a requirement (baseline §0) — the requirement is the platform's TMF651 read behavior.

## Demo story

A CPQ-style submission of a 12-site order with no agreement reference is rejected at intake with a TMF-shaped 400 naming the site-count routing rule that fired — nothing is created. Product ops lowers the threshold or disables the rule live (no redeployment), and an agreement-path order submitted with a TMF651 agreement reference is accepted: the platform reads the agreement from the (simulated) agreement system, validates ordered quantities against the contracted quantities, and records the agreement reference and validation results on the order. A second submission that orders more than the contracted quantity is rejected with both values enumerated, and the viewer switches the registry entry from the simulator to a live agreement URL with no deploy to prove the boundary is configuration.