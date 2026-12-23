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

An incoming order MUST be validated against the published catalog version its items reference: the referenced version MUST exist and item characteristics MUST satisfy the version's typed constraints. The version MUST be `active`, except that an item whose `action` is `modify` or `delete` MAY reference a version in state `retired`. A validation failure MUST reject the order with a TMF-shaped 400 naming the offending item and reason, and MUST NOT create a partially accepted order.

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

#### Scenario: A disconnect order citing a retired version is accepted

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a disconnect order whose single item carries `action` `delete` and references that retired version with characteristics satisfying the version's constraints
- **THEN** the response has status 201 with a ProductOrder in state `acknowledged`, and exactly one `ProductOrderCreateEvent` is published for the order

#### Scenario: A change order citing a retired version is accepted

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a change order whose single item carries `action` `modify` and references that retired version with characteristics satisfying the version's constraints
- **THEN** the response has status 201 with a ProductOrder in state `acknowledged`, and the item's retired reference is retrievable from the accepted order

#### Scenario: A new-sales order citing a retired version is rejected with a reason

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a new-sales order whose item carries `action` `add` and references that retired version
- **THEN** the response has status 400 with a TMF-shaped error body naming the item, the version, its state `retired` and the reason that retired versions are not available for new sales, and no order is created

#### Scenario: A no-change item citing a retired version is rejected

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits an order whose item carries `action` `noChange` and references that retired version
- **THEN** the response has status 400 with a TMF-shaped error body naming the item and the reason, and no order is created

#### Scenario: One offending item rejects the whole order

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits an order with two items — one with `action` `modify` citing the retired version and one with `action` `add` citing the same retired version
- **THEN** the response has status 400 identifying the offending item, and no order is created — the valid lifecycle item does not produce a partially accepted order

#### Scenario: Characteristics of a retired version are still validated

- **GIVEN** a product specification version of `ps-1` in state `retired` whose integer characteristic `bandwidthMbps` is constrained to a minimum of 10 and a maximum of 1000
- **WHEN** CPQ submits a change order whose `modify` item cites that retired version with `bandwidthMbps` set to 5000
- **THEN** the response has status 400 naming the item and the characteristic, and no order is created

#### Scenario: A revision modifying an item onto a retired version is accepted

- **GIVEN** an order in state inProgress and a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a revision referencing that order whose `modify` item cites the retired version
- **THEN** the revision is accepted with status 201, references the original order, and the original order is unchanged apart from the revision relationship

#### Scenario: A revision adding a new-sale item onto a retired version is rejected

- **GIVEN** an order in state inProgress and a product specification version of `ps-1` in state `retired`
- **WHEN** CPQ submits a revision referencing that order whose new item carries `action` `add` and cites the retired version
- **THEN** the revision is rejected with status 400 naming the offending item and the version's state, and the original order is unchanged

#### Scenario: Asynchronous intake applies the same rule

- **GIVEN** a product specification version of `ps-1` in state `retired`
- **WHEN** the same new-sales order citing that retired version arrives over the asynchronous channel instead of REST
- **THEN** the order is not created and the asynchronous entry receives the same rejection result naming the item, the version's state and the reason
- **AND WHEN** the identical submission is re-sent with the same idempotency key or `externalId`
- **THEN** the original rejection result is returned again and no order is created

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

### Requirement: Intake routing rules are configurable by product ops

The platform SHALL maintain configurable intake routing rules that decide the intake path — transactional or agreement — of a submitted ProductOrder. Each rule MUST map conditions over the order's product specification references, item characteristics, site count and site requested dates to a required path. Product ops SHALL manage rules through TMF630-style APIs. Changes apply to subsequent submissions without redeployment and MUST NOT alter accepted orders.

#### Scenario: Product ops creates a routing rule

- **GIVEN** a caller holding the catalog-manager role
- **WHEN** the caller creates a routing rule mapping a condition over item characteristics to the agreement path
- **THEN** the response has status 201 with a rule resource carrying non-empty `id`, `href` and `@type`, the rule is retrievable from the collection, and a subsequent submission matching the condition is evaluated against it

#### Scenario: Rule change takes effect without redeployment

- **GIVEN** the default site-count rule with threshold 10 is active
- **WHEN** product ops disables the site-count rule
- **THEN** a subsequent 12-site order without an agreement reference is accepted, and no redeployment occurred

#### Scenario: Accepted orders keep their path

- **GIVEN** an order was accepted on the transactional path
- **WHEN** a routing rule is added or changed afterwards
- **THEN** the accepted order's path and state are unchanged and only subsequent submissions are evaluated against the new rule set

#### Scenario: Invalid rule payload is rejected

- **WHEN** a caller submits a routing rule whose condition references an unknown field or whose target path is not transactional or agreement
- **THEN** the response has status 400 with a TMF-shaped error body and the existing rule set is unchanged

#### Scenario: Duplicate rule creation is idempotent

- **GIVEN** a caller has created a routing rule with `Idempotency-Key` `key-1`
- **WHEN** the same creation request is sent again with `Idempotency-Key` `key-1`
- **THEN** the second request receives the original status and body, and exactly one rule exists

#### Scenario: Unauthorized callers cannot configure rules

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller attempts to create or update a routing rule
- **THEN** the response has status 403 with a TMF-shaped error body and no rule is changed
- **AND WHEN** a request without a token attempts the same
- **THEN** the response has status 401 with a TMF-shaped error body

#### Scenario: The shipped default rule set implements complexity-first routing

- **WHEN** a caller reads the routing rule collection
- **THEN** the default rules cover custom product, custom SOW, build-required dedicated connectivity, and staggered or customer-driven site dates as agreement-path rules, plus a secondary site-count rule whose threshold is configurable and defaults to 10

### Requirement: Submitted orders are validated against the routing rules and mis-routed orders are rejected

Every submitted TMF622 ProductOrder — over both the sync and async entries, and including revisions — MUST be evaluated against the active routing rules before acceptance. An order without an agreement reference that matches a rule requiring the agreement path MUST be rejected with a TMF-shaped 400 naming the rule that fired and the reason; no order MUST be created. Re-submission with the same idempotency key or `externalId` MUST return the original result, including the rejection.

#### Scenario: Transactional order requiring the agreement path is rejected with a reason

- **GIVEN** the default site-count rule with threshold 10 is active
- **WHEN** CPQ submits a 12-site order without an agreement reference
- **THEN** the response has status 400 with a TMF-shaped error body naming the site-count rule and the reason, and no order is created

#### Scenario: Standard transactional order is accepted

- **GIVEN** the default rule set is active
- **WHEN** CPQ submits a valid 3-site order without an agreement reference that matches no agreement-path rule
- **THEN** the response has status 201 with a ProductOrder in state `acknowledged` and no routing rejection is reported

#### Scenario: Async submission of a mis-routed order is rejected the same way

- **WHEN** the same 12-site mis-routed order arrives over the asynchronous channel
- **THEN** the order is not created and the asynchronous entry receives the rejection result naming the rule that fired

#### Scenario: Duplicate re-submission returns the original rejection

- **GIVEN** a submission with `Idempotency-Key` `key-1` was rejected with status 400 naming the site-count rule
- **WHEN** the same submission is re-sent with `Idempotency-Key` `key-1`
- **THEN** the response carries the original rejection result and no order is created

#### Scenario: A revision crossing a routing threshold is rejected

- **GIVEN** an order in state inProgress with 3 sites
- **WHEN** CPQ submits a revision adding sites so the order exceeds the site-count threshold, without an agreement reference
- **THEN** the revision is rejected with status 400 naming the rule that fired, and the original order is unchanged

#### Scenario: Custom-product order without an agreement reference is rejected

- **GIVEN** the default rule set is active and the order's item references a product specification flagged custom
- **WHEN** CPQ submits the order without an agreement reference
- **THEN** the response has status 400 naming the custom-product rule and the reason, and no order is created

### Requirement: Routing rules are evaluated first-match-wins over the stored rule order

The platform SHALL evaluate enabled routing rules in their stored order and MUST stop at the first rule whose condition matches: that rule determines the required intake path. A transactional rule stored before agreement rules therefore acts as an override, reordering rules changes which rule fires without changing any rule's content, and a rejection MUST name the rule that fired. With the shipped default all-agreement rule set, any matching complexity signal routes to the agreement path.

#### Scenario: The first matching rule determines the path

- **GIVEN** a transactional override rule (condition: item characteristic `priority-order` equals `true`, target path transactional) stored before the default agreement-path rules
- **WHEN** CPQ submits an order that matches both the override condition and a complexity signal, without an agreement reference
- **THEN** the order is evaluated on the transactional path and accepted if otherwise valid, and no agreement-path rule fires for it

#### Scenario: Reordering rules changes precedence without redeployment

- **GIVEN** the default rule set in which the site-count rule fires on a 12-site order
- **WHEN** product ops stores a transactional override rule above the site-count rule
- **THEN** a subsequent 12-site order without an agreement reference is accepted on the transactional path, and no redeployment occurred

#### Scenario: Any complexity signal routes to the agreement path under the default rule set

- **GIVEN** the shipped default rule set, whose rules all require the agreement path
- **WHEN** a submission matches any complexity signal — custom product, custom SOW, build-required dedicated connectivity, or staggered or customer-driven site dates
- **THEN** the first matching rule requires the agreement path, and an order without an agreement reference is rejected with a TMF-shaped 400 naming that rule

### Requirement: Agreement-path orders reference a TMF651 agreement that the platform reads at intake

An order carrying a TMF651 Agreement reference — agreement id and href — as a declared extension on the ProductOrder is an agreement-path order. At intake the platform MUST read the agreement from the registered agreement system over TMF651 and verify that the agreement exists, is in an active state, and names the order's customer as a party. Each failed verification MUST reject the order with a TMF-shaped 400 naming the reason.

#### Scenario: Agreement-path order is accepted with the agreement reference recorded

- **GIVEN** an active agreement `agr-1` naming the order's customer as a party
- **WHEN** CPQ submits an order carrying the agreement reference for `agr-1`
- **THEN** the response has status 201, the order carries the agreement reference for `agr-1`, the reference is retrievable from the order, and the `ProductOrderCreateEvent` published for the order carries the agreement reference

#### Scenario: Unknown agreement reference is rejected

- **WHEN** CPQ submits an order whose agreement reference points to an agreement id the agreement system does not know
- **THEN** the response has status 400 with a TMF-shaped error body naming the unknown agreement, and no order is created

#### Scenario: Non-active agreement is rejected

- **GIVEN** agreement `agr-2` exists in state `suspended`
- **WHEN** CPQ submits an order carrying the agreement reference for `agr-2`
- **THEN** the response has status 400 naming the agreement and its state, and no order is created

#### Scenario: Customer that is not a party to the agreement is rejected

- **GIVEN** agreement `agr-3` names customer `cust-1` as a party
- **WHEN** CPQ submits an order for customer `cust-2` carrying the agreement reference for `agr-3`
- **THEN** the response has status 400 naming the reason, and no order is created

#### Scenario: Agreement system unavailability fails intake cleanly and a retry creates one order

- **GIVEN** the agreement system cannot be read
- **WHEN** CPQ submits an agreement-path order with `Idempotency-Key` `key-1`
- **THEN** the response has status 503 with a TMF-shaped error body and no order is stored
- **AND WHEN** the same submission is retried with `Idempotency-Key` `key-1` after the agreement system becomes readable again
- **THEN** exactly one order is created and returned

#### Scenario: The agreement read is triggered by the reference, not by a rule match

- **GIVEN** the shipped default routing rule set is active
- **WHEN** CPQ submits an order that matches no routing rule (a standard order with no complexity signal and within the site-count threshold) but carries an agreement reference for an active agreement naming the order's customer as a party
- **THEN** the platform still reads and verifies that agreement — carrying the reference is what places the order on the agreement path — and the order is accepted with the agreement reference recorded

### Requirement: Ordered values are validated against the agreement's contracted values

For agreement-path orders the platform SHALL read the agreement's term, pricing and contracted values from the TMF651 agreement and MUST validate ordered values against them using configurable validation rules maintained by product ops. Each rule MUST compare an ordered value — item quantity, item characteristic or requested date — against the corresponding contracted value. A violating order MUST be rejected with a TMF-shaped 400 enumerating each violation with the item and both values.

#### Scenario: Ordered quantity exceeding the contracted quantity is rejected

- **GIVEN** agreement `agr-1` contracts quantity 5 for product specification `ps-1`
- **WHEN** CPQ submits an agreement-path order for `agr-1` with quantity 8 for `ps-1`
- **THEN** the response has status 400 with a TMF-shaped error body enumerating the item, the ordered value 8 and the contracted value 5, and no order is created

#### Scenario: Requested date outside the agreement term is rejected

- **GIVEN** agreement `agr-1` has an agreement period ending 2027-06-30
- **WHEN** CPQ submits an agreement-path order for `agr-1` whose requested completion date is 2027-09-15
- **THEN** the response has status 400 naming the item, the requested date and the contracted term, and no order is created

#### Scenario: A fully contracted order is accepted with validation results recorded

- **GIVEN** agreement `agr-1` with contracted quantities, characteristics and term
- **WHEN** CPQ submits an agreement-path order for `agr-1` whose ordered values all satisfy the active validation rules
- **THEN** the response has status 201 and the order carries the contracted-value validation results, retrievable from the order

#### Scenario: Validation rule change takes effect without redeployment

- **GIVEN** a validation rule comparing ordered quantities to contracted quantities is active
- **WHEN** product ops disables that rule
- **THEN** a subsequent agreement-path order exceeding the contracted quantity is accepted, and no redeployment occurred

#### Scenario: Invalid validation rule payload is rejected

- **WHEN** product ops submits a validation rule comparing an ordered value to a nonexistent contracted value
- **THEN** the response has status 400 with a TMF-shaped error body and the previous rule set remains in effect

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

### Requirement: Order and order-item changes are recorded in an immutable audit trail

Every change to a product order or its items SHALL produce an audit entry carrying: entity type and id, action (create, update, stateChange, revise, reject), actor (identity plus type: human, system or agent), timestamp, changed fields with old and new values, the request's correlation id, and the order id. Entries MUST be written in the same transaction as the change, MUST be append-only, MUST NOT contain secret values, and PII-classified values SHALL be redacted.

#### Scenario: An item date change is auditable

- **GIVEN** product order `po-1001` with item `po-1001-item-2` in state `inProgress`
- **WHEN** user `pm-1` patches the item's requested completion date from `2027-03-01` to `2027-03-15`
- **THEN** exactly one audit entry exists for `po-1001-item-2` with action `update`, actor `pm-1` of type `human`, the field name with old value `2027-03-01` and new value `2027-03-15`, a timestamp, and the request's correlation id

#### Scenario: A PII-bearing field is redacted, not stored

- **WHEN** an order update changes a characteristic value classified as PII (for example a contact telephone number)
- **THEN** the audit entry records the field with both old and new values shown as `[redacted]`, and the real values appear nowhere in the entry

#### Scenario: Entries cannot be modified or deleted

- **WHEN** a caller issues any update or delete operation against an audit entry
- **THEN** the request is refused with a TMF `Error` body and the entry is unchanged

### Requirement: Audit entries cover sync and async intake once and only once

Audit entries SHALL be produced for orders submitted through both the synchronous and the asynchronous entry, with the submitting system recorded as the actor of type `system` for the async path. A duplicate submission — replayed with the same idempotency key or the same `externalId` — MUST return the original result and MUST NOT produce a second audit entry.

#### Scenario: An async order records the submitting system

- **WHEN** order `po-2002` is accepted through the asynchronous entry from system `cpq-sim`
- **THEN** exactly one `create` audit entry exists for `po-2002` naming actor `cpq-sim` of type `system`, with the correlation id of the accepted message

#### Scenario: A replayed submission does not duplicate the entry

- **GIVEN** order `po-1001` was created through the synchronous entry and returned 201
- **WHEN** the identical request is submitted again with the same `Idempotency-Key`
- **THEN** the second submission receives the original result, and exactly one `create` audit entry exists for `po-1001`

### Requirement: Cancellation, revision and rejection history is audited

The full TMF622 lifecycle SHALL be visible in the trail: every state transition of an order (including each step of `assessingCancellation` → `pendingCancellation` → `cancelled`), every revision of an in-flight order (with the changed items and fields per revision), and every rejection with its reason. Each entry records the actor responsible for that transition.

#### Scenario: A cancellation is fully traceable

- **WHEN** user `pm-1` cancels order `po-1001`, which moves through `assessingCancellation` and `pendingCancellation` to `cancelled`
- **THEN** the trail for `po-1001` contains one `stateChange` entry per transition with its actor and timestamp, the last naming the cancellation reason

#### Scenario: A revision records what changed

- **GIVEN** order `po-1001` in state `inProgress`
- **WHEN** a revision arrives that changes the completion date of item `po-1001-item-2` and adds item `po-1001-item-3`
- **THEN** the trail contains a `revise` entry referencing the revision, with per-item changes: the date change of item 2 (old and new values) and the addition of item 3

#### Scenario: A rejected order records its reason

- **WHEN** order `po-3003` is rejected at intake because it references an unpublished catalog version
- **THEN** a `reject` audit entry exists for `po-3003` carrying the rejection reason and the validating actor

### Requirement: Order and item audit history is queryable following TMF630 conventions

The component SHALL expose read-only audit-history collections queryable by entity (order or order item), action, actor and time window, following TMF630 conventions: `offset`/`limit` paging with `X-Total-Count` and `X-Result-Count` headers, and `fields=` attribute selection. Entries SHALL be ordered by timestamp descending. Reads SHALL require the same order-read authorization as order retrieval.

#### Scenario: An auditor retrieves an item's history

- **WHEN** an authorized caller requests the audit history of order item `po-1001-item-2` filtered to action `update`
- **THEN** the response is 200 with only `update` entries for that item, newest first, and `X-Total-Count` and `X-Result-Count` headers matching the result set

#### Scenario: History is filtered by time window

- **WHEN** a caller requests the history of order `po-1001` for the window `2027-01-01T00:00Z` to `2027-01-31T23:59Z`
- **THEN** only entries with timestamps inside that window are returned, and entries outside it are not

#### Scenario: An unauthorized caller is refused

- **WHEN** a caller without order-read authorization requests an audit history
- **THEN** the response is 403 with a TMF `Error` body and no entries are disclosed

#### Scenario: History of an unknown entity is not found

- **WHEN** a caller requests the audit history of order item `po-9999-item-9` that does not exist
- **THEN** the response is 404 with a TMF `Error` body
