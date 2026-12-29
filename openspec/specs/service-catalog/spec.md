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

### Requirement: Service specification versions carry effective dates

Every service specification version SHALL expose optional `validFrom` and `validTo` effective dates as ISO 8601 date-times; an absent bound means unbounded. Dates MUST be settable at creation and changeable only while the version is not `active`. A `validTo` at or before `validFrom` MUST be rejected with a TMF-shaped 400, storing nothing. Decomposition rules carry no effective dates in this change; they inherit effective behavior through promotion.

#### Scenario: Effective dates are set at creation and readable

- **WHEN** a service designer creates a service specification version in state `draft` with `validFrom` one week in the future and no `validTo`
- **THEN** the response has status 201, and reading the version returns `validFrom` equal to the submitted date-time and no `validTo`

#### Scenario: A contradictory effective window is rejected

- **WHEN** a service designer creates a specification version with `validFrom` 2027-03-01T00:00:00Z and `validTo` 2027-02-01T00:00:00Z
- **THEN** the response has status 400 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no version is created

#### Scenario: Effective dates cannot change once the version is active

- **GIVEN** a service specification version in state `active` with `validFrom` set
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` changing `validTo`
- **THEN** the response has status 409 with a TMF-shaped error body, and the stored effective dates are unchanged

### Requirement: Effective dates gate activation and trigger expiry retirement

The transition to `active` MUST be refused with a TMF-shaped 409 naming the date while the current time is before `validFrom`; state unchanged, no event. An `active` version past its `validTo` MUST be retired by scheduled maintenance, publishing one `ServiceSpecificationStateChangeEvent` reporting `retired`; other states are not touched. A specification referenced by an active rule is not retired. Retirement never alters content, so in-flight decomposition is unaffected.

#### Scenario: Activation before validFrom is refused

- **GIVEN** a service specification version in state `test` with `validFrom` one week in the future
- **WHEN** a service designer requests the transition to `active`
- **THEN** the response has status 409 with a TMF-shaped error body naming the `validFrom` date, the state remains `test`, and no `ServiceSpecificationStateChangeEvent` is published

#### Scenario: Activation after validFrom succeeds

- **GIVEN** a service specification version in state `test` with `validFrom` one hour in the past
- **WHEN** a service designer requests the transition to `active`
- **THEN** the response has status 200, the version reports state `active`, and exactly one `ServiceSpecificationStateChangeEvent` with payload state `active` is published

#### Scenario: An expired active version is retired by maintenance

- **GIVEN** a service specification version in state `active`, not referenced by any active decomposition rule, whose `validTo` passed one hour ago
- **WHEN** the scheduled maintenance sweep runs
- **THEN** the version reports state `retired` on read and exactly one `ServiceSpecificationStateChangeEvent` with payload state `retired` has been published

#### Scenario: An expired specification used by an active rule is not retired

- **GIVEN** a service specification version in state `active` whose `validTo` has passed and which is targeted by an active decomposition rule version
- **WHEN** the scheduled maintenance sweep runs
- **THEN** the version remains `active` and no event is published for it

#### Scenario: Decomposition of an in-flight order is unaffected by expiry

- **GIVEN** an order being decomposed against service specification `ss-1`, whose version later expires and is retired
- **WHEN** the already-created service order items are read
- **THEN** they still reference the same `ss-1` version, and that version's content is unchanged

### Requirement: Environments scope service catalog configuration

Every service specification version and every decomposition rule version SHALL belong to an environment — `dev`, `test` or `prod` — assigned at creation, defaulting to `dev`, immutable afterwards, readable and filterable on the collections. Configuration MUST be authored directly only in `dev`: a creation or update naming another environment MUST be rejected with status 403. `test` and `prod` receive content exclusively through approved promotions.

#### Scenario: A created rule defaults to dev

- **WHEN** a service designer creates a decomposition rule without naming an environment
- **THEN** the response has status 201 and the rule version reports environment `dev` on read

#### Scenario: Direct authoring in test is forbidden

- **GIVEN** an authenticated caller holding the service-designer role
- **WHEN** the caller submits a service specification creation request naming environment `test`
- **THEN** the response has status 403 with a TMF-shaped error body stating that `test` and `prod` accept configuration only through promotion, and no version is created

#### Scenario: The collection is filterable by environment

- **GIVEN** service specification versions exist in environments `dev` and `prod`
- **WHEN** a client requests the collection filtered by `environment=prod`
- **THEN** every returned item reports environment `prod` and no `dev` item is returned

### Requirement: Promotion requests are created, validated and cancellable

The catalog SHALL expose promotion requests as TMF630-style resources (source spec or rule version, target environment, reason, requester, state). Only next-environment moves are allowed (`dev` → `test`, `test` → `prod`); others are 400, unknown source 404. New requests start `pendingApproval`; creation requires the service-designer role and accepts `Idempotency-Key`. A same-family pending request blocks new ones with 409. The requester may cancel while pending, reaching terminal `cancelled`.

#### Scenario: A promotion request is created and pending

- **GIVEN** service specification version `ss-1` version 1 in environment `dev`
- **WHEN** a service designer creates a promotion request for it targeting `test` with reason "SD-WAN pattern update"
- **THEN** the response has status 201 with a `Location` header, and the request reports state `pendingApproval`, the source version id, target environment `test` and the reason on read

#### Scenario: A decomposition rule can be promoted

- **GIVEN** an `active` decomposition rule version for product specification `ps-1` in environment `dev`
- **WHEN** a service designer creates a promotion request for that rule version targeting `test`
- **THEN** the response has status 201 and the request reports state `pendingApproval`

#### Scenario: Skipping an environment is rejected

- **GIVEN** a service specification version in environment `dev`
- **WHEN** a promotion request targeting `prod` is created for it
- **THEN** the response has status 400 with a TMF-shaped error body naming the allowed environments, and no request is stored

#### Scenario: Re-submission with the same idempotency key returns the original result

- **GIVEN** a promotion request creation with `Idempotency-Key` `key-1` returned status 201 for request id `pr-1`
- **WHEN** the same creation is submitted again with `Idempotency-Key` `key-1`
- **THEN** the response carries the original result with request id `pr-1`, and exactly one promotion request exists for that family

#### Scenario: The requester cancels a pending request

- **GIVEN** a promotion request in state `pendingApproval`
- **WHEN** the requesting service designer cancels it
- **THEN** the response has status 200, the request reports state `cancelled`, and a later approval attempt is rejected with status 409

#### Scenario: A caller without the role cannot raise a promotion

- **GIVEN** an authenticated caller holding only the catalog-manager role
- **WHEN** the caller creates a promotion request
- **THEN** the response has status 403 with a TMF-shaped error body, and no request is stored

### Requirement: Promotion approval requires an independent approver

Approval or rejection of a `pendingApproval` request MUST be performed only by an authenticated caller holding the platform-admin role; any other caller gets 403, a missing or invalid token 401, with no state change. The requester MUST NOT approve or reject their own request: 409. Rejection MUST carry a reason and reach terminal `rejected`. Approval while the source's `validFrom` is in the future MUST be refused with 409 naming the date, leaving the request pending.

#### Scenario: Self-approval is refused

- **GIVEN** a `pendingApproval` promotion request raised by caller `user-b` holding the platform-admin role
- **WHEN** `user-b` attempts to approve their own request
- **THEN** the response has status 409 with a TMF-shaped error body, and the request remains `pendingApproval`

#### Scenario: An approver rejects with a reason

- **GIVEN** a `pendingApproval` promotion request
- **WHEN** a platform admin rejects it with reason "pattern not dry-run yet"
- **THEN** the request reports state `rejected` with the reason stored, and a later approval attempt is refused with status 409

#### Scenario: Approval is blocked while validFrom is in the future

- **GIVEN** a `pendingApproval` promotion request whose source service specification version has `validFrom` one week in the future
- **WHEN** a platform admin attempts to approve it
- **THEN** the response has status 409 with a TMF-shaped error body naming the `validFrom` date, the request remains `pendingApproval`, and no `PromotionStateChangeEvent` is published

#### Scenario: A registered listener receives the promotion event

- **GIVEN** a listener registered on the platform event hub for `PromotionStateChangeEvent`
- **WHEN** a platform admin approves a promotion request
- **THEN** the listener receives the event with the promotion request id as subject and the new state in the payload

### Requirement: Only active source versions are promotable

A promotion request MUST be created only for a source version whose lifecycle state is `active`; creation for a `draft`, `test` or `retired` source MUST be refused with a TMF-shaped 409 `StateConflict` naming the source's state, storing no request. Approval MUST re-check that the source is still `active`; a source no longer `active` MUST cause the approval to be refused with 409 `StateConflict`, leaving the request `pendingApproval`, creating no version and publishing no event.

#### Scenario: Creation on a non-active source is refused

- **GIVEN** a service specification version in state `draft`
- **WHEN** a service designer creates a promotion request for it targeting `test`
- **THEN** the response has status 409 with a TMF-shaped error body whose reason is `StateConflict` naming the source's state, and no request is stored

#### Scenario: Approval re-checks that the source is still active

- **GIVEN** a `pendingApproval` promotion request whose source version was `active` at creation and was retired afterwards
- **WHEN** a platform admin attempts to approve it
- **THEN** the response has status 409 with a TMF-shaped error body whose reason is `StateConflict`, the request remains `pendingApproval`, the target environment contains no new version, and no `PromotionStateChangeEvent` is published

### Requirement: Promotion approval refuses an expired source

Approval of a `pendingApproval` promotion request MUST be refused with a TMF-shaped 409 `SourceExpired` naming the date when the source service specification version's `validTo` has already passed, leaving the request `pendingApproval`, creating no version and publishing no event. Decomposition rule versions carry no effective dates and are unaffected by this rule.

#### Scenario: Approval of a source whose validTo has passed is refused

- **GIVEN** a `pendingApproval` promotion request whose source service specification version has `validTo` one hour in the past
- **WHEN** a platform admin attempts to approve it
- **THEN** the response has status 409 with a TMF-shaped error body whose reason is `SourceExpired` naming the `validTo` date, the request remains `pendingApproval`, the target environment contains no new version, and no `PromotionStateChangeEvent` is published

### Requirement: Promotion state changes are published as events

Every promotion state change — creation, approval, rejection, cancellation, rollback — MUST publish exactly one `PromotionStateChangeEvent`: type `galaxy.service-catalog.PromotionStateChangeEvent`, subject the request id, `correlationid`, no `orderid`, in the same transaction as the state change. An approved promotion that retires a predecessor also publishes the corresponding `ServiceSpecificationStateChangeEvent` or `DecompositionRuleStateChangeEvent`. A rejected attempt publishes nothing.

#### Scenario: Approval publishes the promotion event

- **WHEN** a platform admin approves a `pendingApproval` promotion request
- **THEN** exactly one `PromotionStateChangeEvent` is published whose subject is the promotion request id and whose payload reports the new state

### Requirement: An approved promotion applies the configuration to the target environment

On approval, the source configuration MUST be copied into the target environment as a new version of the same family, continuing the version numbering there, and MUST immediately reach `active`. A predecessor retired in the same change is recorded as the rollback point; with none, rollback retires the promoted version. The request reaches terminal `promoted`. Application MUST be atomic: on failure the request stays pending, target unchanged.

#### Scenario: Approval promotes a service specification into test

- **GIVEN** service specification family `ss-1` with version 1 `active` in `dev` and no version in `test`
- **WHEN** a `pendingApproval` promotion request for `ss-1` version 1 targeting `test` is approved
- **THEN** environment `test` contains an `ss-1` version in state `active` whose characteristics and pattern reference equal version 1's, the promotion request reports state `promoted`, and a `PromotionStateChangeEvent` is published

#### Scenario: Promoting a rule retires the target environment's active rule

- **GIVEN** an `active` rule version R1 for product specification `ps-1` in `test` and a newer rule version R2 `active` in `dev`
- **WHEN** the promotion of R2 from `dev` to `test` is approved
- **THEN** R2 reports `active` in `test`, R1 reports `retired`, and the promotion records R1 as its rollback point

#### Scenario: A future validFrom blocks application

- **GIVEN** a `pendingApproval` promotion request whose source service specification version has `validFrom` in the future
- **WHEN** the approval is attempted
- **THEN** the response has status 409, the target environment contains no new version, and the request remains `pendingApproval`

### Requirement: Service catalog promotions can be rolled back

The catalog SHALL expose rollback on a `promoted` promotion request — only the family's most recent promotion in the target environment, only once; else 409. Requires the service-designer role (else 403, no token 401) and a non-empty reason (else 400). On success the rollback point becomes `active` again and the promoted version is retired; with no rollback point the promoted version is retired, leaving no `active` version. The request reports `rolledBack`; an audit record is written.

#### Scenario: Rollback restores the previous rule version

- **GIVEN** a promotion of rule version R2 into `test` that retired R1 as its rollback point
- **WHEN** a service designer rolls the promotion back with reason "wrong target service"
- **THEN** R1 reports `active`, R2 reports `retired`, the promotion request reports `rolledBack`, and a `PromotionStateChangeEvent` is published

#### Scenario: Rolling back a first promotion leaves no active version

- **GIVEN** a promotion of a service specification family into `test` that had no prior active version
- **WHEN** the promotion is rolled back
- **THEN** the promoted version reports `retired` and the family has no `active` version in environment `test`

#### Scenario: An older promotion cannot be rolled back out of order

- **GIVEN** family `ss-1` with promotion P1 and a newer promotion P2, both `promoted`
- **WHEN** a rollback is requested for P1
- **THEN** the response has status 409 with a TMF-shaped error body stating that only the most recent promotion can be rolled back, and nothing changes

#### Scenario: Rollback without a reason is rejected

- **GIVEN** a `promoted` promotion request that is the family's most recent
- **WHEN** a service designer rolls it back without a reason
- **THEN** the response has status 400 with a TMF-shaped error body, and the version states are unchanged

### Requirement: Service catalog configuration changes are audited

Every successful configuration change (creation, update, transition, deletion, pattern/rule changes, promotion actions, rollback) MUST write one immutable audit record: actor, timestamp, action, target resource and version, environment, correlation id, and prior/new values on updates. Rejected operations write nothing. The audit trail SHALL be a read-only, paginated TMF630-style collection filterable by target/actor/action; reading requires a valid token; mutations get 405.

#### Scenario: A rule activation is audited with prior and new values

- **GIVEN** rule version 1 for `ps-1` `active` in `dev`
- **WHEN** a service designer activates rule version 2 with correlation id `corr-4`
- **THEN** exactly one audit record exists for rule version 2 whose action is the activation, whose actor is the service designer, whose `correlationid` is `corr-4`, and which records the retirement of version 1 as part of the same change

#### Scenario: A rejected transition writes no audit record

- **GIVEN** a service specification version in state `draft`
- **WHEN** an invalid transition to `active` is rejected with status 409
- **THEN** no audit record is written for that version

#### Scenario: The audit trail is filterable and paginated

- **GIVEN** audit records exist for several resources and actors
- **WHEN** a client requests the audit collection filtered by actor with `offset=0` and `limit=10`
- **THEN** at most 10 records for that actor are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Audit records cannot be modified

- **WHEN** a client sends a `PATCH` or `DELETE` against an audit record
- **THEN** the response has status 405, and the audit record is unchanged

#### Scenario: Unauthenticated audit reads are rejected

- **WHEN** an unauthenticated client requests the audit collection
- **THEN** the response has status 401 with a TMF-shaped error body

### Requirement: Reference data entries follow TMF630 conventions

The component SHALL expose operational reference data entries of the types `milestoneCode` and `jeopardyCode` as TMF630-style resources supporting create, read by id, merge-patch update and collection retrieval. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, `fields=` selection, and filtering by `type` and `status`. Unknown ids MUST return a TMF-shaped 404; invalid payloads a TMF-shaped 400.

#### Scenario: Create and retrieve a jeopardy code

- **WHEN** an order operations user creates a reference data entry with type `jeopardyCode`, code `UNDERLAY_SLIP` and name `Underlay connectivity slipping past committed date`
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href`, `@type`, the submitted `type` and `code`, and `status` `active`, and a subsequent read by that id returns the same entry

#### Scenario: Collection is filterable by type and status

- **GIVEN** entries exist with types `milestoneCode` (active) and `jeopardyCode` (retired)
- **WHEN** a client requests the collection filtered by `type=jeopardyCode`
- **THEN** every returned item reports `type` `jeopardyCode` and no entry of another type is returned

#### Scenario: Unknown reference data id returns a TMF 404

- **WHEN** a client reads reference data entry id `rd-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Reference data entry shape and patchable fields

Every entry MUST carry `id`, `href`, `@type`, its `type`, a non-empty `code`, a non-empty `name`, a `status` of `active` or `retired`, and an optional `description` and typed key-value `attributes`. Patches MUST accept `application/merge-patch+json` and MUST allow changing `name`, `description` and `attributes` but never `type` or `code`.

#### Scenario: Attributes are stored and readable

- **WHEN** an entry is created with attributes `severity` = `high` (string) and `autoNotify` = `true` (boolean)
- **THEN** reading the entry returns those attributes with their values and value shapes preserved

#### Scenario: Patching code or type is refused

- **GIVEN** an existing entry with type `milestoneCode` and code `DESIGN_APPROVED`
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` attempting to change `code` to `DESIGN_OK`
- **THEN** the response has status 400 with a TMF-shaped error body, and the stored code remains `DESIGN_APPROVED`

### Requirement: Reference data types are fixed and validated

The set of reference data types in this component is exactly `milestoneCode` and `jeopardyCode`. A create request with a `type` outside this set, or with no `type`, MUST be rejected with status 400 and a TMF-shaped error body naming the offending value, storing nothing. Adding a new type is a code change and is out of scope for operations maintenance; entries within the fixed types are pure data.

#### Scenario: Unknown type is rejected

- **WHEN** an order operations user submits a create request with type `reasonCode`
- **THEN** the response has status 400 with a TMF-shaped error body naming `reasonCode`, and no entry is created

#### Scenario: Missing type is rejected

- **WHEN** a create request carries a code and name but no `type`
- **THEN** the response has status 400 with a TMF-shaped error body, and no entry is created

### Requirement: Catch-all reference values are not permitted

An entry MUST NOT be stored whose `code` or `name` is a reserved catch-all placeholder: case-insensitively `Generic`, `Unknown`, `N/A`, `None`, `Other`, `Misc`, `TBD`, `Various`, `Multiple`, `All`, `Default`. A create matching a reserved token MUST be rejected with status 400 and a TMF-shaped error body naming the offending value, storing nothing; a patch turning `name` into a reserved token MUST be rejected the same way, leaving the entry unchanged.

#### Scenario: A generic jeopardy code is rejected

- **WHEN** an order operations user submits a create request with type `jeopardyCode`, code `UNKNOWN` and name `Unknown delay`
- **THEN** the response has status 400 with a TMF-shaped error body naming `UNKNOWN`, and no entry is created

#### Scenario: A catch-all milestone name is rejected

- **WHEN** a create request carries type `milestoneCode`, code `M-42` and name `Other`
- **THEN** the response has status 400 with a TMF-shaped error body naming `Other`, and no entry is created

#### Scenario: A patch introducing a catch-all name is refused

- **GIVEN** an existing entry with name `Underlay Slip`
- **WHEN** a client sends a merge-patch changing the name to `Various`
- **THEN** the response has status 400 with a TMF-shaped error body, and the stored name remains `Underlay Slip`

### Requirement: Reference data codes are unique within a type

Within one type, no two entries MAY carry the same `code`, irrespective of status. A create whose `(type, code)` pair already exists MUST be rejected with status 409 and a TMF-shaped error body naming the existing entry, storing nothing. The same `code` under a different type MUST be accepted.

#### Scenario: Duplicate code within a type is a conflict

- **GIVEN** an active entry with type `milestoneCode` and code `CONSTRUCTION_START`
- **WHEN** a create request with type `milestoneCode` and code `CONSTRUCTION_START` is submitted
- **THEN** the response has status 409 with a TMF-shaped error body naming the existing entry, and no second entry is created

#### Scenario: The same code under another type is accepted

- **GIVEN** an entry with type `milestoneCode` and code `CONSTRUCTION_START`
- **WHEN** a create request with type `jeopardyCode` and code `CONSTRUCTION_START` is submitted
- **THEN** the response has status 201 and both entries exist under their respective types

### Requirement: Reference data entries are retired, never deleted

Entries move from `active` to `retired`; retirement is the only deactivation and entries are never hard-deleted, so history stays readable. A retirement MUST return status 200 and the entry MUST subsequently report `status` `retired` while remaining readable. A reactivation (retired → active) MUST be rejected with status 409 and a TMF-shaped error body, leaving the state unchanged. The exposed `status` is what consumers rely on to enforce active-only references.

#### Scenario: Retirement succeeds and the entry stays readable

- **GIVEN** an active entry with type `jeopardyCode` and code `UNDERLAY_SLIP`
- **WHEN** an order operations user retires it
- **THEN** the response has status 200, a subsequent read returns the entry with `status` `retired`, and the entry still appears in unfiltered collection retrieval

#### Scenario: Reactivating a retired entry is refused

- **GIVEN** a retired entry
- **WHEN** a client requests a transition back to `active`
- **THEN** the response has status 409 with a TMF-shaped error body, and the state remains `retired`

### Requirement: Reference data changes are published as events

Every successful create and every successful retirement MUST publish exactly one `ReferenceDataStateChangeEvent` on the platform event hub: CloudEvents 1.0 envelope, type `galaxy.service-catalog.ReferenceDataStateChangeEvent`, subject the entry id, `correlationid` extension, no `orderid`. The payload MUST identify the entry's `type`, `code` and new `status`; the outbox record MUST be written in the same transaction as the change. A rejected create or retirement MUST publish nothing.

#### Scenario: Creation publishes an event

- **WHEN** an entry with type `jeopardyCode` and code `PERMIT_DELAY` is created with correlation id `corr-1`
- **THEN** exactly one `ReferenceDataStateChangeEvent` is published whose subject is the entry id, whose payload reports type `jeopardyCode`, code `PERMIT_DELAY` and status `active`, and whose `correlationid` extension is `corr-1`

#### Scenario: Retirement publishes an event

- **GIVEN** an active entry
- **WHEN** it is retired with correlation id `corr-2`
- **THEN** exactly one `ReferenceDataStateChangeEvent` is published whose payload reports the entry's type, code and status `retired`

#### Scenario: A rejected create publishes no event

- **WHEN** a create is rejected because its code duplicates an existing entry
- **THEN** no `ReferenceDataStateChangeEvent` is published for that request

#### Scenario: A registered listener receives the event

- **GIVEN** a listener registered on the platform event hub for `ReferenceDataStateChangeEvent`
- **WHEN** an entry is created
- **THEN** the listener receives the event with the entry id as subject and the entry's type, code and status in the payload

### Requirement: Reference data mutations require the order-operations or admin role

Creating, updating and retiring reference data entries MUST require a caller holding the `order-operations` or `admin` role. Any other authenticated caller MUST be rejected with status 403 and a TMF-shaped error body, and nothing MUST be changed. A request with a missing or invalid access token MUST be rejected with status 401 and a TMF-shaped error body. Reading reference data requires a valid access token.

#### Scenario: A caller without the role is forbidden

- **GIVEN** an authenticated caller holding only the service-designer role
- **WHEN** the caller submits a valid reference data creation request
- **THEN** the response has status 403 with a TMF-shaped error body, and no entry is created

#### Scenario: An unauthenticated caller is unauthorized

- **WHEN** an unauthenticated client submits a reference data creation request
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no entry is created

#### Scenario: Order operations is authorized

- **GIVEN** an authenticated caller holding the order-operations role
- **WHEN** the caller submits a valid reference data creation request
- **THEN** the response has status 201 and the entry is created

#### Scenario: Any authenticated caller can read

- **GIVEN** a caller holding only the customer-project-manager role
- **WHEN** the caller reads the reference data collection
- **THEN** the response has status 200

### Requirement: Reference data creation is idempotent

Reference data creation MUST accept an `Idempotency-Key` header. Re-submitting a creation request with the same key MUST return the original result — the same status and the same resource id — and MUST NOT create a second entry.

#### Scenario: Re-submission with the same key returns the original result

- **GIVEN** a creation request with `Idempotency-Key` `key-1` returned status 201 for entry id `rd-1`
- **WHEN** the same creation request is submitted again with `Idempotency-Key` `key-1`
- **THEN** the response carries the original result with entry id `rd-1`, and exactly one entry exists for that request

#### Scenario: Different keys with conflicting codes conflict

- **GIVEN** a creation with `Idempotency-Key` `key-1` created entry `rd-1` with type `milestoneCode` and code `DESIGN_APPROVED`
- **WHEN** a second creation with `Idempotency-Key` `key-2` and the same type and code is submitted
- **THEN** the response has status 409, and no second entry is created

### Requirement: New reference data values take effect immediately without a code release

A successfully created or retired entry MUST be visible to every reader — API consumers and the Galaxy Studio reference-data screen — immediately, with no deployment or restart, and MUST be usable as a reference value by any consumer reading the registry. The Studio screen MUST let an order operations user create entries with validation feedback, list them filtered by type and status, edit name/description/attributes, and retire entries, via the same role-gated operations the API exposes.

#### Scenario: Operations adds a jeopardy code from the UI with no code release

- **GIVEN** an order operations user is signed in to Galaxy Studio with the order-operations role
- **WHEN** the user creates jeopardy code `UNDERLAY_SLIP` with name `Underlay connectivity slipping past committed date` on the reference-data screen
- **THEN** the entry appears in the screen's list immediately and is returned by the reference data collection filtered by `type=jeopardyCode`, with no deployment performed at any point

#### Scenario: The UI surfaces the catch-all rejection

- **GIVEN** an order operations user is on the reference-data screen
- **WHEN** the user submits a new entry whose code is `Generic`
- **THEN** the screen shows the validation error reported by the service (TMF-shaped 400 naming the reserved value) and no entry is created

#### Scenario: A retired code is immediately excluded from the active view

- **GIVEN** an active entry with type `milestoneCode`
- **WHEN** it is retired through the UI
- **THEN** the collection filtered by `status=active` no longer returns it, and the unfiltered collection still returns it with status `retired`

### Requirement: Archetype registry resources follow TMF630 conventions

The service catalog SHALL expose archetype definitions as TMF630-style resources supporting create, read by id, merge-patch update and collection retrieval. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, `fields=` selection and filtering by `status`. Unknown ids MUST return a TMF-shaped 404, invalid payloads a TMF-shaped 400, and no DELETE operation MAY exist.

#### Scenario: Create and retrieve an archetype

- **GIVEN** a published pattern version whose single PONR-flagged milestone step is named `Delivery confirmed`
- **WHEN** a service designer creates an archetype with code `ship-and-bill`, name `Ship & Bill`, that pattern as base `pattern`, `ponrMilestone` `Delivery confirmed`, `applicableModifiers` `["billingModel"]` and no variants
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href`, `@type` `Archetype`, code `ship-and-bill` and `status` `active`, and a subsequent read by that id returns the same definition

#### Scenario: Collection is filterable by status and paged

- **GIVEN** active and retired archetypes exist
- **WHEN** a client requests the collection with `status=retired`, `offset=0` and `limit=2`
- **THEN** every returned item reports `status` `retired`, at most two items are returned, and `X-Total-Count` and `X-Result-Count` are consistent with the query

#### Scenario: Unknown archetype id returns a TMF 404

- **WHEN** a client reads archetype id `ar-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

#### Scenario: An invalid archetype payload is rejected

- **WHEN** a service designer submits an archetype creation request with no `code`
- **THEN** the response has status 400 with a TMF-shaped error naming `code`, and no archetype is created

#### Scenario: Merge-patch edits the description

- **GIVEN** an existing archetype with a name and a description
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` changing only the description
- **THEN** the response has status 200, the description is updated, and the name and every other field are unchanged

### Requirement: Archetype definition shape and immutable identity

Every archetype MUST carry a unique non-empty `code` (immutable after creation), a non-empty `name`, optional `description`, a `status` of `active` or `retired`, a required `pattern` reference, a required `ponrMilestone`, non-empty `applicableModifiers` codes and optional `patternVariants`. A duplicate `code` MUST return a TMF-shaped 409 naming the existing archetype; a patch changing `code` MUST return a TMF-shaped 400, leaving it unchanged.

#### Scenario: A duplicate code is a conflict

- **GIVEN** an archetype with code `pure-service`
- **WHEN** a service designer creates another archetype with code `pure-service`
- **THEN** the response has status 409 with a TMF-shaped error naming the existing archetype, and no second archetype is created

#### Scenario: Patching the code is refused

- **GIVEN** an archetype with code `pure-service`
- **WHEN** a client sends a merge-patch setting `code` to `pure`
- **THEN** the response has status 400 with a TMF-shaped error, and the stored code remains `pure-service`

#### Scenario: A missing applicable modifier list is rejected

- **WHEN** a service designer creates an archetype without `applicableModifiers`
- **THEN** the response has status 400 with a TMF-shaped error naming `applicableModifiers`, and no archetype is created

### Requirement: Archetype applicable modifiers are active modifier definitions

A code listed in an archetype's `applicableModifiers` MUST reference an active modifier definition: an unknown code, or one whose modifier definition is `retired`, MUST be rejected with a TMF-shaped 400 naming the code, storing nothing. The same rule applies when an edit adds a code to `applicableModifiers`.

#### Scenario: An unknown applicable modifier code is rejected

- **WHEN** a service designer creates an archetype with `applicableModifiers` `["billingModel", "magic"]`
- **THEN** the response has status 400 with a TMF-shaped error naming `magic`, and no archetype is created

#### Scenario: A retired applicable modifier code is rejected

- **GIVEN** a modifier definition with code `surgeProtection` is `retired` and an active archetype that no active product specification references
- **WHEN** a service designer patches that archetype to add `surgeProtection` to its `applicableModifiers`
- **THEN** the response has status 400 with a TMF-shaped error naming `surgeProtection` and state `retired`, and the archetype is unchanged

### Requirement: Modifier definition resources follow TMF630 conventions

The service catalog SHALL expose modifier definitions as TMF630-style resources supporting create, read by id, merge-patch update and collection retrieval, with `offset`/`limit` and `X-Total-Count`/`X-Result-Count` headers, `fields=` selection and `status` filtering, each carrying `id`, `href` and `@type` `Modifier`. Unknown ids MUST return a TMF-shaped 404, invalid payloads a TMF-shaped 400, and no DELETE operation MAY exist.

#### Scenario: Create and retrieve a modifier definition

- **WHEN** a service designer creates a modifier definition with code `warrantyCoverage`, name `Warranty coverage`, effect `Adds warranty coverage`, `valueType` `enumerated` and `allowedValues` `["none", "standard", "extended"]`
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href`, `@type` `Modifier`, the submitted code and `status` `active`, and a read by that id returns the same definition

#### Scenario: Unknown modifier id returns a TMF 404

- **WHEN** a client reads modifier definition id `md-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Modifier definition shape and immutable identity

Every modifier definition MUST carry a unique non-empty `code` (immutable after creation), a non-empty `name`, optional `description`, a non-empty `effect`, a `valueType` of `enumerated` or `integer` (immutable after creation), and a `status` of `active` or `retired`. A duplicate `code` MUST return a TMF-shaped 409 naming the existing definition; a patch changing `code` or `valueType` MUST return a TMF-shaped 400, leaving them unchanged.

#### Scenario: An enumerated modifier is stored and readable

- **WHEN** a service designer creates a modifier with code `supportTier`, `valueType` `enumerated` and `allowedValues` `["standard", "premium", "platinum"]`
- **THEN** the response has status 201 and reading the definition returns `valueType` `enumerated` and those three allowed values

#### Scenario: An integer modifier is stored and readable

- **WHEN** a service designer creates a modifier with code `seatCount`, `valueType` `integer`, `minimum` 1 and `maximum` 500
- **THEN** the response has status 201 and reading the definition returns `valueType` `integer`, minimum 1 and maximum 500

#### Scenario: A duplicate modifier code is a conflict

- **GIVEN** a modifier definition with code `install`
- **WHEN** another modifier definition with code `install` is created
- **THEN** the response has status 409 with a TMF-shaped error naming the existing definition, and no second definition is created

#### Scenario: Patching code or value type is refused

- **GIVEN** a modifier definition with code `install` and `valueType` `enumerated`
- **WHEN** a client sends a merge-patch changing `valueType` to `integer`
- **THEN** the response has status 400 with a TMF-shaped error, and the value type remains `enumerated`

#### Scenario: Editing a modifier's name and effect is allowed

- **GIVEN** an active modifier definition
- **WHEN** a client sends a merge-patch changing its `name` and `effect`
- **THEN** the response has status 200 and reading the definition returns the new name and effect with `code` and `valueType` unchanged

### Requirement: Modifier value domains are validated

A modifier definition's value domain MUST be valid: an `enumerated` modifier MUST declare a non-empty list of unique `allowedValues`, and an `integer` modifier MUST declare a `minimum` and `maximum` with minimum not above maximum. An invalid domain on creation or edit MUST be rejected with a TMF-shaped 400 naming the offending domain, storing nothing.

#### Scenario: An empty or duplicate allowed-value list is rejected

- **WHEN** a create declares `valueType` `enumerated` with an empty `allowedValues` list, and separately with `["self", "self"]`
- **THEN** each request returns status 400 with a TMF-shaped error naming `allowedValues`, and no modifier is created

#### Scenario: An integer domain with minimum above maximum is rejected

- **WHEN** a create declares `valueType` `integer` with `minimum` 10 and `maximum` 5
- **THEN** the response has status 400 with a TMF-shaped error naming the domain, and no modifier is created

### Requirement: Archetype and modifier definitions are retired, never deleted

Archetype and modifier definitions move only from `active` to `retired`; they are never deleted and a retired definition MUST NOT be reactivated (409). Retirement MUST return 200 reporting `retired` and keep the definition readable. Retiring an archetype referenced by an active product specification, or a modifier referenced by an active archetype, MUST be rejected with a TMF-shaped 409 naming the referrer, status unchanged.

#### Scenario: Retirement succeeds and the definition stays readable

- **GIVEN** an active modifier definition
- **WHEN** a service designer retires it
- **THEN** the response has status 200, a subsequent read reports `status` `retired`, and the unfiltered collection still returns it

#### Scenario: Reactivating a retired definition is refused

- **GIVEN** a retired archetype definition
- **WHEN** a client requests a transition back to `active`
- **THEN** the response has status 409 with a TMF-shaped error, and the status remains `retired`

#### Scenario: Retiring an archetype referenced by an active product specification is refused

- **GIVEN** an active archetype referenced by an active product specification version `ps-1`
- **WHEN** a service designer retires the archetype
- **THEN** the response has status 409 with a TMF-shaped error naming `ps-1`, and the archetype remains `active`

#### Scenario: Retiring a modifier referenced by an active archetype is refused

- **GIVEN** an active modifier listed in the `applicableModifiers` of an active archetype
- **WHEN** a service designer retires the modifier
- **THEN** the response has status 409 with a TMF-shaped error naming the archetype, and the modifier remains `active`

### Requirement: Registry edits that would invalidate active product specifications are refused

An edit to an archetype's `applicableModifiers`, `ponrMilestone`, `pattern` or `patternVariants`, or to a modifier's value domain, MUST be rejected with a TMF-shaped 409 naming an active product specification version whose declaration would become invalid, storing nothing. Edits that keep every active declaration valid MUST succeed and apply to later resolutions immediately.

#### Scenario: Removing an applicable modifier used by an active specification is refused

- **GIVEN** an active archetype that lists `billingModel` among its applicable modifiers and an active product specification version declaring that archetype with `billingModel` `flatRecurring`
- **WHEN** a service designer patches the archetype to remove `billingModel` from `applicableModifiers`
- **THEN** the response has status 409 with a TMF-shaped error naming the specification version, and the archetype is unchanged

#### Scenario: Removing an allowed value used by an active specification is refused

- **GIVEN** an active product specification version declaring `install` `pro` under `managed-hardware-service`
- **WHEN** a service designer edits modifier `install` so `pro` is no longer an allowed value
- **THEN** the response has status 409 with a TMF-shaped error naming the specification version, and the modifier domain is unchanged

#### Scenario: An edit that keeps declarations valid succeeds

- **GIVEN** active product specifications declaring `install` `self` and `install` `pro`
- **WHEN** a service designer removes the unused value `none` from the allowed values of modifier `install`
- **THEN** the response has status 200 and reading the modifier returns allowed values `self`, `pro`, `takeover`

### Requirement: Registry reference guards span all environments and fail closed

The retirement and edit guards MUST consider active product specification versions in every environment (`dev`, `test` and `prod`). Those guards, and the archetype resolution read, MUST fail closed when the product catalog cannot be reached: the operation MUST be rejected with a TMF-shaped 503 naming the unavailable product catalog, nothing MUST be changed and no event MUST be published.

#### Scenario: An active specification in another environment blocks retirement

- **GIVEN** an active archetype referenced by an active product specification version in environment `prod`
- **WHEN** a service designer retires the archetype
- **THEN** the response has status 409 with a TMF-shaped error naming the specification version, and the archetype remains `active`

#### Scenario: An active specification in another environment blocks an invalidating edit

- **GIVEN** an active product specification version in environment `prod` declaring `install` `pro` under `managed-hardware-service`
- **WHEN** a service designer removes `pro` from the allowed values of modifier `install`
- **THEN** the response has status 409 with a TMF-shaped error naming the specification version, and the modifier domain is unchanged

#### Scenario: Retirement fails closed when the product catalog is unavailable

- **GIVEN** the product catalog cannot be reached
- **WHEN** a service designer retires an active archetype
- **THEN** the response has status 503 with a TMF-shaped error naming the product catalog, the archetype remains `active`, and no `ArchetypeStateChangeEvent` is published

#### Scenario: An invalidating edit fails closed when the product catalog is unavailable

- **GIVEN** the product catalog cannot be reached
- **WHEN** a service designer changes the allowed values of an active modifier
- **THEN** the response has status 503 with a TMF-shaped error naming the product catalog, the modifier is unchanged, and no audit record is written

#### Scenario: Resolution fails closed when the product catalog is unavailable

- **GIVEN** the product catalog cannot be reached
- **WHEN** the resolution operation is called with a specification version id
- **THEN** the response has status 503 with a TMF-shaped error naming the product catalog, and no event is published

### Requirement: Registry changes are published as events

Every successful archetype create or retirement MUST publish exactly one `galaxy.service-catalog.ArchetypeStateChangeEvent`, and every successful modifier create or retirement one `galaxy.service-catalog.ModifierStateChangeEvent`, in the CloudEvents convention: subject the resource id, `correlationid` extension, no `orderid`, in the same transaction. The payload MUST name the code and new status; content edits and rejected changes MUST publish nothing.

#### Scenario: Archetype creation publishes an event

- **WHEN** a service designer creates an archetype with code `ship-and-bill` and correlation id `corr-1`
- **THEN** exactly one `ArchetypeStateChangeEvent` is published with the archetype id as subject, payload naming code `ship-and-bill` and status `active`, and `correlationid` `corr-1`

#### Scenario: Modifier retirement publishes an event

- **GIVEN** an active modifier definition with code `surgeProtection` that no active archetype lists
- **WHEN** a service designer retires it
- **THEN** exactly one `ModifierStateChangeEvent` is published whose subject is the modifier id and whose payload names code `surgeProtection` and status `retired`

#### Scenario: A content edit publishes nothing

- **GIVEN** an existing archetype definition
- **WHEN** a service designer patches its description
- **THEN** no `ArchetypeStateChangeEvent` is published

#### Scenario: A rejected create publishes nothing

- **WHEN** an archetype create is rejected because its code duplicates an existing archetype
- **THEN** no `ArchetypeStateChangeEvent` is published

#### Scenario: A registered listener receives the event

- **GIVEN** a listener registered on the platform event hub for `ArchetypeStateChangeEvent`
- **WHEN** an archetype is created
- **THEN** the listener receives the event with the archetype id as subject and its code and status in the payload

### Requirement: Archetype and modifier mutations require the service-designer role

Creating, updating and retiring archetype and modifier definitions MUST require the service-designer role. Any other authenticated caller MUST be rejected with status 403 and a TMF-shaped error, and a missing or invalid token with status 401, each with nothing changed. Reading archetypes, modifier definitions and resolution results requires a valid access token.

#### Scenario: A caller without the role is forbidden

- **GIVEN** an authenticated caller holding only the catalog-manager role
- **WHEN** the caller creates an archetype
- **THEN** the response has status 403 with a TMF-shaped error, and no archetype is created

#### Scenario: An unauthenticated caller is unauthorized

- **WHEN** an unauthenticated client creates a modifier definition
- **THEN** the response has status 401 with a TMF-shaped error whose `code` and `reason` are non-empty

#### Scenario: A service designer is authorized

- **GIVEN** an authenticated caller holding the service-designer role
- **WHEN** the caller creates a valid modifier definition
- **THEN** the response has status 201

#### Scenario: Any authenticated caller can read

- **GIVEN** a caller holding only the customer-project-manager role
- **WHEN** the caller reads the archetype collection
- **THEN** the response has status 200

### Requirement: Archetype and modifier creation are idempotent

Creating an archetype or modifier definition MUST accept an `Idempotency-Key` header. Re-submitting a creation with the same key MUST return the original status and resource id and MUST NOT create a second definition; a different key with the same code MUST return a TMF-shaped 409.

#### Scenario: Re-submission with the same key returns the original result

- **GIVEN** a creation request with `Idempotency-Key` `key-1` returned status 201 for archetype id `ar-1`
- **WHEN** the same creation request is submitted again with `key-1`
- **THEN** the response carries the original result with id `ar-1`, and exactly one archetype exists

#### Scenario: A different key with the same code conflicts

- **GIVEN** a creation with `Idempotency-Key` `key-1` created modifier `md-1` with code `powerRedundancy`
- **WHEN** a second creation with `Idempotency-Key` `key-2` and code `powerRedundancy` is submitted
- **THEN** the response has status 409 with a TMF-shaped error, and no second definition is created

### Requirement: Archetype and modifier configuration changes are audited

Every successful creation, content edit and retirement of an archetype or modifier definition MUST write one immutable audit record through the existing audit trail — actor, timestamp, action, target resource and code, correlation id, and prior and new values on edits. The audit collection MUST accept the new entity types as filters. Rejected operations MUST write nothing.

#### Scenario: An edit is audited with prior and new values

- **GIVEN** an archetype definition with name `Ship & Bill`
- **WHEN** a service designer patches its name to `Ship and Bill` with correlation id `corr-7`
- **THEN** exactly one audit record exists for that archetype whose actor is the service designer, whose `correlationid` is `corr-7`, and which records prior value `Ship & Bill` and new value `Ship and Bill`

#### Scenario: The audit trail filters by entity type

- **GIVEN** audit records exist for archetypes and for modifiers
- **WHEN** a client requests the audit collection filtered by entity type `archetype`
- **THEN** only archetype audit records are returned

#### Scenario: A rejected create writes no audit record

- **WHEN** a modifier create is rejected for an invalid value domain
- **THEN** no audit record is written for that request

### Requirement: Archetype resolution is a read-only query

The service catalog SHALL expose a read-only archetype resolution operation accepting a product specification version id and returning the archetype, modifier declaration, matched variant or none, resolved pattern version and effective soft-PONR milestone name and step id. It MUST not change configuration or publish events. An unknown version id MUST return 404; a retired archetype or stale declaration MUST return 409 naming the archetype or modifier.

#### Scenario: A valid specification resolves

- **GIVEN** a product specification version declaring archetype `managed-hardware-service` and modifiers matching its applicable modifiers
- **WHEN** a client submits that version id to the resolution operation
- **THEN** the response has status 200 and reports the archetype, the modifier declaration, the matched variant or none, the resolved pattern version and the effective PONR milestone name and step id

#### Scenario: An unknown specification version id returns 404

- **WHEN** the resolution operation is called with version id `ps-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body, and no event is published

#### Scenario: Resolving against a retired archetype is a conflict

- **GIVEN** a product specification version whose archetype has since been retired
- **WHEN** the version is resolved
- **THEN** the response has status 409 with a TMF-shaped error naming the retired archetype

#### Scenario: A stale draft declaration is reported as a conflict

- **GIVEN** a draft product specification version declaring `billingModel` for an active archetype that no active product specification references, and `billingModel` has been removed from that archetype's applicable modifiers
- **WHEN** the draft version is resolved
- **THEN** the response has status 409 with a TMF-shaped error naming `billingModel`, and no event is published
