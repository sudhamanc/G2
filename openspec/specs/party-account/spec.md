# party-account Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the party-account component: Galaxy holds references to the customer's parties, customer records and billing accounts (TMF629, TMF632, TMF666) without owning them, resolves the parties behind an order, and exposes them so ordering, billing and project views can attribute work to the right customer, site contact and billing account. Until the real party systems are onboarded, simulators stand in for them.

## Requirements

### Requirement: Party and customer references are resolvable

The component SHALL expose lookup of a party, customer and billing account by their external identifiers as registered in the sources of truth, and the lookup result MUST identify the system of record for each reference.

#### Scenario: Resolve a customer by external id

- **GIVEN** a customer exists in the registered party system of record with external id `ext-cust-9`
- **WHEN** the component is asked to resolve customer `ext-cust-9`
- **THEN** it returns the customer reference including its id, name and the identifier of the system of record

#### Scenario: Unknown reference is reported, not guessed

- **WHEN** the component is asked to resolve an external id that exists in no registered system
- **THEN** it returns a not-found result in the platform error shape naming the id, and no reference is invented

### Requirement: Orders carry resolved party context

When a product order is accepted, the component SHALL resolve the ordering party, the on-site contact parties and the billing account referenced by the order, and the resolved context MUST be available to downstream components for that order.

#### Scenario: Order intake resolves billing account

- **GIVEN** an incoming order references billing account `ba-77`
- **WHEN** the order is accepted and party context is resolved
- **THEN** the resolved context for the order contains billing account `ba-77` with its registered name, and downstream consumers can retrieve it

#### Scenario: Unresolvable billing account blocks acceptance with a clear error

- **GIVEN** an incoming order references a billing account that cannot be resolved
- **WHEN** the order is validated
- **THEN** acceptance fails with a validation error naming the unresolvable billing account, and no partial order context is left behind

### Requirement: Party interactions are recorded

Interactions with parties relevant to order handling (for example a site-access appointment request or a clarification query) SHALL be recordable against a party and linked to the related order, and the record SHALL be retrievable per party and per order.

#### Scenario: Interaction is linked to an order

- **WHEN** an interaction of type `query` is recorded for party `p-3` in connection with order `po-5`
- **THEN** the interaction is retrievable by party `p-3` and by order `po-5`, and carries its type, timestamp and content

### Requirement: Customer-to-project assignment is authoritative for visibility

The component SHALL hold the assignments of project managers to customers, and other components (including the user interfaces) MUST use these assignments to decide which customers' data a project manager may see.

#### Scenario: Assignment change takes effect for visibility

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` and not to `c-2`
- **WHEN** the assignment is changed so that `pm-1` is also assigned to `c-2`
- **THEN** queries scoped to `pm-1` include customer `c-2` data and exclude nothing previously visible

### Requirement: Reference data stays current with the sources of truth

The component SHALL refresh its cached party, customer and account references from the registered systems of truth on a schedule and on demand, and a stale reference MUST be detectable (for example by a last-synced timestamp).

#### Scenario: On-demand refresh picks up a renamed customer

- **GIVEN** customer `c-1` was renamed in the system of record after the last sync
- **WHEN** an on-demand refresh is triggered for customer `c-1`
- **THEN** subsequent lookups return the new name, and the reference reports the refresh timestamp
