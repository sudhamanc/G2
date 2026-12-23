# Spec Delta

## ADDED Requirements

### Requirement: Lifecycle orders are validated against installed-base references at intake

A TMF622 order whose items carry `action: modify` or `action: delete` is a lifecycle order acting on existing installed-base entries. Each such item MUST reference its entry by entry identifier and inventory type. At intake — over both entries — the platform MUST read the referenced entries and verify each exists and is `active`, else reject the whole order with a TMF-shaped 400 naming the item and reason. New-sale orders (`action: add`) are not subject to this validation.

#### Scenario: Change order referencing an active entry is accepted

- **GIVEN** an installed-base entry `ib-1` for customer `cust-1` at site `site-1` is `active`
- **WHEN** CPQ submits a TMF622 order whose item carries `action: modify` referencing `ib-1`
- **THEN** the response has status 201 with the order in state `acknowledged`, and the item's installed-base reference is retrievable from the order

#### Scenario: Order referencing an unknown installed-base entry is rejected

- **WHEN** CPQ submits an order whose item carries `action: modify` referencing an entry identifier the installed base does not know
- **THEN** the response has status 400 with a TMF-shaped error body naming the item and the unknown entry, and no order is created

#### Scenario: Order targeting a terminated entry is rejected

- **GIVEN** installed-base entry `ib-2` is `terminated`
- **WHEN** CPQ submits an order whose item carries `action: delete` referencing `ib-2`
- **THEN** the response has status 400 naming the item, the entry and its state `terminated`, and no order is created

#### Scenario: Async submission is validated the same way

- **WHEN** the same lifecycle order referencing unknown entry `ib-9` arrives over the asynchronous channel
- **THEN** no order is created and the asynchronous entry receives the rejection result naming the unknown entry

#### Scenario: Re-submission with the same key returns the original rejection

- **GIVEN** a lifecycle order submission with `Idempotency-Key` `key-1` was rejected with status 400 for an unknown entry
- **WHEN** the same submission is re-sent with `Idempotency-Key` `key-1`
- **THEN** the response carries the original rejection result and no order is created

### Requirement: Installed-base unavailability fails lifecycle intake cleanly

When the installed base cannot be read during intake of a lifecycle order, intake MUST fail with a TMF-shaped 503 error and store no order, so the sender can retry; a stale or empty installed base MUST NOT be accepted as validation input. A retry of the same submission with the same idempotency key after the installed base becomes readable again MUST create exactly one order.

#### Scenario: Unavailable installed base fails intake cleanly and a retry creates one order

- **GIVEN** the installed base cannot be read
- **WHEN** CPQ submits a lifecycle order with `Idempotency-Key` `key-1`
- **THEN** the response has status 503 with a TMF-shaped error body and no order is stored
- **AND WHEN** the same submission is retried with `Idempotency-Key` `key-1` after the installed base becomes readable again
- **THEN** exactly one order is created and returned

### Requirement: Changes to live services are new orders, never edits to the original order

Once an order has reached a final state, the installed-base changes it produced can only be requested by submitting a new lifecycle order (`action: modify` or `delete`) referencing the installed-base entries. An attempt to alter a final-state order's items to change a live service — including reopening it or amending its items — MUST be rejected with a TMF-shaped error and leave the order and the installed base unchanged.

#### Scenario: Amending a completed order to change a live service is rejected

- **GIVEN** a completed order whose item activated the service recorded as installed-base entry `ib-1`
- **WHEN** a client submits an amendment to that order's items to change the service
- **THEN** the response has a TMF-shaped error status, the completed order is unchanged, and the installed base is unchanged

#### Scenario: The supported path is a new lifecycle order

- **GIVEN** a completed order whose item activated the service recorded as installed-base entry `ib-1` in state `active`
- **WHEN** CPQ submits a new TMF622 order whose item carries `action: modify` referencing `ib-1`
- **THEN** the new order is accepted per the lifecycle intake validation, and the original completed order remains unchanged