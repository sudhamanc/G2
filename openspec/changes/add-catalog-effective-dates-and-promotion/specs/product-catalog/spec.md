# Spec Delta: product-catalog

## ADDED Requirements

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