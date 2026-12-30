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

Each ProductOrder MUST follow the TMF622 state machine — acknowledged → inProgress → completed | failed | partial | cancelled, plus `pending`, `held`, `rejected`, assessingCancellation and pendingCancellation — rejecting any other transition with a TMF-shaped 409. The umbrella roll-up MAY only additionally move acknowledged → failed and inProgress → cancelled (internal transitions). An order MUST NOT be force-closed or aged out: an order open over 12 months stays valid and trackable.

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
- **THEN** the order state returns to inProgress; for an umbrella order the roll-up is then re-evaluated

#### Scenario: Umbrella roll-up transition from acknowledged to failed is allowed

- **GIVEN** umbrella order `po-u` in `acknowledged` with its only child order `po-c` in `acknowledged`
- **WHEN** the rejection of `po-c` leaves every child order final with none completed or partial
- **THEN** `po-u` moves from `acknowledged` to `failed` without a 409 rejection and reports state `failed`

#### Scenario: Umbrella roll-up transition from inProgress to cancelled is allowed

- **GIVEN** umbrella order `po-u` in `inProgress` with child orders `po-c1` and `po-c2` in progress
- **WHEN** both child orders reach `cancelled`
- **THEN** `po-u` moves from `inProgress` to `cancelled` without a 409 rejection and reports state `cancelled`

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

Submitting orders, requesting cancellation, submitting revisions, placing and releasing holds and creating item relationships MUST require an authenticated caller authorized for order intake. A request with a missing or invalid access token MUST be rejected with status 401 and an authenticated caller without the order-intake authorization with status 403, each with a TMF-shaped error body and no state change. Reading orders requires a valid access token and a policy allow.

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

#### Scenario: A policy-denied caller cannot read orders

- **GIVEN** an authenticated caller whose policy decision on an order read is deny
- **WHEN** the caller requests `GET /tmf-api/productOrderingManagement/v5/productOrder`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned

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

The component SHALL expose read-only audit-history collections queryable by entity (order or order item), action, actor and time window, following TMF630 conventions: `offset`/`limit` paging with `X-Total-Count` and `X-Result-Count` headers, and `fields=` attribute selection. Entries SHALL be ordered by timestamp descending. Reads SHALL require audit-history read authorization; a customer project manager MUST be refused.

#### Scenario: An auditor retrieves an item's history

- **WHEN** an authorized caller requests the audit history of order item `po-1001-item-2` filtered to action `update`
- **THEN** the response is 200 with only `update` entries for that item, newest first, and `X-Total-Count` and `X-Result-Count` headers matching the result set

#### Scenario: History is filtered by time window

- **WHEN** a caller requests the history of order `po-1001` for the window `2027-01-01T00:00Z` to `2027-01-31T23:59Z`
- **THEN** only entries with timestamps inside that window are returned, and entries outside it are not

#### Scenario: An unauthorized caller is refused

- **WHEN** a caller without audit-history read authorization requests an audit history
- **THEN** the response is 403 with a TMF `Error` body and no entries are disclosed

#### Scenario: History of an unknown entity is not found

- **WHEN** a caller requests the audit history of order item `po-9999-item-9` that does not exist
- **THEN** the response is 404 with a TMF `Error` body

#### Scenario: A project manager cannot read audit history

- **GIVEN** `galaxy-pm` holds the `customerProjectManager` role and is assigned to `customer-a`, and order `po-a` of `customer-a` has audit entries
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/auditRecord?entityId=po-a`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no audit entries are disclosed

### Requirement: Umbrella orders expose a rolled-up status derived from their child orders

An umbrella order is an agreement-path order with neither a parent-order nor a project reference and not a revision; a transactional-path order is never one. It SHALL expose a state rolled up from its child orders (orders referencing it as parent, not revisions). Its own TMF622 flow states (`pending`, `held`, the cancellation states, `cancelled`, `rejected`) MUST NOT be overwritten by the roll-up; the roll-up state MUST NOT be settable through an update.

#### Scenario: Accepted umbrella order stays acknowledged until a child starts

- **GIVEN** umbrella order `po-u` has just been accepted in state `acknowledged`
- **WHEN** child order `po-c` referencing `po-u` is accepted and has not started fulfillment
- **THEN** `po-u` reports state `acknowledged`

#### Scenario: First child fulfillment activity moves the umbrella to inProgress

- **GIVEN** umbrella order `po-u` in state `acknowledged` with child order `po-c` in state `acknowledged`
- **WHEN** the first fulfillment activity on `po-c` moves `po-c` to `inProgress`
- **THEN** `po-u` reports state `inProgress`

#### Scenario: A held or pending child moves the umbrella to inProgress

- **GIVEN** umbrella order `po-u` in state `acknowledged` with child order `po-c`
- **WHEN** `po-c` is in state `held` (or `pending`)
- **THEN** `po-u` reports state `inProgress`

#### Scenario: A held umbrella is not overwritten by the roll-up

- **GIVEN** umbrella order `po-u` in state `held` with child order `po-c` in progress
- **WHEN** `po-c` completes
- **THEN** `po-u` remains `held` and the completed child does not change its state

#### Scenario: A pending umbrella is not overwritten by the roll-up

- **GIVEN** umbrella order `po-u` in state `pending` with child order `po-c` in progress
- **WHEN** `po-c` completes
- **THEN** `po-u` remains `pending`, the completed child does not change its state, and no `ProductOrderStateChangeEvent` is published with subject `po-u`

#### Scenario: A revision of a child order is not a roll-up child

- **GIVEN** umbrella order `po-u` in state `inProgress` with child order `po-c` in `inProgress`
- **WHEN** a revision supplementing `po-c` is accepted and completes its own lifecycle
- **THEN** `po-u` remains `inProgress` — the revision order does not count as a child in the roll-up — and no `ProductOrderStateChangeEvent` is published for `po-u` because of the revision

#### Scenario: Umbrella state cannot be set through an update

- **WHEN** a merge-patch on umbrella order `po-u` attempts to set its `state`
- **THEN** the response is 400 with a TMF-shaped error naming the field, and the roll-up state is unchanged

### Requirement: Umbrella roll-up maps every final child order state

While a child order is non-final the umbrella SHALL report `inProgress`, except that an umbrella still in `acknowledged` reports `acknowledged` while it has no child or every child is `acknowledged`. Once at least one child exists and every child is final the umbrella SHALL report `completed` when every child is `completed`; `cancelled` when every child is `cancelled`; `failed` when no child is `completed` or `partial` and at least one is `failed` or `rejected`; and `partial` otherwise.

#### Scenario: All children complete and the umbrella completes

- **GIVEN** umbrella order `po-u` with child orders `po-c1` and `po-c2` both in `inProgress`
- **WHEN** `po-c1` completes and then `po-c2` completes
- **THEN** after `po-c1` completes `po-u` reports `inProgress`, and after `po-c2` completes `po-u` reports `completed`

#### Scenario: A completed and a failed child yield partial

- **GIVEN** umbrella order `po-u` with child order `po-c1` in state `completed` and child order `po-c2` in state `inProgress`
- **WHEN** `po-c2` reaches `failed`
- **THEN** `po-u` reports state `partial`

#### Scenario: All children failed yield failed

- **GIVEN** umbrella order `po-u` with child orders `po-c1` and `po-c2`, neither completed
- **WHEN** both reach `failed`
- **THEN** `po-u` reports state `failed`

#### Scenario: All children cancelled yields cancelled

- **GIVEN** umbrella order `po-u` with child orders `po-c1` and `po-c2` in progress
- **WHEN** both are cancelled through the delivered cancellation flow
- **THEN** `po-u` reports state `cancelled`

#### Scenario: A single partially completed child yields partial

- **GIVEN** umbrella order `po-u` with child order `po-c` in `inProgress`
- **WHEN** `po-c` reaches `partial`
- **THEN** `po-u` reports state `partial`

#### Scenario: A completed and a partially completed child yield partial

- **GIVEN** umbrella order `po-u` with child order `po-c1` in state `completed` and child order `po-c2` in state `inProgress`
- **WHEN** `po-c2` reaches `partial`
- **THEN** `po-u` reports state `partial`

#### Scenario: A completed and a rejected child yield partial

- **GIVEN** umbrella order `po-u` with child order `po-c1` in state `completed` and child order `po-c2` in state `inProgress`
- **WHEN** `po-c2` reaches `rejected`
- **THEN** `po-u` reports state `partial`

#### Scenario: All children rejected yield failed

- **GIVEN** umbrella order `po-u` with child orders `po-c1` and `po-c2`, neither completed
- **WHEN** both reach `rejected`
- **THEN** `po-u` reports state `failed`

#### Scenario: A single child rejected from acknowledged yields failed

- **GIVEN** umbrella order `po-u` in `acknowledged` with its only child order `po-c` in `acknowledged`
- **WHEN** a fulfillment status report with signal `orderRejected` moves `po-c` from `acknowledged` to `rejected`
- **THEN** `po-c` reports `rejected`, `po-u` reports `failed` — the roll-up applies the acknowledged → failed transition without a 409 — and exactly one `ProductOrderStateChangeEvent` is published with subject `po-u`

### Requirement: Umbrella roll-up is re-evaluated on child changes and on leaving an own-flow state

The umbrella roll-up SHALL be re-evaluated on each child order state change or acceptance and on leaving an own-flow state to `inProgress` (hold released, `informationProvided`). Leaving applies the delivered transition first; if the mapped state differs it moves to it and publishes one `ProductOrderStateChangeEvent`. Roll-up transitions MUST obey the ProductOrder transition set as modified by this delta (with its two umbrella exceptions), and MUST NOT move `inProgress` back to `acknowledged`.

#### Scenario: A resumed held umbrella completes when its children are already final

- **GIVEN** umbrella order `po-u` in `held` with child order `po-c` in `completed`
- **WHEN** the hold on `po-u` is released
- **THEN** the delivered hold release moves `po-u` to `inProgress` and the roll-up immediately moves it to `completed`; `po-u` reports state `completed` and two `ProductOrderStateChangeEvent`s are published with subject `po-u`, one reporting `inProgress` and one reporting `completed`

#### Scenario: A resumed pending umbrella completes when its children are already final

- **GIVEN** umbrella order `po-u` in `pending` with child order `po-c` in `completed`
- **WHEN** a fulfillment status report with signal `informationProvided` moves `po-u` from `pending` to `inProgress`
- **THEN** the roll-up immediately moves `po-u` to `completed`, `po-u` reports state `completed`, and two `ProductOrderStateChangeEvent`s are published with subject `po-u`, one reporting `inProgress` and one reporting `completed`

#### Scenario: A resumed umbrella with children in progress stays inProgress

- **GIVEN** umbrella order `po-u` in `held` with child order `po-c` in progress
- **WHEN** the hold on `po-u` is released
- **THEN** `po-u` returns to `inProgress`, the roll-up maps to `inProgress`, and no `ProductOrderStateChangeEvent` is published for `po-u` beyond the delivered hold-release event

#### Scenario: Accepting a child order while the umbrella is inProgress does not return it to acknowledged

- **GIVEN** umbrella order `po-u` in `inProgress` with no child order
- **WHEN** child order `po-c` referencing `po-u` is accepted in state `acknowledged`
- **THEN** `po-u` remains `inProgress` — the roll-up does not move it back to `acknowledged` — and no `ProductOrderStateChangeEvent` is published with subject `po-u`

### Requirement: Child orders cannot extend an umbrella whose roll-up is final

Child-order intake MUST reject a child order naming an umbrella order whose roll-up state is final — `completed`, `failed` or `partial` — with a TMF-shaped 409 naming the parent order and its state, on both entries; no order is created. The roll-up mapping applies only while an umbrella is `acknowledged` or `inProgress`; a completed, failed or partial roll-up state is final and no child order can reference the umbrella.

#### Scenario: A child order naming a completed umbrella is rejected

- **GIVEN** umbrella order `po-u` (agreement `agr-1`, customer `c-1`) rolled up to `completed` by its completed child order `po-c1`, and active project `proj-1` of `c-1` with released site `site-b`
- **WHEN** CPQ submits a child order carrying parent `po-u`, agreement `agr-1`, project `proj-1` and place `site-b`
- **THEN** the response is 409 with a TMF-shaped error body naming `po-u` and its state `completed`, no order is created, and `po-u` remains `completed` with no `ProductOrderStateChangeEvent` published for it

#### Scenario: A child order naming a failed or partial umbrella is rejected

- **GIVEN** umbrella order `po-u` whose roll-up state is `failed` (or `partial`), and active project `proj-1` of `c-1` with released site `site-b`
- **WHEN** CPQ submits a child order carrying parent `po-u`, the parent's agreement, project `proj-1` and place `site-b`
- **THEN** the response is 409 with a TMF-shaped error body naming `po-u` and its roll-up state, and no order is created

#### Scenario: The async entry applies the final-roll-up rejection

- **GIVEN** umbrella order `po-u` rolled up to `completed`
- **WHEN** a child order naming `po-u` arrives over the asynchronous channel
- **THEN** no order is created and the asynchronous entry receives the rejection naming `po-u` and its state `completed`

### Requirement: An umbrella with no child order never maps to a completion outcome

An umbrella order with no child order SHALL report `acknowledged` while it is `acknowledged` and `inProgress` once it is `inProgress` or leaves `held` or `pending` for `inProgress`; zero children MUST NEVER map to a completion outcome (`completed`, `failed`, `partial` or `cancelled`).

#### Scenario: A resumed held umbrella with no child order stays inProgress

- **GIVEN** umbrella order `po-u` in `held` with no child order
- **WHEN** the hold on `po-u` is released
- **THEN** `po-u` returns to `inProgress`, the roll-up maps zero children to `inProgress` — not `completed` — and no `ProductOrderStateChangeEvent` is published for `po-u` beyond the delivered hold-release event

#### Scenario: A resumed pending umbrella with no child order stays inProgress

- **GIVEN** umbrella order `po-u` in `pending` with no child order
- **WHEN** a fulfillment status report with signal `informationProvided` moves `po-u` from `pending` to `inProgress`
- **THEN** `po-u` reports `inProgress` — zero children do not map to a completion outcome — and no further `ProductOrderStateChangeEvent` is published for `po-u` beyond the delivered transition event

### Requirement: Umbrella orders are fulfilled only through their child orders

An umbrella order MUST NOT itself be fulfilled: accepting it SHALL NOT create service orders for its items and SHALL NOT produce an orchestration plan for its own items. Its scope is fulfilled only through its child orders, and each child order (and each transactional-path order) follows the delivered decomposition and orchestration chain.

#### Scenario: An agreement-path order produces no service orders and no plan

- **GIVEN** a valid agreement-path order `po-u` with items and places
- **WHEN** `po-u` is accepted and its acceptance event is consumed
- **THEN** the response is 201 with `po-u` in state `acknowledged`, no service order is created for `po-u`, and no orchestration plan exists for `po-u`

#### Scenario: A revision of an umbrella order produces no service orders and no plan

- **GIVEN** accepted umbrella order `po-u`
- **WHEN** a revision supplementing `po-u` is accepted and its acceptance event is consumed
- **THEN** no service order is created for the revision and no orchestration plan exists for it

#### Scenario: A transactional-path order is fulfilled as delivered

- **GIVEN** a valid transactional-path order `po-t` with items
- **WHEN** `po-t` is accepted and its acceptance event is consumed
- **THEN** service orders are created for `po-t` by the delivered decomposition

#### Scenario: A child order is fulfilled as delivered

- **GIVEN** child order `po-c` referencing umbrella `po-u` has been accepted
- **WHEN** the acceptance event of `po-c` is consumed
- **THEN** service orders are created for `po-c` and `po-c` walks the delivered fulfillment chain

### Requirement: Child orders reference the agreement, parent order and project

A non-revision submission carrying a parent-order or project reference is a child order; it MUST carry a parent order that exists and is an umbrella order (not a child order or revision), the parent's agreement, and an `active` project of the order's customer. Without either reference, an agreement-path submission is an umbrella order. A missing or invalid reference MUST reject the order with a TMF-shaped 400 naming it and the reason on both entries; references are retrievable on the order.

#### Scenario: A child order with three valid references is accepted

- **GIVEN** umbrella order `po-u` for customer `c-1` carrying agreement `agr-1`, and active project `proj-1` belonging to `c-1` with released site `site-a`
- **WHEN** CPQ submits a child order carrying parent `po-u`, agreement `agr-1`, project `proj-1` and place `site-a`
- **THEN** the response is 201 with the child order in state `acknowledged`, the parent, agreement and project references are retrievable from the child order, its `ProductOrderCreateEvent` carries them, and the order is linked to `site-a`

#### Scenario: A missing project reference is rejected

- **WHEN** a submission carries parent `po-u` and agreement `agr-1` but no project reference
- **THEN** the response is 400 with a TMF-shaped error body naming the missing project reference, and no order is created

#### Scenario: A missing agreement reference is rejected

- **WHEN** a submission carries parent `po-u` and project `proj-1` but no agreement reference
- **THEN** the response is 400 with a TMF-shaped error body naming the missing agreement reference, and no order is created

#### Scenario: A project reference without a parent-order reference is rejected

- **GIVEN** umbrella order `po-u` carrying agreement `agr-1` and active project `proj-1` belonging to the order's customer
- **WHEN** a submission carries agreement `agr-1` and project `proj-1` but no parent-order reference
- **THEN** the response is 400 with a TMF-shaped error body naming the missing parent-order reference — it is evaluated as an incomplete child order, not an umbrella order — and no order is created

#### Scenario: An unknown parent order is rejected

- **WHEN** a child order's parent reference names an order that does not exist
- **THEN** the response is 400 with a TMF-shaped error body naming the parent reference, and no order is created

#### Scenario: A child order cannot be a parent

- **GIVEN** child order `po-c` references `po-u`
- **WHEN** a submission names `po-c` as its parent order
- **THEN** the response is 400 with a TMF-shaped error body naming the reason, and no order is created

#### Scenario: A revision cannot be a parent order

- **GIVEN** revision `po-r` supplements umbrella order `po-u`
- **WHEN** a submission names `po-r` as its parent order
- **THEN** the response is 400 with a TMF-shaped error body naming the reason, and no order is created

#### Scenario: An agreement mismatch is rejected

- **GIVEN** umbrella order `po-u` carries agreement `agr-1`
- **WHEN** a child order references `po-u` and carries agreement `agr-2`
- **THEN** the response is 400 with a TMF-shaped error body naming the mismatch, and no order is created

#### Scenario: A project of another customer is rejected

- **GIVEN** project `proj-2` belongs to customer `c-2`
- **WHEN** a child order for customer `c-1` references `proj-2`
- **THEN** the response is 400 with a TMF-shaped error body naming the reason, and no order is created

#### Scenario: A closed project is rejected

- **GIVEN** project `proj-1` is in state `closed`
- **WHEN** a child order references `proj-1`
- **THEN** the response is 400 with a TMF-shaped error body naming the reason, and no order is created

#### Scenario: Reference lookup unavailable fails intake cleanly

- **GIVEN** the project-management service cannot be read
- **WHEN** a child order is submitted with `Idempotency-Key` `key-1`
- **THEN** the response is 503 with a TMF-shaped error body and no order is stored
- **AND WHEN** the same submission is retried with `key-1` once the service is readable again
- **THEN** exactly one order is created and returned

#### Scenario: The async entry applies the same validation

- **WHEN** a child order missing its project reference arrives over the asynchronous channel
- **THEN** no order is created and the asynchronous entry receives the rejection naming the missing reference
- **AND WHEN** the same submission is re-sent with the same idempotency key or `externalId`
- **THEN** the original rejection result is returned and no order is created

#### Scenario: Duplicate child order submission is idempotent

- **GIVEN** a child order accepted with `Idempotency-Key` `key-2` returned 201
- **WHEN** the same request is submitted again with `key-2`
- **THEN** the original status and body are returned and exactly one child order exists

#### Scenario: An unauthorized child order submission is rejected

- **WHEN** a caller without order-intake authorization submits a valid child order
- **THEN** the response is 403 with a TMF-shaped error body and no order is created
- **AND WHEN** a request arrives without a valid access token
- **THEN** the response is 401 with a TMF-shaped error body

### Requirement: Child orders target released sites of their project

A child order MUST name at least one site, and every place MUST be a site of the referenced project and in release state `released`. A place that is not a site of the referenced project MUST reject the order with a TMF-shaped 400 naming the site; a site that is not `released` MUST reject the order with a TMF-shaped 409 naming the site and its release state, on both entries. A rejected submission creates no order.

#### Scenario: A child order for a released site of its project is accepted

- **GIVEN** active project `proj-1` of customer `c-1` with released site `site-a`, and umbrella order `po-u` carrying agreement `agr-1`
- **WHEN** CPQ submits a child order carrying parent `po-u`, agreement `agr-1`, project `proj-1` and place `site-a`
- **THEN** the response is 201, the child order is linked to `proj-1` and `site-a`, and no new site is created

#### Scenario: A child order for an unreleased site is rejected

- **GIVEN** umbrella order `po-u` for customer `c-1` carrying agreement `agr-1`, and active project `proj-1` of `c-1` with unreleased site `site-a`
- **WHEN** CPQ submits a child order carrying parent `po-u`, agreement `agr-1`, project `proj-1` and place `site-a`
- **THEN** the response is 409 with a TMF-shaped error body naming `site-a` and its release state `unreleased`, and no order is created

#### Scenario: A child order naming a place that is not a site of the project is rejected

- **GIVEN** active project `proj-1` of `c-1` with site `site-a`, and site `site-x` that is not a site of `proj-1`
- **WHEN** a child order with valid parent and agreement references for `proj-1` carries place `site-x`
- **THEN** the response is 400 with a TMF-shaped error body naming `site-x` and that it is not a site of `proj-1`, and no order is created

#### Scenario: A child order with no place is rejected

- **WHEN** a child order referencing a valid parent order, agreement and project carries no place
- **THEN** the response is 400 with a TMF-shaped error body naming the missing site, and no order is created

#### Scenario: The async entry applies the site gate

- **GIVEN** umbrella order `po-u`, agreement `agr-1` and active project `proj-1` of `c-1` with unreleased site `site-a`
- **WHEN** a child order carrying place `site-a` arrives over the asynchronous channel
- **THEN** no order is created and the asynchronous entry receives the rejection naming `site-a` and its release state `unreleased`

### Requirement: Revisions keep the classification of the order they supplement

A revision — a submission carrying a `supplements` relationship — is classified by the order it supplements and is never a new umbrella: a revision of an umbrella order is an umbrella revision, of a child order a child-order revision, of a transactional-path order a transactional revision. A child-order revision inherits the original child's parent-order, agreement and project references; a different parent, agreement or project MUST be rejected with a TMF-shaped 400 naming the reference.

#### Scenario: A revision of a child order is a child-order revision, not an umbrella

- **GIVEN** released site `site-a` with its in-flight child order `po-c` referencing umbrella `po-u` and project `proj-1`
- **WHEN** CPQ submits a revision supplementing `po-c` that changes a product characteristic
- **THEN** the response is 201, the revision references `po-c`, carries the parent `po-u`, agreement and project `proj-1` references, and is not an umbrella order — it exposes no roll-up of its own and no new project is created

#### Scenario: A revision of an umbrella order remains an umbrella revision

- **GIVEN** umbrella order `po-u` carrying agreement `agr-1` with unreleased site `site-a` and no child orders
- **WHEN** CPQ submits a revision supplementing `po-u` that changes a product characteristic of `site-a`'s ordered scope
- **THEN** the response is 201, the revision references `po-u` and carries agreement `agr-1`, `site-a` remains `unreleased` in the project, and the revision is not a new umbrella order — it exposes no roll-up and cannot be referenced as a parent

#### Scenario: A revision inherits the original child's references when it names none

- **GIVEN** child order `po-c` of umbrella `po-u` (agreement `agr-1`) and project `proj-1`
- **WHEN** CPQ submits a revision supplementing `po-c` that carries no parent-order, agreement or project reference
- **THEN** the response is 201 and the revision carries the parent `po-u`, agreement `agr-1` and project `proj-1` references of `po-c`

#### Scenario: A revision naming a different parent, agreement or project is rejected

- **GIVEN** child order `po-c` of umbrella `po-u` (agreement `agr-1`) and project `proj-1`
- **WHEN** CPQ submits a revision supplementing `po-c` naming project `proj-2` of the same customer
- **THEN** the response is 400 with a TMF-shaped error body naming the project reference, and no revision is created
- **AND WHEN** a revision supplementing `po-c` names another umbrella order `po-u2` as its parent
- **THEN** the response is 400 with a TMF-shaped error body naming the parent reference, and no revision is created
- **AND WHEN** a revision supplementing `po-c` carries agreement `agr-2` instead of `agr-1`
- **THEN** the response is 400 with a TMF-shaped error body naming the agreement reference, and no revision is created

#### Scenario: A revision of a transactional-path order stays a transactional revision

- **GIVEN** transactional-path order `po-t` accepted
- **WHEN** CPQ submits a revision supplementing `po-t`
- **THEN** the response is 201 under the delivered revision rules, the revision references `po-t`, requires no parent-order, agreement or project reference, and is not an umbrella order

### Requirement: Revisions follow the site release lifecycle path

On revision intake the platform MUST determine the sites whose ordered scope — products, quantities, characteristics or places — the revision changes. Revisions of a child order or a transactional-path order follow the delivered revision rules. A revision of an umbrella order changing a `released` site's scope MUST be rejected with a TMF-shaped 409 naming the required path — `inFlightChange`, or `changeOrder` for a live site — while a change confined to `unreleased` sites is accepted in place.

#### Scenario: A revision of an umbrella order changing a released site's scope is rejected with the in-flight path

- **GIVEN** umbrella order `po-u` with released site `site-a` whose child order `po-c` is in flight
- **WHEN** CPQ submits a revision of `po-u` changing a product characteristic of the ordered scope covering `site-a`
- **THEN** the response is 409 with a TMF-shaped error body naming `site-a`, its release state `released` and the required path `inFlightChange`, and `po-u` is unchanged

#### Scenario: A revision of an umbrella order covering a freshly released site names the in-flight path

- **GIVEN** umbrella order `po-u` with site `site-a` released by a release command and no child order or active service created for it yet
- **WHEN** CPQ submits a revision of `po-u` changing a product characteristic of the ordered scope covering `site-a`
- **THEN** the response is 409 with a TMF-shaped error body naming `site-a`, its release state `released` and the required path `inFlightChange`, and `po-u` is unchanged

#### Scenario: A revision of an umbrella order changing a live site's scope is rejected with the change-order path

- **GIVEN** umbrella order `po-u` with live site `site-a` — released, and every active item of its released child order in state `completed`
- **WHEN** CPQ submits a revision of `po-u` changing a product characteristic of the ordered scope covering `site-a`
- **THEN** the response is 409 with a TMF-shaped error body naming `site-a` and the required path `changeOrder`, and `po-u` is unchanged

#### Scenario: A revision of an umbrella order changing an unreleased site's scope is applied in place

- **GIVEN** umbrella order `po-u` with unreleased site `site-a` and no child orders
- **WHEN** CPQ submits a revision of `po-u` changing a product characteristic of the ordered scope covering `site-a`
- **THEN** the response is 201 and the revision references `po-u`, `site-a` remains `unreleased` in the project, and no child order is created or amended

#### Scenario: A revision of a released site's child order is accepted as the in-flight change

- **GIVEN** released site `site-a` and its in-flight child order `po-c`
- **WHEN** CPQ submits a revision referencing `po-c` that changes a product characteristic
- **THEN** the response is 201 under the delivered revision rules and no site path rejection is returned

#### Scenario: A date-only revision of an umbrella order is accepted

- **GIVEN** umbrella order `po-u` with released site `site-a`
- **WHEN** CPQ submits a revision of `po-u` that changes only its requested completion date
- **THEN** the response is 201 under the delivered revision rules

#### Scenario: Release-state lookup unavailable fails intake cleanly

- **GIVEN** the project-management service cannot be read
- **WHEN** a revision of umbrella order `po-u` changing a product characteristic is submitted with `Idempotency-Key` `key-1`
- **THEN** the response is 503 with a TMF-shaped error body and no revision is stored
- **AND WHEN** the same submission is retried with `key-1` once the service is readable again
- **THEN** exactly one revision is created

#### Scenario: Re-submission returns the original rejection

- **GIVEN** a revision of `po-u` was rejected with 409 naming `site-a` under `Idempotency-Key` `key-3`
- **WHEN** the same submission is re-sent with `key-3`
- **THEN** the original rejection result is returned and neither order changes

#### Scenario: The async entry applies the same path rule

- **WHEN** a revision of `po-u` changing a released site's scope arrives over the asynchronous channel
- **THEN** no revision is created and the asynchronous entry receives the rejection naming the site and the required path

#### Scenario: An unauthorized revision is refused

- **WHEN** a caller without order-intake authorization submits a revision of `po-u`
- **THEN** the response is 403 with a TMF-shaped error body and no revision is created

### Requirement: Umbrella and child order changes are announced as TMF event notifications

Every roll-up change of an umbrella order MUST publish exactly one `ProductOrderStateChangeEvent` for the umbrella order, alongside the child's own events, with the order id as subject and `orderid`, a populated `correlationid`, and committed with the change. A roll-up that does not change the state, a redelivered child change and a rejected command MUST publish nothing.

#### Scenario: A child state change publishes for the child and a roll-up change publishes for the parent

- **GIVEN** umbrella order `po-u` in state `acknowledged` with child order `po-c` in state `acknowledged`
- **WHEN** `po-c` moves to `inProgress`
- **THEN** exactly one `ProductOrderStateChangeEvent` is published with subject `po-c` and `orderid` `po-c` reporting `inProgress`, and exactly one with subject `po-u` and `orderid` `po-u` reporting `inProgress`, both with a populated `correlationid`

#### Scenario: Child completion publishes for both orders

- **GIVEN** `po-u` in `inProgress` with child `po-c` in `inProgress`
- **WHEN** `po-c` completes
- **THEN** one `ProductOrderStateChangeEvent` with subject `po-c` reports `completed` and one with subject `po-u` reports `completed`

#### Scenario: A roll-up that does not change the state publishes no parent event

- **GIVEN** `po-u` in `inProgress` with children `po-c1` in `acknowledged` and `po-c2` in `inProgress`
- **WHEN** `po-c1` moves to `inProgress`
- **THEN** no `ProductOrderStateChangeEvent` is published with subject `po-u`

#### Scenario: A redelivered child change publishes nothing

- **GIVEN** `po-c`'s completion has been applied
- **WHEN** the same event is delivered again
- **THEN** no further event is published for either order

#### Scenario: A rejected child transition publishes nothing

- **WHEN** a child order state transition that the state machine forbids is rejected with 409
- **THEN** no event is published for the child or the parent

#### Scenario: A listener receives the parent and child events

- **GIVEN** a listener is registered on the platform event hub for `ProductOrderStateChangeEvent`
- **WHEN** a child order moves to `inProgress` and changes the umbrella's roll-up
- **THEN** the listener receives one event for the child and one event for the parent

### Requirement: The product order carries a settable expected completion date

A ProductOrder SHALL carry `expectedCompletionDate`, the committed (FOC) completion date set by order operations. The field MUST be accepted in a merge-patch while the order is `acknowledged` or `inProgress`, returned on every read, and refused with a TMF-shaped 400 when malformed; a final-state order MUST refuse the change with a TMF-shaped 409 and stay unchanged.

#### Scenario: The expected completion date is set on an in-progress order

- **GIVEN** order `po-1` in state `inProgress` with no `expectedCompletionDate`
- **WHEN** order operations sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 200 and the order reports `expectedCompletionDate` 2027-02-20 with every other field unchanged

#### Scenario: A malformed expected completion date is rejected

- **WHEN** a merge-patch sets `expectedCompletionDate` to `next week` on an `inProgress` order
- **THEN** the response is 400 with a TMF `Error` body, the order is unchanged and no event is published

#### Scenario: A final-state order refuses the date change

- **GIVEN** order `po-1` is in state `completed`
- **WHEN** a merge-patch sets `expectedCompletionDate` 2027-02-20
- **THEN** the response is 409 with a TMF `Error` body and the order is unchanged

### Requirement: Order date changes are announced as attribute-change events

A merge-patch that changes `expectedCompletionDate` or `requestedCompletionDate` SHALL publish exactly one `ProductOrderAttributeValueChangeEvent` — type `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent`, subject the order id, extensions `orderid` and `correlationid` populated, payload carrying the changed dates — committed in the same transaction as the update. A patch that changes no date and a rejected patch MUST publish nothing.

#### Scenario: Setting the expected completion date publishes one event

- **GIVEN** order `po-1` in state `inProgress` with no `expectedCompletionDate`
- **WHEN** a merge-patch sets `expectedCompletionDate` 2027-02-20 with correlation id `corr-1`
- **THEN** exactly one `ProductOrderAttributeValueChangeEvent` is published with type `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent`, subject `po-1`, extensions `orderid` `po-1` and `correlationid` `corr-1`, and a payload carrying `expectedCompletionDate` 2027-02-20

#### Scenario: Changing the requested completion date publishes one event

- **GIVEN** order `po-1` in state `inProgress` with `requestedCompletionDate` 2027-03-31
- **WHEN** a merge-patch sets `requestedCompletionDate` to 2027-04-15
- **THEN** exactly one `ProductOrderAttributeValueChangeEvent` is published for `po-1` carrying `requestedCompletionDate` 2027-04-15

#### Scenario: A replay under the same Idempotency-Key publishes no second event

- **GIVEN** a merge-patch with `Idempotency-Key` `k-1` returned 200 and published one `ProductOrderAttributeValueChangeEvent`
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the original result is returned and no second `ProductOrderAttributeValueChangeEvent` is published

#### Scenario: A patch that changes no date publishes nothing

- **GIVEN** order `po-1` in state `inProgress`
- **WHEN** a merge-patch changes only `description`
- **THEN** no `ProductOrderAttributeValueChangeEvent` is published

#### Scenario: A rejected patch publishes nothing

- **WHEN** a merge-patch setting `expectedCompletionDate` is rejected with 400 or 409
- **THEN** no `ProductOrderAttributeValueChangeEvent` is published

### Requirement: Order operations is authorized to set the expected completion date

Setting an order's `expectedCompletionDate` MUST be authorized for callers holding the `orderOperations` role and for administrators; an authenticated caller without that authorization MUST be refused with 403 and a request without a valid token with 401, each with a TMF-shaped error, no change and no event. The decision MUST be made by the platform policy service and fail closed.

#### Scenario: Order operations sets the committed date

- **GIVEN** an authenticated user holding the `orderOperations` role and order `po-1` in state `inProgress`
- **WHEN** the user sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 200, the date is set and one `ProductOrderAttributeValueChangeEvent` is published

#### Scenario: An administrator sets the committed date

- **GIVEN** an authenticated user holding the `admin` role and order `po-1` in state `inProgress`
- **WHEN** the user sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 200 and the date is set

#### Scenario: A caller without the role is forbidden

- **GIVEN** an authenticated caller holding only the `customerProjectManager` role
- **WHEN** the caller sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 403 with a TMF `Error` body, the order is unchanged and no event is published

#### Scenario: An unauthenticated request is refused

- **WHEN** a merge-patch setting `expectedCompletionDate` arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body, the order is unchanged and no event is published

#### Scenario: Policy service unavailability fails closed

- **GIVEN** the platform policy service is unavailable
- **WHEN** a user holding the `orderOperations` role sends a merge-patch setting `expectedCompletionDate` 2027-02-20
- **THEN** the response is 503 with a TMF `Error` body, the order is unchanged and no event is published

### Requirement: Customer-scoped product-order reads return only orders of assigned customers

A customer-scoped caller (identity-access definition: `customerProjectManager` or `programManager`, not `admin`, `orderOperations`, `integrationEngineer` or `internalReadOnly`) SHALL read only product orders whose customer references include an assigned customer. A collection MUST list only those orders and count only them in `X-Total-Count` and `X-Result-Count`. A direct read outside the scope MUST return a TMF-shaped 403 with no order data; an unknown id MUST return a TMF-shaped 404.

#### Scenario: A project manager lists only assigned customers' orders

- **GIVEN** 384 product orders exist: 60 reference `customer-a` as their customer, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`, and 263 carry no customer reference; and user `galaxy-pm` holds the `customerProjectManager` role and is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` with `offset=0` and `limit=50`
- **THEN** the response is 200 with 50 orders, every returned order references `customer-a` as its customer, `X-Total-Count` is 60 and `X-Result-Count` is 50, and no order of `cust-1`, `customer-b`, `party-acme` or with no customer reference appears

#### Scenario: Paging totals count only visible orders

- **GIVEN** the same 384 orders and `galaxy-pm` assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` with `offset=50` and `limit=50`
- **THEN** the response is 200 with 10 orders, `X-Total-Count` is 60 and `X-Result-Count` is 10, and no order outside `customer-a` appears

#### Scenario: The state filter counts only visible orders

- **GIVEN** 5 `customer-a` orders are in state `inProgress`, 7 `customer-b` orders are in state `inProgress`, and 9 orders with no customer reference are in state `inProgress`; and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder?state=inProgress`
- **THEN** the response is 200 with 5 orders, every returned order references `customer-a` and reports state `inProgress`, and `X-Total-Count` is 5

#### Scenario: A project manager reads an assigned customer's order by id

- **GIVEN** product order `po-a` references `customer-a` as its customer and has 2 items; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-a`
- **THEN** the response is 200 with the order and its 2 items

#### Scenario: A project manager cannot read another customer's order by id

- **GIVEN** product order `po-b` references `customer-b` as its customer and has 2 items; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and the response body contains no order fields, items, external id or customer reference

#### Scenario: A project manager cannot read an order with no customer reference

- **GIVEN** product order `po-n` carries no `relatedParty` entry with role `customer`; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no order data is returned

#### Scenario: A project manager reading an unknown order id receives 404

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/7f0c0f0e-0000-4000-8000-000000000000` which matches no order
- **THEN** the response is 404 with a TMF `Error` body

#### Scenario: A program manager reads the union of supervised customers

- **GIVEN** `pgm-1` holds only the `programManager` role and oversees `pm-1` (assigned to `customer-a`) and `pm-2` (assigned to `customer-b`); 384 product orders exist: 60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme` and 263 with no customer reference
- **WHEN** `pgm-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` with `limit=100`
- **THEN** the response is 200 with `X-Total-Count` 77 (the 60 `customer-a` and 17 `customer-b` orders), and no `cust-1`, `party-acme` or no-customer order appears

#### Scenario: A caller holding a scoped role and an unrestricted role reads all orders

- **GIVEN** `pm-ops` holds both `customerProjectManager` (assigned to `customer-a`) and `orderOperations`, product order `po-a` references `customer-a`, product order `po-n` carries no customer reference, and the 384 orders exist
- **WHEN** `pm-ops` requests `GET /tmf-api/productOrderingManagement/v5/productOrder`
- **THEN** the response is 200 with `X-Total-Count` 384
- **AND WHEN** `pm-ops` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n`
- **THEN** the response is 200 with the order data

#### Scenario: Umbrella, child and revision orders follow the same customer rule

- **GIVEN** product order `po-u` is an umbrella order for `customer-a`, `po-c` is a child order referencing `po-u` whose customer reference is `customer-a`, `po-r` is a revision supplementing `po-u` whose customer reference is `customer-a`, and `po-u2` is an umbrella order for `customer-b`; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests each of `GET /tmf-api/productOrderingManagement/v5/productOrder/po-u`, `.../po-c`, `.../po-r` and `.../po-u2`
- **THEN** `po-u`, `po-c` and `po-r` return 200 with the order data, and `po-u2` returns 403 with a TMF `Error` body and no order data

#### Scenario: The Project Portal hierarchy still reads a project's umbrella and child orders

- **GIVEN** a customer project of `customer-a` has umbrella order `po-u` and child order `po-c`, both carrying `customer-a` as their customer, and `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` (the caller the Project Portal hierarchy panel uses) requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-u` and `GET /productOrder/po-c`
- **THEN** both responses are 200 with the order data, so the portal renders the umbrella roll-up and its child orders unchanged

#### Scenario: Unassignment removes order access on the next request

- **GIVEN** `galaxy-pm` is assigned to `customer-a` and reads `GET /productOrder/po-a` with 200, and an administrator then unassigns `galaxy-pm` from `customer-a`
- **WHEN** `galaxy-pm` next requests `GET /productOrder/po-a`
- **THEN** the response is 403 with a TMF `Error` body and no order data

### Requirement: Product-order customer attribution for scoping follows stored references and revision inheritance

A product order's customer for read scoping is the customer parties it references (`relatedParty` with role `customer`), as stored at the time of the read. A revision that carries no customer reference of its own MUST belong to the customer of the order it supplements; a revision that carries its own customer reference belongs to that customer.

#### Scenario: A transactional revision without relatedParty inherits the supplemented order's customer

- **GIVEN** transactional order `po-t` references `customer-a` and is in state `inProgress`; revision `po-r` supplements `po-t`, is in state `inProgress`, and carries no `relatedParty` entry with role `customer`; `galaxy-pm` holds `customerProjectManager` and is assigned only to `customer-a`; `pm-b` holds `customerProjectManager` and is assigned only to `customer-b`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-r`
- **THEN** the response is 200 with the revision data
- **AND WHEN** `pm-b` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-r`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no order data is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder?state=inProgress`
- **THEN** `po-r` is among the returned orders and `X-Total-Count` counts it

#### Scenario: A revision of an order with no customer stays hidden from scoped callers

- **GIVEN** transactional order `po-n` carries no customer reference; revision `po-rn` supplements `po-n` and carries no customer reference; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-rn`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder`
- **THEN** `po-rn` does not appear in the returned orders

#### Scenario: A revision carrying its own customer reference belongs to that customer

- **GIVEN** transactional order `po-t` references `customer-a`; revision `po-r2` supplements `po-t` and carries `customer-b` as its customer reference; `galaxy-pm` is assigned only to `customer-a`; `pm-b` is assigned only to `customer-b`
- **WHEN** `pm-b` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-r2`
- **THEN** the response is 200 with the revision data
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-r2`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned

#### Scenario: Changing an order's customer reference changes who can read it

- **GIVEN** product order `po-a` references `customer-a` and is in state `inProgress`; `galaxy-pm` is assigned only to `customer-a`; `pm-b` is assigned only to `customer-b`
- **WHEN** an authorized caller sends `PATCH /tmf-api/productOrderingManagement/v5/productOrder/po-a` with `application/merge-patch+json` setting `relatedParty` to reference `customer-b`
- **THEN** `pm-b` requests `GET /productOrder/po-a` and receives 200 with the order data, and `po-a` appears in `pm-b`'s collection
- **AND WHEN** `galaxy-pm` requests `GET /productOrder/po-a`
- **THEN** the response is 403 with a TMF `Error` body and no order data is returned, and `po-a` is absent from `galaxy-pm`'s collection

### Requirement: Product-order sub-resource reads follow the order's customer scoping

Item-relationship reads and cancellation reads of a product order MUST apply the same customer scoping as the order itself. A customer-scoped caller MUST receive a TMF-shaped 403 with no data for a sub-resource of an order outside the caller's scope, and a TMF-shaped 404 for an unknown order or cancellation id.

#### Scenario: A project manager reads their order's item relationships

- **GIVEN** product order `po-a` references `customer-a` and has 2 item relationships; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-a/productOrderItemRelationship`
- **THEN** the response is 200 with 2 relationship resources, `X-Total-Count` is 2 and `X-Result-Count` is 2

#### Scenario: Item-relationship reads of an out-of-scope order are forbidden

- **GIVEN** product order `po-b` references `customer-b` and has 2 item relationships, and product order `po-n` has no customer reference and has 2 item relationships; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b/productOrderItemRelationship`
- **THEN** the response is 403 with a TMF `Error` body whose `code` and `reason` are non-empty, and no relationship resource or count is returned
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n/productOrderItemRelationship`
- **THEN** the response is 403 with a TMF `Error` body and no relationship resource or count is returned

#### Scenario: Cancellation reads follow the order's customer

- **GIVEN** cancellation `c-a` belongs to product order `po-a` of `customer-a`, cancellation `c-b` belongs to product order `po-b` of `customer-b`, and cancellation `c-n` belongs to an order with no customer reference; `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/cancelProductOrder/c-a`
- **THEN** the response is 200 with the cancellation resource
- **AND WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/cancelProductOrder/c-b` and `.../c-n`
- **THEN** each response is 403 with a TMF `Error` body and no cancellation data

#### Scenario: An unknown product-order or cancellation id returns 404

- **GIVEN** `galaxy-pm` is assigned only to `customer-a`
- **WHEN** `galaxy-pm` requests `GET /tmf-api/productOrderingManagement/v5/productOrder/7f0c0f0e-0000-4000-8000-000000000000/productOrderItemRelationship` and `GET /tmf-api/productOrderingManagement/v5/cancelProductOrder/7f0c0f0e-0000-4000-8000-000000000000`
- **THEN** each response is 404 with a TMF `Error` body

### Requirement: Non-manager product-order readers keep full access

Callers who are not customer-scoped — administrators, order operations, integration engineering, internal read-only users, users holding none of the scoped roles and machine callers authenticated with a client-credentials token — SHALL read every product order regardless of customer, including orders with no customer reference, with collection totals counting all orders. Writes and their authorization are unchanged.

#### Scenario: An administrator reads all orders including orders with no customer

- **GIVEN** the 384 product orders exist (60 `customer-a`, 27 `cust-1`, 17 `customer-b`, 17 `party-acme`, 263 with no customer) and `admin-1` holds the `admin` role
- **WHEN** `admin-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n` (the order with no customer reference)
- **THEN** the collection returns 200 with `X-Total-Count` 384 and `X-Result-Count` 50, no order is excluded by customer, and `po-n` returns 200 with its data

#### Scenario: Order operations reads all orders

- **GIVEN** `ops-1` holds the `orderOperations` role and the 384 orders exist
- **WHEN** `ops-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b` (an order of `customer-b`)
- **THEN** the collection returns 200 with `X-Total-Count` 384, and `po-b` returns 200 with its data

#### Scenario: A machine caller reads all orders

- **GIVEN** a client-credentials token for a registered system (for example the service-ordering client) and the 384 orders exist
- **WHEN** the system requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-n` (the order with no customer reference)
- **THEN** the collection returns 200 with `X-Total-Count` 384, and `po-n` returns 200 with its data

#### Scenario: An internal read-only user reads all orders

- **GIVEN** `ro-1` holds only the `internalReadOnly` role and the 384 orders exist
- **WHEN** `ro-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder` and `GET /tmf-api/productOrderingManagement/v5/productOrder/po-b`
- **THEN** the collection returns 200 with `X-Total-Count` 384, and `po-b` returns 200 with its data

#### Scenario: A user holding none of the scoped roles reads all orders

- **GIVEN** `cat-1` holds only the `catalogManager` role and the 384 orders exist
- **WHEN** `cat-1` requests `GET /tmf-api/productOrderingManagement/v5/productOrder`
- **THEN** the response is 200 with `X-Total-Count` 384
