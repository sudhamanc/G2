# product-ordering Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of product ordering: the entry point where enterprise product orders arrive from CPQ as TMF622 ProductOrder resources, over both synchronous REST and asynchronous queue. Orders are validated against the published catalog version they reference, tracked through the TMF622 state machine, amended mid-flight as revisions, and cancelled via the TMF622 cancellation flow. Orders are long-running — weeks to months, and possibly open for more than a year — so no order may be force-closed by age. Every state change is published as an event on the platform event hub.

## Requirements

### Requirement: Orders are accepted over sync and async entry with one idempotent handler

The component SHALL accept a ProductOrder submission both synchronously (REST create) and asynchronously (the platform's asynchronous channel), and both entries MUST share one idempotent handler: a duplicate submission — same `Idempotency-Key` or same CPQ `externalId` natural key — MUST return the original result without creating a second order, regardless of which entry the duplicate arrives on.

#### Scenario: Sync submission creates the order

- **WHEN** CPQ submits a valid ProductOrder over REST with idempotency key `key-1`
- **THEN** the response has status 201 with a ProductOrder carrying non-empty `id`, `href`, `@type` and state `acknowledged`, and the order is retrievable by id

#### Scenario: Async submission with the same natural key returns the original result

- **GIVEN** an order with CPQ `externalId` `ext-1` was created synchronously
- **WHEN** the same order arrives again over the asynchronous channel with `externalId` `ext-1`
- **THEN** no second order is created and the asynchronous entry receives the result of the original order

#### Scenario: Concurrent duplicates execute once

- **GIVEN** two identical submissions with the same idempotency key arrive concurrently over both entries
- **WHEN** both are processed
- **THEN** exactly one order exists and both submissions receive the same original result

#### Scenario: Sync re-submission with the same key returns the original result

- **GIVEN** a submission with `Idempotency-Key` `key-1` returned status 201 for order `po-1`
- **WHEN** the same submission request is sent again with `Idempotency-Key` `key-1`
- **THEN** the response carries the original result with order id `po-1`, and exactly one order exists for that request

### Requirement: Orders are validated against the published catalog version they reference

An incoming order MUST be validated against the published product catalog version its items reference: the referenced product specification version MUST exist and be in state `active`, and item characteristics MUST satisfy the version's typed constraints. A validation failure MUST reject the whole order with a TMF-shaped 400 error identifying the offending item and reason, and MUST NOT create a partially accepted order.

#### Scenario: Order citing an unknown catalog version is rejected

- **WHEN** CPQ submits an order whose item references product specification `ps-1` at a version that does not exist in the published catalog
- **THEN** the response has status 400 with a TMF-shaped error body naming the item and the missing version, and no order is created

#### Scenario: Invalid characteristic rejects the whole order

- **GIVEN** an order with two items, the second carrying a characteristic value outside its specification's constraints
- **WHEN** the order is submitted
- **THEN** the response has status 400 identifying the failing item and characteristic, and no order is created

#### Scenario: Order citing a non-active version is rejected

- **GIVEN** a product specification version in state `draft`
- **WHEN** CPQ submits an order whose item cites that version
- **THEN** the response has status 400 with a TMF-shaped error body naming the item and the version's state, and no order is created

### Requirement: ProductOrder state machine follows TMF622

Each ProductOrder MUST move through the states acknowledged → inProgress → completed | failed | partial | cancelled, including the states `pending`, `held` and `rejected` and the cancellation states assessingCancellation and pendingCancellation, and any transition not allowed by the TMF622 state machine MUST be rejected with a TMF-shaped 409 error. An order MUST NOT be force-closed or aged out because of its duration: an order open for more than 12 months MUST remain valid and trackable.

#### Scenario: Progression to inProgress on fulfillment start

- **GIVEN** an order in state acknowledged whose fulfillment has begun
- **WHEN** the first fulfillment activity is reported
- **THEN** the order state becomes inProgress and a state-change event is published

#### Scenario: Transition from a final state is rejected

- **GIVEN** an order in state completed
- **WHEN** a client requests a transition back to inProgress
- **THEN** the response has status 409 with a TMF-shaped error body, and the state is unchanged

#### Scenario: An order open for over 12 months stays valid

- **GIVEN** an order created more than 12 months ago that is still inProgress
- **WHEN** the order is read
- **THEN** it is returned with its current state and no expiry, closure or error is reported

#### Scenario: A held order is frozen until resumed

- **GIVEN** an order in state inProgress
- **WHEN** a hold is requested
- **THEN** the order state becomes held and a state-change event is published
- **AND WHEN** a fulfillment completion report arrives while the order is held
- **THEN** the report is rejected with status 409 and the state remains held
- **AND WHEN** the hold is released
- **THEN** the order state returns to inProgress

### Requirement: Cancellation follows the TMF622 cancellation flow

The component SHALL support cancelling an in-flight order via the TMF622 cancellation flow: a cancellable order moves to pendingCancellation (or assessingCancellation when fulfillment work must first be stopped) and then to cancelled once all fulfillment work has stopped; a request on a final-state order is rejected with a TMF-shaped 409 error. Work already past PONR MUST be reported rather than silently dropped. Each accepted cancellation MUST publish `CancelProductOrderCreateEvent` and a `CancelProductOrderStateChangeEvent` for each cancellation state change.

#### Scenario: Cancel an in-flight order

- **GIVEN** an order in state inProgress whose fulfillment work is before PONR
- **WHEN** a cancellation is requested
- **THEN** the order moves to pendingCancellation, a cancellation event is published, and once fulfillment confirms all work stopped the order reaches cancelled

#### Scenario: Cancel a completed order is rejected

- **GIVEN** an order in state completed
- **WHEN** a cancellation is requested
- **THEN** the response has status 409 with a TMF-shaped error body, and the state is unchanged

#### Scenario: Cancellation of an order with no fulfillment work completes immediately

- **GIVEN** an order in state acknowledged with no fulfillment work started
- **WHEN** a cancellation is requested
- **THEN** the order reaches cancelled, and `CancelProductOrderCreateEvent` and `CancelProductOrderStateChangeEvent` events are published

#### Scenario: Cancellation waits for confirmation when work must stop

- **GIVEN** an order in state inProgress whose fulfillment work has not yet stopped
- **WHEN** a cancellation is requested
- **THEN** the order moves to pendingCancellation and remains there until downstream confirms all work has stopped
- **AND WHEN** the confirmation arrives
- **THEN** the order reaches cancelled and a `CancelProductOrderStateChangeEvent` is published

#### Scenario: Work past PONR is reported, not silently dropped

- **GIVEN** an order whose fulfillment work has passed the point of no return
- **WHEN** a cancellation is requested
- **THEN** the work past PONR is reported for follow-on handling and the order is not silently marked cancelled

### Requirement: Revisions amend an in-flight order

The component SHALL support amending an in-flight order as a revision (supplement): the revision is a new ProductOrder that references the original order, MUST be validated like a new order, and the relationship between original and revision MUST be retrievable from both orders. A revision request on an order in a final state MUST be rejected with a TMF-shaped 409 error.

#### Scenario: Revise an in-progress order

- **GIVEN** an order in state inProgress
- **WHEN** CPQ submits a valid revision referencing that order
- **THEN** the revision is accepted, references the original order, and the relationship is retrievable from both orders

#### Scenario: Revise a completed order is rejected

- **GIVEN** an order in state completed
- **WHEN** a revision referencing it is submitted
- **THEN** the response has status 409 with a TMF-shaped error body, and no revision is created

#### Scenario: An invalid revision is rejected like an invalid order

- **GIVEN** an order in state inProgress
- **WHEN** CPQ submits a revision whose item cites a product specification version in state `draft`
- **THEN** the response has status 400 naming the offending item and version, and no revision is created

### Requirement: Every state change is published as an event

Every ProductOrder state change MUST publish exactly one `ProductOrderStateChangeEvent` on the platform event hub in the platform event convention: CloudEvents 1.0 envelope, type `galaxy.product-ordering.ProductOrderStateChangeEvent`, subject the order id, extensions `orderid` and `correlationid` populated, written through the transactional outbox in the same transaction as the state change. Acceptance of an order MUST publish exactly one `ProductOrderCreateEvent` in the same convention.

#### Scenario: State change publishes exactly one event

- **WHEN** an order transitions from acknowledged to inProgress
- **THEN** exactly one `ProductOrderStateChangeEvent` is published with subject equal to the order id and extensions `orderid` and `correlationid` populated

#### Scenario: Acceptance publishes a create event

- **WHEN** an order is accepted over either entry
- **THEN** exactly one `ProductOrderCreateEvent` is published with subject equal to the order id and extensions `orderid` and `correlationid` populated

#### Scenario: A registered listener receives the event

- **GIVEN** a listener registered on the platform event hub for `ProductOrderStateChangeEvent`
- **WHEN** an order transitions from acknowledged to inProgress
- **THEN** the listener receives the event with the order id as subject and the new state `inProgress` in the payload

### Requirement: Order retrieval follows TMF630 conventions

The component SHALL expose ProductOrder resources per TMF630: read by id, and collection retrieval with `offset`/`limit` paging, `X-Total-Count` and `X-Result-Count` headers, `fields=` attribute selection and filtering by `state`. Unknown ids MUST return a TMF-shaped 404.

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more orders exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items and headers `X-Total-Count` and `X-Result-Count` whose values are consistent with the query

#### Scenario: Collection is filterable by state

- **GIVEN** orders exist in states `acknowledged` and `inProgress`
- **WHEN** a client requests the collection filtered by `state=inProgress`
- **THEN** every returned item reports state `inProgress`, and no item in another state is returned

#### Scenario: Read by id returns the order; unknown id returns 404

- **GIVEN** an order `po-1` exists
- **WHEN** a client reads `po-1`, then reads an id that does not exist
- **THEN** the first read returns the order with non-empty `id`, `href` and `@type`, and the second returns status 404 with a TMF-shaped error body

### Requirement: Order updates are limited to patchable fields

Updates MUST accept `application/merge-patch+json` and change only patchable fields. An attempt to change a non-patchable field, or any field of an order in a final state, MUST be rejected with a TMF-shaped error and leave the order unchanged.

#### Scenario: Merge-patch updates a patchable field

- **GIVEN** an order in state inProgress with a requested completion date
- **WHEN** a client sends a PATCH with content type `application/merge-patch+json` changing only the requested completion date
- **THEN** the response has status 200, the date is updated, and every other field is unchanged

#### Scenario: Patching a final-state order is rejected

- **GIVEN** an order in state completed
- **WHEN** a client sends a merge-patch changing a patchable field
- **THEN** the response has status 409 with a TMF-shaped error body, and the order is unchanged

### Requirement: Order item relationships are exposed per TMF622

Relationships between product order items (for example bundled items that must be fulfilled together) SHALL be stored and retrievable as TMF622 `productOrderItemRelationship` resources, and a relationship referencing a non-existent order item MUST be rejected.

#### Scenario: Create and read an item relationship

- **WHEN** a relationship is created between two items of the same order
- **THEN** the response has status 201 with a relationship resource carrying non-empty `id`, `href` and `@type`, and it is readable from both items

#### Scenario: Relationship to a missing item is rejected

- **WHEN** a relationship is created referencing an order item id that does not exist
- **THEN** the response has status 400 with a TMF-shaped error body, and no relationship is stored

### Requirement: Order commands require order-intake authorization

Submitting orders, requesting cancellation, submitting revisions, placing and releasing holds and creating item relationships MUST require an authenticated caller authorized for order intake. A request with a missing or invalid access token MUST be rejected with status 401 and an authenticated caller without the order-intake authorization with status 403, each with a TMF-shaped error body and no state change. Reading orders requires a valid access token.

#### Scenario: Unauthenticated submission is rejected

- **WHEN** a client without a token submits a valid ProductOrder
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no order is created

#### Scenario: Caller without order-intake authorization is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller submits a valid ProductOrder
- **THEN** the response has status 403 with a TMF-shaped error body, and no order is created

#### Scenario: Authorized machine caller is accepted

- **GIVEN** an authenticated caller authorized for order intake
- **WHEN** the caller submits a valid ProductOrder
- **THEN** the response has status 201 and the order is created

### Requirement: Catalog unavailability fails order intake cleanly

When the product catalog cannot be read, intake MUST fail with a TMF-shaped 503 error and store no order, so the sender can retry. A retry of the same submission with the same idempotency key after the catalog becomes readable again MUST create exactly one order.

#### Scenario: Catalog unavailable fails intake cleanly and a retry creates one order

- **GIVEN** the product catalog cannot be read
- **WHEN** CPQ submits an order with `Idempotency-Key` `key-1`
- **THEN** the response has status 503 with a TMF-shaped error body and no order is stored
- **AND WHEN** the same submission is retried with `Idempotency-Key` `key-1` after the catalog becomes readable again
- **THEN** exactly one order is created and returned

### Requirement: Fulfillment status reports advance order state

The component SHALL advance order state from fulfillment status reports received from downstream fulfillment components. A status report referencing an unknown order MUST be rejected with a TMF-shaped 404, a report that would cause a transition not allowed by the TMF622 state machine MUST be rejected with a TMF-shaped 409, and redelivery of a report already applied MUST NOT change the order state again.

#### Scenario: First activity report advances the order to inProgress

- **GIVEN** an order in state acknowledged
- **WHEN** the first fulfillment activity report for that order arrives
- **THEN** the order state becomes inProgress and a `ProductOrderStateChangeEvent` is published

#### Scenario: Report for an unknown order is rejected

- **WHEN** a fulfillment status report references an order id that does not exist
- **THEN** the report is rejected with status 404 and a TMF-shaped error body

#### Scenario: Redelivered report changes nothing

- **GIVEN** a fulfillment status report that advanced order `po-1` to inProgress has been applied
- **WHEN** the same report is delivered again
- **THEN** the order state remains inProgress and no further `ProductOrderStateChangeEvent` is published for that report
