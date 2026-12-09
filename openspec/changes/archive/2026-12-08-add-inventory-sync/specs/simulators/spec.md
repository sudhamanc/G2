# Spec Delta

## ADDED Requirements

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