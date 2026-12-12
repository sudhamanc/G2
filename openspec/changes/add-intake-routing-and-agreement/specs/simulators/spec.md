# Spec Delta

## ADDED Requirements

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