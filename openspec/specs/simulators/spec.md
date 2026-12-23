# simulators Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the simulators: vendor-like stand-ins for every external system Galaxy integrates with — CPQ (order intake), Cosmos (OTT security and third-party fulfillment), OSO (connectivity fulfillment), NRM (billing) and the inventory sources of truth. Each simulator exposes its own vendor-style API with a published description, holds enough state to behave plausibly over a long-running order's life, and can be configured per run with latency, failure rate, callback delay and scripted scenarios — so demos and tests can exercise jeopardy, fallout and live-onboarding paths without any real system.

## Requirements

### Requirement: Vendor-like APIs per external system

Each simulated system SHALL expose an API in the style of the real vendor it stands in for (its own resource shapes, not Galaxy's TMF shapes), with a published machine-readable description of its endpoints, and the platform's integration of that system MUST work against the simulator with no code change when the simulator is later swapped for the live system.

#### Scenario: Fulfillment runs against the Cosmos simulator

- **GIVEN** the Cosmos simulator is registered as the OTT-security fulfillment system
- **WHEN** an order's fulfillment step calls it
- **THEN** the simulator accepts the call in its vendor-style shape, tracks the work, and later reports completion in its own style, which the integration maps back to a platform event

### Requirement: Configurable latency, failure rate and callback delay

Each simulator SHALL accept configuration — without redeployment — for: response latency (including slow responses), failure rate (percentage of calls rejected or errored), and callback delay (how long before an asynchronous completion callback fires, including callbacks later than the platform's polling fallback).

#### Scenario: Callback delay exercises the polling fallback

- **GIVEN** the OSO simulator is configured with a callback delay longer than the platform's callback timeout
- **WHEN** an order step waits for OSO's completion
- **THEN** the simulator eventually delivers the callback late, and the platform's polling fallback retrieves the completion in the meantime, with the order proceeding exactly once

#### Scenario: Failure rate produces fallout

- **GIVEN** the Cosmos simulator is configured with a 100% failure rate for a given operation
- **WHEN** an order step calls that operation
- **THEN** every call is rejected with a vendor-style error, and the platform records fallout for the step rather than hanging

### Requirement: Scripted scenarios

Each simulator SHALL support selecting a scripted scenario per run or per test — for example `happy-path`, `partial-failure` (some sites succeed, others fail), `timeout`, `late-callback` and `rejection-after-accept` — and the scenario SHALL deterministically control the simulator's responses for the duration of the run.

#### Scenario: Partial-failure scenario drives mixed site outcomes

- **GIVEN** the Cosmos simulator runs scenario `partial-failure` for a multi-site order
- **WHEN** fulfillment fans out per site
- **THEN** the simulator completes some sites and fails others deterministically, and the same scenario selection produces the same outcome pattern on replay

### Requirement: Stateful behavior across a long-running order

Simulators SHALL retain state between calls for the duration of a run: an accepted order or work item SHALL be retrievable by id, its status SHALL progress only through plausible transitions, and completed work SHALL remain retrievable for later status checks.

#### Scenario: Status polling after acceptance

- **GIVEN** the NRM simulator accepted a charge-start for order item `oi-9`
- **WHEN** the platform polls the charge status by its id
- **THEN** the simulator returns the current status consistent with what was accepted, and the same id remains resolvable after the polling window

### Requirement: Scenario and configuration changes need no deployment

Changing a simulator's configuration or scenario SHALL take effect for subsequent calls without redeploying the platform or the simulator, so an operator can switch a demo from happy-path to a jeopardy scenario live.

#### Scenario: Live scenario switch during a demo

- **GIVEN** an order is in flight against the OSO simulator on `happy-path`
- **WHEN** the operator switches the simulator to `timeout` mid-run
- **THEN** subsequent calls to OSO time out per the new scenario, the in-flight order raises jeopardy or fallout accordingly, and no redeployment occurred

#### Scenario: Registry swap to a live endpoint

- **GIVEN** a system is registered pointing at its simulator
- **WHEN** the registry entry is repointed to a live URL and saved
- **THEN** subsequent calls go to the live URL with no deployment, proving the simulator boundary is configuration, not code

### Requirement: The CPQ simulator submits TMF622 product orders

The CPQ simulator SHALL submit TMF622-conformant `ProductOrder` resources to a configurable order-intake endpoint over synchronous REST. Each order MUST be built from a stored order template and MUST carry a unique `externalId`, `productOrderItem[]` with an `action`, product references with characteristics, `place[]` with one entry per site, `relatedParty[]`, `billingAccount` and requested dates. Every submission MUST be recorded with its request payload and the target's response.

#### Scenario: Multi-site order is submitted synchronously

- **GIVEN** the order-intake endpoint returns 201 with a `ProductOrder` carrying id `po-1` and state `acknowledged`
- **WHEN** the simulator submits the three-site order template
- **THEN** the recorded submission shows request status 201 and order id `po-1`, and the recorded request payload carries three `place` entries, one per site, and a non-empty `externalId`

#### Scenario: Recorded order carries TMF622 resource shape

- **WHEN** a submission is recorded
- **THEN** the recorded request body carries `@type` `ProductOrder` and every `productOrderItem` carries an `action` of `add`, `modify`, `delete` or `noChange`

#### Scenario: Target rejects the order with a validation error

- **GIVEN** the order-intake endpoint is configured to reject the submitted order
- **WHEN** the simulator submits it
- **THEN** the target responds 400 with a TMF-shaped error body whose `code` and `reason` are non-empty, the simulator records the rejection with the error body, and no retry is attempted

#### Scenario: Submission publishes no hub event

- **GIVEN** a listener registered on the platform event hub
- **WHEN** the simulator submits an order
- **THEN** the listener receives no event from the simulator itself; any order-intake events are emitted by the order-intake component, not the simulator

### Requirement: The CPQ simulator supports an asynchronous submission mode

The CPQ simulator SHALL support an asynchronous delivery mode in which the order is posted to a configured asynchronous channel instead of a synchronous REST call. Both modes MUST use the same order template and the same `externalId` and `Idempotency-Key`, and each submission MUST record which channel it used.

#### Scenario: Asynchronous submission is recorded

- **GIVEN** the delivery mode is set to asynchronous
- **WHEN** the simulator submits the order template
- **THEN** the order is posted to the configured asynchronous channel and the submission is recorded with the asynchronous channel marker and the acceptance result

#### Scenario: Same order over both channels keeps one identity

- **GIVEN** an order with `externalId` `ext-1` was submitted synchronously
- **WHEN** the same template is submitted asynchronously with the same `externalId`
- **THEN** both submissions are recorded with the same `externalId` and the same `Idempotency-Key`, so a target that deduplicates on the natural key sees exactly one order

### Requirement: CPQ submissions are idempotent

Every submission MUST carry a stable `externalId` and an `Idempotency-Key` header. A retry of a failed submission MUST reuse the same `externalId` and `Idempotency-Key` as the failed attempt. Re-submission of the same order MUST return the target's original result rather than creating a second order.

#### Scenario: Duplicate submission returns the original result

- **GIVEN** a submission with `Idempotency-Key` `key-1` returned 201 for order `po-1`
- **WHEN** the same submission is re-submitted with `key-1`
- **THEN** the recorded result is the original 201 with order id `po-1`, and no second order is created at the target

#### Scenario: Retries reuse the idempotency key

- **GIVEN** a submission fails with a retryable error
- **WHEN** the simulator retries per its configured retry policy
- **THEN** every attempt carries the same `externalId` and `Idempotency-Key` as the first attempt

#### Scenario: Different templates get distinct identities

- **WHEN** two different order templates are submitted
- **THEN** each submission carries a distinct `externalId`

### Requirement: The CPQ simulator supports scripted scenarios

The CPQ simulator SHALL support selecting a scripted scenario per run: `happy`, `invalid-payload`, `duplicate-submission`, `revision`, `cancellation`, `slow` and `downstream-error`. The selected scenario MUST deterministically control the simulator's submissions for the duration of the run: the same seed and scenario MUST produce the same outcome pattern on replay.

#### Scenario: Invalid-payload scenario produces a recorded rejection

- **GIVEN** scenario `invalid-payload` is selected
- **WHEN** the simulator submits the order
- **THEN** the target responds 400 with a TMF-shaped error naming the offending item, the rejection is recorded, and no retry occurs

#### Scenario: Duplicate-submission scenario exercises deduplication

- **GIVEN** scenario `duplicate-submission` is selected
- **WHEN** the scenario runs
- **THEN** the same order is submitted twice and the second submission records the target's original result with the original order id

#### Scenario: Revision scenario amends an in-flight order

- **GIVEN** an in-flight order `po-1` and scenario `revision`
- **WHEN** the scenario runs
- **THEN** the simulator submits a `ProductOrder` whose item carries `action` `modify` and references order `po-1`, and the submission is recorded

#### Scenario: Cancellation scenario sends the TMF622 cancellation

- **GIVEN** an in-flight order `po-1` and scenario `cancellation`
- **WHEN** the scenario runs
- **THEN** the simulator submits a TMF622 cancellation for order `po-1` and records the target's response

#### Scenario: Downstream error scenario retries per policy

- **GIVEN** scenario `downstream-error` and a target that responds 503 or does not respond within the read timeout
- **WHEN** the simulator submits
- **THEN** it retries per the configured retry policy with the same idempotency key and records the final outcome and the attempt count

#### Scenario: Same seed replays identically

- **GIVEN** a fixed seed and a selected scenario
- **WHEN** the scenario is run twice
- **THEN** both runs produce the same outcome pattern: the same attempts fail, the same latencies apply and the same final state is recorded

### Requirement: CPQ simulator behavior is configurable without redeployment

The CPQ simulator SHALL accept configuration — without redeployment — for scenario, submission latency, failure rate, retry policy (maximum attempts and backoff) and the order-intake target endpoint. Changes MUST take effect for subsequent submissions. Invalid configuration values MUST be rejected with a TMF-shaped 400 error and the previous configuration MUST remain in effect.

#### Scenario: Live scenario switch during a run

- **GIVEN** the simulator is submitting orders on scenario `happy`
- **WHEN** an operator switches the scenario to `slow` mid-run
- **THEN** subsequent submissions carry the configured latency and no redeployment occurred

#### Scenario: Invalid configuration is rejected

- **WHEN** an operator sets the failure rate to 150 or a negative latency
- **THEN** the response is 400 with a TMF-shaped error body and the previous configuration remains in effect for subsequent submissions

#### Scenario: Target endpoint is repointed with no code change

- **GIVEN** the simulator submits to a stub order-intake endpoint
- **WHEN** an operator repoints the target endpoint to a different order-intake URL
- **THEN** subsequent submissions are sent to the new endpoint with no code change

### Requirement: The CPQ simulator control API is admin-protected

All control endpoints — scenario selection, configuration, submission triggering, submission history, reset and seed — MUST require an authenticated caller holding the admin role. A missing or invalid token MUST be rejected with status 401 and an authenticated caller without the admin role with status 403, each with a TMF-shaped error and no state change.

#### Scenario: Unauthenticated caller is rejected

- **WHEN** a request without a token triggers a submission
- **THEN** the response is 401 with a TMF-shaped error and no submission is recorded

#### Scenario: Caller without the admin role is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller changes the scenario
- **THEN** the response is 403 with a TMF-shaped error and the scenario is unchanged

#### Scenario: Admin is authorized

- **GIVEN** a caller holding the admin role
- **WHEN** the caller selects scenario `slow`
- **THEN** the response is 200 and the scenario is changed

### Requirement: CPQ submission history is retrievable and resettable

The CPQ simulator SHALL retain a record of every submission — id, `externalId`, scenario, channel, request payload, response status, returned order id, attempt count and timestamps — for the duration of the run. Records MUST be retrievable by id and as a paginated collection supporting `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers. Reset MUST clear the history and return the simulator to its seeded state.

#### Scenario: Submission is retrievable by id

- **GIVEN** a submission was recorded with id `sub-1`
- **WHEN** a client reads `sub-1`
- **THEN** the record returns with its externalId, scenario, channel, request payload, response status, order id, attempt count and timestamps

#### Scenario: Collection retrieval reports totals

- **GIVEN** more submissions exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** at most 10 records are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Reset clears the history

- **GIVEN** submissions exist
- **WHEN** an admin requests reset
- **THEN** the history is cleared and a subsequent collection read returns an empty result with `X-Total-Count` 0

#### Scenario: Seeded replay is deterministic

- **GIVEN** a deterministic seed
- **WHEN** the simulator is reset and a scenario is run again
- **THEN** the recorded outcome pattern matches the seeded expectation for that scenario

### Requirement: The CPQ simulator publishes its API description and TMF622-conformant payloads

The CPQ simulator SHALL publish a machine-readable description of its control API and submission-history resources. The deployed control endpoints MUST match the published description, and the order payloads the simulator sends MUST conform to the published TMF622 `ProductOrder` schema, so a live CPQ could replace the simulator with no change to the platform.

#### Scenario: Deployed control API matches the published description

- **WHEN** each control endpoint listed in the published description is called with a valid admin request
- **THEN** the response matches the described status and body shape

#### Scenario: Order payloads conform to the TMF622 schema

- **WHEN** a recorded submission's request body is validated against the published TMF622 `ProductOrder` schema
- **THEN** validation passes, confirming a live CPQ posting the same payload would be accepted identically

### Requirement: The inventory simulator accepts TMF637/638/639 inventory updates

The inventory simulator SHALL stand in for the product, service and resource inventory sources of truth, with TMF637/638/639-conformant endpoints. It SHALL accept activation and termination updates, track each inventory item's state, and confirm each update — in the response for synchronous transports, or via callback after the configured delay. Every accepted update MUST be recorded with its payload, order item reference and response; the simulator MUST NOT publish platform hub events.

#### Scenario: Product activation is accepted and confirmed

- **GIVEN** the inventory simulator is registered as the product inventory source of truth
- **WHEN** an activation update for order item `oi-1` arrives
- **THEN** the simulator records the update, creates or updates the product inventory item in the TMF637 shape, and confirms it — in the response for a synchronous transport, or via callback for a callback transport

#### Scenario: Termination updates the inventory item

- **GIVEN** an inventory item for order item `oi-1` is `active`
- **WHEN** a termination update arrives
- **THEN** the simulator's inventory item state becomes `terminated` and the confirmation references the same update

#### Scenario: Recorded update carries the order item reference

- **WHEN** an update is recorded
- **THEN** the record shows the originating order item and the request payload conforms to the published TMF637/638/639 schema for that inventory type

#### Scenario: The simulator publishes no hub events

- **GIVEN** a listener registered on the platform event hub
- **WHEN** the simulator confirms an update
- **THEN** the confirmation is delivered through the response or the callback, and the listener receives no event from the simulator itself

### Requirement: The inventory simulator applies updates idempotently

The inventory simulator MUST apply each update exactly once: a duplicate update carrying the same idempotency key MUST NOT produce a second change to the inventory item, and the simulator MUST return the original result for the duplicate.

#### Scenario: Duplicate update is applied once

- **GIVEN** an activation for order item `oi-1` has been confirmed
- **WHEN** the same update is re-sent with the same idempotency key
- **THEN** the inventory item is unchanged and the original result is returned

#### Scenario: Distinct updates apply separately

- **GIVEN** two different activation updates with different idempotency keys
- **WHEN** both are applied
- **THEN** both inventory changes are recorded

### Requirement: The inventory simulator supports scripted scenarios

The inventory simulator SHALL support selecting a scripted scenario per run: `happy-path`, `reject` (validation or state rejection with a TMF-shaped error), `timeout` (no response within the read timeout) and `late-confirm` (confirmation after a configurable delay, exercising the polling fallback). The selected scenario MUST deterministically control the simulator's responses for the duration of the run: the same seed and scenario MUST produce the same outcome pattern on replay.

#### Scenario: Reject scenario drives fallout

- **GIVEN** scenario `reject` is selected
- **WHEN** an activation update is sent
- **THEN** the simulator responds with a TMF-shaped error naming the reason, and the platform records fallout for the update rather than hanging

#### Scenario: Timeout scenario exercises retries

- **GIVEN** scenario `timeout` is selected
- **WHEN** an update is sent
- **THEN** the simulator does not respond within the read timeout, and the platform retries per its policy with the same idempotency key

#### Scenario: Late-confirm scenario exercises the polling fallback

- **GIVEN** scenario `late-confirm` is selected with a confirmation delay longer than the platform's confirmation timeout
- **WHEN** an update is sent
- **THEN** the simulator eventually confirms late, and the platform's polling fallback retrieves the confirmation in the meantime, with the update applied exactly once

#### Scenario: Same seed replays identically

- **GIVEN** a fixed seed and a selected scenario
- **WHEN** the scenario is run twice
- **THEN** both runs produce the same outcome pattern: the same attempts fail, the same latencies apply and the same final state is recorded

### Requirement: The inventory simulator's state and update history are retrievable

The inventory simulator SHALL retain inventory item state between calls: an inventory item SHALL be retrievable by id with its current state and order item reference, and every received update SHALL be recorded and retrievable as a paginated collection supporting `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers. Reset MUST clear the recorded state and return the simulator to its seeded state.

#### Scenario: Inventory item is retrievable by id

- **GIVEN** an activation was confirmed for inventory item `inv-1`
- **WHEN** a client reads `inv-1`
- **THEN** the simulator returns the item with state `active` and its order item reference

#### Scenario: Update history is paginated

- **GIVEN** more updates exist than the requested page size
- **WHEN** a client requests the update collection with `offset=0` and `limit=10`
- **THEN** at most 10 records are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Reset clears state

- **GIVEN** inventory items and update records exist
- **WHEN** an admin requests reset
- **THEN** the inventory items and update history are cleared and a subsequent read returns an empty result

### Requirement: The inventory simulator control API is admin-protected

All control endpoints — scenario selection, configuration, reset and update history — MUST require an authenticated caller holding the admin role. A missing or invalid token MUST be rejected with status 401 and an authenticated caller without the admin role with status 403, each with a TMF-shaped error and no state change.

#### Scenario: Unauthenticated caller is rejected

- **WHEN** a request without a token changes the scenario
- **THEN** the response has status 401 with a TMF-shaped error body and the scenario is unchanged

#### Scenario: Caller without the admin role is forbidden

- **GIVEN** an authenticated caller holding only the order-operations role
- **WHEN** the caller changes the scenario
- **THEN** the response has status 403 with a TMF-shaped error body and the scenario is unchanged

#### Scenario: Admin is authorized

- **GIVEN** a caller holding the admin role
- **WHEN** the caller selects scenario `reject`
- **THEN** the response has status 200 and the scenario is changed

### Requirement: The inventory simulator publishes its API description and conformant payloads

The inventory simulator SHALL publish a machine-readable description of its inventory and control endpoints. The deployed endpoints MUST match the published description, and the update payloads the simulator accepts MUST conform to the published TMF637/638/639 schemas, so a live TMF-conformant inventory system could replace the simulator with no change to the platform.

#### Scenario: Deployed API matches the published description

- **WHEN** each endpoint listed in the published description is called with a valid request
- **THEN** the response matches the described status and body shape

#### Scenario: Accepted payloads conform to the TMF schemas

- **WHEN** a recorded update's request body is validated against the published TMF637/638/639 schema for its inventory type
- **THEN** validation passes, confirming a live TMF-conformant system posting the same payload would be accepted identically

### Requirement: The NRM simulator is the billing system of record

The NRM simulator SHALL hold billing accounts and charges in a vendor-style API (its own shapes, not TMF) with a published machine-readable description of its endpoints. It SHALL be seeded with demo billing accounts, accept charge-start and charge-stop instructions referencing an account and an order-item reference, report charge status by id, and retain state between calls. The platform's billing integration MUST work against it unchanged when swapped for a live NRM via the registry.

#### Scenario: Seeded billing account accepts a charge start

- **GIVEN** the simulator is seeded with its demo billing accounts
- **WHEN** a client starts a charge for order item `oi-9` against a seeded account
- **THEN** the response carries a non-empty charge id and status, and the charge is retrievable by that id referencing `oi-9` and the account

#### Scenario: Charge stop terminates the charge

- **GIVEN** an active charge exists for order item `oi-9`
- **WHEN** a client stops the charge referencing its charge id
- **THEN** the charge status becomes stopped and a subsequent status read returns the stopped status

#### Scenario: Duplicate charge start does not double-bill

- **GIVEN** a charge for `oi-9` was started with idempotency key `key-1`
- **WHEN** the same charge start is sent again with `key-1`
- **THEN** the simulator returns the original charge and holds exactly one active charge for `oi-9`

#### Scenario: Deployed API matches the published description

- **WHEN** each endpoint listed in the simulator's published description is called with a valid request
- **THEN** the response matches the described status and body shape, confirming a live NRM with the same description could replace the simulator

### Requirement: The NRM simulator supports configurable behavior and scripted scenarios

The NRM simulator SHALL accept configuration — without redeployment — for latency, failure rate, confirmation delay and a scripted scenario per run (at minimum `happy`, `slow`, `reject-charge-start`, `late-confirmation`, `down`). The same seed and scenario MUST produce the same outcome pattern on replay. Invalid configuration MUST be rejected with a TMF-shaped 400 error, leaving the previous configuration in effect.

#### Scenario: Reject scenario produces fallout-inducing rejections

- **GIVEN** scenario `reject-charge-start` is selected
- **WHEN** a client starts a charge
- **THEN** the simulator rejects the call with a vendor-style error carrying a non-empty reason, and no charge is created

#### Scenario: Late-confirmation scenario delays the confirmation

- **GIVEN** scenario `late-confirmation` is configured with a confirmation delay longer than the platform's callback timeout
- **WHEN** a client starts a charge
- **THEN** the charge is accepted and its confirmation arrives after the configured delay, letting the platform demonstrate its polling fallback

#### Scenario: Down scenario makes billing calls fail

- **GIVEN** scenario `down` is selected
- **WHEN** a client starts or stops a charge
- **THEN** the simulator rejects the call with a vendor-style error and no charge state changes

#### Scenario: Live scenario switch during a run

- **GIVEN** the simulator is serving charge starts on scenario `happy`
- **WHEN** an operator switches the scenario to `reject-charge-start` mid-run
- **THEN** subsequent charge starts fail per the new scenario with no redeployment of the platform or the simulator

#### Scenario: Invalid configuration is rejected

- **WHEN** an operator sets the failure rate to 150 or a negative latency
- **THEN** the response has status 400 with a TMF-shaped error body and the previous configuration remains in effect for subsequent calls

### Requirement: The NRM simulator control API is admin-protected

All control endpoints — scenario selection, configuration, seeding and reset — MUST require an authenticated caller holding the admin role. A missing or invalid token MUST be rejected with status 401 and an authenticated caller without the admin role with status 403, each with a TMF-shaped error and no state change.

#### Scenario: Unauthenticated caller is rejected

- **WHEN** a request without a token changes the simulator's scenario
- **THEN** the response has status 401 with a TMF-shaped error and the scenario is unchanged

#### Scenario: Caller without the admin role is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller changes the scenario
- **THEN** the response has status 403 with a TMF-shaped error and the scenario is unchanged

#### Scenario: Admin is authorized

- **GIVEN** a caller holding the admin role
- **WHEN** the caller selects scenario `down`
- **THEN** the response has status 200 and the scenario is changed

### Requirement: The NRM simulator charge history is retrievable and resettable

The NRM simulator SHALL retain a record of every charge instruction it processed — id, order-item reference, account reference, kind, status, idempotency key and timestamps — for the duration of the run. Records MUST be retrievable by id and as a paginated collection with `offset`/`limit` and totals headers. Reset MUST clear the history and restore the seeded state; a deterministic seed MUST replay the same outcome pattern.

#### Scenario: Charge record is retrievable by id

- **GIVEN** a charge-start was processed with record id `ch-1`
- **WHEN** a client reads `ch-1`
- **THEN** the record returns with its order-item reference, account reference, kind, status, idempotency key and timestamps

#### Scenario: Collection retrieval reports totals

- **GIVEN** more charge records exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** at most 10 records are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Reset clears the history

- **GIVEN** charge records exist
- **WHEN** an admin requests reset
- **THEN** the history is cleared and a subsequent collection read returns an empty result with `X-Total-Count` 0

#### Scenario: Seeded replay is deterministic

- **GIVEN** a deterministic seed
- **WHEN** the simulator is reset and the same scenario is run again
- **THEN** the recorded outcome pattern matches the seeded expectation for that scenario

### Requirement: The CPQ simulator stands in for the agreement system with a TMF651 agreement surface

The CPQ simulator SHALL stand in for the external agreement system by exposing a TMF651-conformant Agreement surface: agreements retrievable by id and as a paginated collection per TMF630 conventions. Each agreement MUST carry an id, state, engaged parties, agreement period and agreement items with contracted values (product references, quantities, characteristics, pricing). Agreements SHALL be seedable and state-changeable without redeployment; the surface MUST be repointable to a live system.

#### Scenario: The platform reads a seeded agreement with contracted values

- **GIVEN** the CPQ simulator is seeded with agreement `agr-1` in state `active`, carrying agreement items with contracted quantities, characteristics and an agreement period
- **WHEN** the platform reads agreement `agr-1` over the agreement surface
- **THEN** the response has status 200 with the agreement's id, state, engaged parties, agreement period and agreement items with their contracted values

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more agreements exist than the requested page size
- **WHEN** a client requests the agreement collection with `offset=0` and `limit=10`
- **THEN** at most 10 agreements are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Unknown agreement id returns 404

- **WHEN** a client reads an agreement id that does not exist in the simulator
- **THEN** the response has status 404 with a TMF-shaped error body

#### Scenario: Agreement state is changeable without redeployment

- **GIVEN** agreement `agr-2` is seeded in state `active`
- **WHEN** an operator changes `agr-2` to state `suspended` through the simulator's control surface
- **THEN** subsequent reads of `agr-2` report state `suspended`, and no redeployment occurred

#### Scenario: Agreement surface is repointed to a live system with no code change

- **GIVEN** the agreement system is registered pointing at the CPQ simulator's agreement surface
- **WHEN** the registry entry is repointed to a live agreement-system URL and saved
- **THEN** subsequent agreement reads go to the live URL with no deployment, proving the simulator boundary is configuration, not code

#### Scenario: Agreement read failure drives the platform's clean-failure path

- **GIVEN** the agreement surface is configured to fail or time out agreement reads
- **WHEN** the platform reads an agreement at order intake
- **THEN** the read fails and the platform fails intake with a TMF-shaped 503 storing no order, rather than hanging

#### Scenario: Agreement seeding and control endpoints are admin-protected

- **WHEN** a request without a token attempts to seed or change an agreement
- **THEN** the response has status 401 with a TMF-shaped error body and no agreement is changed
- **AND WHEN** an authenticated caller holding only the order-operations role attempts the same
- **THEN** the response has status 403 with a TMF-shaped error body and no agreement is changed

#### Scenario: The agreement surface matches its published description

- **WHEN** each endpoint listed in the CPQ simulator's published API description for the agreement surface is called with a valid request
- **THEN** the response matches the described status and body shape, and the agreement payloads conform to the published TMF651 Agreement schema

### Requirement: CPQ simulator order templates can carry an agreement reference

The CPQ simulator SHALL support order templates that carry a TMF651 agreement reference, so agreement-path orders can be submitted over both the sync and async entries with the same idempotency and recording behavior as transactional orders. A submission rejected by the target with a TMF-shaped error — including a routing rejection naming the rule that fired — MUST be recorded with the error body, and no retry MUST be attempted.

#### Scenario: Agreement-path order is submitted and recorded

- **GIVEN** an order template carrying the agreement reference for seeded agreement `agr-1`
- **WHEN** the simulator submits the template over synchronous REST
- **THEN** the recorded submission shows the target's 201 with the created order id, and the recorded request payload carries the agreement reference

#### Scenario: Mis-routed submission is recorded with the rejection reason

- **GIVEN** an order template that matches an agreement-path routing rule at the target and carries no agreement reference
- **WHEN** the simulator submits the template
- **THEN** the target responds 400 with a TMF-shaped error body naming the rule that fired, the simulator records the rejection with the error body, and no retry is attempted

#### Scenario: The same agreement-path template keeps one identity over both channels

- **GIVEN** an agreement-path order template with `externalId` `ext-1` was submitted synchronously
- **WHEN** the same template is submitted over the asynchronous channel
- **THEN** both submissions are recorded with the same `externalId` and `Idempotency-Key`, so a target that deduplicates on the natural key sees exactly one order

### Requirement: The inventory simulator serves installed-base reads

The inventory simulator SHALL expose a TMF637/638/639-conformant read surface over the inventory items it holds: by id, and as collections filterable by customer, site, product-specification reference and state, with `offset`/`limit` paging and totals headers. Reads MUST be side-effect-free and idempotent. The simulator SHALL be seedable with pre-existing entries, and its scripted scenarios SHALL cover read behavior: `happy-path`, `reject` and `timeout`.

#### Scenario: Seeded entries are returned by filter

- **GIVEN** the simulator is seeded with an `active` entry for customer `cust-1` at site `site-1`
- **WHEN** a client reads the inventory collection filtered by customer `cust-1` and site `site-1`
- **THEN** the seeded entry is returned in the TMF637 shape with state `active` and totals headers consistent with the query

#### Scenario: Reads confirm adopted entries

- **GIVEN** an adoption write for an existing-service entry has been confirmed by the simulator
- **WHEN** a client reads the inventory collection filtered by that entry's site
- **THEN** the adopted entry is returned with its confirmed state and adoption reference

#### Scenario: Timeout scenario fails platform reads

- **GIVEN** scenario `timeout` is selected for read behavior
- **WHEN** the platform reads the installed base
- **THEN** the simulator does not respond within the read timeout, and the platform's read-failure behavior applies

#### Scenario: Repeated reads change nothing

- **GIVEN** the simulator holds seeded and confirmed entries
- **WHEN** the same read is issued twice
- **THEN** both responses are identical and the simulator's inventory state is unchanged

### Requirement: The Cosmos simulator stands in for OTT security and third-party fulfillment

The Cosmos simulator SHALL expose a vendor-style API with a published description covering its work and control APIs. It SHALL accept activation, termination and amend work for OTT-security and third-party products per order item and site, and MUST return an external work reference. Status MUST progress only through plausible transitions, and completed work MUST remain retrievable. The deployed endpoints MUST match the published description, so a live Cosmos could replace it with no code change.

#### Scenario: Activation work is accepted and tracked

- **GIVEN** the Cosmos simulator is registered as the OTT-security fulfillment system
- **WHEN** a client submits an activation work request for order item `oi-1` at site `site-a` carrying an idempotency key
- **THEN** the response carries a non-empty external work reference and an initial status, and the work is retrievable by that reference referencing `oi-1` and `site-a`

#### Scenario: Termination work is accepted for in-flight or completed work

- **GIVEN** an activation for order item `oi-1` has been accepted
- **WHEN** a client submits a termination work request referencing the same order item
- **THEN** the simulator accepts it with its own work reference and the tracked work progresses toward termination through plausible transitions only

#### Scenario: Unknown work reference returns a vendor-style not-found

- **WHEN** a client reads a work reference that does not exist in the simulator
- **THEN** the response has status 404 with a vendor-style error body carrying a non-empty reason

#### Scenario: Invalid work request is rejected with a vendor-style error

- **WHEN** a client submits a work request with no site reference
- **THEN** the simulator rejects it with status 400 and a vendor-style error naming the missing field, and no work item is created

#### Scenario: Deployed work API matches the published description

- **WHEN** each work endpoint listed in the simulator's published description is called with a valid request
- **THEN** the response matches the described status and body shape, confirming a live system with the same description could replace the simulator

#### Scenario: The simulator publishes no hub events

- **GIVEN** a listener registered on the platform event hub
- **WHEN** the simulator accepts work or reports completion
- **THEN** the listener receives no event from the simulator itself; completion is delivered through the response, the callback or the pollable status only

### Requirement: The OSO simulator stands in for connectivity fulfillment

The OSO simulator SHALL expose a vendor-style API with a published description covering its work and control APIs. It SHALL accept activation, termination and amend work for connectivity services (DIA, SD-WAN) per order item and site, and MUST return an external work reference. Status MUST progress only through plausible transitions, and completed work MUST remain retrievable. The deployed endpoints MUST match the published description, so a live OSO could replace it with no code change.

#### Scenario: Circuit provisioning work is accepted and tracked

- **GIVEN** the OSO simulator is registered as the connectivity fulfillment system
- **WHEN** a client submits a DIA circuit provisioning work request for order item `oi-2` at site `site-b` carrying an idempotency key
- **THEN** the response carries a non-empty external work reference and an initial status, and the work is retrievable by that reference referencing `oi-2` and `site-b`

#### Scenario: Status progresses only through plausible transitions

- **GIVEN** a provisioning work request has been accepted with status `pending`
- **WHEN** a client polls the work status repeatedly
- **THEN** the reported statuses follow the simulator's plausible progression (for example `pending` → `in-progress` → `completed`) and never skip to a state the work has not reached

#### Scenario: Deployed work API matches the published description

- **WHEN** each work endpoint listed in the simulator's published description is called with a valid request
- **THEN** the response matches the described status and body shape, confirming a live system with the same description could replace the simulator

### Requirement: Fulfillment work acceptance is idempotent

Each fulfillment simulator MUST apply a work request exactly once: a re-sent request carrying the same idempotency key MUST return the original work item and MUST NOT create a second work item. Requests with distinct idempotency keys MUST create distinct work items.

#### Scenario: Duplicate work request returns the original

- **GIVEN** an activation for order item `oi-1` was accepted with idempotency key `key-1`
- **WHEN** the same request is re-sent with `key-1`
- **THEN** the simulator returns the original work reference and holds exactly one work item for that request

#### Scenario: Distinct requests apply separately

- **GIVEN** two activation requests for different sites with different idempotency keys
- **WHEN** both are accepted
- **THEN** both work items exist and are retrievable by their own references

### Requirement: Completion is reported by signed callbacks to the hub

Each fulfillment simulator SHALL deliver a completion or failure callback to its configured callback endpoint when work finishes or fails. Every callback MUST be signed with the registry entry's callback secret under the hub's callback-verification contract (timestamped HMAC signature, 5-minute replay window) and MUST carry the external work reference and correlation id. The callback delay MUST be configurable, including delays longer than the platform's callback timeout.

#### Scenario: A signed callback is verifiable and resolves one wait

- **GIVEN** work awaiting completion with correlation id `corr-3`
- **WHEN** the simulator delivers its completion callback for that work
- **THEN** the callback carries the valid timestamped signature and the external work reference and `corr-3`, and the hub's receiver accepts it and resolves the matching wait exactly once

#### Scenario: Callback delay exercises the polling fallback

- **GIVEN** the OSO simulator is configured with a callback delay longer than the platform's callback timeout
- **WHEN** provisioning work for order item `oi-2` finishes
- **THEN** the simulator eventually delivers the callback late, and the platform's polling fallback retrieves the completion from the work status in the meantime, with the work counted as completed exactly once

#### Scenario: Failure is reported by callback with a vendor-style error

- **GIVEN** work for order item `oi-1` fails inside the simulator
- **WHEN** the simulator reports the failure
- **THEN** the callback carries the failure outcome with a non-empty vendor-style error reason and the work reference, signed per the verification contract

#### Scenario: The callback secret is never exposed

- **WHEN** the simulator delivers callbacks and its control API is read
- **THEN** no callback secret value appears in any callback payload, control-API response, work record or log the simulator produces

### Requirement: Work status is pollable by external reference

Each fulfillment simulator SHALL expose the current status of any accepted work item by its external reference, for the duration of a run, so a waiting plan item can complete from polled status when its callback is late or lost. A completed work item MUST remain retrievable after the polling window.

#### Scenario: Status is readable after acceptance

- **GIVEN** a work request was accepted with external reference `w-1`
- **WHEN** a client reads the status of `w-1`
- **THEN** the response carries `w-1` with its current status and its order-item and site references

#### Scenario: Polling completes work whose callback was late

- **GIVEN** work `w-2` finished but its callback delay exceeds the platform's callback timeout
- **WHEN** the platform polls the status of `w-2` after the timeout
- **THEN** the polled status reports completion, and the later callback delivery does not change the outcome or create a second completion

### Requirement: The fulfillment simulators support scripted scenarios

Each fulfillment simulator SHALL support selecting a scripted scenario per run: `happy-path`, `partial-failure`, `timeout`, `late-callback`, `rejection-after-accept` (accepted, then fails in flight) and `fail-first-succeeds-on-retry`. The selected scenario MUST deterministically control the simulator's responses for the duration of the run: the same seed and scenario MUST produce the same outcome pattern on replay.

#### Scenario: Partial-failure scenario drives mixed site outcomes

- **GIVEN** the Cosmos simulator runs scenario `partial-failure` for a three-site activation
- **WHEN** fulfillment fans out per site
- **THEN** the simulator completes some sites' work and fails others deterministically, and the same scenario selection produces the same outcome pattern on replay

#### Scenario: Rejection-after-accept drives fallout recovered by compensation

- **GIVEN** the Cosmos simulator runs scenario `rejection-after-accept`
- **WHEN** a plan item's work is accepted and then fails while in flight
- **THEN** the simulator first accepts the work with a reference and later reports the failure by callback or status, so the platform records fallout for the item and runs its pre-PONR saga compensation rather than hanging

#### Scenario: Timeout scenario exercises retries

- **GIVEN** scenario `timeout` is selected
- **WHEN** a work request is sent
- **THEN** the simulator does not respond within the read timeout, and the platform retries per its policy with the same idempotency key, receiving the original work on the retry

#### Scenario: Fail-first scenario succeeds on retry

- **GIVEN** scenario `fail-first-succeeds-on-retry` is selected
- **WHEN** a plan item calls the simulator with retries enabled
- **THEN** the first call fails with a vendor-style error and the retry with the same idempotency key succeeds, and the work completes

#### Scenario: Same seed replays identically

- **GIVEN** a fixed seed and a selected scenario
- **WHEN** the scenario is run twice
- **THEN** both runs produce the same outcome pattern: the same attempts fail, the same sites succeed, the same latencies and callback deliveries apply and the same final work states are recorded

### Requirement: Fulfillment simulator behavior is configurable without redeployment

Each fulfillment simulator SHALL accept configuration — without redeployment — for scenario, seed, response latency (including slow responses), failure rate (percentage of calls rejected or errored), callback delay and the callback endpoint. Changes MUST take effect for subsequent calls. Invalid configuration values MUST be rejected with a TMF-shaped 400 error and the previous configuration MUST remain in effect.

#### Scenario: Live scenario switch during a run

- **GIVEN** an order is in flight against the OSO simulator on `happy-path`
- **WHEN** the operator switches the simulator to `late-callback` mid-run
- **THEN** subsequent work items carry the configured callback delay and no redeployment of the platform or the simulator occurred

#### Scenario: Invalid configuration is rejected

- **WHEN** an operator sets the failure rate to 150 or a negative latency
- **THEN** the response has status 400 with a TMF-shaped error body and the previous configuration remains in effect for subsequent calls

#### Scenario: Callback endpoint is repointed with no code change

- **GIVEN** the simulator delivers callbacks to a stub callback endpoint
- **WHEN** an operator repoints the callback endpoint to the hub's callback receiver URL
- **THEN** subsequent callbacks are delivered to the new URL with no code change

### Requirement: The fulfillment simulator control APIs are admin-protected

All control endpoints of both fulfillment simulators — scenario selection, configuration, reset, seed and work/callback history — MUST require an authenticated caller holding the admin role. A missing or invalid token MUST be rejected with status 401 and an authenticated caller without the admin role with status 403, each with a TMF-shaped error and no state change.

#### Scenario: Unauthenticated caller is rejected

- **WHEN** a request without a token changes a simulator's scenario
- **THEN** the response has status 401 with a TMF-shaped error body and the scenario is unchanged

#### Scenario: Caller without the admin role is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller changes the scenario
- **THEN** the response has status 403 with a TMF-shaped error body and the scenario is unchanged

#### Scenario: Admin is authorized

- **GIVEN** a caller holding the admin role
- **WHEN** the caller selects scenario `rejection-after-accept` on the Cosmos simulator
- **THEN** the response has status 200 and the scenario is changed

### Requirement: Fulfillment work history is retrievable and resettable

Each fulfillment simulator SHALL retain a record of every work request and callback delivery it processed for the duration of the run. Records MUST be retrievable by id and as a paginated collection supporting `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers. Reset MUST clear the history and return the simulator to its seeded state.

#### Scenario: Work record is retrievable by id

- **GIVEN** a work request was processed with record id `rec-1`
- **WHEN** a client reads `rec-1`
- **THEN** the record returns with its external work reference, work kind, order-item reference, site reference, scenario, status, idempotency key, callback delivery result and timestamps

#### Scenario: Collection retrieval reports totals

- **GIVEN** more work records exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** at most 10 records are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Reset clears the history

- **GIVEN** work records exist
- **WHEN** an admin requests reset
- **THEN** the history is cleared and a subsequent collection read returns an empty result with `X-Total-Count` 0

#### Scenario: Seeded replay is deterministic

- **GIVEN** a deterministic seed
- **WHEN** the simulator is reset and the same scenario is run again
- **THEN** the recorded outcome pattern matches the seeded expectation for that scenario

### Requirement: In-flight fulfillment work can be cancelled

Each fulfillment simulator SHALL accept a vendor-style cancellation of in-flight work: the work MUST end in a cancelled state and remain retrievable. Cancelling work that has already completed or failed MUST be rejected with a vendor-style state-conflict error and MUST NOT change the work's outcome.

#### Scenario: In-flight work is cancelled

- **GIVEN** work `w-5` for order item `oi-1` is in flight
- **WHEN** a client submits a cancellation for `w-5`
- **THEN** the simulator accepts it and `w-5` becomes retrievable in state `cancelled`

#### Scenario: Completed work cannot be cancelled

- **GIVEN** work `w-6` has status `completed`
- **WHEN** a client submits a cancellation for `w-6`
- **THEN** the simulator rejects it with status 409 and a vendor-style error naming the state conflict, and `w-6` remains `completed`
