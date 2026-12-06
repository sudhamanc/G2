# Proposal

## Why

The product catalog (change 1) says what Galaxy sells, but nothing yet says how a sold product turns into fulfillable services. Order decomposition (change 5) and orchestration (change 6) need three things first: service specifications (CFS/RFS), decomposition rules that map a product specification version to them, and versioned, data-defined fulfillment patterns that describe how each service is fulfilled. Without them every new product would need code. This change delivers that catalog layer so the ordering spine can be built on real, published data.

## What Changes

- Add the **service catalog**: TMF633 `serviceSpecification` resources (CFS and RFS), TMF630 conventions, merge-patch, paging, field selection, filters, idempotent creation, role-protected mutations.
- Add **service specification versioning and lifecycle** (draft → test → active → retired), immutable once active, with an observable `fulfillable` flag (does it carry a published pattern).
- Add **decomposition rules**: versioned data records keyed on a product specification version, with an optional characteristic condition, target CFS/RFS specs, a per-site cardinality and a characteristic mapping. Exactly one active rule version per product specification version; selection is deterministic.
- Add **fulfillment patterns**: versioned, data-defined step graphs attached to a service specification. Step kinds: call system, wait for event, per-site fan-out, manual task, approval, timer, compensation. Every step carries retry and timeout policy and a PONR flag. Patterns are validated at save time (unique ids, no cycles, known systems, policies present).
- Add **pattern dry run** (expands a pattern against a sample order item into a plan preview with no side effects) and **promotion** (draft → test → published → retired; publish requires a successful dry run of the exact content).
- Publish **state-change events** for service specifications, decomposition rule versions and fulfillment pattern versions on the platform event hub.
- Link to product specifications: a rule must reference an existing product specification version and the service specs that product-catalog's CFS/RFS links name.
- **No BREAKING changes.** `product-catalog` is consumed read-only.

## Capabilities

### New Capabilities
<!-- none: both capabilities exist as planned baselines in openspec/specs -->

### Modified Capabilities
- `service-catalog`: planned baseline refined into delivered behavior — TMF633 CFS/RFS specs, versioning, lifecycle, decomposition rules (versioned, deterministic, per-site), pattern references, role-based authorization, idempotency, events.
- `fulfillment-patterns`: planned baseline refined into delivered behavior — pattern DSL step kinds, retry/timeout/PONR policies, validation, dry run, promotion lifecycle, versioning and immutability, events.

## Impact

- **Component / folder:** new `service-catalog` service (`services/service-catalog`) covering both capabilities (AGENTS.md §2.1). No orchestration, no UI, no agent, no simulator in this change.
- **TMF APIs:** TMF633 v5 `ServiceSpecification` (+ custom `FulfillmentPattern` and `DecompositionRule` resources following TMF630 style); consumes TMF620 (`product-catalog`) for product specification version lookup; TMF688 events via the hub.
- **Contracts:** new `contracts/openapi/service-catalog.yaml`; new event contracts under `contracts/asyncapi/` for `ServiceSpecificationStateChangeEvent`, `DecompositionRuleStateChangeEvent`, `FulfillmentPatternStateChangeEvent` (type prefix `galaxy.service-catalog.`).
- **Events:** the three events above, CloudEvents 1.0, `correlationid` extension, no `orderid`, outbox in the same transaction as the change.
- **Data:** new tables for service specifications, characteristics, decomposition rules and versions, fulfillment patterns and versions, dry-run records, outbox (detailed in design).
- **Roles / authz:** a `service-designer` role is required for mutations; policies updated in `identity-access` data (policy content, not behavior).
- **UIs / agents / MCP / simulators:** none delivered. The OpenAPI contract is MCP-exposable later; the Studio designer and catalog-design agent belong to later initiatives.
- **Downstream:** unblocks `add-service-ordering` (5) and `add-orchestration` (6).

## Out of scope

- Studio UI for the service/pattern designer and the visual graph designer (later).
- Executing patterns, building orchestration plans, plan items, jeopardy timers or fallout (orchestration, change 6). Dry run only previews.
- Service ordering / TMF641 decomposition at order time (change 5); this change only stores and serves the rules.
- System registry and mappings (integration-hub, change 7): pattern steps reference system and mapping ids only.
- Pattern sub-patterns (`subPattern` step kind), JSONata evaluation in production paths beyond dry-run preview, and bulk import/export.
- ADK catalog-design agent and MCP tool exposure.

## Assumptions

- The integration-hub registry does not exist yet. Until it is delivered, system ids in call steps are validated against a platform-configured list of known system ids (initially `cosmos`, `oso`, `nrm`, `cpq`); once the registry exists the same rule validates against registered systems. Mapping ids are stored as opaque references and not validated.
- Mutations require a new `service-designer` role (catalog-manager alone is not sufficient); reads require any valid token. Admin holds all roles.
- Product specification version lookup uses the delivered product-catalog read API; a rule may be saved for a product specification version in any state, but a rule version may be activated only while that product specification version is `test` or `active`.
- A rule's condition is a restricted comparison over characteristic values (equals, in-list, numeric range) — not free-form code — so behavior is testable and deterministic. Full JSONata conditions are deferred.
- Fan-out is per site: the sample order item in a dry run carries a list of sites, and a fan-out step expands once per site.
- Durations use ISO-8601 (for example `PT30S`, `P10D`).
- Event types: `galaxy.service-catalog.ServiceSpecificationStateChangeEvent` follows TMF633; the other two have no TMF equivalent and follow the same naming style.

## Demo story

A service designer opens the catalog API, creates a CFS "Managed SD-WAN Site" and an RFS "Edge Activation", and writes a fulfillment pattern: call OSO to design connectivity, wait for the activation callback event, fan out per site to call Cosmos for security, then a manual task. Saving a broken version (missing retry policy, a cyclic dependency) returns precise TMF errors. A dry run against a three-site sample order shows the expanded plan preview with per-site items and the PONR step highlighted; the pattern is published, the service specs are activated, and a decomposition rule links the active product specification from the product catalog to the two services. A listener registered on the hub receives each state-change event live.
