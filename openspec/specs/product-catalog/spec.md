# product-catalog Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the product catalog: the system of record for what Galaxy sells. A catalog manager defines product specifications (TMF620) with their characteristics, versions them, and moves them through a lifecycle from draft to retired. Product specifications are the anchor of the whole ordering chain — orders arriving from CPQ are validated against the published catalog version they reference, and decomposition rules in the service catalog link product specifications to the services that fulfill them. All resources follow TMF630 conventions and lifecycle changes are published as events on the platform event hub.

## Requirements

### Requirement: Product specification management follows TMF620 and TMF630 conventions

The catalog SHALL expose product specifications as TMF620 resources supporting create, read, update and collection retrieval. Every resource MUST carry `id`, `href` and `@type`; collections MUST support `offset` and `limit` query parameters and MUST return `X-Total-Count` and `X-Result-Count` headers; updates MUST accept `application/merge-patch+json`; and attribute selection via `fields=` MUST be supported.

#### Scenario: Create and retrieve a product specification

- **WHEN** a catalog manager submits a valid product specification creation request
- **THEN** the response has status 201 and a body carrying non-empty `id`, `href` and `@type`, and a subsequent read by id returns the same resource

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more product specifications exist than the requested page size
- **WHEN** a client requests the collection with `offset` and `limit`
- **THEN** the response returns at most `limit` items and headers `X-Total-Count` and `X-Result-Count` whose values are consistent with the query

#### Scenario: Partial update via merge-patch

- **GIVEN** an existing product specification
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` changing only the description
- **THEN** the response has status 200, the description is updated, and all other fields are unchanged

### Requirement: Product specification lifecycle with enforced transitions

Each product specification MUST move through the lifecycle states draft → test → active → retired, and any transition not allowed by this sequence MUST be rejected. Only specifications in the active state MAY be referenced by incoming orders.

#### Scenario: Valid lifecycle progression

- **WHEN** a product specification in state draft is moved to test, then to active
- **THEN** each transition succeeds and the specification reports the new state

#### Scenario: Invalid transition is rejected

- **GIVEN** a product specification in state draft
- **WHEN** a client requests a transition directly to retired
- **THEN** the response has status 409 and a TMF-shaped error body with non-empty `code` and `reason`, and the state is unchanged

#### Scenario: Order referencing a non-active specification is rejected

- **GIVEN** a product specification in state draft
- **WHEN** an incoming order references it
- **THEN** the order is rejected with a TMF-shaped 400 error naming the specification and its state

### Requirement: Versioned product specifications

Product specifications MUST be versioned: creating a new version of an existing specification MUST NOT alter the stored content of prior versions, and an order MUST reference a specific version. A specification that is referenced by an active or in-flight order MUST NOT be deleted; it MAY only be retired.

#### Scenario: New version does not mutate the old one

- **GIVEN** product specification `ps-1` version 1 is active
- **WHEN** version 2 is created and later activated
- **THEN** version 1 remains readable with its original content and version 2 is a distinct resource

#### Scenario: Deleting a referenced specification fails

- **GIVEN** a product specification referenced by an in-flight order
- **WHEN** a delete is requested
- **THEN** the response has status 409 with a TMF-shaped error body, and the specification still exists

### Requirement: Characteristics are typed and validated

A product specification MUST declare its characteristics with a type and optional constraints (allowed values, ranges, required flag). An order item referencing the specification MUST be validated against those constraints, and a violation MUST be reported as a TMF-shaped 400 error identifying the failing characteristic.

#### Scenario: Characteristic value out of range is rejected

- **GIVEN** a product specification with a required numeric characteristic constrained to a minimum of 1
- **WHEN** an order item supplies the value 0 for that characteristic
- **THEN** the order is rejected with status 400 and a TMF-shaped error body naming the characteristic

### Requirement: Link to service specifications

A product specification MUST be linkable to one or more service specifications (customer-facing and resource-facing) so that decomposition can map sold products to fulfilling services. A link to a service specification that does not exist MUST be rejected.

#### Scenario: Linking to an existing service specification

- **WHEN** a catalog manager links product specification `ps-1` to service specification `ss-1` that exists
- **THEN** the link is stored and readable on the product specification

#### Scenario: Linking to a missing service specification fails

- **WHEN** a catalog manager links product specification `ps-1` to service specification `ss-999` that does not exist
- **THEN** the response has status 400 with a TMF-shaped error body, and no link is stored

### Requirement: Lifecycle changes are published as events

Every product specification state change and version activation MUST publish an event on the platform event hub in the platform event convention, carrying the specification id as the event subject and the correlation id of the acting request.

#### Scenario: Activation publishes an event

- **WHEN** a product specification is activated
- **THEN** exactly one state-change event is published whose subject is the specification id and whose payload identifies the new state, and the event is recorded in the outbox in the same transaction as the state change
