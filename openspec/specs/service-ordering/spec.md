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

### Requirement: Customer-scoped service-order reads return only orders of assigned customers

A customer-scoped caller (identity-access definition: `customerProjectManager` or `programManager`, not `admin`, `orderOperations`, `integrationEngineer` or `internalReadOnly`) SHALL read only service orders whose product order carries an assigned customer reference at read time. A collection MUST list only those orders and count only them in `X-Total-Count` and `X-Result-Count`. A direct read outside scope MUST return a TMF-shaped 403 with no data; an unknown id MUST return a TMF-shaped 404.

#### Scenario: A project manager lists only assigned customers' service orders

- **GIVEN** 100 service orders exist: 30 belong to product orders whose customer is `customer-a`, 20 to `customer-b`, 10 to `cust-1`, and 40 to product orders with no customer reference; and user `galaxy-pm` holds the `customerProjectManager` role and is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder` with `offset=0` and `limit=50`
- **THEN** the response is 200 with 30 orders, every returned order belongs to `customer-a`, `X-Total-Count` is 30 and `X-Result-Count` is 30, and no service order of `customer-b`, `cust-1` or a product order with no customer reference appears

#### Scenario: Service-order paging totals count only visible orders

- **GIVEN** the same 100 service orders and `galaxy-pm` assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder` with `offset=20` and `limit=10`
- **THEN** the response is 200 with 10 orders, `X-Total-Count` is 30 and `X-Result-Count` is 10, and every returned order belongs to `customer-a`

#### Scenario: The state filter counts only visible orders

- **GIVEN** 4 `customer-a` service orders are in state `inProgress`, 6 `customer-b` service orders are in state `inProgress`, and 8 service orders of product orders with no customer reference are in state `inProgress`; and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?state=inProgress`
- **THEN** the response is 200 with 4 orders, every returned order belongs to `customer-a` and reports state `inProgress`, and `X-Total-Count` is 4

#### Scenario: A service order belongs to the customer of its originating product order

- **GIVEN** service order `so-a` was decomposed from product order `po-a` of `customer-a`, `so-b` from `po-b` of `customer-b`, and `so-n` from a product order with no customer reference; and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a`
- **THEN** the response is 200 with the service order and its items
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-b` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** each response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no service order data is returned

#### Scenario: Service orders of a child order follow the same customer rule

- **GIVEN** child product order `po-c` of `customer-a` has service order `so-c`, child product order `po-c2` of `customer-b` has service order `so-c2`, and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-c` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-c2`
- **THEN** `so-c` returns 200 with its data and `so-c2` returns 403 with a TMF `Error` body and no data

#### Scenario: A project manager filtering by another customer's product order is refused

- **GIVEN** product order `po-b` of `customer-b` has service orders, and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?productOrderId=po-b`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no service order or count is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?productOrderId=7f0c0f0e-0000-4000-8000-000000000000` (a valid identifier that matches no product order)
- **THEN** the response is 403 with a TMF `Error` body and no service order or count is returned

#### Scenario: A project manager reading an unknown service order id receives 404

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/7f0c0f0e-0000-4000-8000-000000000000` which matches no service order
- **THEN** the response is 404 with a TMF `Error` body

#### Scenario: A program manager reads the union of supervised customers

- **GIVEN** `pgm-1` holds only the `programManager` role and oversees `pm-1` (assigned to `customer-a`) and `pm-2` (assigned to `customer-b`); and the 100 service orders exist (30 `customer-a`, 20 `customer-b`, 10 `cust-1`, 40 from product orders with no customer reference)
- **WHEN** `pgm-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100`
- **THEN** the response is 200 with `X-Total-Count` 50 (the 30 `customer-a` and 20 `customer-b` orders), and no `cust-1` or no-customer service order appears

#### Scenario: A caller holding a scoped role and an unrestricted role reads all service orders

- **GIVEN** `pm-ops` holds both `customerProjectManager` (assigned to `customer-a`) and `orderOperations`; `so-n` belongs to a product order with no customer reference; and the 100 service orders exist
- **WHEN** `pm-ops` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100`
- **THEN** the response is 200 with `X-Total-Count` 100
- **AND WHEN** `pm-ops` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** the response is 200 with the service order data

#### Scenario: A product order customer change moves its service orders with it

- **GIVEN** product order `po-a` references `customer-a` and is in state `inProgress`; service order `so-a` was decomposed from `po-a` and its stored `relatedParty` snapshot still references `customer-a`; `galaxy-pm` is assigned only to `customer-a`; `pm-b` is assigned only to `customer-b`
- **WHEN** an authorized caller sends `PATCH /tmf-api/productOrderingManagement/v5/productOrder/po-a` with `application/merge-patch+json` setting `relatedParty` to reference `customer-b`
- **THEN** `pm-b` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a` and receives 200 with the service order data, and `pm-b` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-a` and receives 200
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** the single read is 403 with a TMF `Error` body and no data, and `so-a` is absent from the collection

#### Scenario: A service order's own relatedParty change does not change its scope

- **GIVEN** product order `po-a` references `customer-a` and is in state `inProgress`; service order `so-a` was decomposed from `po-a` and is in state `inProgress`; `galaxy-pm` is assigned only to `customer-a`; `pm-b` is assigned only to `customer-b`
- **WHEN** an authorized caller sends `PATCH /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a` with `application/merge-patch+json` setting `relatedParty` to reference `customer-b`
- **THEN** `pm-b` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a` and receives 403 with a TMF `Error` body and no data
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-a`
- **THEN** the response is 200 with the service order data

### Requirement: Service-order sub-resource reads follow the order's customer scoping

Cancellation reads and decomposition-status reads MUST apply the same customer scoping as the service order or product order they concern. A customer-scoped caller MUST receive a TMF-shaped 403 with no data for a cancellation or decomposition run outside the caller's scope, and a TMF-shaped 404 when no such order or run exists.

#### Scenario: A project manager reads the cancellation of their service order

- **GIVEN** cancellation `c-a` belongs to service order `so-a` of `customer-a`; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/cancelServiceOrder/c-a`
- **THEN** the response is 200 with the cancellation resource

#### Scenario: Cancellation reads of out-of-scope service orders are forbidden

- **GIVEN** cancellation `c-b` belongs to service order `so-b` of `customer-b`, and cancellation `c-n` belongs to a service order of a product order with no customer reference; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/cancelServiceOrder/c-b`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no cancellation data is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/cancelServiceOrder/c-n`
- **THEN** the response is 403 with a TMF `Error` body and no cancellation data is returned

#### Scenario: Decomposition status reads follow the product order's customer

- **GIVEN** decomposition runs exist for product order `po-a` of `customer-a`, for `po-b` of `customer-b` and for product order `po-n` with no customer reference; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/decomposition/po-a`
- **THEN** the response is 200 with the run record or failure report
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/decomposition/po-b` and `GET /tmf-api/serviceOrderingManagement/v5/decomposition/po-n`
- **THEN** each response is 403 with a TMF `Error` body and no run record or failure report is returned

#### Scenario: An unknown cancellation or decomposition id returns 404

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/serviceOrderingManagement/v5/cancelServiceOrder/7f0c0f0e-0000-4000-8000-000000000000` and `GET /tmf-api/serviceOrderingManagement/v5/decomposition/7f0c0f0e-0000-4000-8000-000000000000` (no run exists)
- **THEN** each response is 404 with a TMF `Error` body

### Requirement: Non-manager service-order readers keep full access

Callers who are not customer-scoped — administrators, order operations, integration engineering, internal read-only users, users holding none of the scoped roles and machine callers authenticated with a client-credentials token — SHALL read every service order regardless of customer, including orders whose product order has no customer reference, with collection totals counting all orders. Service-order commands and their authorization are unchanged.

#### Scenario: An administrator reads all service orders including orders with no customer

- **GIVEN** the 100 service orders exist (30 `customer-a`, 20 `customer-b`, 10 `cust-1`, 40 from product orders with no customer reference) and `admin-1` holds the `admin` role
- **WHEN** `admin-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n` (a service order of a product order with no customer reference)
- **THEN** the collection returns 200 with 100 orders, `X-Total-Count` 100 and `X-Result-Count` 100, no order is excluded by customer, and `so-n` returns 200 with its data

#### Scenario: Order operations reads all service orders

- **GIVEN** `ops-1` holds the `orderOperations` role and the 100 service orders exist
- **WHEN** `ops-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-b`
- **THEN** the collection returns 200 with `X-Total-Count` 100, and `so-b` returns 200 with its data

#### Scenario: A machine caller reads all service orders

- **GIVEN** a client-credentials token for a registered system and the 100 service orders exist
- **WHEN** the system requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-n`
- **THEN** the collection returns 200 with `X-Total-Count` 100, and `so-n` returns 200 with its data

#### Scenario: An internal read-only user reads all service orders

- **GIVEN** `ro-1` holds only the `internalReadOnly` role and the 100 service orders exist
- **WHEN** `ro-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100` and `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder/so-b`
- **THEN** the collection returns 200 with `X-Total-Count` 100, and `so-b` returns 200 with its data

#### Scenario: A user holding none of the scoped roles reads all service orders

- **GIVEN** `cat-1` holds only the `catalogManager` role and the 100 service orders exist
- **WHEN** `cat-1` requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder?limit=100`
- **THEN** the response is 200 with `X-Total-Count` 100

### Requirement: Service-order commands and reads require authorization

Submitting decomposition triggers, requesting service-order cancellation, placing and releasing holds and submitting fulfillment status reports MUST require an authenticated caller authorized for service ordering. A request with a missing or invalid access token MUST be rejected with status 401 and an authenticated caller without the service-ordering authorization with status 403, each with a TMF-shaped error body and no state change. Reading service orders requires a token and a policy allow.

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

#### Scenario: A policy-allowed project manager reads only assigned customers' service orders

- **GIVEN** service orders exist for `customer-a` and `customer-b`, and `galaxy-pm` holds `customerProjectManager` and is assigned only to `customer-a`
- **WHEN** `galaxy-pm` reads the service order collection with a valid access token and a policy allow
- **THEN** the response is 200 and contains only `customer-a` service orders

#### Scenario: A policy-denied caller cannot read service orders

- **GIVEN** an authenticated caller whose policy decision on a service-order read is deny
- **WHEN** the caller requests `GET /tmf-api/serviceOrderingManagement/v5/serviceOrder`
- **THEN** the response is 403 with a TMF `Error` body and no service order data is returned
