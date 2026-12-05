# product-ordering Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of product ordering: the entry point where enterprise product orders arrive from CPQ as TMF622 ProductOrder resources, over both synchronous REST and asynchronous queue. Orders are validated against the published catalog version they reference, tracked through the TMF622 state machine, amended mid-flight as revisions, and cancelled via the TMF622 cancellation flow. Orders are long-running — weeks to months, and possibly open for more than a year — so no order may be force-closed by age. Every state change is published as an event on the platform event hub.

## Requirements

### Requirement: Orders are accepted over sync and async entry with one idempotent handler

The component SHALL accept a ProductOrder submission both synchronously (REST create) and asynchronously (queue message), and both entries MUST share one idempotent handler: a duplicate submission — same `Idempotency-Key` or same CPQ `externalId` natural key — MUST return the original result without creating a second order.

#### Scenario: Sync submission creates the order

- **WHEN** CPQ submits a valid ProductOrder over REST with idempotency key `key-1`
- **THEN** the response has status 201 with a ProductOrder carrying non-empty `id`, `href`, `@type` and state `acknowledged`, and the order is retrievable by id

#### Scenario: Async submission with the same natural key returns the original result

- **GIVEN** an order with CPQ `externalId` `ext-1` was created synchronously
- **WHEN** the same order arrives again over the queue with `externalId` `ext-1`
- **THEN** no second order is created and the asynchronous entry receives the result of the original order

#### Scenario: Concurrent duplicates execute once

- **GIVEN** two identical submissions with the same idempotency key arrive concurrently over both entries
- **WHEN** both are processed
- **THEN** exactly one order exists and both submissions receive the same original result

### Requirement: Orders are validated against the published catalog version they reference

An incoming order MUST be validated against the published product catalog version its items reference: the referenced product specification versions must exist and be active, and item characteristics must satisfy the specification's constraints. A validation failure MUST reject the order with a TMF-shaped 400 error identifying the offending item and reason, and MUST NOT create a partially accepted order.

#### Scenario: Order citing an unknown catalog version is rejected

- **WHEN** CPQ submits an order whose item references product specification `ps-1` at a version that does not exist in the published catalog
- **THEN** the response has status 400 with a TMF-shaped error body naming the item and the missing version, and no order is created

#### Scenario: Invalid characteristic rejects the whole order

- **GIVEN** an order with two items, the second carrying a characteristic value outside its specification's constraints
- **WHEN** the order is submitted
- **THEN** the response has status 400 identifying the failing item and characteristic, and no order is created

### Requirement: ProductOrder state machine follows TMF622

Each ProductOrder MUST move through the states acknowledged → inProgress → completed | failed | partial | cancelled, including the cancellation states pendingCancellation and assessingCancellation and the held state, and any transition not allowed by the TMF622 state machine MUST be rejected with a TMF-shaped 409 error. An order MUST NOT be force-closed or aged out because of its duration: an order open for more than 12 months MUST remain valid and trackable.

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

### Requirement: Cancellation follows the TMF622 cancellation flow

The component SHALL support cancelling an in-flight order via the TMF622 cancellation flow. A cancellation request on an order that can still be cancelled MUST move the order to pendingCancellation (or assessingCancellation when fulfillment work must first be stopped) and then to cancelled once all fulfillment work has stopped; a cancellation request on an order in a final state MUST be rejected with a TMF-shaped 409 error. Cancellation before the point of no return of the underlying plan MUST succeed; work already past PONR MUST be reported rather than silently dropped.

#### Scenario: Cancel an in-flight order

- **GIVEN** an order in state inProgress whose fulfillment work is before PONR
- **WHEN** a cancellation is requested
- **THEN** the order moves to pendingCancellation, a cancellation event is published, and once fulfillment confirms all work stopped the order reaches cancelled

#### Scenario: Cancel a completed order is rejected

- **GIVEN** an order in state completed
- **WHEN** a cancellation is requested
- **THEN** the response has status 409 with a TMF-shaped error body, and the state is unchanged

### Requirement: Revisions amend an in-flight order

The component SHALL support amending an in-flight order as a revision (supplement): the revised order MUST reference the original order, MUST be validated like a new order, and the relationship between original and revision MUST be retrievable. A revision request on an order in a final state MUST be rejected with a TMF-shaped 409 error.

#### Scenario: Revise an in-progress order

- **GIVEN** an order in state inProgress
- **WHEN** CPQ submits a valid revision referencing that order
- **THEN** the revision is accepted, references the original order, and the relationship is retrievable from both orders

#### Scenario: Revise a completed order is rejected

- **GIVEN** an order in state completed
- **WHEN** a revision referencing it is submitted
- **THEN** the response has status 409 with a TMF-shaped error body, and no revision is created

### Requirement: Order item relationships are exposed per TMF679

Relationships between product order items (for example bundled items that must be fulfilled together) SHALL be stored and retrievable as TMF679 ProductOrderItemRelationship resources, and a relationship referencing a non-existent order item MUST be rejected.

#### Scenario: Create and read an item relationship

- **WHEN** a relationship is created between two items of the same order
- **THEN** the response has status 201 with a relationship resource carrying non-empty `id`, `href` and `@type`, and it is readable from both items

#### Scenario: Relationship to a missing item is rejected

- **WHEN** a relationship is created referencing an order item id that does not exist
- **THEN** the response has status 400 with a TMF-shaped error body, and no relationship is stored

### Requirement: Every state change is published as an event

Every ProductOrder state change MUST publish a `ProductOrderStateChangeEvent` on the platform event hub in the platform event convention, with the order id as the event subject and the `orderid` and `correlationid` extensions populated, committed in the same transaction as the state change.

#### Scenario: State change publishes exactly one event

- **WHEN** an order transitions from acknowledged to inProgress
- **THEN** exactly one `ProductOrderStateChangeEvent` is published with subject equal to the order id and extensions `orderid` and `correlationid` populated
