# Spec Delta

## ADDED Requirements

### Requirement: Catalog version references by order items follow the lifecycle state

A product specification version in state `active` MAY be referenced by any order item. A version in state `retired` MUST remain readable with its content unchanged and its `lifecycleStatus` exposed, and MAY be referenced only by lifecycle order items — items whose action is `modify` or `delete` against the installed base — never by new-sales items whose action is `add` or `noChange`. Versions in any other state MUST NOT be referenced by any order item.

#### Scenario: A retired version remains readable with its state exposed

- **GIVEN** a product specification version that has been retired
- **WHEN** a client reads that version
- **THEN** the response has status 200, the version returns its full stored content unchanged, and it reports `lifecycleStatus` `retired` so that order intake can decide whether a reference to it is a lifecycle action or a new sale

## MODIFIED Requirements

### Requirement: Product specification lifecycle transitions are enforced

Each product specification version MUST move through the lifecycle states draft → test → active → retired. The only allowed transitions are draft → test, test → active and active → retired; any other transition MUST be rejected with status 409 and a TMF-shaped error body, leaving the state unchanged. Every version MUST expose its `lifecycleStatus` so that order intake can validate references.

#### Scenario: Valid lifecycle progression

- **GIVEN** a product specification version in state `draft`
- **WHEN** a catalog manager moves it to `test`, then to `active`
- **THEN** each transition succeeds with status 200 and the specification reports the new state on read

#### Scenario: Invalid transition is rejected

- **GIVEN** a product specification version in state `draft`
- **WHEN** a client requests a transition directly to `retired`
- **THEN** the response has status 409 with a TMF-shaped error body whose `code` and `reason` are non-empty, and the state remains `draft`

#### Scenario: Moving backwards is rejected

- **GIVEN** a product specification version in state `active`
- **WHEN** a client requests a transition to `test`
- **THEN** the response has status 409 with a TMF-shaped error body, and the state remains `active`

#### Scenario: A retired version cannot be reactivated

- **GIVEN** a product specification version in state `retired`
- **WHEN** a client requests a transition to `active`
- **THEN** the response has status 409 with a TMF-shaped error body, and the state remains `retired`