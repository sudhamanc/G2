# service-catalog Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the service catalog: the system of record for customer-facing and resource-facing service specifications (TMF633) and for the decomposition rules that map sold products to those services. A service designer defines service specifications, attaches fulfillment patterns to them, and authors decomposition rules keyed on product specification and characteristics. Decomposition rules are the bridge the ordering chain relies on: when a product order arrives, the rules turn its items into service order items. All resources follow TMF630 conventions and lifecycle changes are published as events.

## Requirements

### Requirement: Service specification management follows TMF633 and TMF630 conventions

The catalog SHALL expose service specifications as TMF633 resources supporting create, read, update and collection retrieval, distinguishing customer-facing (CFS) from resource-facing (RFS) specifications. Every resource MUST carry `id`, `href` and `@type`; collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers; updates MUST accept `application/merge-patch+json`; and `fields=` attribute selection MUST be supported.

#### Scenario: Create a customer-facing service specification

- **WHEN** a service designer submits a valid service specification of type CFS
- **THEN** the response has status 201 and the resource carries non-empty `id`, `href`, `@type` and a type marker identifying it as customer-facing

#### Scenario: Collection retrieval reports totals

- **WHEN** a client requests the service specification collection with `offset` and `limit`
- **THEN** the response returns at most `limit` items with `X-Total-Count` and `X-Result-Count` headers consistent with the query

### Requirement: Service specification lifecycle with enforced transitions

Each service specification MUST move through the lifecycle states draft → test → active → retired, and any transition not allowed by this sequence MUST be rejected. Only active service specifications MAY be referenced by decomposition rules or fulfillment patterns.

#### Scenario: Invalid transition is rejected

- **GIVEN** a service specification in state draft
- **WHEN** a client requests a transition directly to active, skipping test
- **THEN** the response has status 409 with a TMF-shaped error body, and the state is unchanged

#### Scenario: Decomposition rule referencing a non-active service specification is rejected

- **GIVEN** a service specification in state draft
- **WHEN** a decomposition rule is saved that references it
- **THEN** the rule is rejected with a TMF-shaped 400 error naming the specification and its state

### Requirement: Decomposition rules map product specifications to service specifications

The catalog SHALL store decomposition rules that, for a given product specification and a set of characteristic values, produce the customer-facing and resource-facing service specifications required to fulfill it. A rule MUST reference an existing product specification and existing active service specifications, and a rule whose referenced service specifications do not all exist or are not active MUST be rejected.

#### Scenario: Save a valid decomposition rule

- **WHEN** a service designer saves a rule mapping product specification `ps-1` (with characteristic `bandwidth` in range 100–1000) to CFS specification `ss-cfs-1` and RFS specification `ss-rfs-1`, both active
- **THEN** the rule is stored, versioned, and retrievable by product specification id

#### Scenario: Rule referencing a retired specification is rejected

- **GIVEN** service specification `ss-rfs-1` is in state retired
- **WHEN** a decomposition rule referencing it is saved
- **THEN** the response has status 400 with a TMF-shaped error body, and no rule is stored

### Requirement: Decomposition rules are versioned and deterministically selected

Decomposition rules MUST be versioned, and decomposition of a product order item MUST use exactly one rule version: the version referenced by the product specification version the order cites. Two decompositions of the same order item against the same catalog data MUST produce the same result.

#### Scenario: Same input decomposes identically

- **GIVEN** a product order item citing product specification `ps-1` version 2
- **WHEN** decomposition runs twice against the same catalog data
- **THEN** both runs produce the same set of service order items referencing the same rule version

### Requirement: Service specifications reference fulfillment patterns

An active service specification MAY reference a published fulfillment pattern that defines how the service is fulfilled. A reference to a pattern that does not exist or is not published MUST be rejected, and a service specification without a fulfillment pattern MUST be flagged so the ordering chain can report it as not fulfillable.

#### Scenario: Referencing an unpublished pattern is rejected

- **GIVEN** a fulfillment pattern in state draft
- **WHEN** a service designer attaches it to a service specification
- **THEN** the response has status 400 with a TMF-shaped error body, and no reference is stored

### Requirement: Catalog changes are published as events

Every service specification state change and every decomposition rule version activation MUST publish an event on the platform event hub in the platform event convention, with the affected resource id as the event subject, committed in the same transaction as the change.

#### Scenario: Rule activation publishes an event

- **WHEN** a decomposition rule version is activated
- **THEN** exactly one event is published whose subject is the rule's id and whose payload identifies the product specification and the new version
