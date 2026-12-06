# service-catalog Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the service catalog: the system of record for customer-facing and resource-facing service specifications (TMF633) and for the decomposition rules that map sold products to those services. A service designer defines service specifications, attaches fulfillment patterns to them, and authors decomposition rules keyed on product specification and characteristics. Decomposition rules are the bridge the ordering chain relies on: when a product order arrives, the rules turn its items into service order items. All resources follow TMF630 conventions and lifecycle changes are published as events.

## Requirements

### Requirement: Service specification management follows TMF633 and TMF630 conventions

The catalog SHALL expose service specifications as TMF633 resources (create, read, update, delete, collection), distinguishing CFS from RFS. Resources MUST carry `id`, `href`, `@type`; collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count`, `fields=` and filters on `lifecycleStatus`, `name` and role; updates MUST accept `application/merge-patch+json`. Unknown ids return a TMF-shaped 404, invalid payloads a 400.

#### Scenario: Create a customer-facing service specification

- **WHEN** a service designer submits a valid service specification named `Managed SD-WAN Site` with service role `CFS` and lifecycle state `draft`
- **THEN** the response has status 201 with a `Location` header, and the body carries non-empty `id`, `href`, `@type`, service role `CFS`, version number 1 and `lifecycleStatus` `draft`

#### Scenario: Collection retrieval reports totals

- **GIVEN** more service specifications exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Collection is filterable by role and state

- **GIVEN** specifications exist as CFS `draft`, CFS `active` and RFS `active`
- **WHEN** a client requests the collection filtered by `lifecycleStatus=active` and service role `RFS`
- **THEN** only the RFS `active` specification is returned

#### Scenario: Fields selection

- **WHEN** a client reads a service specification with `fields=name,lifecycleStatus`
- **THEN** the body contains `id`, `href`, `name` and `lifecycleStatus` and omits all other attributes

#### Scenario: Partial update via merge-patch

- **GIVEN** a draft service specification with a name and a description
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` changing only the description
- **THEN** the response has status 200, the description is updated, and the name and all other fields are unchanged

#### Scenario: Unknown specification and invalid payload

- **WHEN** a client reads service specification id `ss-does-not-exist`, and separately a service designer submits a creation request with no name or with service role `XFS`
- **THEN** the read returns status 404 and the creation returns status 400, each with a TMF-shaped error body whose `code` and `reason` are non-empty, and nothing is created

### Requirement: Service specification lifecycle with enforced transitions

Each service specification version MUST move through draft → test → active → retired, and the only allowed transitions are draft → test, test → active and active → retired; any other transition MUST be rejected with status 409 and a TMF-shaped error. Only `active` service specifications MAY be referenced by decomposition rules. Fulfillment patterns MAY be authored against service specifications that are not retired.

#### Scenario: Valid lifecycle progression

- **GIVEN** a service specification version in state `draft`
- **WHEN** a service designer moves it to `test`, then to `active`
- **THEN** each transition returns status 200 and the specification reports the new state on read

#### Scenario: Invalid transition is rejected

- **GIVEN** a service specification in state `draft`
- **WHEN** a client requests a transition directly to `active`
- **THEN** the response has status 409 with a TMF-shaped error body, and the state is unchanged

#### Scenario: Retired specification cannot be reactivated

- **GIVEN** a service specification in state `retired`
- **WHEN** a client requests a transition to `active`
- **THEN** the response has status 409 and the state remains `retired`

#### Scenario: Decomposition rule referencing a non-active service specification is rejected

- **GIVEN** a service specification in state `draft`
- **WHEN** a decomposition rule is saved that references it
- **THEN** the rule is rejected with a TMF-shaped 400 error naming the specification and its state, and no rule is stored

### Requirement: Decomposition rules map product specifications to service specifications

The catalog SHALL store decomposition rules that, for a given product specification version and characteristic values, produce the CFS and RFS specifications needed to fulfill it. A rule MUST reference an existing product specification version in the product catalog and existing `active` service specifications; otherwise it MUST be rejected with a TMF-shaped 400 error naming the offending reference and storing nothing.

#### Scenario: Save a valid decomposition rule

- **GIVEN** product specification version `ps-1` exists in the product catalog and CFS `ss-cfs-1` and RFS `ss-rfs-1` are active
- **WHEN** a service designer saves a rule for `ps-1` targeting `ss-cfs-1` (role CFS) and `ss-rfs-1` (role RFS) with condition `bandwidthMbps` between 100 and 1000
- **THEN** the response has status 201, the rule is stored as version 1 in state `draft`, and it is retrievable by product specification version id `ps-1`

#### Scenario: Rule referencing a retired specification is rejected

- **GIVEN** service specification `ss-rfs-1` is in state `retired`
- **WHEN** a decomposition rule referencing it is saved
- **THEN** the response has status 400 with a TMF-shaped error body naming `ss-rfs-1` and state `retired`, and no rule is stored

#### Scenario: Rule referencing an unknown product specification version is rejected

- **WHEN** a decomposition rule is saved for product specification version `ps-does-not-exist`
- **THEN** the response has status 400 with a TMF-shaped error body naming `ps-does-not-exist`, and no rule is stored

#### Scenario: Rule condition referencing an undeclared characteristic is rejected

- **GIVEN** product specification version `ps-1` declares only characteristic `bandwidthMbps`
- **WHEN** a rule for `ps-1` carries a condition on characteristic `colour`
- **THEN** the response has status 400 naming `colour`, and no rule is stored

### Requirement: Decomposition rules are versioned and deterministically selected

Decomposition rules MUST be versioned and move through draft → active → retired. At most one rule version per product specification version MAY be `active`; activating another MUST retire the previously active one in the same change. Decomposition of an order item MUST use the single active rule version of the product specification version the order cites, and the same input MUST always yield the same result. An active rule version MUST NOT be edited in place.

#### Scenario: Same input decomposes identically

- **GIVEN** an active rule version for `ps-1` and a sample order item citing `ps-1` with `bandwidthMbps` 500
- **WHEN** the rule is evaluated twice against that item
- **THEN** both evaluations return the same ordered list of target service specifications and the same rule version number

#### Scenario: Activating a new version retires the previous one

- **GIVEN** rule version 1 for `ps-1` is `active`
- **WHEN** rule version 2 for `ps-1` is activated
- **THEN** version 2 reports `active`, version 1 reports `retired`, and exactly one active version exists

#### Scenario: Editing an active rule version is refused

- **GIVEN** an active rule version
- **WHEN** a client attempts to patch it
- **THEN** the response has status 409 with a TMF-shaped error stating that a new version must be created, and the version is unchanged

#### Scenario: Evaluation selects the matching condition

- **GIVEN** an active rule version for `ps-1` with condition `bandwidthMbps` between 100 and 1000
- **WHEN** it is evaluated for items with `bandwidthMbps` 500 and 2000
- **THEN** the first returns the rule's service targets and the second returns no match, reported as "no applicable rule"

### Requirement: Service specifications reference fulfillment patterns

An `active` service specification MAY reference one published fulfillment pattern version that defines how it is fulfilled. A reference to a pattern version that does not exist, is not `published`, or belongs to a different service specification MUST be rejected with a TMF-shaped 400 error and storing nothing. A service specification without a published pattern MUST report `fulfillable` as false so the ordering chain can flag it.

#### Scenario: Referencing an unpublished pattern is rejected

- **GIVEN** a fulfillment pattern version in state `draft`
- **WHEN** a service designer attaches it to a service specification
- **THEN** the response has status 400 with a TMF-shaped error body, and no reference is stored

#### Scenario: Attaching a published pattern makes the specification fulfillable

- **GIVEN** a published pattern version for service specification `ss-1`
- **WHEN** a service designer attaches it to `ss-1`
- **THEN** reading `ss-1` returns the pattern reference and `fulfillable` true

#### Scenario: Specification without a pattern is not fulfillable

- **GIVEN** an active service specification with no attached pattern
- **WHEN** a client reads it
- **THEN** `fulfillable` is false and no pattern reference is present

#### Scenario: Pattern of another service specification is rejected

- **GIVEN** a published pattern version belonging to `ss-2`
- **WHEN** it is attached to `ss-1`
- **THEN** the response has status 400 naming both specifications

### Requirement: Catalog changes are published as events

Every service specification transition MUST publish exactly one `galaxy.service-catalog.ServiceSpecificationStateChangeEvent` (subject: version id); every rule version activation or retirement exactly one `galaxy.service-catalog.DecompositionRuleStateChangeEvent` (subject: rule version id). Events carry a `correlationid` extension and no `orderid`, and MUST be committed in the same transaction as the change. A rejected change MUST publish nothing.

#### Scenario: Service specification activation publishes an event

- **GIVEN** a service specification version in state `test`
- **WHEN** a service designer activates it with correlation id `corr-1`
- **THEN** exactly one `ServiceSpecificationStateChangeEvent` is published with the version id as subject, payload state `active` and `correlationid` `corr-1`

#### Scenario: Rule activation publishes an event

- **WHEN** a decomposition rule version is activated
- **THEN** exactly one `DecompositionRuleStateChangeEvent` is published whose subject is the rule version id and whose payload identifies the product specification version, the new rule version number and state `active`

#### Scenario: Activation that retires a predecessor publishes both events

- **GIVEN** rule version 1 is active
- **WHEN** rule version 2 is activated
- **THEN** one event reports version 2 `active` and one reports version 1 `retired`

#### Scenario: Rejected transition publishes nothing

- **WHEN** an invalid transition is rejected with status 409
- **THEN** no state-change event is published for that resource

#### Scenario: A registered listener receives the event

- **GIVEN** a listener registered on the event hub for `ServiceSpecificationStateChangeEvent`
- **WHEN** a service specification moves from `draft` to `test`
- **THEN** the listener receives the event with the version id as subject and state `test` in the payload

### Requirement: Service specifications are versioned and immutable once active

Each service specification version MUST be a distinct resource with its own id, an integer version number and a family name; creating a new version MUST NOT alter earlier versions. An `active` version MUST NOT be edited in place (status 409, new draft version required). A specification referenced by an active decomposition rule MUST NOT be deleted or retired (status 409). Unreferenced `draft` or `test` specifications MAY be deleted.

#### Scenario: New version does not mutate the old one

- **GIVEN** `ss-1` version 1 is active
- **WHEN** a service designer creates version 2 of the same family
- **THEN** version 2 has its own id, version number 2 and state `draft`, and version 1 remains readable and unchanged

#### Scenario: Editing an active version is refused

- **GIVEN** an active service specification version
- **WHEN** a client sends a `PATCH` changing its characteristics
- **THEN** the response has status 409 with a TMF-shaped error stating a new draft version must be created, and the stored version is unchanged

#### Scenario: Retiring a specification used by an active rule is refused

- **GIVEN** `ss-rfs-1` is targeted by an active decomposition rule version
- **WHEN** a client requests its retirement
- **THEN** the response has status 409 naming the rule, and the state remains `active`

#### Scenario: Deleting an unreferenced draft succeeds

- **GIVEN** a draft service specification no rule or pattern references
- **WHEN** a delete is requested
- **THEN** the response has status 204 and a subsequent read returns 404

### Requirement: Service specifications declare typed characteristics

Each service specification version MUST declare characteristics with name, value type (`string`, `integer`, `decimal` or `boolean`), required flag and optional constraints (allowed values, numeric minimum and maximum). Decomposition rules MUST be able to map product characteristics to service characteristics by name. An unsupported value type or a minimum greater than the maximum MUST be rejected with a TMF-shaped 400 error naming the characteristic.

#### Scenario: Characteristic with constraints is stored

- **WHEN** a service designer creates a specification with a required integer characteristic `bandwidthMbps` with minimum 10 and maximum 1000
- **THEN** the response is 201 and a read returns the characteristic with type, required flag and both bounds

#### Scenario: Contradictory range is rejected

- **WHEN** a specification is created with a numeric characteristic whose minimum is 100 and maximum is 10
- **THEN** the response is 400 naming the characteristic and nothing is created

#### Scenario: Characteristic mapping to a service characteristic

- **GIVEN** a rule for product `ps-1` whose mapping sends product characteristic `bandwidthMbps` to service characteristic `bandwidthMbps` of `ss-cfs-1`
- **WHEN** the rule is evaluated for an item with `bandwidthMbps` 500
- **THEN** the result carries service characteristic `bandwidthMbps` with value 500 for `ss-cfs-1`

#### Scenario: Mapping to an undeclared service characteristic is rejected

- **WHEN** a rule maps to service characteristic `colour` that `ss-cfs-1` does not declare
- **THEN** the response is 400 naming `colour` and no rule is stored

### Requirement: Decomposition rules support per-site multiplicity

A decomposition rule target MUST declare whether the target service is produced once per order item or once per site of the order item. Evaluating a rule for an order item with N sites MUST return one result per site for per-site targets and exactly one for per-item targets.

#### Scenario: Per-site target expands per site

- **GIVEN** an active rule for `ps-1` with CFS target `ss-cfs-1` per site and RFS target `ss-rfs-1` per item
- **WHEN** it is evaluated for an order item with sites `site-A`, `site-B`, `site-C`
- **THEN** the result contains three `ss-cfs-1` results, one for each site, and one `ss-rfs-1` result

### Requirement: Service catalog resources link to the product catalog

A product specification version's CFS/RFS links in the product catalog MUST be consistent with the service catalog: a rule MUST target only service specifications of the roles the product specification version links to. A rule target whose role differs from the link role MUST be rejected with a TMF-shaped 400 error.

#### Scenario: Role mismatch is rejected

- **GIVEN** product specification `ps-1` links `ss-cfs-1` with role `CFS`
- **WHEN** a rule for `ps-1` targets `ss-cfs-1` as role `RFS`
- **THEN** the response is 400 naming the role mismatch, and no rule is stored

#### Scenario: Matching links are accepted

- **GIVEN** `ps-1` links `ss-cfs-1` as `CFS` and `ss-rfs-1` as `RFS`
- **WHEN** a rule for `ps-1` targets them with those roles
- **THEN** the rule is stored

### Requirement: Catalog mutations require the service-designer role

Creating, updating, transitioning, deleting and attaching patterns to service specifications and creating, updating and activating decomposition rules MUST require the service-designer role. An authenticated caller without it MUST be rejected with status 403, and a missing or invalid token with status 401, each with a TMF-shaped error and no change. Reads require a valid token.

#### Scenario: Caller without the role is forbidden

- **GIVEN** an authenticated caller holding only the catalog-manager role
- **WHEN** the caller submits a valid service specification creation request
- **THEN** the response is 403 with a TMF-shaped error and nothing is created

#### Scenario: Unauthenticated caller

- **WHEN** a request without a token creates a decomposition rule
- **THEN** the response is 401 with a TMF-shaped error and no rule is created

#### Scenario: Service designer is authorized

- **GIVEN** a caller holding the service-designer role
- **WHEN** the caller creates a service specification
- **THEN** the response is 201

#### Scenario: Any authenticated caller can read

- **GIVEN** a caller holding only the customer-project-manager role
- **WHEN** the caller reads the service specification collection
- **THEN** the response is 200

### Requirement: Duplicate creation requests return the original result

Creation of service specifications and decomposition rules MUST accept an `Idempotency-Key` header. Re-submitting with the same key MUST return the original status and resource id and MUST NOT create a second resource.

#### Scenario: Re-submission with the same key

- **GIVEN** a creation with `Idempotency-Key` `key-1` returned 201 for id `ss-1`
- **WHEN** the same request is re-submitted with `key-1`
- **THEN** the response carries the original result with id `ss-1` and exactly one specification exists

#### Scenario: Different keys create separate resources

- **WHEN** two creation requests with different keys and identical payloads are submitted
- **THEN** two distinct resources exist
