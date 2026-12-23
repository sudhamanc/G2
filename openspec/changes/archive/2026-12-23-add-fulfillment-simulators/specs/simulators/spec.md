# Spec Delta

## ADDED Requirements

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