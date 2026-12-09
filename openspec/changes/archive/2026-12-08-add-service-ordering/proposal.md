# Proposal

## Why

The order-walking-skeleton needs its middle act: product ordering (change 4, delivered) accepts and validates TMF622 orders and publishes `ProductOrderCreateEvent`, and the service catalog (change 2, delivered) stores versioned decomposition rules — but nothing turns an accepted product order into service orders, so no fulfillment work can ever start and Act 3 of the demo does not exist. Service ordering is the component that decomposes accepted product orders into TMF641 `ServiceOrder` resources using the delivered decomposition rules, per site, and owns the service-order lifecycle that orchestration (change 6) will later drive.

## What Changes

- New `service-ordering` component exposing **TMF641 v5** `ServiceOrder` resources under TMF630 conventions: read by id, collection retrieval with paging, totals headers, `fields=` selection and filtering by `state` and product order id, and merge-patch updates limited to patchable fields.
- **Decomposition on order acceptance, dual entry, one idempotent handler:** decomposition runs when a product order is accepted. It is triggered asynchronously by the product order acceptance event on the platform hub and synchronously by a REST decomposition command; both entries share one idempotent handler keyed on the product order id — a duplicate trigger (redelivered event, retried or concurrent sync call) returns the original result and never creates a second set of service orders.
- **Rule-driven, per-site decomposition:** for each product order item, the single `active` decomposition rule version of the cited product specification version is evaluated (as delivered by the service catalog): its condition selects the rule, its mappings produce the target CFS/RFS service specifications with mapped characteristics, and per-site targets expand one result per site while per-item targets produce exactly one. The resulting `ServiceOrder` carries one item per result, each recording the source product order item id, the rule version used, the mapped characteristics and — for per-site targets — the site it belongs to, so every service order item is traceable to its origin. Decomposition is deterministic: the same order and catalog data always yield the same service order items.
- **Fulfillability check at decomposition:** a target service specification that is not fulfillable (no published fulfillment pattern attached) fails the decomposition with a TMF-shaped error naming the offending item and reason; the order is never left partially decomposed without an explicit report.
- **Decomposition failures are reported, not silent:** a missing rule, a rule whose condition matches no item, or a non-fulfillable target fails the whole order's decomposition with a TMF-shaped error identifying the offending item and reason, stores no partial service orders, records a durable failure report retrievable per product order, and publishes a failure event so order operations can see it as fallout (the Studio fallout view itself is change 9).
- **TMF641 state machine:** each ServiceOrder moves through acknowledged → inProgress → completed | failed | partial | cancelled, including `pending`, `held`, `rejected` and the cancellation states assessingCancellation / pendingCancellation; any transition not allowed is rejected with a TMF-shaped 409. Service orders start `acknowledged`; progression is driven by fulfillment status reports from downstream (orchestration, change 6 — exercised by the test harness until then).
- **Revision propagation before PONR:** when a revision of a product order is accepted (a new ProductOrder referencing the original, per delivered product-ordering), service ordering diffs the revision against the current service orders: work before the point of no return is updated to match the revision, traceably to the revision id; work past PONR is reported, never silently changed. PONR itself is reported by downstream fulfillment (orchestration, change 6); until then all service order items are before PONR.
- **Cancellation propagation:** when a product order cancellation is accepted, cancellation propagates to every service order of that order that can still be cancelled, moving each through the TMF641 cancellation states to `cancelled` with events for each transition; service order items past PONR are reported rather than silently cancelled.
- **Events:** creation publishes exactly one `ServiceOrderCreateEvent`; every state change exactly one `ServiceOrderStateChangeEvent`; cancellation publishes `CancelServiceOrderCreateEvent` and `CancelServiceOrderStateChangeEvent` per state change; decomposition failure publishes `DecompositionFailedEvent` (a component event — no TMF641 event covers it). All in the platform event convention (CloudEvents 1.0, type `galaxy.service-ordering.<EventType>`, subject = service order id, `orderid` and `correlationid` extensions), written through the transactional outbox.
- **Catalog unavailability fails cleanly:** when the service catalog (or the product order) cannot be read, decomposition fails with a TMF-shaped 503 and stores nothing, so the trigger can be retried; a retry after recovery produces exactly one set of service orders.
- **Auth:** decomposition triggers and service-order commands require an authenticated caller authorized for service ordering (machine credential); missing/invalid token → 401, insufficient authorization → 403, both TMF-shaped. Reads require a valid token.
- Refines the planned-baseline `service-ordering` spec into delivered behavior.

## Capabilities

### New Capabilities

(none — the capability already exists as a planned baseline)

### Modified Capabilities

- `service-ordering`: refine the planned baseline into delivered behavior — the dual sync/async decomposition entry with one idempotent handler keyed on the product order id, the exact rule-evaluation and per-site expansion semantics with traceability fields, the fulfillability check, the whole-order failure semantics with a durable failure report and a `DecompositionFailedEvent`, the full TMF641 state machine with the 409 rule, revision and cancellation propagation with PONR-aware reporting, TMF630 retrieval conventions, and the exact event names and envelope.

## Impact

- **Code:** new service workspace `services/service-ordering` (Python, on `galaxy_common`); no changes to existing services.
- **Contracts:** new `contracts/openapi/` file for the TMF641 v5 ServiceOrderingManagement API (serviceOrder, cancelServiceOrder) plus the decomposition command; new `contracts/asyncapi/` channels for `ServiceOrderCreateEvent`, `ServiceOrderStateChangeEvent`, `CancelServiceOrderCreateEvent`, `CancelServiceOrderStateChangeEvent`, `DecompositionFailedEvent`, and for the consumed product-ordering events (`ProductOrderCreateEvent`, `CancelProductOrderCreateEvent`, `CancelProductOrderStateChangeEvent`).
- **Events:** consumes `galaxy.product-ordering.ProductOrderCreateEvent` (acceptance and revisions) and the product-order cancellation events; publishes `galaxy.service-ordering.ServiceOrderCreateEvent`, `ServiceOrderStateChangeEvent`, `CancelServiceOrderCreateEvent`, `CancelServiceOrderStateChangeEvent`, `DecompositionFailedEvent` (subject = service order id, `orderid` + `correlationid` extensions).
- **Data:** new Aurora DSQL tables for service orders, service order items, decomposition runs (per product order: rule versions used, result, failure report) and a component-prefixed outbox table; idempotency keys in the platform idempotency store. No existing table changes.
- **Auth:** new Cedar policy set granting decomposition triggers and service-order commands to the service-ordering role; reads open to any valid token.
- **UIs:** none in this change — the Studio order-operations cockpit (fallout view) and Project Portal status views are wired in change 9.
- **Agents/MCP tools:** none in this change — the service-ordering agent and its MCP tools are deferred to a later change.
- **Simulators:** none new and none changed. The CPQ simulator remains the upstream client; integration tests drive decomposition through the delivered product-ordering endpoints and the test harness.
- **Downstream:** unblocks `add-orchestration` (change 6), which expands these service orders' fulfillment patterns into an orchestration plan.

## Out of scope

- Orchestration plans, plan items, the plan coordinator, pattern expansion, PONR determination, jeopardy and the fallout queue UI — change 6 (and the Studio cockpit in change 9). This change consumes PONR state reported by downstream; it never decides PONR itself.
- Fulfillment execution against Cosmos/OSO/NRM and the integration hub — changes 7–8.
- Inventory updates (inventory-sync) and billing activation (billing-bridge).
- Studio UI screens, agents, MCP tool exposure.
- Changes to the delivered service-catalog rule evaluation or product-ordering behavior — both are consumed as-is.

## Assumptions

- The delivered service catalog is the rule source: decomposition uses the single `active` rule version of the product specification version the order cites, and a target service specification reports `fulfillable` (published pattern attached) exactly as the delivered service-catalog spec defines.
- The delivered product-ordering publishes `ProductOrderCreateEvent` on acceptance of both original orders and revisions (a revision is a new ProductOrder referencing the original), and the cancellation events on cancellation; service ordering consumes them and adds no product-ordering behavior.
- The delivered event hub, policy service and `galaxy_common` (outbox, idempotency, TMF base models, error model) are consumed as-is; this change adds no platform machinery.
- Until orchestration exists, fulfillment status reports that drive service-order progression (acknowledged → inProgress → completed/failed/partial, cancellation confirmation, PONR reports) are delivered by the test harness through the component's internal status-report path; the design decides its shape, the spec only requires the resulting observable state and events.
- One `ServiceOrder` per product order (with one item per decomposition result) is sufficient for the walking skeleton; multiple service orders per product order remain possible in TMF641 but are not exercised here.
- Sites referenced by order items exist as delivered by product-ordering (`place` on product order items); service ordering references them, it does not own site data.

## Demo story

A viewer triggers decomposition of the CPQ simulator's three-site "OTT Security + DIA" order: one `ServiceOrder` appears whose items cover all three sites — a per-site CFS item for each site and a per-item RFS item — each traceable to its source product order item and rule version, with `ServiceOrderCreateEvent` landing on a registered hub listener. Re-triggering the same order (redelivered event or sync retry) returns the original set with nothing duplicated. Switching to an order citing a product specification with no active rule shows the whole-order failure: a TMF-shaped error naming the item, no partial service orders, and a `DecompositionFailedEvent` on the hub — proving the decomposition edge is rule-driven, per-site, idempotent and honest about failures before any fulfillment exists.