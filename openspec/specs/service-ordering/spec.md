# service-ordering Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of service ordering: the decomposition step between product ordering and orchestration. When a product order is accepted, its items are decomposed — using the decomposition rules of the catalog version the order cites — into TMF641 ServiceOrder resources, one set per product order, traceable back to the originating items and rule versions. Decomposition is idempotent under event redelivery, deterministic for the same catalog data, and propagates product-order revisions and cancellations to service orders that have not passed the point of no return. Every state change is published as an event.

## Requirements

### Requirement: Product orders are decomposed into service orders

On acceptance of a product order that is not an umbrella order or a revision of one, the component SHALL produce TMF641 ServiceOrders by evaluating, for each product order item, the single `active` decomposition rule version of the cited product specification version. Per-site targets MUST expand to one result per site; per-item targets MUST produce exactly one. Each service order item MUST record the source product order item id, the rule version used, its mapped characteristics and its site.

#### Scenario: Decomposition produces traceable service orders

- **GIVEN** an accepted product order with one item citing product specification `ps-1` version 2 whose active decomposition rule maps to one CFS and one RFS specification
- **WHEN** decomposition runs
- **THEN** a ServiceOrder exists whose items reference those service specifications, and each item records the source product order item id and the rule version used

#### Scenario: Multi-site order decomposes per site

- **GIVEN** an active rule for `ps-1` with CFS target `ss-cfs-1` declared per site and RFS target `ss-rfs-1` declared per item
- **WHEN** it is evaluated for a product order item with sites `site-A`, `site-B`, `site-C`
- **THEN** the resulting service order contains three `ss-cfs-1` items, one bound to each site, and one `ss-rfs-1` item, and no site's work is merged into another's

#### Scenario: Mapped characteristics are carried onto the service order items

- **GIVEN** a rule for `ps-1` whose mapping sends product characteristic `bandwidthMbps` to service characteristic `bandwidthMbps` of `ss-cfs-1`
- **WHEN** it is evaluated for an order item with `bandwidthMbps` 500
- **THEN** the resulting `ss-cfs-1` service order item carries characteristic `bandwidthMbps` with value 500

#### Scenario: Same order data decomposes identically

- **GIVEN** two product orders whose items cite the same product specification version with identical characteristics and sites, and one active rule version for that specification version
- **WHEN** both are decomposed
- **THEN** both produce the same ordered list of service order items referencing the same service specifications and the same rule version number

#### Scenario: A child order decomposes as delivered

- **GIVEN** child order `po-c` referencing umbrella order `po-u` has been accepted
- **WHEN** the acceptance event of `po-c` is consumed
- **THEN** service orders are created for `po-c` and a `ServiceOrderCreateEvent` is published for each

### Requirement: Decomposition is idempotent under redelivery

The component SHALL accept the decomposition command both synchronously (REST) and asynchronously (the product order acceptance event on the platform event hub), sharing one idempotent handler keyed on the product order id: a duplicate trigger — redelivered event, retried or concurrent sync command — MUST return the original result and MUST NOT create a second set of service orders, on either entry.

#### Scenario: Acceptance event triggers decomposition asynchronously

- **GIVEN** a product order `po-1` accepted by product ordering, whose acceptance event is published on the platform event hub
- **WHEN** the acceptance event is consumed
- **THEN** the service orders for `po-1` are created and a `ServiceOrderCreateEvent` is published for each

#### Scenario: Sync trigger returns the original result

- **GIVEN** decomposition for product order `po-1` has completed
- **WHEN** the synchronous decomposition command is submitted for `po-1`
- **THEN** the command returns the result of the original decomposition and no further service orders are created

#### Scenario: Duplicate acceptance event creates no duplicates

- **GIVEN** decomposition for product order `po-1` has completed
- **WHEN** the same product order acceptance event is delivered again
- **THEN** the set of service orders for `po-1` is unchanged and no further `ServiceOrderCreateEvent` is published

#### Scenario: Concurrent triggers execute once

- **GIVEN** two identical decomposition triggers for the same product order arrive concurrently, one over each entry
- **WHEN** both are processed
- **THEN** exactly one set of service orders exists and both triggers receive the same original result

### Requirement: Decomposition failures are reported, not silent

If no decomposition rule exists for a product order item, the rule's condition matches no item, or a referenced service specification is not fulfillable (no published fulfillment pattern), decomposition MUST fail for the whole order with a TMF-shaped error identifying the offending item and reason, store no partial service orders, record a durable failure report retrievable per product order, and publish exactly one `DecompositionFailedEvent` in the platform event convention.

#### Scenario: Missing rule fails decomposition visibly

- **GIVEN** a product order item citing a product specification with no active decomposition rule
- **WHEN** decomposition runs
- **THEN** decomposition fails with a TMF-shaped error naming the item and the reason "no applicable rule", no service orders are stored, a failure report is retrievable for the product order, and one `DecompositionFailedEvent` is published

#### Scenario: Condition matching no item fails decomposition

- **GIVEN** an active rule for `ps-1` with condition `bandwidthMbps` between 100 and 1000
- **WHEN** it is evaluated for an order item with `bandwidthMbps` 2000
- **THEN** decomposition fails naming the item and the reason that no rule condition matched, and no service orders are stored

#### Scenario: Non-fulfillable target fails decomposition

- **GIVEN** an active rule for `ps-1` targeting service specification `ss-x` which has no published fulfillment pattern attached
- **WHEN** decomposition runs
- **THEN** decomposition fails naming `ss-x` and the reason that the specification is not fulfillable, and no service orders are stored

#### Scenario: Failure report is retrievable per product order

- **GIVEN** decomposition of product order `po-1` failed because of item `item-2`
- **WHEN** a client retrieves the decomposition status for `po-1`
- **THEN** the report states the decomposition failed and names `item-2` with its reason

### Requirement: Product order revisions propagate to service orders before PONR

When a revision of a product order is accepted — a new product order referencing the original — the component SHALL diff the revision against the current service orders: work before the point of no return MUST be updated to match the revision, traceably to the revision id; work past PONR MUST NOT be silently changed but reported for follow-on handling or amendment rejection. PONR state is reported by downstream fulfillment; until then all items are before PONR.

#### Scenario: Pre-PONR revision updates service orders

- **GIVEN** a product order in flight whose service order items are all before PONR
- **WHEN** a valid revision adding one site to an existing item is accepted for the product order
- **THEN** the affected service order items are updated to reflect the revision, the new per-site work is added, and every update is traceable to the revision id

#### Scenario: Post-PONR work is reported, not silently changed

- **GIVEN** a service order item that downstream fulfillment has reported as past PONR
- **WHEN** a revision affecting it arrives
- **THEN** the item is not modified, and the situation is reported for follow-on handling or amendment rejection

#### Scenario: Revision on an order fully past PONR is reported as not amendable

- **GIVEN** a product order whose service order items are all reported past PONR
- **WHEN** a revision referencing it is accepted for decomposition
- **THEN** the revision is reported as not amendable in place, and no service order is modified

### Requirement: Product order cancellation propagates to service orders

When a product order cancellation is accepted, cancellation MUST propagate to every service order of that order that can still be cancelled, moving each through the TMF641 cancellation states to `cancelled`; service order items past PONR MUST be reported rather than silently cancelled. Each accepted cancellation MUST publish `CancelServiceOrderCreateEvent` and a `CancelServiceOrderStateChangeEvent` for each cancellation state change, in the platform event convention.

#### Scenario: Cancellation propagates before PONR

- **GIVEN** a product order in flight with service orders whose items are all before PONR
- **WHEN** the product order cancellation is accepted
- **THEN** each cancellable service order moves to pendingCancellation and then cancelled, with a `CancelServiceOrderCreateEvent` and a `CancelServiceOrderStateChangeEvent` published for each transition

#### Scenario: Cancellation of service orders with no fulfillment work completes immediately

- **GIVEN** a product order in state acknowledged whose service orders have no fulfillment activity
- **WHEN** the product order cancellation is accepted
- **THEN** each service order reaches cancelled and the cancellation events are published

#### Scenario: Work past PONR is reported, not silently cancelled

- **GIVEN** a service order item that downstream fulfillment has reported as past PONR
- **WHEN** the product order cancellation is accepted
- **THEN** the item is not silently cancelled and the situation is reported for follow-on handling

### Requirement: Service order state machine follows TMF641 and publishes events

Each ServiceOrder MUST move through the states acknowledged → inProgress → completed | failed | partial | cancelled, including `pending`, `held`, `rejected`, assessingCancellation and pendingCancellation; any transition not allowed MUST be rejected with a TMF-shaped 409. Creation MUST publish exactly one `ServiceOrderCreateEvent`; every state change exactly one `ServiceOrderStateChangeEvent` in the platform event convention, committed with the state change.

#### Scenario: Creation publishes exactly one create event

- **WHEN** decomposition creates a service order for product order `po-1`
- **THEN** exactly one `ServiceOrderCreateEvent` is published with subject equal to the service order id and extensions `orderid` and `correlationid` populated

#### Scenario: State change publishes exactly one event

- **WHEN** a service order transitions from acknowledged to inProgress
- **THEN** exactly one `ServiceOrderStateChangeEvent` is published with subject equal to the service order id and extensions `orderid` and `correlationid` populated

#### Scenario: Invalid transition is rejected

- **GIVEN** a service order in state completed
- **WHEN** a transition back to inProgress is requested
- **THEN** the response has status 409 with a TMF-shaped error body, and the state is unchanged

#### Scenario: A held service order is frozen until resumed

- **GIVEN** a service order in state inProgress
- **WHEN** a hold is requested
- **THEN** the service order state becomes held and a state-change event is published
- **AND WHEN** a fulfillment completion report arrives while the order is held
- **THEN** the report is rejected with status 409 and the state remains held
- **AND WHEN** the hold is released
- **THEN** the service order state returns to inProgress

#### Scenario: First fulfillment activity advances the service order

- **GIVEN** a service order in state acknowledged
- **WHEN** the first fulfillment activity report for that service order arrives
- **THEN** the service order state becomes inProgress and a `ServiceOrderStateChangeEvent` is published

#### Scenario: Redelivered fulfillment report changes nothing

- **GIVEN** a fulfillment status report that advanced service order `so-1` to inProgress has been applied
- **WHEN** the same report is delivered again
- **THEN** the service order state remains inProgress and no further `ServiceOrderStateChangeEvent` is published for that report

### Requirement: Service order retrieval follows TMF630 conventions

The component SHALL expose ServiceOrder resources per TMF630: read by id, and collection retrieval with `offset`/`limit` paging, `X-Total-Count` and `X-Result-Count` headers, `fields=` attribute selection and filtering by `state` and by product order id. Unknown ids MUST return a TMF-shaped 404.

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more service orders exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items and headers `X-Total-Count` and `X-Result-Count` whose values are consistent with the query

#### Scenario: Collection is filterable by product order

- **GIVEN** service orders exist for product orders `po-1` and `po-2`
- **WHEN** a client requests the collection filtered by product order id `po-1`
- **THEN** every returned item belongs to `po-1`, and no item of `po-2` is returned

#### Scenario: Read by id returns the order; unknown id returns 404

- **GIVEN** a service order `so-1` exists
- **WHEN** a client reads `so-1`, then reads an id that does not exist
- **THEN** the first read returns the service order with non-empty `id`, `href` and `@type`, and the second returns status 404 with a TMF-shaped error body

### Requirement: Catalog unavailability fails decomposition cleanly

When the service catalog or the product order cannot be read, decomposition MUST fail with a TMF-shaped 503 error and store no service orders, so the trigger can be retried. A retry of the same trigger after the dependency becomes readable again MUST produce exactly one set of service orders.

#### Scenario: Catalog unavailable fails cleanly and a retry creates one set

- **GIVEN** the service catalog cannot be read
- **WHEN** the decomposition trigger for product order `po-1` runs
- **THEN** the trigger fails with status 503 and a TMF-shaped error body and no service orders are stored
- **AND WHEN** the same trigger is retried after the catalog becomes readable again
- **THEN** exactly one set of service orders is created and returned

### Requirement: Service-order commands require service-ordering authorization

Submitting decomposition triggers, requesting service-order cancellation, placing and releasing holds and submitting fulfillment status reports MUST require an authenticated caller authorized for service ordering. A request with a missing or invalid access token MUST be rejected with status 401 and an authenticated caller without the service-ordering authorization with status 403, each with a TMF-shaped error body and no state change. Reading service orders requires a valid access token.

#### Scenario: Unauthenticated trigger is rejected

- **WHEN** a client without a token submits a decomposition command
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no service orders are created

#### Scenario: Caller without service-ordering authorization is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller submits a valid decomposition command
- **THEN** the response has status 403 with a TMF-shaped error body, and no service orders are created

#### Scenario: Authorized machine caller is accepted

- **GIVEN** an authenticated caller authorized for service ordering
- **WHEN** the caller submits a valid decomposition command for an accepted product order
- **THEN** the command succeeds and the service orders are created

#### Scenario: Any authenticated caller can read

- **GIVEN** a caller holding only the customer-project-manager role
- **WHEN** the caller reads the service order collection
- **THEN** the response is 200

### Requirement: Umbrella orders and their revisions are excluded from decomposition

An umbrella order, and a revision of an umbrella order, MUST NOT be decomposed: on either the acceptance event or the synchronous trigger no service order is created, no decomposition run or failure report is recorded, no decomposition event is published, and because no service order exists no orchestration plan is built for it.

#### Scenario: An umbrella order produces no service orders

- **GIVEN** an accepted umbrella order `po-u` (agreement path, carrying no parent-order or project reference)
- **WHEN** its acceptance event is consumed
- **THEN** no service order is created for `po-u`, no decomposition failure report is retrievable for `po-u`, and no decomposition or failure event is published for `po-u`

#### Scenario: A revision of an umbrella order produces no service orders

- **GIVEN** accepted umbrella order `po-u` and a revision `po-u-rev` supplementing it
- **WHEN** the acceptance event of the revision is consumed
- **THEN** no service order is created or updated for `po-u-rev` or `po-u`, no decomposition failure report is retrievable for `po-u-rev`, and no decomposition or failure event is published for `po-u-rev`

#### Scenario: A synchronous decomposition trigger for an umbrella order is refused

- **WHEN** the synchronous decomposition command is submitted for umbrella order `po-u`
- **THEN** the response is 409 with a TMF-shaped error body naming the reason, no service order exists for `po-u`, and no decomposition run is recorded for `po-u`
