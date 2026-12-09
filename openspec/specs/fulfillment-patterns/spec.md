# fulfillment-patterns Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of fulfillment patterns: versioned, data-defined workflow templates attached to service specifications that describe how a service is fulfilled. A service designer composes a pattern from steps — call system, wait for event, per-site fan-out, manual task, approval, timer, compensation — each carrying a retry policy, a timeout policy and a point-of-no-return flag, and arranges them in a dependency graph. Patterns are data, not code: a new product needs a new pattern, not a new deployment. Patterns are validated by a dry run before publication, and only published patterns may be referenced by service specifications and expanded into orchestration plans.

## Requirements

### Requirement: Patterns are data-defined workflow templates

A fulfillment pattern SHALL be storable, readable and updatable as data attached to a service specification, describing a dependency graph of steps. Each step MUST declare a unique id, its kind (call system, wait for event, per-site fan-out, manual task, approval, timer, compensation), its target and its dependencies. No code change or redeployment MAY be needed. An invalid pattern MUST be rejected with a TMF-shaped 400 error naming the step.

#### Scenario: Compose and store a pattern

- **WHEN** a service designer stores a pattern for service specification `ss-1` with steps `design` (call system `oso`, operation `createDesign`) → `activated` (wait for event `ServiceActivated`, depends on `design`) → `notify` (manual task, depends on `activated`)
- **THEN** the response is 201, the pattern is version 1 in state `draft`, and reading it returns the same steps, kinds, targets and dependencies

#### Scenario: Pattern references an unknown target

- **GIVEN** a pattern whose call step names system `nosuchsystem`, which is not registered
- **WHEN** the pattern is saved
- **THEN** the response is 400 with a TMF-shaped error naming `nosuchsystem` and the step, and the pattern is not stored

#### Scenario: Dependency on an unknown step is rejected

- **WHEN** a pattern is saved where step `notify` depends on step `ghost`
- **THEN** the response is 400 naming `notify` and `ghost`, and nothing is stored

#### Scenario: Cyclic dependencies are rejected

- **WHEN** a pattern is saved where step `a` depends on `b` and `b` depends on `a`
- **THEN** the response is 400 naming the cycle, and nothing is stored

#### Scenario: Duplicate step ids are rejected

- **WHEN** a pattern is saved with two steps both with id `design`
- **THEN** the response is 400 naming `design`, and nothing is stored

### Requirement: Steps carry retry, timeout and PONR policies

Every step MUST carry a retry policy (maximum attempts, initial interval, backoff coefficient, maximum interval, optional non-retryable error codes) and a timeout, and MUST declare whether it is a point-of-no-return (PONR). An optional jeopardy-after interval MUST be shorter than the timeout. A step without a retry policy or timeout MUST be rejected at save time.

#### Scenario: Step without retry policy fails validation

- **WHEN** a pattern is saved whose call step `design` declares no retry policy
- **THEN** the response is 400 with a TMF-shaped error naming `design` and the missing retry policy, and the pattern is not stored

#### Scenario: Step without timeout fails validation

- **WHEN** a pattern is saved whose wait step declares no timeout
- **THEN** the response is 400 naming the step and the missing timeout

#### Scenario: Jeopardy interval must be shorter than the timeout

- **WHEN** a step declares timeout `P10D` and jeopardy-after `P12D`
- **THEN** the response is 400 naming the step

#### Scenario: PONR flag is visible on the step

- **GIVEN** a stored pattern whose third step is flagged PONR
- **WHEN** the pattern is read back
- **THEN** the third step reports PONR true and the other steps report false

### Requirement: Pattern lifecycle with dry run before publication

Each pattern version MUST move through draft → test → published → retired; the only allowed transitions are draft → test, test → published and published → retired, and any other MUST be rejected with status 409 and a TMF-shaped error. A pattern version MAY be published only if a dry run succeeded against its exact current content; any edit after a dry run MUST invalidate it.

#### Scenario: Publish requires a successful dry run

- **GIVEN** a pattern version in state `test` that has never been dry-run
- **WHEN** publication is requested
- **THEN** the response is 409 with a TMF-shaped error stating a dry run is required first, and the state remains `test`

#### Scenario: Edit invalidates a prior dry run

- **GIVEN** a `test` version with a successful dry run
- **WHEN** a service designer edits a step and then requests publication
- **THEN** the response is 409 stating a new dry run is required

#### Scenario: Valid progression to published

- **GIVEN** a `draft` version
- **WHEN** it is moved to `test`, dry-run successfully, then published
- **THEN** each step returns status 200 and the version reports `published`

#### Scenario: Invalid transition is rejected

- **GIVEN** a `draft` version
- **WHEN** a transition directly to `published` is requested
- **THEN** the response is 409 with a TMF-shaped error and the state is unchanged

#### Scenario: Dry run returns a plan preview with no side effects

- **GIVEN** a valid `draft` pattern attached to service specification `ss-1`
- **WHEN** a dry run is executed with a sample order item for `ss-1`
- **THEN** the response contains the previewed plan items and dependencies, and no external system call, task or event was produced by the dry run

### Requirement: Patterns are versioned and immutable once referenced

Fulfillment pattern versions MUST each be a distinct resource. A `published` version MUST NOT be modified, and a published version referenced by a service specification MUST NOT be retired; changes require a new version. Orchestration plans already built from an older version MUST continue to use that version.

#### Scenario: Editing a referenced published version is rejected

- **GIVEN** pattern version 1 is `published` and attached to `ss-1`
- **WHEN** a client attempts to patch version 1
- **THEN** the response is 409 with a TMF-shaped error stating a new version is required, and version 1 is unchanged

#### Scenario: In-flight plans keep their pattern version

- **GIVEN** an orchestration plan built from pattern version 1
- **WHEN** pattern version 2 is published while the plan is running
- **THEN** version 1 remains readable by id with its original content, so the running plan continues to resolve and execute its items from version 1

#### Scenario: New version leaves the old one intact

- **GIVEN** version 1 is published
- **WHEN** a service designer creates version 2 from it and edits a step
- **THEN** version 2 is `draft` with its own id and version number 2, and version 1 is unchanged

#### Scenario: Retiring a referenced version is rejected

- **GIVEN** published version 1 is attached to `ss-1`
- **WHEN** retirement is requested
- **THEN** the response is 409 naming `ss-1`, and the state remains `published`

#### Scenario: Pattern version identity is stable for plan building

- **GIVEN** version 1 is published and version 2 is later published
- **WHEN** a client reads version 1 by id
- **THEN** it returns the original content, so a plan built from version 1 continues to resolve it

### Requirement: Only published patterns may be referenced

A service specification MAY reference only a `published` pattern version. Referencing a draft, test or retired version MUST be rejected with a TMF-shaped 400 error, and retiring a pattern version still referenced by an active service specification MUST be rejected.

#### Scenario: Referencing a draft pattern is rejected

- **GIVEN** a pattern in state `draft`
- **WHEN** a service designer attaches it to a service specification
- **THEN** the response is 400 with a TMF-shaped error, and no reference is stored

#### Scenario: Referencing a published pattern succeeds

- **GIVEN** a `published` pattern for `ss-1`
- **WHEN** it is attached to `ss-1`
- **THEN** the response is 200 and reading `ss-1` shows the reference

### Requirement: Pattern changes are published as events

Every pattern version lifecycle transition MUST publish exactly one `FulfillmentPatternStateChangeEvent` (type `galaxy.service-catalog.FulfillmentPatternStateChangeEvent`, subject the pattern version id) in the platform CloudEvents convention, with a `correlationid` extension and no `orderid`, committed in the same transaction as the change. The payload MUST identify the service specification, the version number and the new state. A rejected change and a dry run MUST publish nothing.

#### Scenario: Publication publishes an event

- **WHEN** a pattern version transitions to `published` with correlation id `corr-2`
- **THEN** exactly one `FulfillmentPatternStateChangeEvent` is published with the version id as subject, payload naming the service specification, version number and state `published`, and `correlationid` `corr-2`

#### Scenario: Rejected publication publishes nothing

- **WHEN** a publication is rejected for lack of a dry run
- **THEN** no event is published

#### Scenario: A dry run publishes nothing

- **WHEN** a dry run is executed
- **THEN** no event is published

### Requirement: Step kinds carry the fields their kind requires

Each step kind MUST be validated for its own required fields: call system (system, operation, completion mode sync, callback or poll), wait for event (event type), per-site fan-out (the steps it repeats per site), manual task (assignee role, task type), approval (approver role), timer (ISO-8601 duration). A step missing a field MUST be rejected with a TMF-shaped 400 error.

#### Scenario: Call step without an operation is rejected

- **WHEN** a pattern is saved whose call step names system `oso` but no operation
- **THEN** the response is 400 naming the step and field `operation`

#### Scenario: Timer step with an invalid duration is rejected

- **WHEN** a timer step declares duration `soon`
- **THEN** the response is 400 naming the step and the invalid duration

#### Scenario: Each step kind can be stored

- **WHEN** a valid pattern contains one step of each kind: call system, wait for event, per-site fan-out, manual task, approval, timer and compensation
- **THEN** the pattern is stored and reading it returns all seven steps with their kinds

#### Scenario: Approval without an approver role is rejected

- **WHEN** an approval step declares no approver role
- **THEN** the response is 400 naming the step and field `approverRole`

### Requirement: Compensation steps undo earlier steps

A compensation step MUST name the step it compensates, and that step MUST precede it in the dependency graph. A step MAY have at most one compensation. A step flagged PONR, and any step depending on a PONR step, MUST NOT have a compensation. On read, each compensable step MUST expose its compensation.

#### Scenario: Compensation for a call step is stored

- **WHEN** a pattern declares compensation `cancel-design` for call step `design`
- **THEN** the pattern is stored and `design` reports `cancel-design` as its compensation

#### Scenario: Compensation on a PONR step is rejected

- **WHEN** a pattern declares a compensation for a step flagged PONR
- **THEN** the response is 400 naming the step and stating that PONR steps cannot be compensated

#### Scenario: Compensation of an unknown step is rejected

- **WHEN** a compensation names step `ghost` that does not exist
- **THEN** the response is 400 naming `ghost`

### Requirement: Dry run previews the plan without side effects

A dry run MUST accept a sample order item (product specification version, characteristics, sites) and return a plan preview: one item per step, fan-out expanded once per site, with dependencies, PONR markers, timeout and jeopardy-after. It MUST NOT call any external system, create any task, or publish any event. An invalid sample MUST return a TMF-shaped 400 error and record no success.

#### Scenario: Dry run expands fan-out per site

- **GIVEN** a pattern with a fan-out step repeating a call step and a sample order item with sites `site-A`, `site-B`, `site-C`
- **WHEN** a dry run is executed
- **THEN** the preview contains one item of the repeated step per site (three), each depending on the same predecessors, and the response status is 200

#### Scenario: Preview marks PONR and timers

- **GIVEN** a pattern whose step `activate` is PONR with timeout `P10D` and jeopardy-after `P7D`
- **WHEN** a dry run is executed
- **THEN** the preview item for `activate` reports PONR true, timeout `P10D` and jeopardy-after `P7D`

#### Scenario: Dry run has no side effects

- **WHEN** a dry run is executed
- **THEN** no outbound call, task or event is produced, and the pattern content is unchanged

#### Scenario: Invalid sample is rejected

- **WHEN** a dry run is submitted with an empty site list for a pattern that fans out per site
- **THEN** the response is 400 with a TMF-shaped error and no success is recorded

#### Scenario: Successful dry run enables publication

- **GIVEN** a `test` pattern version
- **WHEN** a dry run succeeds
- **THEN** a subsequent publication request returns 200

### Requirement: Pattern mutations require the service-designer role

Creating, updating, transitioning and dry-running pattern versions MUST require the service-designer role. An authenticated caller without it MUST be rejected with status 403, and a missing or invalid token with status 401, each with a TMF-shaped error and no change. Reading patterns requires a valid token.

#### Scenario: Caller without the role is forbidden

- **GIVEN** a caller holding only the customer-project-manager role
- **WHEN** the caller creates a pattern
- **THEN** the response is 403 and nothing is created

#### Scenario: Unauthenticated dry run

- **WHEN** a dry run is requested without a token
- **THEN** the response is 401 with a TMF-shaped error

#### Scenario: Service designer is authorized

- **GIVEN** a caller holding the service-designer role
- **WHEN** the caller creates a valid pattern
- **THEN** the response is 201

### Requirement: Duplicate pattern creation returns the original result

Pattern version creation MUST accept an `Idempotency-Key` header. Re-submitting with the same key MUST return the original status and id and MUST NOT create a second version.

#### Scenario: Re-submission with the same key

- **GIVEN** a creation with `Idempotency-Key` `key-1` returned 201 for pattern version `fp-1`
- **WHEN** the request is re-submitted with `key-1`
- **THEN** the response carries id `fp-1` and exactly one version exists

#### Scenario: Different keys create separate versions

- **WHEN** two creations with different keys and identical content are submitted for the same service specification
- **THEN** two distinct draft versions exist with different version numbers
