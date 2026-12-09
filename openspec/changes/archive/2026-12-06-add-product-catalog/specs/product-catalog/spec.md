# Spec Delta

## MODIFIED Requirements

### Requirement: Product specification management follows TMF620 and TMF630 conventions

The catalog SHALL expose product specifications as TMF620 v5 resources supporting create, read by id, update and collection retrieval, each resource carrying `id`, `href` and `@type`. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, `fields=` selection, and filtering by `lifecycleStatus` and `name`. Updates MUST accept `application/merge-patch+json`. Unknown ids MUST return a TMF-shaped 404; invalid payloads a TMF-shaped 400.

#### Scenario: Create and retrieve a product specification

- **WHEN** a catalog manager submits a valid product specification creation request with a name and lifecycle state `draft`
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href` and `@type`, and a subsequent read by that id returns the same resource

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more product specifications exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items and headers `X-Total-Count` and `X-Result-Count` whose values are consistent with the query

#### Scenario: Partial update via merge-patch

- **GIVEN** an existing product specification with a name and a description
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` changing only the description
- **THEN** the response has status 200, the description is updated, and the name and every other field are unchanged

#### Scenario: Reading an unknown specification returns a TMF 404

- **WHEN** a client reads product specification id `ps-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

#### Scenario: Invalid creation payload is rejected

- **WHEN** a catalog manager submits a creation request with no name
- **THEN** the response has status 400 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no specification is created

#### Scenario: Collection is filterable by lifecycle state

- **GIVEN** specifications exist in states `draft`, `test` and `active`
- **WHEN** a client requests the collection filtered by `lifecycleStatus=test`
- **THEN** every returned item reports `lifecycleStatus` `test`, and no item in another state is returned

### Requirement: Versioned product specifications

Every version is a distinct resource with its own `id`, an integer version number and a family name; creating a new version MUST NOT alter prior versions. An `active` version MUST NOT be edited in place: such an edit MUST be rejected with status 409 and a message that a new draft version must be created. A specification referenced by an active or in-flight order MUST NOT be deleted (status 409); it MAY only be retired. Unreferenced, non-active specifications MAY be deleted.

#### Scenario: New version does not mutate the old one

- **GIVEN** product specification `ps-1` version 1 is active
- **WHEN** a catalog manager creates version 2 of `ps-1` and later activates it
- **THEN** version 2 is a distinct resource with its own id and version number 2, and version 1 remains readable with its original content unchanged

#### Scenario: Editing an active version in place is refused

- **GIVEN** a product specification version in state `active`
- **WHEN** a client sends a `PATCH` changing that version's characteristics
- **THEN** the response has status 409 with a TMF-shaped error body stating that active versions are immutable and a new draft version must be created, and the stored version is unchanged

#### Scenario: Deleting a referenced specification fails

- **GIVEN** a product specification referenced by an in-flight order
- **WHEN** a delete is requested
- **THEN** the response has status 409 with a TMF-shaped error body, and the specification still exists and is readable

#### Scenario: Deleting an unreferenced draft specification succeeds

- **GIVEN** a product specification in state `draft` that no order references
- **WHEN** a delete is requested
- **THEN** the response has status 204, and a subsequent read of that id returns status 404

### Requirement: Lifecycle changes are published as events

Every successful lifecycle transition MUST publish exactly one `ProductSpecificationStateChangeEvent` on the platform event hub: CloudEvents 1.0 envelope, type `galaxy.product-catalog.ProductSpecificationStateChangeEvent`, subject the specification version id, `correlationid` extension, no `orderid`. The payload MUST identify the specification and its new `lifecycleStatus`; the outbox record MUST be written in the same transaction as the state change. A rejected transition MUST NOT publish.

#### Scenario: Activation publishes an event

- **GIVEN** a product specification version in state `test`
- **WHEN** a catalog manager activates it with correlation id `corr-1`
- **THEN** exactly one `ProductSpecificationStateChangeEvent` is published whose subject is the specification version id, whose payload reports the new state `active`, whose `correlationid` extension is `corr-1`, and whose outbox record was written in the same transaction as the state change

#### Scenario: A rejected transition publishes no event

- **GIVEN** a product specification version in state `draft`
- **WHEN** a client requests an invalid transition to `retired`
- **THEN** no `ProductSpecificationStateChangeEvent` is published for that specification

#### Scenario: A registered listener receives the event

- **GIVEN** a listener registered on the platform event hub for `ProductSpecificationStateChangeEvent`
- **WHEN** a product specification version is moved from `draft` to `test`
- **THEN** the listener receives the event with the specification id as subject and the new state `test` in the payload

## REMOVED Requirements

### Requirement: Product specification lifecycle with enforced transitions

**Reason**: The baseline scenario "Order referencing a non-active specification is rejected" is order-intake behavior owned by the `product-ordering` capability (already baselined there as "Order citing an unknown catalog version is rejected" and implemented in change add-product-ordering). This change delivers the catalog side only: enforced transitions and exposure of `lifecycleStatus` for order validation.
**Migration**: Re-added as "Product specification lifecycle transitions are enforced" with catalog-side scenarios; order-reference rejection is specified and tested under `product-ordering`.

### Requirement: Characteristics are typed and validated

**Reason**: The baseline scenario "Characteristic value out of range is rejected" validates order-item values, which is order-intake behavior owned by `product-ordering` (baselined there as "Invalid characteristic rejects the whole order"). This change delivers the catalog side: typed characteristic definitions, authoring-time validation of the definitions, and exposure of the constraints for order validation.
**Migration**: Re-added as "Characteristic definitions are typed and validated" with authoring-time scenarios; value validation against order items is specified and tested under `product-ordering`.

### Requirement: Link to service specifications

**Reason**: The baseline scenario "Linking to a missing service specification fails" requires checking that the referenced service specification exists, which is impossible until the service catalog is delivered (change add-service-catalog). This change stores and reads links with reference-shape validation only.
**Migration**: Re-added as "Product specifications link to service specifications"; existence checking of the referenced service specification is added when the service catalog is delivered.

## ADDED Requirements

### Requirement: Product specification lifecycle transitions are enforced

Each product specification version MUST move through the lifecycle states draft → test → active → retired. The only allowed transitions are draft → test, test → active and active → retired; any other transition MUST be rejected with status 409 and a TMF-shaped error body, leaving the state unchanged. Every version MUST expose its `lifecycleStatus` so that order intake can validate references; only versions in state `active` MAY be referenced by orders.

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

### Requirement: Characteristic definitions are typed and validated

Each product specification version MUST declare characteristics with a name, value type (`string`, `integer`, `decimal` or `boolean`), required flag, cardinality, and optional constraints (allowed values, numeric min and max). Definitions MUST be validated at authoring time: an unsupported value type or a minimum greater than the maximum MUST be rejected with status 400 and a TMF-shaped error body, storing nothing. Stored constraints MUST be readable so order intake can validate order items.

#### Scenario: A constrained characteristic is stored and readable

- **WHEN** a catalog manager creates a specification with a required integer characteristic named `bandwidthMbps` constrained to a minimum of 10 and a maximum of 1000
- **THEN** the response has status 201, and reading the specification returns the characteristic with its value type, required flag and both bounds

#### Scenario: An unsupported value type is rejected

- **WHEN** a catalog manager creates a specification whose characteristic declares value type `image`
- **THEN** the response has status 400 with a TMF-shaped error body naming the offending characteristic, and no specification is created

#### Scenario: A contradictory range is rejected

- **WHEN** a catalog manager creates a specification whose numeric characteristic declares a minimum of 100 and a maximum of 10
- **THEN** the response has status 400 with a TMF-shaped error body naming the offending characteristic, and no specification is created

### Requirement: Product specifications link to service specifications

A product specification version MUST be linkable to one or more service specifications, each link carrying a TMF633 reference (a non-empty id or href) and a role of `CFS` or `RFS`. Stored links MUST be readable on the product specification. A link without a non-empty reference, or with a role other than `CFS` or `RFS`, MUST be rejected with status 400 and a TMF-shaped error body, storing nothing.

#### Scenario: Linking to a service specification

- **WHEN** a catalog manager links product specification `ps-1` to service specification `ss-1` with role `CFS`
- **THEN** the response has status 200, and reading `ps-1` returns the link with reference `ss-1` and role `CFS`

#### Scenario: Linking without a reference fails

- **WHEN** a catalog manager links product specification `ps-1` to a service specification reference with an empty id
- **THEN** the response has status 400 with a TMF-shaped error body, and no link is stored

#### Scenario: Linking with an unknown role fails

- **WHEN** a catalog manager links product specification `ps-1` to service specification `ss-1` with role `XFS`
- **THEN** the response has status 400 with a TMF-shaped error body, and no link is stored

### Requirement: Catalog mutations require the catalog-manager role

Creating, updating, transitioning, linking and deleting product specifications MUST require a caller holding the catalog-manager role. Any other authenticated caller MUST be rejected with status 403 and a TMF-shaped error body, and nothing MUST be changed. A request with a missing or invalid access token MUST be rejected with status 401 and a TMF-shaped error body. Reading the catalog requires a valid access token.

#### Scenario: A caller without the role is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller submits a valid product specification creation request
- **THEN** the response has status 403 with a TMF-shaped error body, and no specification is created

#### Scenario: A caller without a token is unauthorized

- **WHEN** an unauthenticated client submits a product specification creation request
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no specification is created

#### Scenario: A catalog manager is authorized

- **GIVEN** an authenticated caller holding the catalog-manager role
- **WHEN** the caller submits a valid product specification creation request
- **THEN** the response has status 201 and the specification is created

### Requirement: Duplicate creation requests return the original result

Product specification creation MUST accept an `Idempotency-Key` header. Re-submitting a creation request with the same key MUST return the original result — the same status and the same resource id — and MUST NOT create a second specification.

#### Scenario: Re-submission with the same key returns the original result

- **GIVEN** a creation request with `Idempotency-Key` `key-1` returned status 201 for specification id `ps-1`
- **WHEN** the same creation request is submitted again with `Idempotency-Key` `key-1`
- **THEN** the response carries the original result with specification id `ps-1`, and the collection contains exactly one specification for that request

#### Scenario: Different keys create separate specifications

- **WHEN** two creation requests with different `Idempotency-Key` values and identical payloads are submitted
- **THEN** two distinct specifications exist, each with its own id