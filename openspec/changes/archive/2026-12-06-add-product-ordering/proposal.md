# Proposal

## Why

The order-walking-skeleton needs its intake edge: the CPQ simulator (change 3, delivered) can submit TMF622 orders, but nothing in the platform can receive them — no order is stored, validated, tracked or cancellable, so no downstream act of the demo exists. Product ordering is the entry point where enterprise orders arrive from CPQ as TMF622 `ProductOrder` resources, over both sync and async edges, and it is the component every later act (decomposition, orchestration, status) hangs from. This is change 4 of 9 in the order-walking-skeleton initiative; changes 5 (service ordering) and 6 (orchestration) consume what this change accepts.

## What Changes

- New `product-ordering` component exposing **TMF622 v5** `ProductOrder` resources under TMF630 conventions: create, read by id, collection retrieval with paging, totals headers, `fields=` selection and filtering by `state`, and merge-patch updates limited to patchable fields.
- **Dual entry, one idempotent handler:** orders are accepted over sync REST and over the platform's asynchronous channel; both share one idempotent handler keyed on `Idempotency-Key` or the CPQ `externalId` natural key — a duplicate submission (same key or same `externalId`, on either entry) returns the original result and never creates a second order.
- **Catalog validation at acceptance:** every order item's referenced product specification version must exist and be `active` in the delivered product catalog (TMF620), and item characteristics must satisfy the version's typed constraints (value type, required flag, cardinality, allowed values, numeric bounds). Any failure rejects the whole order with a TMF-shaped 400 naming the offending item and reason; no partially accepted order is ever created. If the catalog cannot be read, intake fails with a TMF-shaped 503 and no order is stored, so the sender can retry with the same key.
- **TMF622 state machine:** states acknowledged → inProgress → completed | failed | partial | cancelled, plus `pending`, `held`, `rejected` and the cancellation states `assessingCancellation` / `pendingCancellation`; any transition not allowed by the state machine is rejected with a TMF-shaped 409. Orders are never force-closed or aged out: an order open for more than 12 months stays valid and trackable. Progression past `acknowledged` is driven by fulfillment status reports from downstream; until orchestration exists (change 6) those reports are exercised by tests.
- **Cancellation (TMF622 cancelProductOrder):** a cancellation request on a cancellable order moves it through `pendingCancellation` (or `assessingCancellation` when fulfillment work must first be stopped) to `cancelled` once all fulfillment work has stopped; a cancellation on a final-state order is rejected with a TMF-shaped 409. Work already past the point of no return is reported, never silently dropped (PONR-aware reporting is driven by downstream status reports; the PONR logic itself belongs to orchestration, change 6).
- **Revisions (supplements):** CPQ can amend an in-flight order by submitting a revision referencing the original order; the revision is validated like a new order, references the original, and the original↔revision relationship is retrievable from both orders. A revision referencing a final-state order is rejected with a TMF-shaped 409.
- **Order item relationships:** relationships between items of the same order (for example bundled items that must be fulfilled together) are stored and retrievable as TMF622 `productOrderItemRelationship` resources; a relationship referencing a non-existent item is rejected. (The planned baseline attributed this to TMF679; TMF679 is Product Offering Qualification and stays out of scope — item relationships are part of TMF622. See Decisions.)
- **Events:** every state change publishes exactly one `ProductOrderStateChangeEvent`; acceptance publishes `ProductOrderCreateEvent`; cancellation publishes `CancelProductOrderCreateEvent` and `CancelProductOrderStateChangeEvent` — all on the platform event hub in the platform envelope convention (CloudEvents 1.0, type `galaxy.product-ordering.<EventType>`, subject = order id, `orderid` and `correlationid` extensions), written through the transactional outbox.
- **Auth:** order commands require an authenticated caller authorized for order intake (machine credential for CPQ); missing/invalid token → 401, insufficient authorization → 403, both TMF-shaped. Reads require a valid token.
- Refines the planned-baseline `product-ordering` spec into delivered behavior.

## Capabilities

### New Capabilities

(none — the capability already exists as a planned baseline)

### Modified Capabilities

- `product-ordering`: refine the planned baseline into delivered behavior — exact sync/async entry semantics and the shared idempotent handler, catalog-validation rules and the 503-on-catalog-unavailable case, the full TMF622 state machine including `pending`/`held`/`rejected` and the 409 rule, the TMF622 cancellation flow with its events, revision (supplement) acceptance and relationship retrieval, item relationships corrected to TMF622 `productOrderItemRelationship`, and the exact event names and envelope.

## Impact

- **Code:** new service workspace `services/product-ordering` (Python, on `galaxy_common`); no changes to existing services.
- **Contracts:** new `contracts/openapi/` file for the TMF622 v5 ProductOrderingManagement API (ProductOrder, cancelProductOrder, productOrderItemRelationship); new `contracts/asyncapi/` channels for `ProductOrderCreateEvent`, `ProductOrderStateChangeEvent`, `CancelProductOrderCreateEvent`, `CancelProductOrderStateChangeEvent`.
- **Events:** publishes `galaxy.product-ordering.ProductOrderCreateEvent`, `ProductOrderStateChangeEvent`, `CancelProductOrderCreateEvent`, `CancelProductOrderStateChangeEvent` on the platform event bus (subject = order id, `orderid` + `correlationid` extensions). Consumes nothing in this change; service ordering (change 5) will consume `ProductOrderCreateEvent` to decompose.
- **Data:** new Aurora DSQL tables for product orders, order items, item relationships, revision relationships and cancellation records, plus a component-prefixed outbox table (per the board resolution on m-0027); idempotency keys in the platform idempotency store. No existing table changes.
- **Auth:** new Cedar policy set granting order commands to the order-intake role (delivered identity-access policies); reads open to any valid token.
- **UIs:** none in this change — the Studio order-operations cockpit and Project Portal status views are wired in change 9.
- **Agents/MCP tools:** none in this change — the order-intake agent and its MCP tools are deferred to a later change.
- **Simulators:** none new. The delivered CPQ simulator is the client: its `happy`, `duplicate-submission`, `invalid-payload`, `revision` and `cancellation` scenarios target this change's endpoints; integration tests point the simulator at the real endpoint.
- **Downstream:** unblocks `add-service-ordering` (change 5), which decomposes the accepted orders this change stores.

## Out of scope

- Decomposition into service orders (TMF641) — change 5.
- Orchestration plans, plan coordinator, PONR logic, jeopardy and fallout — change 6.
- Product Offering Qualification (TMF679) and product offerings (they stay in CPQ).
- Studio UI screens, order-intake agent, MCP tool exposure.
- Async entry for cancellation and revision commands (both are sync REST commands in this change; the CPQ simulator uses them synchronously).
- Integration-hub registration of CPQ as an external system (change 7); in this change the CPQ simulator calls the endpoint directly with a machine credential.
- Billing activation (billing-bridge) and inventory updates (inventory-sync).

## Assumptions

- The delivered product catalog (change 1) is the validation source: "published catalog version" means a product specification version whose `lifecycleStatus` is `active`; only active versions are referenceable by orders.
- The delivered event hub, policy service and `galaxy_common` (outbox, idempotency, TMF base models, error model) are consumed as-is; this change adds no platform machinery.
- The CPQ simulator's machine credential is provisioned in dev and holds the order-intake authorization; token handling is configuration, not spec behavior.
- Until orchestration exists, fulfillment status reports that drive order progression (acknowledged → inProgress → completed/failed/partial, and cancellation confirmation) are delivered by the test harness through the component's internal status-report path; the design decides its shape, the spec only requires the resulting observable state and events.
- A revision is a new `ProductOrder` resource referencing the original (TMF622 supplement pattern), not an in-place edit of the original order.
- Cancellation of an order with no fulfillment work yet (state `acknowledged`) completes immediately to `cancelled`; the `assessingCancellation` detour applies only when fulfillment work must first be stopped.

## Demo story

A viewer triggers the CPQ simulator's `happy` scenario: a three-site "OTT Security + DIA" order is submitted and Galaxy accepts it idempotently — 201 with state `acknowledged`, and a `ProductOrderCreateEvent` lands on a registered hub listener. Switching to `duplicate-submission` shows the original result returned with no second order; `invalid-payload` shows a TMF-shaped 400 naming the offending item when the order cites a draft-state catalog version. Then the `cancellation` scenario walks the order through `pendingCancellation` to `cancelled` with cancellation events on the hub — proving the intake edge is idempotent, catalog-validated and cancellable before any fulfillment exists.