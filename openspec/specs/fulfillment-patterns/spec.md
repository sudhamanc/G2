# fulfillment-patterns Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of fulfillment patterns: versioned, data-defined workflow templates attached to service specifications that describe how a service is fulfilled. A service designer composes a pattern from steps — call system, wait for event, per-site fan-out, manual task, approval, timer, compensation — each carrying a retry policy, a timeout policy and a point-of-no-return flag, and arranges them in a dependency graph. Patterns are data, not code: a new product needs a new pattern, not a new deployment. Patterns are validated by a dry run before publication, and only published patterns may be referenced by service specifications and expanded into orchestration plans.

## Requirements

### Requirement: Patterns are data-defined workflow templates

A fulfillment pattern SHALL be storable, readable and updatable as data attached to a service specification, describing an ordered dependency graph of steps. Each step MUST declare its kind (call system, wait for event, per-site fan-out, manual task, approval, timer, compensation), the target it acts on, and its position in the dependency graph. Creating or updating a pattern MUST NOT require any code change or redeployment.

#### Scenario: Compose and store a pattern

- **WHEN** a service designer stores a pattern for service specification `ss-1` with steps "provision resource (call system) → wait for activation event → notify (manual task)" wired in that order
- **THEN** the pattern is stored as data, readable back with the same steps, kinds and dependencies

#### Scenario: Pattern references an unknown target

- **GIVEN** a pattern whose step calls a system that is not registered
- **WHEN** the pattern is saved
- **THEN** the response has status 400 with a TMF-shaped error body naming the unknown target, and the pattern is not stored

### Requirement: Steps carry retry, timeout and PONR policies

Every step of a pattern MUST carry a retry policy (attempt count and backoff) and a timeout policy, and each step MUST declare whether it is a point-of-no-return (PONR): after a PONR step has executed, the plan item containing it can no longer be cancelled or amended in place. A pattern without explicit policies on a step MUST be rejected at validation.

#### Scenario: Step without retry policy fails validation

- **WHEN** a pattern is saved whose "call system" step declares no retry policy
- **THEN** validation fails with a TMF-shaped 400 error naming the step, and the pattern is not stored

#### Scenario: PONR flag is visible on the step

- **GIVEN** a pattern whose third step is flagged PONR
- **WHEN** the pattern is read back
- **THEN** the third step reports its PONR flag as set and the other steps report it unset

### Requirement: Pattern lifecycle with dry run before publication

Each fulfillment pattern MUST move through the lifecycle states draft → test → published (and retired), and a pattern MAY only be published after a successful dry run. A dry run MUST expand the pattern against a sample order item and return the resulting plan preview — the plan items and their dependencies — without executing any step or calling any external system.

#### Scenario: Publish requires a successful dry run

- **GIVEN** a pattern in state draft that has never been dry-run
- **WHEN** a publication to published is requested
- **THEN** the request is rejected with a TMF-shaped 409 error stating that a dry run is required first

#### Scenario: Dry run returns a plan preview with no side effects

- **GIVEN** a valid draft pattern attached to service specification `ss-1`
- **WHEN** a dry run is executed with a sample order item for `ss-1`
- **THEN** the response contains the previewed plan items and dependencies, and no external system call, task or event was produced by the dry run

### Requirement: Patterns are versioned and immutable once referenced

Fulfillment patterns MUST be versioned. A published pattern version referenced by a service specification or by an in-flight orchestration plan MUST NOT be modified; changes require a new version. Plans already built from an older version MUST continue to run on the version they were built from.

#### Scenario: Editing a referenced published version is rejected

- **GIVEN** pattern version 1 is published and referenced by service specification `ss-1`
- **WHEN** a client attempts to modify version 1 in place
- **THEN** the response has status 409 with a TMF-shaped error body, and version 1 is unchanged

#### Scenario: In-flight plans keep their pattern version

- **GIVEN** an orchestration plan built from pattern version 1
- **WHEN** pattern version 2 is published while the plan is running
- **THEN** the running plan continues to expand and execute its items from version 1

### Requirement: Only published patterns may be referenced

A service specification MAY reference only a published pattern version. Referencing a draft or retired pattern MUST be rejected, and retiring a pattern version still referenced by an active service specification MUST be rejected.

#### Scenario: Referencing a draft pattern is rejected

- **GIVEN** a pattern in state draft
- **WHEN** a service designer attaches it to a service specification
- **THEN** the response has status 400 with a TMF-shaped error body, and no reference is stored

### Requirement: Pattern changes are published as events

Every pattern state change (including publication of a new version) MUST publish an event on the platform event hub in the platform event convention, with the pattern id as the event subject, committed in the same transaction as the change.

#### Scenario: Publication publishes an event

- **WHEN** a fulfillment pattern version transitions to published
- **THEN** exactly one event is published whose subject is the pattern id and whose payload identifies the service specification and the version
