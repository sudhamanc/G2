# Proposal

## Why

The product catalog is the anchor of the whole ordering chain: orders arriving from CPQ are validated against the published catalog version they reference, and decomposition rules in the service catalog link product specifications to the services that fulfill them. The foundations (platform baseline, `galaxy_common`, identity-access, event-hub) are delivered and deployed, but nothing in the platform can yet say what a product is, which version of it is active, or what its characteristics allow. This is change 1 of 9 in the order-walking-skeleton initiative: without it, changes 2 (service catalog) and 4 (product ordering) have nothing to link to or validate against.

## What Changes

- New `product-catalog` component exposing TMF620 v5 `ProductSpecification` resources under the TMF630 conventions: create, read by id, merge-patch update, and collection retrieval with paging, totals headers, `fields=` selection and filtering.
- Enforced lifecycle `draft → test → active → retired` on every product specification version; any other transition is rejected with a TMF-shaped 409. Only active versions are referenceable by orders (the rejection itself is enforced by product ordering, change 4).
- Versioning: each version is a distinct resource with its own id and version number; creating a new version never mutates prior versions; active versions are immutable in place (a new draft version must be created); a specification referenced by an order cannot be deleted, only retired.
- Typed characteristics per specification version (value type, required flag, cardinality, allowed values, numeric ranges), validated at authoring time and exposed for order validation.
- Links from a product specification version to service specifications (TMF633 references), stored and readable; existence checking of the referenced service spec arrives with the service catalog (change 2).
- Every lifecycle transition publishes exactly one `ProductSpecificationStateChangeEvent` on the platform event hub through the transactional outbox, in the platform envelope convention.
- Role-gated mutations (catalog-manager role, enforced through the delivered policy service) and idempotent creation (`Idempotency-Key`; a duplicate returns the original result).
- Refines the planned-baseline `product-catalog` spec into delivered behavior. Two baseline scenarios move out of this capability with reason: "order referencing a non-active specification is rejected" and "characteristic value out of range is rejected" are order-intake behavior already baselined under `product-ordering` and implemented in change 4; this change's obligation is to expose the lifecycle state, version and characteristic constraints they validate against.

## Capabilities

### New Capabilities

(none — the capability already exists as a planned baseline)

### Modified Capabilities

- `product-catalog`: refine the planned baseline into delivered behavior — exact allowed transition set, active-version immutability, idempotent creation, catalog-manager role gating, catalog-side validation of characteristic definitions, TMF event names and envelope for lifecycle events, and the deferral of order-side rejection and service-spec existence checks to their owning capabilities.

## Impact

- **Code:** new service workspace `services/product-catalog` (Python, on `galaxy_common`); no changes to existing services.
- **Contracts:** new `contracts/openapi/` file for the TMF620 v5 ProductCatalogManagement API; new `contracts/asyncapi/` channel for `ProductSpecificationStateChangeEvent`.
- **Events:** publishes `galaxy.product-catalog.ProductSpecificationStateChangeEvent` on the platform event bus (subject = specification version id, `correlationid` extension, no `orderid` — not order-scoped). No consumer is required for this change; any hub-registered listener receives it.
- **Data:** new Aurora DSQL tables for product specification versions, their characteristics, service-spec links, and a component-prefixed outbox table (per the board resolution on m-0027); no existing table changes.
- **Auth:** new Cedar policy set granting catalog mutations to the catalog-manager role (delivered identity-access policies).
- **UIs:** none in this change — the Studio catalog designer is wired in change 9.
- **Agents/MCP tools:** none in this change — the catalog-design agent and its MCP tools are deferred to a later change.
- **Simulators:** none.

## Out of scope

- Service catalog, decomposition rules and fulfillment patterns (change 2).
- Order intake and the enforcement of catalog validation on orders (changes 3–4); this change only exposes state and constraints.
- Studio UI screens, catalog-design agent, MCP tool exposure.
- Seed data or a product-type-family import: demo specifications are created through the API.
- Product Offering Qualification (TMF679) and product offerings (they stay in CPQ).

## Assumptions

- Lifecycle state values are `draft`, `test`, `active`, `retired` per the project's baseline and roadmap convention (TMF620's published enum differs; the project convention governs).
- "An order references a specific version" is satisfied by each version being a distinct resource with its own id; the catalog needs no separate "current version" pointer for this change.
- Service-spec link existence checking is deferred to change 2, when the service catalog exists to check against; until then links are stored as TMF633 references with shape validation only.
- The delivered event hub, policy service and `galaxy_common` outbox are consumed as-is; this change adds no platform machinery.

## Demo story

A catalog manager creates an "OTT Security + DIA bundle" product specification in draft with typed characteristics (for example a required bandwidth integer constrained to 10–1000 Mbps), then walks it draft → test → active while a listener registered on the event hub receives each `ProductSpecificationStateChangeEvent`. A jump straight from draft to retired is refused with a TMF 409, and an attempt to edit the active version in place is refused with a message that a new draft version must be created. Creating version 2 leaves version 1 byte-identical, and a second creation with the same idempotency key returns the original result instead of a duplicate. The payoff for the next acts: an order item can now cite a specific active version, and the constraints the catalog exposes are exactly what order intake will validate against in change 4.