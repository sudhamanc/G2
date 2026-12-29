# product-catalog Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the product catalog: the system of record for what Galaxy sells. A catalog manager defines product specifications (TMF620) with their characteristics, versions them, and moves them through a lifecycle from draft to retired. Product specifications are the anchor of the whole ordering chain — orders arriving from CPQ are validated against the published catalog version they reference, and decomposition rules in the service catalog link product specifications to the services that fulfill them. All resources follow TMF630 conventions and lifecycle changes are published as events on the platform event hub.

## Requirements

### Requirement: Product specification management follows TMF620 and TMF630 conventions

The catalog SHALL expose product specifications as TMF620 v5 resources supporting create, read by id, update and collection retrieval, each resource carrying `id`, `href` and `@type`. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, `fields=` selection, and filtering by `lifecycleStatus` and `name`. Updates MUST accept `application/merge-patch+json`. Unknown ids MUST return a TMF-shaped 404; invalid payloads a TMF-shaped 400.

#### Scenario: Create and retrieve a product specification

- **WHEN** a catalog manager submits a valid product specification creation request with a name, an active archetype and a declaration for each of its applicable modifiers
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href` and `@type`, and a subsequent read by that id returns the same resource including its archetype and modifier declaration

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

### Requirement: Product specification versions carry effective dates

Every product specification version SHALL expose optional `validFrom` and `validTo` effective dates as ISO 8601 date-times; an absent bound means unbounded. Dates MUST be settable at creation and changeable only while the version is not `active`. A `validTo` at or before `validFrom` MUST be rejected with a TMF-shaped 400, storing nothing.

#### Scenario: Effective dates are set at creation and readable

- **WHEN** a catalog manager creates a product specification version in state `draft` with `validFrom` one week in the future and no `validTo`
- **THEN** the response has status 201, and reading the version returns `validFrom` equal to the submitted date-time and no `validTo`

#### Scenario: A contradictory effective window is rejected

- **WHEN** a catalog manager creates a specification version with `validFrom` 2027-03-01T00:00:00Z and `validTo` 2027-02-01T00:00:00Z
- **THEN** the response has status 400 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no version is created

#### Scenario: Effective dates cannot change once the version is active

- **GIVEN** a product specification version in state `active` with `validFrom` set
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` changing `validTo`
- **THEN** the response has status 409 with a TMF-shaped error body, and the stored effective dates are unchanged

#### Scenario: Effective dates are editable while the version is a draft

- **GIVEN** a product specification version in state `draft` with no `validTo`
- **WHEN** a client sends a merge-patch setting `validTo` to a date-time after `validFrom`
- **THEN** the response has status 200, the version reports the new `validTo` on read, and all other fields are unchanged

### Requirement: Effective dates gate activation and trigger expiry retirement

The transition to `active` MUST be refused with a TMF-shaped 409 naming the date while the current time is before `validFrom`; the state stays unchanged and no event is published. An `active` version past its `validTo` MUST be retired by scheduled maintenance, publishing exactly one `ProductSpecificationStateChangeEvent` reporting `retired`; other states are not touched. Retirement never alters content, so in-flight orders remain on the version they started with.

#### Scenario: Activation before validFrom is refused

- **GIVEN** a product specification version in state `test` with `validFrom` one week in the future
- **WHEN** a catalog manager requests the transition to `active`
- **THEN** the response has status 409 with a TMF-shaped error body naming the `validFrom` date, the state remains `test`, and no `ProductSpecificationStateChangeEvent` is published

#### Scenario: Activation after validFrom succeeds

- **GIVEN** a product specification version in state `test` with `validFrom` one hour in the past
- **WHEN** a catalog manager requests the transition to `active`
- **THEN** the response has status 200, the version reports state `active`, and exactly one `ProductSpecificationStateChangeEvent` with payload state `active` is published

#### Scenario: An expired active version is retired by maintenance

- **GIVEN** a product specification version in state `active` whose `validTo` passed one hour ago
- **WHEN** the scheduled maintenance sweep runs
- **THEN** the version reports state `retired` on read and exactly one `ProductSpecificationStateChangeEvent` with payload state `retired` and the version id as subject has been published

#### Scenario: Expiry maintenance ignores non-active versions

- **GIVEN** a version in state `test` whose `validTo` has passed and a version in state `retired`
- **WHEN** the scheduled maintenance sweep runs
- **THEN** both versions keep their current states and no event is published for either

#### Scenario: An in-flight order keeps the version content it started with

- **GIVEN** an order referencing product specification version `ps-1` version 2, and `ps-1` version 2 was later retired because its `validTo` passed
- **WHEN** a client reads `ps-1` version 2
- **THEN** the version is returned with state `retired` and its content — characteristics, links and effective dates — identical to what it had before retirement

### Requirement: Environments scope product catalog configuration

Every product specification version SHALL belong to an environment — `dev`, `test` or `prod` — assigned at creation, defaulting to `dev`, immutable afterwards, readable and filterable on the collection. Configuration MUST be authored directly only in `dev`: a creation or update naming another environment MUST be rejected with status 403. `test` and `prod` receive content exclusively through approved promotions.

#### Scenario: A created version defaults to dev

- **WHEN** a catalog manager creates a product specification without naming an environment
- **THEN** the response has status 201 and the version reports environment `dev` on read

#### Scenario: Direct authoring in prod is forbidden

- **GIVEN** an authenticated caller holding the catalog-manager role
- **WHEN** the caller submits a product specification creation request naming environment `prod`
- **THEN** the response has status 403 with a TMF-shaped error body stating that `test` and `prod` accept configuration only through promotion, and no version is created

#### Scenario: Direct edits of a promoted version are forbidden

- **GIVEN** a product specification version in environment `test`
- **WHEN** a catalog manager sends a merge-patch changing that version
- **THEN** the response has status 403, and the stored version is unchanged

#### Scenario: The collection is filterable by environment

- **GIVEN** versions exist in environments `dev` and `test`
- **WHEN** a client requests the product specification collection filtered by `environment=dev`
- **THEN** every returned item reports environment `dev` and no `test` item is returned

### Requirement: Promotion requests are created, validated and cancellable

The catalog SHALL expose promotion requests as TMF630-style resources (source version, target environment, reason, requester, state). Only next-environment moves are allowed (`dev` → `test`, `test` → `prod`); others are 400, unknown source 404. New requests start `pendingApproval`; creation requires the catalog-manager role and accepts `Idempotency-Key`. A same-family pending request blocks new ones with 409. The requester may cancel while pending → terminal `cancelled`.

#### Scenario: A promotion request is created and pending

- **GIVEN** a product specification version `ps-1` version 1 in environment `dev`
- **WHEN** a catalog manager creates a promotion request for it targeting `test` with reason "new bundle pricing"
- **THEN** the response has status 201 with a `Location` header, and the request reports state `pendingApproval`, the source version id, target environment `test` and the reason on read

#### Scenario: Skipping an environment is rejected

- **GIVEN** a product specification version in environment `dev`
- **WHEN** a promotion request targeting `prod` is created for it
- **THEN** the response has status 400 with a TMF-shaped error body naming the allowed environments, and no request is stored

#### Scenario: An unknown source version returns 404

- **WHEN** a promotion request is created for source version `ps-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body, and no request is stored

#### Scenario: Re-submission with the same idempotency key returns the original result

- **GIVEN** a promotion request creation with `Idempotency-Key` `key-1` returned status 201 for request id `pr-1`
- **WHEN** the same creation is submitted again with `Idempotency-Key` `key-1`
- **THEN** the response carries the original result with request id `pr-1`, and exactly one promotion request exists for that family

#### Scenario: A second pending request for the same family is refused

- **GIVEN** a `pendingApproval` promotion request for specification family `ps-1`
- **WHEN** another promotion request for `ps-1` is created
- **THEN** the response has status 409 with a TMF-shaped error body naming the open request, and no second request is stored

#### Scenario: The requester cancels a pending request

- **GIVEN** a promotion request in state `pendingApproval`
- **WHEN** the requesting catalog manager cancels it
- **THEN** the response has status 200, the request reports state `cancelled`, and a later approval attempt is rejected with status 409

#### Scenario: A caller without the role cannot raise a promotion

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller creates a promotion request
- **THEN** the response has status 403 with a TMF-shaped error body, and no request is stored

### Requirement: Promotion approval requires an independent approver

Approval or rejection of a `pendingApproval` request MUST be performed only by an authenticated caller holding the platform-admin role; any other caller gets 403, a missing or invalid token 401, with no state change. The requester MUST NOT approve or reject their own request: 409. Rejection MUST carry a reason and reach terminal `rejected`. Approval while the source's `validFrom` is in the future MUST be refused with 409 naming the date, leaving the request pending.

#### Scenario: A platform admin approves

- **GIVEN** a `pendingApproval` promotion request raised by a catalog manager
- **WHEN** an authenticated caller holding the platform-admin role approves it
- **THEN** the promotion proceeds as specified by the promotion-application requirement, and exactly one `PromotionStateChangeEvent` reporting the new state is published

#### Scenario: A caller without the approver role is forbidden

- **GIVEN** an authenticated caller holding only the catalog-manager role
- **WHEN** the caller attempts to approve a `pendingApproval` promotion request
- **THEN** the response has status 403 with a TMF-shaped error body, and the request remains `pendingApproval`

#### Scenario: Self-approval is refused

- **GIVEN** a `pendingApproval` promotion request raised by caller `user-a` holding the platform-admin role
- **WHEN** `user-a` attempts to approve their own request
- **THEN** the response has status 409 with a TMF-shaped error body, and the request remains `pendingApproval`

#### Scenario: An approver rejects with a reason

- **GIVEN** a `pendingApproval` promotion request
- **WHEN** a platform admin rejects it with reason "needs re-pricing"
- **THEN** the request reports state `rejected` with the reason stored, the request is terminal, and a later approval attempt is refused with status 409

#### Scenario: Approval is blocked while validFrom is in the future

- **GIVEN** a `pendingApproval` promotion request whose source version has `validFrom` one week in the future
- **WHEN** a platform admin attempts to approve it
- **THEN** the response has status 409 with a TMF-shaped error body naming the `validFrom` date, the request remains `pendingApproval`, and no `PromotionStateChangeEvent` is published

### Requirement: Only active source versions are promotable

A promotion request MUST be created only for a source version whose lifecycle state is `active`; creation for a `draft`, `test` or `retired` source MUST be refused with a TMF-shaped 409 `StateConflict` naming the source's state, storing no request. Approval MUST re-check that the source is still `active`; a source no longer `active` MUST cause the approval to be refused with 409 `StateConflict`, leaving the request `pendingApproval`, creating no version and publishing no event.

#### Scenario: Creation on a non-active source is refused

- **GIVEN** a product specification version in state `draft`
- **WHEN** a catalog manager creates a promotion request for it targeting `test`
- **THEN** the response has status 409 with a TMF-shaped error body whose reason is `StateConflict` naming the source's state, and no request is stored

#### Scenario: Approval re-checks that the source is still active

- **GIVEN** a `pendingApproval` promotion request whose source version was `active` at creation and was retired afterwards
- **WHEN** a platform admin attempts to approve it
- **THEN** the response has status 409 with a TMF-shaped error body whose reason is `StateConflict`, the request remains `pendingApproval`, the target environment contains no new version, and no `PromotionStateChangeEvent` is published

### Requirement: Promotion approval refuses an expired source

Approval of a `pendingApproval` promotion request MUST be refused with a TMF-shaped 409 whose reason is `SourceExpired` when the source version's `validTo` has already passed. The error MUST name the `validTo` date. The request MUST remain `pendingApproval`, no version MUST be created in the target environment, and no event MUST be published. A source without a `validTo` is unaffected by this rule.

#### Scenario: Approval of a source whose validTo has passed is refused

- **GIVEN** a `pendingApproval` promotion request whose source version has `validTo` one hour in the past
- **WHEN** a platform admin attempts to approve it
- **THEN** the response has status 409 with a TMF-shaped error body whose reason is `SourceExpired` naming the `validTo` date, the request remains `pendingApproval`, the target environment contains no new version, and no `PromotionStateChangeEvent` is published

### Requirement: Promotion state changes are published as events

Every promotion state change — creation, approval, rejection, cancellation and rollback — MUST publish exactly one `PromotionStateChangeEvent` on the platform event hub: type `galaxy.product-catalog.PromotionStateChangeEvent`, subject the promotion request id, `correlationid` extension, no `orderid`, committed in the same transaction as the state change. A rejected attempt MUST publish nothing.

#### Scenario: Approval publishes the promotion event

- **WHEN** a platform admin approves a `pendingApproval` promotion request
- **THEN** exactly one `PromotionStateChangeEvent` is published whose subject is the promotion request id and whose payload reports the new state

#### Scenario: A registered listener receives the promotion event

- **GIVEN** a listener registered on the platform event hub for `PromotionStateChangeEvent`
- **WHEN** a promotion request is cancelled by its requester
- **THEN** the listener receives the event with the promotion request id as subject and state `cancelled` in the payload

#### Scenario: A rejected approval attempt publishes nothing

- **GIVEN** a `pendingApproval` promotion request
- **WHEN** a caller without the platform-admin role attempts to approve it and is rejected with 403
- **THEN** no `PromotionStateChangeEvent` is published for that request

### Requirement: An approved promotion applies the configuration to the target environment

On approval, the source configuration MUST be copied into the target environment as a new version of the same family, continuing the version numbering there, and MUST immediately reach `active`. A predecessor retired in the same change is recorded as the rollback point; with none, rollback retires the promoted version. The request reaches terminal `promoted`. Application MUST be atomic: on failure the request stays pending, target unchanged.

#### Scenario: Approval promotes the configuration into test

- **GIVEN** product specification family `ps-1` with version 1 `active` in `dev` and no version in `test`
- **WHEN** a `pendingApproval` promotion request for `ps-1` version 1 targeting `test` is approved
- **THEN** environment `test` contains a `ps-1` version in state `active` whose characteristics and links equal version 1's, the promotion request reports state `promoted`, and a `PromotionStateChangeEvent` is published

#### Scenario: The previously active version in the target environment is retired

- **GIVEN** family `ps-1` has version 1 `active` in `dev` and version 2 `active` in `test`
- **WHEN** the promotion of `ps-1` version 1 from `dev` to `test` is approved
- **THEN** the new version is `active` in `test`, version 2 reports `retired`, and the promotion records version 2 as its rollback point

#### Scenario: A future validFrom blocks application

- **GIVEN** a `pendingApproval` promotion request whose source version has `validFrom` in the future
- **WHEN** the approval is attempted
- **THEN** the response has status 409, the target environment contains no new version, and the request remains `pendingApproval`

### Requirement: Product specification promotions can be rolled back

The catalog SHALL expose rollback on a `promoted` promotion request — only the target environment's most recent promotion of the family, only once; else 409. Requires the catalog-manager role (else 403/401) and a non-empty reason (else 400). On success the rollback point becomes `active` again and the promoted version is retired; with no rollback point the promoted version is retired, leaving no `active` version. The request reports `rolledBack`; an audit record is written.

#### Scenario: Rollback restores the previous version

- **GIVEN** family `ps-1` where an approved promotion retired version 2 in `test` and made the promoted version 3 `active`
- **WHEN** a catalog manager rolls the promotion back with reason "wrong characteristic default"
- **THEN** version 2 reports `active`, version 3 reports `retired`, the promotion request reports `rolledBack`, and a `PromotionStateChangeEvent` is published

#### Scenario: Rolling back a first promotion leaves no active version

- **GIVEN** a promotion of family `ps-1` into `test` that had no prior active version and recorded no rollback point
- **WHEN** the promotion is rolled back
- **THEN** the promoted version reports `retired` and the family has no `active` version in environment `test`

#### Scenario: An older promotion cannot be rolled back out of order

- **GIVEN** family `ps-1` with promotion P1 (v1 → `test`) and a newer promotion P2 (v2 → `test`), both `promoted`
- **WHEN** a rollback is requested for P1
- **THEN** the response has status 409 with a TMF-shaped error body stating that only the most recent promotion can be rolled back, and nothing changes

#### Scenario: A promotion cannot be rolled back twice

- **GIVEN** a promotion already in state `rolledBack`
- **WHEN** a rollback is requested again
- **THEN** the response has status 409 with a TMF-shaped error body, and the states are unchanged

#### Scenario: Rollback without a reason is rejected

- **GIVEN** a `promoted` promotion request that is the family's most recent
- **WHEN** a catalog manager rolls it back without a reason
- **THEN** the response has status 400 with a TMF-shaped error body, and the version states are unchanged

### Requirement: Product catalog configuration changes are audited

Every successful configuration change (creation, update, transition, deletion, promotion actions, rollback) MUST write one immutable audit record: actor, timestamp, action, target resource and version, environment, correlation id, and prior/new values for updates. Rejected or failed operations write nothing. The audit trail SHALL be a read-only TMF630-style collection with paging and filtering by target, actor, action; reading requires a valid token; update/delete attempts get 405.

#### Scenario: An update is audited with prior and new values

- **GIVEN** a draft product specification version with description "old"
- **WHEN** a catalog manager patches the description to "new" with correlation id `corr-9`
- **THEN** exactly one audit record exists for the version whose action is the update, whose actor is the catalog manager, whose environment is `dev`, whose `correlationid` is `corr-9`, and which records prior value "old" and new value "new" for the description

#### Scenario: A promotion approval is audited

- **WHEN** a platform admin approves a promotion request
- **THEN** exactly one audit record exists naming the approver as actor and the promotion request as target, in addition to the audit records of the configuration change the approval applied

#### Scenario: A rejected transition writes no audit record

- **GIVEN** a product specification version in state `draft`
- **WHEN** an invalid transition to `retired` is rejected with status 409
- **THEN** no audit record is written for that version

#### Scenario: The audit trail is filterable and paginated

- **GIVEN** audit records exist for several resources and actors
- **WHEN** a client requests the audit collection filtered by target resource id with `offset=0` and `limit=10`
- **THEN** at most 10 records for that resource are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Audit records cannot be modified

- **WHEN** a client sends a `PATCH` or `DELETE` against an audit record
- **THEN** the response has status 405, and the audit record is unchanged

#### Scenario: Unauthenticated audit reads are rejected

- **WHEN** an unauthenticated client requests the audit collection
- **THEN** the response has status 401 with a TMF-shaped error body

### Requirement: Catalog version references by order items follow the lifecycle state

A product specification version in state `active` MAY be referenced by any order item. A version in state `retired` MUST remain readable with its content unchanged and its `lifecycleStatus` exposed, and MAY be referenced only by lifecycle order items — items whose action is `modify` or `delete` against the installed base — never by new-sales items whose action is `add` or `noChange`. Versions in any other state MUST NOT be referenced by any order item.

#### Scenario: A retired version remains readable with its state exposed

- **GIVEN** a product specification version that has been retired
- **WHEN** a client reads that version
- **THEN** the response has status 200, the version returns its full stored content unchanged, and it reports `lifecycleStatus` `retired` so that order intake can decide whether a reference to it is a lifecycle action or a new sale

### Requirement: Reference data entries follow TMF630 conventions

The component SHALL expose operational reference data entries of the types `vendor`, `accessProvider` and `reasonCode` as TMF630-style resources supporting create, read by id, merge-patch update and collection retrieval. Collections MUST support `offset`/`limit` with `X-Total-Count` and `X-Result-Count` headers, `fields=` selection, and filtering by `type` and `status`. Unknown ids MUST return a TMF-shaped 404; invalid payloads a TMF-shaped 400.

#### Scenario: Create and retrieve a reference data entry

- **WHEN** an order operations user creates a reference data entry with type `vendor`, code `ACME-FIBER`, name `Acme Fiber Co` and status omitted
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href`, `@type`, the submitted `type` and `code`, and `status` `active`, and a subsequent read by that id returns the same entry

#### Scenario: Collection is filterable by type and status

- **GIVEN** entries exist with types `vendor` (active), `accessProvider` (active) and `reasonCode` (retired)
- **WHEN** a client requests the collection filtered by `type=vendor`
- **THEN** every returned item reports `type` `vendor` and no entry of another type is returned

#### Scenario: Unknown reference data id returns a TMF 404

- **WHEN** a client reads reference data entry id `rd-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Reference data entry shape and patchable fields

Every entry MUST carry `id`, `href`, `@type`, its `type`, a non-empty `code`, a non-empty `name`, a `status` of `active` or `retired`, and an optional `description` and typed key-value `attributes`. Patches MUST accept `application/merge-patch+json` and MUST allow changing `name`, `description` and `attributes` but never `type` or `code`.

#### Scenario: Attributes are stored and readable

- **WHEN** an entry is created with attributes `country` = `US` (string) and `tier` = `2` (integer)
- **THEN** reading the entry returns those attributes with their values and value shapes preserved

#### Scenario: Patching code or type is refused

- **GIVEN** an existing entry with type `vendor` and code `ACME-FIBER`
- **WHEN** a client sends a `PATCH` with content type `application/merge-patch+json` attempting to change `code` to `ACME2`
- **THEN** the response has status 400 with a TMF-shaped error body, and the stored code remains `ACME-FIBER`

### Requirement: Reference data types are fixed and validated

The set of reference data types in this component is exactly `vendor`, `accessProvider` and `reasonCode`. A create request with a `type` outside this set, or with no `type`, MUST be rejected with status 400 and a TMF-shaped error body naming the offending value, storing nothing. Adding a new type is a code change and is out of scope for operations maintenance; entries within the fixed types are pure data.

#### Scenario: Unknown type is rejected

- **WHEN** an order operations user submits a create request with type `carrierPigeon`
- **THEN** the response has status 400 with a TMF-shaped error body naming `carrierPigeon`, and no entry is created

#### Scenario: Missing type is rejected

- **WHEN** a create request carries a code and name but no `type`
- **THEN** the response has status 400 with a TMF-shaped error body, and no entry is created

### Requirement: Catch-all reference values are not permitted

An entry MUST NOT be stored whose `code` or `name` is a reserved catch-all placeholder: case-insensitively `Generic`, `Unknown`, `N/A`, `None`, `Other`, `Misc`, `TBD`, `Various`, `Multiple`, `All`, `Default`. A create matching a reserved token MUST be rejected with status 400 and a TMF-shaped error body naming the offending value, storing nothing; a patch turning `name` into a reserved token MUST be rejected the same way, leaving the entry unchanged.

#### Scenario: A generic code is rejected

- **WHEN** an order operations user submits a create request with type `reasonCode`, code `GENERIC` and name `Generic cancellation reason`
- **THEN** the response has status 400 with a TMF-shaped error body naming `GENERIC`, and no entry is created

#### Scenario: An unknown name is rejected

- **WHEN** a create request carries type `vendor`, code `ACME-FIBER` and name `Unknown`
- **THEN** the response has status 400 with a TMF-shaped error body naming `Unknown`, and no entry is created

#### Scenario: A patch introducing a catch-all name is refused

- **GIVEN** an existing entry with name `Acme Fiber Co`
- **WHEN** a client sends a merge-patch changing the name to `Misc`
- **THEN** the response has status 400 with a TMF-shaped error body, and the stored name remains `Acme Fiber Co`

### Requirement: Reference data codes are unique within a type

Within one type, no two entries MAY carry the same `code`, irrespective of status. A create whose `(type, code)` pair already exists MUST be rejected with status 409 and a TMF-shaped error body naming the existing entry, storing nothing. The same `code` under a different type MUST be accepted.

#### Scenario: Duplicate code within a type is a conflict

- **GIVEN** an active entry with type `reasonCode` and code `SITE_ACCESS_DENIED`
- **WHEN** a create request with type `reasonCode` and code `SITE_ACCESS_DENIED` is submitted
- **THEN** the response has status 409 with a TMF-shaped error body naming the existing entry, and no second entry is created

#### Scenario: The same code under another type is accepted

- **GIVEN** an entry with type `reasonCode` and code `SITE_ACCESS_DENIED`
- **WHEN** a create request with type `vendor` and code `SITE_ACCESS_DENIED` is submitted
- **THEN** the response has status 201 and both entries exist under their respective types

### Requirement: Reference data entries are retired, never deleted

Entries move from `active` to `retired`; retirement is the only deactivation and entries are never hard-deleted, so history stays readable. A retirement MUST return status 200 and the entry MUST subsequently report `status` `retired` while remaining readable. A reactivation (retired → active) MUST be rejected with status 409 and a TMF-shaped error body, leaving the state unchanged. The exposed `status` is what consumers rely on to enforce active-only references.

#### Scenario: Retirement succeeds and the entry stays readable

- **GIVEN** an active entry with type `accessProvider` and code `FIBRA-LINK`
- **WHEN** an order operations user retires it
- **THEN** the response has status 200, a subsequent read returns the entry with `status` `retired`, and the entry still appears in unfiltered collection retrieval

#### Scenario: Reactivating a retired entry is refused

- **GIVEN** a retired entry
- **WHEN** a client requests a transition back to `active`
- **THEN** the response has status 409 with a TMF-shaped error body, and the state remains `retired`

### Requirement: Reference data changes are published as events

Every successful create and every successful retirement MUST publish exactly one `ReferenceDataStateChangeEvent` on the platform event hub: CloudEvents 1.0 envelope, type `galaxy.product-catalog.ReferenceDataStateChangeEvent`, subject the entry id, `correlationid` extension, no `orderid`. The payload MUST identify the entry's `type`, `code` and new `status`; the outbox record MUST be written in the same transaction as the change. A rejected create or retirement MUST publish nothing.

#### Scenario: Creation publishes an event

- **WHEN** an entry with type `reasonCode` and code `PERMIT_PENDING` is created with correlation id `corr-1`
- **THEN** exactly one `ReferenceDataStateChangeEvent` is published whose subject is the entry id, whose payload reports type `reasonCode`, code `PERMIT_PENDING` and status `active`, and whose `correlationid` extension is `corr-1`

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

- **GIVEN** an authenticated caller holding only the customer-project-manager role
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

- **GIVEN** a creation with `Idempotency-Key` `key-1` created entry `rd-1` with type `vendor` and code `ACME-FIBER`
- **WHEN** a second creation with `Idempotency-Key` `key-2` and the same type and code is submitted
- **THEN** the response has status 409, and no second entry is created

### Requirement: New reference data values take effect immediately without a code release

A successfully created or retired entry MUST be visible to every reader — API consumers and the Galaxy Studio reference-data screen — immediately, with no deployment or restart, and MUST be usable as a reference value by any consumer reading the registry. The Studio screen MUST let an order operations user create entries with validation feedback, list them filtered by type and status, edit name/description/attributes, and retire entries, via the same role-gated operations the API exposes.

#### Scenario: Operations adds a reason code from the UI with no code release

- **GIVEN** an order operations user is signed in to Galaxy Studio with the order-operations role
- **WHEN** the user creates reason code `SITE_ACCESS_DENIED` with name `Site access denied at the customer premises` on the reference-data screen
- **THEN** the entry appears in the screen's list immediately and is returned by the reference data collection filtered by `type=reasonCode`, with no deployment performed at any point

#### Scenario: The UI surfaces the catch-all rejection

- **GIVEN** an order operations user is on the reference-data screen
- **WHEN** the user submits a new entry whose name is `Generic`
- **THEN** the screen shows the validation error reported by the service (TMF-shaped 400 naming the reserved value) and no entry is created

#### Scenario: A retired code is immediately excluded from the active view

- **GIVEN** an active entry with type `reasonCode`
- **WHEN** it is retired through the UI
- **THEN** the collection filtered by `status=active` no longer returns it, and the unfiltered collection still returns it with status `retired`

### Requirement: Product specifications declare an archetype and modifiers

A product specification version MUST declare an active archetype by code and a declaration for every modifier that archetype applies. A creation omitting the archetype or an applicable modifier, declaring a non-applicable or duplicate modifier, naming an unknown or retired archetype or modifier, giving a disallowed value or invalid quantity bounds MUST be rejected with a TMF-shaped 400 naming the offending item, storing nothing.

#### Scenario: A valid declaration is stored and readable

- **WHEN** a catalog manager creates a product specification version with name `Managed SD-WAN`, archetype `managed-hardware-service` and the eight declarations `siteBound` `yes`, `equipmentOwnership` `rental`, `delivery` `onNet`, `buildRequired` `no`, `billingModel` `flatRecurring`, `install` `self`, `highAvailability` `no`, and `quantitySeat` minimum 1 maximum 50
- **THEN** the response has status 201 and reading the version returns archetype `managed-hardware-service` and each modifier declaration with its value or bounds

#### Scenario: Missing archetype is rejected

- **WHEN** a catalog manager submits a creation request with a name, characteristics and a full modifier declaration but no archetype
- **THEN** the response has status 400 with a TMF-shaped error naming `archetype`, and no specification is created

#### Scenario: Missing applicable modifier is rejected

- **GIVEN** archetype `managed-hardware-service` applies all eight modifier definitions
- **WHEN** a creation request declares seven of them and omits `install`
- **THEN** the response has status 400 with a TMF-shaped error naming `install`, and no specification is created

#### Scenario: Unknown archetype is rejected

- **WHEN** a catalog manager creates a specification naming archetype `smart-toaster`
- **THEN** the response has status 400 with a TMF-shaped error naming `smart-toaster`, and no specification is created

#### Scenario: Retired archetype is rejected

- **GIVEN** an archetype with status `retired`
- **WHEN** a catalog manager creates a specification naming that archetype's code
- **THEN** the response has status 400 with a TMF-shaped error naming the code and state `retired`, and no specification is created

#### Scenario: A modifier not applicable to the archetype is rejected

- **GIVEN** an archetype whose applicable modifiers do not include `equipmentOwnership`
- **WHEN** a creation for that archetype declares `equipmentOwnership` `rental`
- **THEN** the response has status 400 with a TMF-shaped error naming `equipmentOwnership` and the archetype, and no specification is created

#### Scenario: A disallowed modifier value is rejected

- **WHEN** a creation for `managed-hardware-service` declares `install` with value `sneaky`
- **THEN** the response has status 400 with a TMF-shaped error naming `install` and `sneaky`, and no specification is created

#### Scenario: An invalid quantity range is rejected

- **WHEN** a creation for `managed-hardware-service` declares all eight modifiers, with `quantitySeat` minimum 100 maximum 10, and separately with `quantitySeat` minimum 0 maximum 50
- **THEN** each request returns status 400 with a TMF-shaped error naming `quantitySeat`, and no specification is created

#### Scenario: Registry unavailability fails cleanly

- **GIVEN** the archetype and modifier registry cannot be reached
- **WHEN** a catalog manager submits an otherwise valid creation request
- **THEN** the response has status 503 with a TMF-shaped error naming the registry, and no specification is created

### Requirement: The numeric quantity modifier carries bounds

A numeric modifier declaration MUST give a `minimum` and a `maximum` integer cardinality within the modifier definition's own bounds, with the minimum not greater than the maximum. A declaration missing either bound, or giving a bound outside the definition's range, MUST be rejected with a TMF-shaped 400 naming the modifier. An enumerated modifier declaration MUST give exactly one `value` from the definition's allowed values.

#### Scenario: Bounds outside the modifier definition are rejected

- **GIVEN** modifier `quantitySeat` is defined with minimum 1 and maximum 10000
- **WHEN** a declaration gives `quantitySeat` minimum 1 maximum 10001
- **THEN** the response has status 400 with a TMF-shaped error naming `quantitySeat`, and no specification is created

#### Scenario: Missing quantity bound is rejected

- **WHEN** a declaration gives `quantitySeat` only a `minimum` of 1 and no `maximum`
- **THEN** the response has status 400 with a TMF-shaped error naming `quantitySeat`, and no specification is created

### Requirement: The declaration is editable while draft and immutable once active

A product specification's `archetype` and `modifiers` MUST be content fields: patchable with `application/merge-patch+json` only while `draft` or `test`, revalidated against the registry on every change, and immutable once `active` or `retired` (a change returns a TMF-shaped 409, leaving them unchanged). Reads and `fields=` selection MUST expose them, and the collection MUST be filterable by `archetype` code.

#### Scenario: Patch while draft is revalidated and stored

- **GIVEN** a draft specification for `managed-hardware-service` with `install` `self`
- **WHEN** a catalog manager patches `install` to `pro`
- **THEN** the response has status 200, and reading the version returns `install` `pro` with all other declarations unchanged

#### Scenario: Patch with an invalid declaration is rejected

- **GIVEN** a draft specification for `managed-hardware-service`
- **WHEN** a catalog manager patches `install` to `sneaky`
- **THEN** the response has status 400 with a TMF-shaped error naming `install` and `sneaky`, and the stored declaration is unchanged

#### Scenario: An active version's declaration cannot change

- **GIVEN** an active product specification version with an archetype and modifier declaration
- **WHEN** a client sends a merge-patch changing its modifiers
- **THEN** the response has status 409 with a TMF-shaped error, and the stored declaration is unchanged

#### Scenario: Patch fails closed when the registry is unavailable

- **GIVEN** a draft product specification version with a valid archetype and modifier declaration and the archetype and modifier registry cannot be reached
- **WHEN** a catalog manager patches the `install` declaration
- **THEN** the response has status 503 with a TMF-shaped error naming the registry, and the stored declaration is unchanged

#### Scenario: Collection is filterable by archetype

- **GIVEN** specifications exist for archetypes `managed-hardware-service` and `pure-service`
- **WHEN** a client requests the collection filtered by `archetype=pure-service`
- **THEN** every returned item reports archetype `pure-service` and no specification of another archetype is returned

#### Scenario: Fields selection exposes the declaration

- **WHEN** a client reads a product specification with `fields=name,archetype,modifiers`
- **THEN** the body contains `id`, `href`, `name`, `archetype` and `modifiers` and omits other attributes

### Requirement: Lifecycle transitions revalidate the archetype and modifier declaration

Moving a product specification version to `test` or `active` MUST revalidate its declaration against the current registry. A stale declaration — retired or unknown archetype or modifier, missing applicable modifier, or disallowed value or bounds — MUST be rejected with a TMF-shaped 409 naming it, state unchanged, no event. An unreachable registry MUST fail closed with a TMF-shaped 503 naming it, state unchanged, no event.

#### Scenario: Activation refuses a declaration whose archetype was retired

- **GIVEN** a `test` product specification version declaring an archetype that was active when the version was created, and that archetype was later retired while no active product specification referenced it
- **WHEN** a catalog manager requests the transition to `active`
- **THEN** the response has status 409 with a TMF-shaped error naming the retired archetype and its state, the version remains `test`, and no `ProductSpecificationStateChangeEvent` is published

#### Scenario: Activation refuses a declaration whose modifier value was removed

- **GIVEN** a `test` product specification version declaring a modifier value that its archetype no longer allows, because the value was removed from the modifier definition while no active product specification used it
- **WHEN** a catalog manager requests the transition to `active`
- **THEN** the response has status 409 with a TMF-shaped error naming the modifier and the disallowed value, the version remains `test`, and no `ProductSpecificationStateChangeEvent` is published

#### Scenario: A stale draft version cannot move to test

- **GIVEN** a `draft` product specification version declaring a modifier that its archetype no longer applies, because the archetype's applicable modifiers were edited while no active product specification referenced it
- **WHEN** a catalog manager requests the transition to `test`
- **THEN** the response has status 409 with a TMF-shaped error naming the modifier, the version remains `draft`, and no `ProductSpecificationStateChangeEvent` is published

#### Scenario: Activation succeeds once the declaration is fixed

- **GIVEN** a `test` product specification version whose declared modifier value is no longer allowed
- **WHEN** the catalog manager patches that modifier to an allowed value and then requests the transition to `active`
- **THEN** the patch returns status 200, the transition returns status 200, the version reports `active`, and exactly one `ProductSpecificationStateChangeEvent` is published

#### Scenario: Activation fails closed when the registry is unavailable

- **GIVEN** a `test` product specification version with a valid declaration and the archetype and modifier registry cannot be reached
- **WHEN** a catalog manager requests the transition to `active`
- **THEN** the response has status 503 with a TMF-shaped error naming the registry, the version remains `test`, and no `ProductSpecificationStateChangeEvent` is published

### Requirement: Promotions carry the archetype and modifier declaration

An approved promotion MUST copy the source version's archetype and modifier declaration verbatim into the new version in the target environment, and the promoted version MUST continue to report the same archetype and modifier values. Rolling a promotion back MUST leave the restored version's declaration unchanged.

#### Scenario: Approval copies the declaration into the target environment

- **GIVEN** an active `dev` specification version with archetype `managed-hardware-service` and eight modifier values
- **WHEN** a promotion of that version to `test` is approved
- **THEN** the resulting `active` version in `test` reports archetype `managed-hardware-service` and the same eight modifier values

#### Scenario: Rollback restores the predecessor's declaration

- **GIVEN** a promoted version in `test` and a retired predecessor version carrying its own archetype and modifier declaration
- **WHEN** the promotion is rolled back
- **THEN** the restored predecessor reports its original archetype and modifier declaration

### Requirement: Promotion rollback revalidates the restored declaration

Rolling back a promotion MUST revalidate the rollback point's declaration against the current registry before restoring it to `active`. A stale declaration — retired or unknown archetype or modifier, missing applicable modifier, or disallowed value or bounds — MUST be refused with a TMF-shaped 409 naming it, leaving the promotion `promoted` and versions unchanged, no event or audit record. An unreachable registry MUST fail closed with a TMF-shaped 503 naming it, unchanged, no event.

#### Scenario: Rollback refuses a stale rollback point

- **GIVEN** a `promoted` promotion whose `retired` rollback point declares `install` `self`, and `self` was later removed from the allowed values of `install` while no active product specification declaration used it
- **WHEN** a catalog manager rolls the promotion back with the reason `restore previous`
- **THEN** the response has status 409 with a TMF-shaped error naming `install` and `self`, the promotion remains `promoted`, the rollback point remains `retired`, the promoted version remains `active`, and no `PromotionStateChangeEvent` is published

#### Scenario: Rollback fails closed when the registry is unavailable

- **GIVEN** a `promoted` promotion whose rollback point declaration is valid and the archetype and modifier registry cannot be reached
- **WHEN** a catalog manager rolls the promotion back with the reason `restore previous`
- **THEN** the response has status 503 with a TMF-shaped error naming the registry, the promotion remains `promoted`, the rollback point remains `retired`, the promoted version remains `active`, and no `PromotionStateChangeEvent` is published

#### Scenario: Rollback succeeds when the rollback point declaration is valid

- **GIVEN** a `promoted` promotion whose rollback point declaration matches the current registry
- **WHEN** a catalog manager rolls the promotion back with the reason `wrong characteristic default`
- **THEN** the response has status 200, the rollback point reports `active`, the promoted version reports `retired`, the promotion reports `rolledBack`, and exactly one `PromotionStateChangeEvent` is published

### Requirement: Product specification declaration changes are audited

Every successful creation or update that sets or changes a product specification version's archetype or modifier declaration MUST be recorded by the configuration audit trail, with prior and new declaration values on updates; a rejected declaration MUST write no audit record.

#### Scenario: A modifier change is audited with prior and new values

- **GIVEN** a draft specification for `managed-hardware-service` with `install` `self`
- **WHEN** a catalog manager patches `install` to `pro` with correlation id `corr-9`
- **THEN** exactly one audit record exists for the version whose `correlationid` is `corr-9` and which records prior value `self` and new value `pro` for `install`

#### Scenario: A rejected declaration writes no audit record

- **WHEN** a creation is rejected for a disallowed modifier value
- **THEN** no audit record is written for that specification
