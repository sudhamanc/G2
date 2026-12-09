# service-ordering Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of service ordering: the decomposition step between product ordering and orchestration. When a product order is accepted, its items are decomposed — using the decomposition rules of the catalog version the order cites — into TMF641 ServiceOrder resources, one set per product order, traceable back to the originating items and rule versions. Decomposition is idempotent under event redelivery, deterministic for the same catalog data, and propagates product-order revisions and cancellations to service orders that have not passed the point of no return. Every state change is published as an event.

## Requirements

### Requirement: Product orders are decomposed into service orders

On acceptance of a product order, the component SHALL produce ServiceOrder resources (TMF641) whose items realize the customer-facing and resource-facing service specifications required by the decomposition rules for each product order item. Each service order item MUST record the product order item it came from and the decomposition rule version used, so every service order item is traceable to its origin.

#### Scenario: Decomposition produces traceable service orders

- **GIVEN** an accepted product order with one item citing product specification `ps-1` version 2 whose decomposition rule maps to one CFS and one RFS specification
- **WHEN** decomposition runs
- **THEN** a ServiceOrder exists whose items reference those service specifications, and each item records the source product order item id and the rule version used

#### Scenario: Multi-site order decomposes per site

- **GIVEN** a product order with items for three sites
- **WHEN** decomposition runs
- **THEN** the resulting service orders cover all three sites, and no site's work is merged into another's

### Requirement: Decomposition is idempotent under redelivery

Redelivery of the same product order acceptance (duplicate event or retried message) MUST NOT create duplicate service orders: decomposition SHALL be keyed on the product order id, and a second delivery MUST observe the already-created service orders and produce no further ones.

#### Scenario: Duplicate acceptance event creates no duplicates

- **GIVEN** decomposition for product order `po-1` has completed
- **WHEN** the same product order acceptance event is delivered again
- **THEN** the set of service orders for `po-1` is unchanged

### Requirement: Decomposition failures are reported, not silent

If no decomposition rule exists for a product order item, or a referenced service specification is not fulfillable (no published fulfillment pattern), decomposition MUST fail for that order with a TMF-shaped error identifying the offending item and reason, the product order MUST NOT be left partially decomposed without an explicit report, and the failure MUST be visible to order operations as fallout.

#### Scenario: Missing rule fails decomposition visibly

- **GIVEN** a product order item citing a product specification with no decomposition rule
- **WHEN** decomposition runs
- **THEN** decomposition fails with a TMF-shaped error naming the item, and the failure appears in the order operations fallout view

### Requirement: Product order revisions propagate to service orders before PONR

When a product order is revised, the component SHALL diff the revision against the current service orders: service order work before the point of no return MUST be updated to match the revision, and work already past PONR MUST NOT be silently changed — it MUST be reported so follow-on work or rejection of the amendment can be decided. A revision on an order whose service orders are all past PONR MUST be reported as not amendable in place.

#### Scenario: Pre-PONR revision updates service orders

- **GIVEN** a product order in flight whose service order items are all before PONR
- **WHEN** a valid revision is accepted for the product order
- **THEN** the affected service order items are updated to reflect the revision and the updates are traceable to the revision id

#### Scenario: Post-PONR work is reported, not silently changed

- **GIVEN** a service order item that has passed PONR
- **WHEN** a revision affecting it arrives
- **THEN** the item is not modified, and the situation is reported for follow-on handling or amendment rejection

### Requirement: Product order cancellation propagates to service orders

When a product order is cancelled, cancellation MUST propagate to every service order of that order that can still be cancelled, moving them through the TMF641 cancellation states; service order items past PONR MUST be reported rather than silently cancelled.

#### Scenario: Cancellation propagates before PONR

- **GIVEN** a product order in flight with service orders whose items are before PONR
- **WHEN** the product order cancellation is accepted
- **THEN** each cancellable service order moves to pendingCancellation and then cancelled, with events published for each transition

### Requirement: Service order state machine follows TMF641 and publishes events

Each ServiceOrder MUST move through the states acknowledged → inProgress → completed | failed | partial | cancelled, and any transition not allowed MUST be rejected with a TMF-shaped 409 error. Every state change MUST publish a `ServiceOrderStateChangeEvent` on the platform event hub in the platform event convention, with the service order id as subject and the `orderid` and `correlationid` extensions populated, committed in the same transaction as the state change.

#### Scenario: State change publishes exactly one event

- **WHEN** a service order transitions from acknowledged to inProgress
- **THEN** exactly one `ServiceOrderStateChangeEvent` is published with subject equal to the service order id and extensions `orderid` and `correlationid` populated

#### Scenario: Invalid transition is rejected

- **GIVEN** a service order in state completed
- **WHEN** a transition back to inProgress is requested
- **THEN** the response has status 409 with a TMF-shaped error body, and the state is unchanged
