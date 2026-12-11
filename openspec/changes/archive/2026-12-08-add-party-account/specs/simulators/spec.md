# Spec Delta

## ADDED Requirements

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