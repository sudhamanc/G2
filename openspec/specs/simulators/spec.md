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
### Requirement: The party simulator is the customer source of truth

The party simulator SHALL hold customers, party roles and billing accounts in a vendor-style API with a published machine-readable description of its endpoints. It SHALL be seeded with demo records carrying unique external identifiers, support lookup by id and external identifier, support mutation (create, update including rename), and retain state between calls. Platform reference resolution MUST work against the simulator with no code change when it is swapped for a live party system.

#### Scenario: Seeded customer is resolvable by external id

- **GIVEN** the simulator is seeded with its demo customers
- **WHEN** a client looks up a seeded customer by its external identifier
- **THEN** the simulator returns the customer in its vendor-style shape with a non-empty id, name and external identifier

#### Scenario: Rename is reflected in subsequent lookups

- **GIVEN** customer `ext-cust-9` exists in the simulator
- **WHEN** a client updates the customer's name and then looks the customer up again
- **THEN** the lookup returns the new name, and the customer's id and external identifier are unchanged

#### Scenario: Created customer is retrievable

- **WHEN** a client creates a new customer with a unique external identifier
- **THEN** the response carries the created customer's id, and the customer is retrievable by both its id and its external identifier

#### Scenario: Deployed API matches the published description

- **WHEN** each endpoint listed in the simulator's published description is called with a valid request
- **THEN** the response matches the described status and body shape, confirming a live party system with the same description could replace the simulator

### Requirement: The party simulator supports configurable behavior and scripted scenarios

The party simulator SHALL accept configuration — without redeployment — for response latency, failure rate and a scripted scenario per run (at minimum `happy`, `stale-data` and `down`), and the selected scenario MUST deterministically control the simulator's responses for the duration of the run. Invalid configuration values MUST be rejected with a TMF-shaped 400 error and the previous configuration MUST remain in effect.

#### Scenario: Down scenario makes reference lookups fail

- **GIVEN** scenario `down` is selected
- **WHEN** a client looks up a customer
- **THEN** the simulator rejects the call with a vendor-style error, and no customer data is returned

#### Scenario: Stale-data scenario serves outdated records

- **GIVEN** scenario `stale-data` is selected
- **WHEN** a client looks up a customer that was renamed before the scenario was selected
- **THEN** the simulator returns the pre-rename record, letting the platform demonstrate detectable staleness

#### Scenario: Live scenario switch during a run

- **GIVEN** the simulator is serving lookups on scenario `happy`
- **WHEN** an operator switches the scenario to `down` mid-run
- **THEN** subsequent lookups fail per the new scenario with no redeployment of the platform or the simulator

#### Scenario: Invalid configuration is rejected

- **WHEN** an operator sets the failure rate to 150 or a negative latency
- **THEN** the response has status 400 with a TMF-shaped error body and the previous configuration remains in effect for subsequent calls

### Requirement: The party simulator control API is admin-protected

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
