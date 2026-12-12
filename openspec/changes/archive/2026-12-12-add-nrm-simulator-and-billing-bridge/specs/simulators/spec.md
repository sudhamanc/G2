# Spec Delta

## ADDED Requirements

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
