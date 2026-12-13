# Spec Delta

## ADDED Requirements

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