# Spec Delta: service-catalog

## ADDED Requirements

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