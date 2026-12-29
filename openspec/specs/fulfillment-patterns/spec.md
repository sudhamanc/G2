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

Each step kind MUST be validated for its own required fields: call system (system-target: system, operation, completion mode sync, callback or poll, pollInterval for poll; capability-target: capability, no system/operation/completion mode/pollInterval), wait for event (event type), per-site fan-out (the steps it repeats per site), manual task (assignee role, task type), approval (approver role), timer (ISO-8601 duration). A step missing a field MUST be rejected with a TMF-shaped 400 error.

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

#### Scenario: Unknown-system validation applies only to the system-target form

- **GIVEN** a pattern whose `callSystem` step declares capability `activateService` with no system, and separately a pattern whose call step names system `nosuchsystem`, which is not registered
- **WHEN** each pattern is saved
- **THEN** the capability-target pattern is stored, and the system-target pattern returns status 400 with a TMF-shaped error naming `nosuchsystem` and the step, and is not stored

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

### Requirement: Archetypes are expressed by published fulfillment patterns

An archetype definition MUST reference a `published` fulfillment pattern version as its base pattern, and every pattern variant referenced by an archetype MUST reference a `published` pattern version. A reference to an unknown, `draft`, `test` or `retired` pattern MUST be rejected with a TMF-shaped 400 naming the pattern and its state, storing nothing.

#### Scenario: A draft base pattern is rejected

- **GIVEN** a fulfillment pattern version in state `draft`
- **WHEN** a service designer creates an archetype whose base `pattern` is that version
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern id and state `draft`, and no archetype is created

#### Scenario: A retired variant pattern is rejected

- **GIVEN** an existing archetype
- **WHEN** a merge-patch adds a `patternVariants` rule whose `pattern` reference is a `retired` version
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern id and state `retired`, and the archetype is unchanged

#### Scenario: Published patterns are accepted

- **GIVEN** a published pattern version whose single PONR-flagged step is named `Activation complete`
- **WHEN** a service designer creates an archetype with code `internet-backup`, name `Internet Backup`, `applicableModifiers` `["billingModel"]`, that base pattern and `ponrMilestone` `Activation complete`
- **THEN** the response has status 201 and reading the archetype returns the base pattern reference and status `active`

### Requirement: A fulfillment pattern is reserved by one active archetype

New archetypes MUST be expressed by a distinct published fulfillment pattern: a pattern version referenced by an active archetype, as base or variant, MUST NOT be referenced by any other active archetype, and the attempt MUST be rejected with a TMF-shaped 400 naming the pattern and the other archetype. Variations MUST be expressed through the archetype's modifiers and pattern variants, not by reusing a pattern for another archetype.

#### Scenario: Reusing another active archetype's base pattern is rejected

- **GIVEN** active archetype `pure-service` referencing published pattern `fp-pure-1`
- **WHEN** a service designer creates another archetype whose base pattern is `fp-pure-1`
- **THEN** the response has status 400 with a TMF-shaped error naming `fp-pure-1` and `pure-service`, and no archetype is created

#### Scenario: Reusing a pattern as another archetype's variant is rejected

- **GIVEN** active archetype `shared-connectivity` referencing published pattern `fp-shared-1`
- **WHEN** a service designer adds to archetype `pure-service` a variant rule with condition `[{"modifier": "billingModel", "value": "flatRecurring"}]` referencing `fp-shared-1`
- **THEN** the response has status 400 with a TMF-shaped error naming `fp-shared-1` and `shared-connectivity`

#### Scenario: A distinct published pattern version is accepted

- **GIVEN** active archetype `pure-service` referencing published pattern `fp-pure-1`
- **WHEN** a service designer creates a new published pattern version from `fp-pure-1` and creates archetype `ship-and-bill` referencing it with `ponrMilestone` equal to the new pattern's PONR-flagged milestone step name
- **THEN** the response has status 201 and both archetypes are active

### Requirement: Patterns referenced by archetypes are not retired

A `published` fulfillment pattern version referenced as the base pattern or a pattern variant of any archetype MUST NOT be retired: requesting its retirement MUST be rejected with a TMF-shaped 409 naming the archetype, leaving the pattern `published` and publishing no event. Archetypes and patterns carry no environment, so this guard is global and applies to every archetype, active or retired, and to base and variant references alike.

#### Scenario: Retiring an archetype's base pattern is refused

- **GIVEN** an active archetype `managed-hardware-service` whose base `pattern` is published version `fp-mhw-1`
- **WHEN** a service designer requests the transition of `fp-mhw-1` to `retired`
- **THEN** the response has status 409 with a TMF-shaped error naming `managed-hardware-service`, `fp-mhw-1` remains `published`, and no `FulfillmentPatternStateChangeEvent` is published

#### Scenario: Retiring an archetype variant pattern is refused

- **GIVEN** an active archetype whose `patternVariants` rule references published version `fp-construction-1`
- **WHEN** a service designer requests the transition of `fp-construction-1` to `retired`
- **THEN** the response has status 409 with a TMF-shaped error naming the archetype, `fp-construction-1` remains `published`, and no `FulfillmentPatternStateChangeEvent` is published

#### Scenario: A retired archetype's pattern is also protected

- **GIVEN** a retired archetype whose base `pattern` is published version `fp-legacy-1`
- **WHEN** a service designer requests the transition of `fp-legacy-1` to `retired`
- **THEN** the response has status 409 with a TMF-shaped error naming the retired archetype, `fp-legacy-1` remains `published`, and no `FulfillmentPatternStateChangeEvent` is published

### Requirement: The registry is seeded with the six fulfillment archetypes

The registry MUST be seeded active with the six baseline fulfillment archetypes: `shared-connectivity`, `dedicated-connectivity`, `managed-hardware-service`, `unified-communications`, `pure-service` and `professional-services`. Each MUST carry its baseline display name, reference a published pattern expressing its fulfillment chain, and declare non-empty applicable modifiers and a default soft-PONR milestone.

#### Scenario: The six archetypes are listed

- **WHEN** an authenticated client lists archetypes filtered by `status=active`
- **THEN** exactly six are returned: `shared-connectivity` Shared Connectivity, `dedicated-connectivity` Dedicated Connectivity, `managed-hardware-service` Managed Hardware + Service, `unified-communications` Unified Communications, `pure-service` Pure Service and `professional-services` Professional Services, each reporting a published pattern reference, a non-empty `applicableModifiers` list and a non-empty `ponrMilestone`

#### Scenario: Managed Hardware + Service applies every modifier

- **GIVEN** archetype `managed-hardware-service`
- **WHEN** the archetype and its base pattern are read
- **THEN** `applicableModifiers` contains all eight modifier codes, the base pattern is `published`, and its single PONR-flagged named milestone step is named `Service activated`, equal to the archetype's `ponrMilestone`

#### Scenario: Managed Hardware + Service seeds a construction variant

- **GIVEN** archetype `managed-hardware-service`
- **WHEN** the archetype is read
- **THEN** `patternVariants` contains a rule with condition `[{"modifier": "buildRequired", "value": "yes"}]` referencing a published pattern other than the base whose single PONR-flagged named milestone step is named `Construction complete`, with the variant's `ponrMilestone` override `Construction complete`

### Requirement: The registry is seeded with the eight modifier definitions

Modifier definitions MUST be seeded active for the eight baseline modifiers: `siteBound` yes|no; `equipmentOwnership` rental|byo|purchase; `delivery` onNet|offNet|partner|external; `buildRequired` yes|no; `billingModel` flatRecurring|tiered|perSeat|usage|oneTime|milestone; `install` self|pro|takeover|none; `highAvailability` yes|no; `quantitySeat` integer minimum 1 maximum 10000. Each MUST carry a display name and a non-empty `effect`.

#### Scenario: The eight modifiers are listed

- **WHEN** an authenticated client lists modifier definitions filtered by `status=active`
- **THEN** exactly eight are returned with the codes above, each active with a non-empty `name` and `effect`

#### Scenario: An enumerated modifier lists its allowed values

- **WHEN** modifier `delivery` is read
- **THEN** its `valueType` is `enumerated` and `allowedValues` is `onNet`, `offNet`, `partner`, `external`

#### Scenario: The quantity modifier is integer-typed

- **WHEN** modifier `quantitySeat` is read
- **THEN** its `valueType` is `integer`, `minimum` is 1, `maximum` is 10000, and no `allowedValues` is present

### Requirement: Pattern variants bind modifier conditions

An archetype's `patternVariants` MUST each declare a non-empty `condition` of `modifier`/`value` pairs and a published `pattern` reference, with an optional `ponrMilestone` override. Every condition modifier MUST be applicable and `enumerated`, and its `value` allowed by the definition; an empty condition, a non-applicable or integer modifier, or a disallowed value MUST be rejected with a TMF-shaped 400 naming the modifier and value.

#### Scenario: A valid variant is stored and readable

- **GIVEN** an archetype applicable to enumerated modifiers `buildRequired` and `delivery`
- **WHEN** a merge-patch adds a variant rule with condition `[{"modifier": "buildRequired", "value": "yes"}]` and a published pattern reference whose PONR-flagged milestone step matches the archetype's `ponrMilestone`
- **THEN** the response has status 200 and reading the archetype returns the variant with that condition and pattern reference

#### Scenario: A condition on a non-applicable modifier is rejected

- **GIVEN** an archetype whose applicable modifiers do not include `delivery`
- **WHEN** a variant rule declares condition `[{"modifier": "delivery", "value": "onNet"}]`
- **THEN** the response has status 400 with a TMF-shaped error naming `delivery` and the archetype, and nothing is stored

#### Scenario: A condition on the integer modifier is rejected

- **GIVEN** an archetype applicable to `quantitySeat`
- **WHEN** a variant rule declares condition `[{"modifier": "quantitySeat", "value": "5"}]`
- **THEN** the response has status 400 with a TMF-shaped error naming `quantitySeat`, and nothing is stored

#### Scenario: A condition value not allowed by the definition is rejected

- **GIVEN** an archetype applicable to `install`
- **WHEN** a variant rule declares condition `[{"modifier": "install", "value": "sneaky"}]`
- **THEN** the response has status 400 with a TMF-shaped error naming `install` and `sneaky`, and nothing is stored

#### Scenario: An empty condition is rejected

- **WHEN** a variant rule declares no condition pairs
- **THEN** the response has status 400 with a TMF-shaped error naming the variant condition, and nothing is stored

### Requirement: Variant conditions within an archetype are disjoint

Variant conditions within one archetype MUST be pairwise disjoint: no modifier combination may satisfy two variant rules. Saving an archetype whose variant conditions overlap MUST be rejected with a TMF-shaped 400 naming both conditions and the shared modifier; conditions that assign different values to a shared modifier are disjoint and accepted.

#### Scenario: Conditions that can both match are rejected

- **GIVEN** an archetype with variant condition `[{"modifier": "buildRequired", "value": "yes"}]`
- **WHEN** a variant rule with condition `[{"modifier": "delivery", "value": "offNet"}]` is added
- **THEN** the response has status 400 with a TMF-shaped error naming both conditions and stating they can both match, and the archetype is unchanged

#### Scenario: A narrower overlapping condition is rejected

- **GIVEN** an archetype with variant condition `[{"modifier": "buildRequired", "value": "yes"}]`
- **WHEN** a variant rule with condition `[{"modifier": "buildRequired", "value": "yes"}, {"modifier": "delivery", "value": "offNet"}]` is added
- **THEN** the response has status 400 with a TMF-shaped error naming both conditions

#### Scenario: Disjoint conditions are accepted

- **GIVEN** an archetype with variant condition `[{"modifier": "buildRequired", "value": "yes"}]`
- **WHEN** a variant rule with condition `[{"modifier": "buildRequired", "value": "no"}]` is added
- **THEN** the response has status 200 and both variant rules are stored

### Requirement: Resolution selects the variant matching the modifier combination

Resolving a product specification version id MUST evaluate that version's archetype variant conditions against its declared modifiers and return the variant whose condition is satisfied, or the base pattern when none matches. The result MUST be deterministic for the same declaration and registry state, reporting the resolved pattern version, the matched variant or none, and the effective soft-PONR milestone name and step id.

#### Scenario: A matching variant is selected

- **GIVEN** archetype `managed-hardware-service` with a variant rule for `buildRequired` `yes` referencing the construction pattern, and a product specification declaring `buildRequired` `yes`
- **WHEN** the product specification version id is resolved
- **THEN** the response has status 200 and reports the construction pattern with its version number, the matched variant, and `ponrMilestone` name `Construction complete` with the step id of that step in the construction pattern

#### Scenario: No variant matches falls back to the base pattern

- **GIVEN** the same archetype and a product specification declaring `buildRequired` `no`
- **WHEN** the product specification version id is resolved
- **THEN** the response reports the base pattern with its version number, no matched variant, and `ponrMilestone` name `Service activated` with the step id of that step in the base pattern

#### Scenario: A multi-modifier condition requires every pair

- **GIVEN** an archetype whose only variant rule requires `buildRequired` `yes` and `delivery` `offNet`, and two product specifications of that archetype
- **WHEN** the specifications declaring `buildRequired` `yes` `delivery` `offNet` and `buildRequired` `yes` `delivery` `onNet` are resolved
- **THEN** the first resolves to the variant pattern and the second to the base pattern

#### Scenario: Resolution is deterministic

- **GIVEN** a product specification version and an unchanged registry
- **WHEN** the version id is resolved twice
- **THEN** both responses are identical in resolved pattern, matched variant and PONR milestone

#### Scenario: Resolution has no side effects

- **WHEN** a product specification version id is resolved
- **THEN** no event is published and the archetype, modifier definitions and product specification are unchanged

### Requirement: A pattern referenced by an archetype carries one named PONR milestone

A pattern version referenced by an archetype as base or variant MUST carry exactly one step flagged PONR, and that step MUST be a named milestone step (a non-empty `name`). An archetype whose referenced pattern has no PONR-flagged step, more than one, or an unnamed PONR-flagged step MUST be rejected with a TMF-shaped 400 naming the pattern and the offending step.

#### Scenario: A pattern without a PONR-flagged step is rejected

- **GIVEN** a published pattern version whose steps are all `ponr` false
- **WHEN** a service designer creates an archetype referencing it as base
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern, and no archetype is created

#### Scenario: A pattern with two PONR-flagged steps is rejected

- **GIVEN** a published pattern version with two PONR-flagged named steps
- **WHEN** an archetype references it as a variant pattern
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern and both steps, and nothing is stored

#### Scenario: A pattern with an unnamed PONR-flagged step is rejected

- **GIVEN** a published pattern version whose single PONR-flagged step carries no name
- **WHEN** an archetype references it as base
- **THEN** the response has status 400 with a TMF-shaped error naming the pattern and the step, and no archetype is created

### Requirement: The soft PONR milestone is configurable per archetype and modifier

Each archetype MUST declare a default `ponrMilestone` equal to the name of its base pattern's PONR-flagged milestone step. A variant MAY override it; the effective milestone for that combination is the override if present, else the archetype default, and MUST equal the PONR-flagged milestone step name of the variant's pattern. A mismatch MUST be rejected with a TMF-shaped 400 naming the milestone, pattern and variant.

#### Scenario: A default milestone not naming the base PONR step is rejected

- **GIVEN** a published base pattern whose PONR-flagged milestone step is named `Service activated`
- **WHEN** a service designer creates an archetype with base pattern that version and `ponrMilestone` `Install scheduled`
- **THEN** the response has status 400 with a TMF-shaped error naming `Install scheduled`, the pattern and its PONR step, and no archetype is created

#### Scenario: A variant pattern with a different PONR milestone needs an override

- **GIVEN** archetype `managed-hardware-service` with default `ponrMilestone` `Service activated`
- **WHEN** a variant rule for condition `buildRequired` `yes` references a published pattern whose PONR-flagged milestone step is named `Construction complete`, without a `ponrMilestone` override
- **THEN** the response has status 400 naming `Service activated`, the variant pattern and the variant, and nothing is stored

#### Scenario: A matching variant override is accepted

- **GIVEN** archetype `managed-hardware-service` with default `ponrMilestone` `Service activated`
- **WHEN** a variant rule for condition `buildRequired` `yes` references that pattern and declares `ponrMilestone` override `Construction complete`
- **THEN** the response has status 200 and reading the archetype returns the variant with override `Construction complete`

#### Scenario: Changing the configured milestone changes resolution

- **GIVEN** the seeded archetype `managed-hardware-service` whose `buildRequired` `yes` variant references the construction pattern with PONR milestone `Construction complete`
- **WHEN** a service designer patches that variant to reference another published pattern whose PONR-flagged milestone step is named `Build approved` and sets the override to `Build approved`
- **THEN** resolving a product specification with `buildRequired` `yes` returns that pattern and `ponrMilestone` name `Build approved` with its step id

### Requirement: CallSystem steps accept a capability target form

A `callSystem` step MAY declare a capability target instead of a system target. The capability target MUST carry a `capability` name matching `^[a-z][A-Za-z0-9]{0,63}$` and MAY carry optional `mappingId` and `parameters`, and MUST NOT declare `system`, `operation`, `completionMode` or `pollInterval`. Common step fields keep their existing rules; the target system and completion mode come from the adapter resolved at plan-item creation.

#### Scenario: Store a pattern with a capability-target call step

- **WHEN** a service designer stores a pattern for service specification `ss-1` with a `callSystem` step `activate` declaring capability `activateService`, mappingId `map-activate`, parameters `{"region": "US"}`, a valid retry policy, timeout `P10D` and jeopardyAfter `P7D`
- **THEN** the response has status 201 and reading the pattern reports `dslVersion` `1.0` and the step `activate` with kind `callSystem`, capability `activateService`, mappingId `map-activate`, the parameters and the declared policies, with no `system`, `operation`, `completionMode` or `pollInterval`

#### Scenario: An invalid capability name is rejected

- **WHEN** a service designer stores a pattern whose `callSystem` step `activate` declares capability `ActivateService`, and separately one declaring `activate_service`
- **THEN** each response has status 400 with a TMF-shaped error body naming step `activate` and field `capability`, and no pattern is stored

### Requirement: CallSystem target forms are mutually exclusive

A `callSystem` step MUST declare exactly one target form: the system-target form (`system`, `operation`, `completionMode`, with `pollInterval` for `poll`) or the capability-target form (`capability`). Declaring both forms, declaring a capability alongside `system`, `operation`, `completionMode` or `pollInterval`, or declaring neither target form MUST be rejected with a TMF-shaped 400 naming the step and the conflicting or missing fields, storing nothing.

#### Scenario: Both target forms are rejected

- **WHEN** a service designer stores a pattern whose `callSystem` step `activate` declares capability `activateService` together with system `oso`, operation `activateService` and completionMode `callback`
- **THEN** the response has status 400 with a TMF-shaped error body naming step `activate` and the conflicting fields, and no pattern is stored

#### Scenario: Capability alongside any system-target field is rejected

- **WHEN** a service designer stores a pattern whose `callSystem` step `activate` declares capability `activateService` together with only system `oso`, and separately a step `activate` declaring capability `activateService` together with only pollInterval `PT30S`
- **THEN** each response has status 400 with a TMF-shaped error body naming step `activate` and the conflicting field(s), and no pattern is stored

#### Scenario: Neither target form is rejected

- **WHEN** a service designer stores a pattern whose `callSystem` step `activate` declares only common fields, retryPolicy and timeout `P10D`, with no `capability`, `system`, `operation` or `completionMode`
- **THEN** the response has status 400 with a TMF-shaped error body naming step `activate` and the missing target fields, and no pattern is stored

### Requirement: System-targeted call steps and dslVersion 1.0 stay backward compatible

System-targeted `callSystem` steps MUST keep the delivered fields and behavior: `system`, `operation`, `completionMode` (`sync`, `callback` or `poll`), `pollInterval` for `poll`, and optional `mappingId` and `parameters`. The pattern document's `dslVersion` MUST remain `1.0` for both target forms; existing pattern documents and plans built from them MUST continue to validate, dry-run, expand and execute unchanged, with no re-publication or rebuild required.

#### Scenario: Existing system-targeted pattern is unchanged

- **GIVEN** a pattern for `ss-1` with a `callSystem` step `design` declaring system `oso`, operation `createDesign` and completionMode `callback`
- **WHEN** a service designer stores it, dry-runs it and publishes it
- **THEN** the pattern reports `dslVersion` `1.0` with step `design` retaining system `oso`, operation `createDesign` and completionMode `callback`, and the dry-run preview reports that system, operation and completion mode

#### Scenario: An already-published pattern is readable and dry-runs unchanged

- **GIVEN** a pattern version published before this change with a system-targeted `callSystem` step
- **WHEN** the pattern is read and dry-run after this change
- **THEN** reading returns the original content and `dslVersion` `1.0` unchanged, and the dry run previews the same system target without modification

#### Scenario: A different dslVersion is rejected

- **WHEN** a service designer stores a pattern whose document declares `dslVersion` `1.1` with a capability-target `callSystem` step
- **THEN** the response has status 400 with a TMF-shaped error body naming `dslVersion`, and no pattern is stored

### Requirement: Pattern save and publish validate capability target syntax only

Saving, dry-running or publishing a pattern MUST validate a capability-target step's `capability` syntax and target exclusivity only and MUST NOT check capability-registry membership. A syntactically valid unregistered capability MUST be accepted and publishable; registry membership MUST be validated at routing resolution at plan-item creation, where an unregistered capability is rejected (TMF-shaped 400 on the synchronous trigger; logged rejection and acknowledgment on the asynchronous build).

#### Scenario: Unregistered capability is accepted at save and publish

- **GIVEN** capability `teleportCustomer` is not registered in the integration hub's capability registry
- **WHEN** a service designer stores a pattern for `ss-1` with a `callSystem` step `activate` declaring capability `teleportCustomer`, moves it to test, dry-runs it successfully and publishes it
- **THEN** save, dry run and publication succeed, the pattern reports `lifecycleStatus` `published`, the capability target `teleportCustomer` is retained, and no error is raised for registry membership

#### Scenario: Save and dry run make no capability-registry lookup

- **GIVEN** the integration hub is unavailable
- **WHEN** a service designer stores and dry-runs a pattern with a `callSystem` step declaring capability `activateService`
- **THEN** the pattern is stored and the dry run succeeds without contacting the hub

#### Scenario: Registry membership is checked at plan-item creation

- **GIVEN** the published pattern with capability `teleportCustomer` from the unregistered-capability scenario
- **WHEN** the synchronous plan-building trigger is submitted for a service order using that pattern
- **THEN** the response has status 400 with a TMF-shaped error naming `teleportCustomer`, no plan is stored, and no `OrchestrationPlanCreateEvent` is published

#### Scenario: The asynchronous plan build logs the unregistered capability and acknowledges the event

- **GIVEN** the same published pattern with capability `teleportCustomer` and a service order whose creation event is delivered from the platform event hub
- **WHEN** plan building runs for that event
- **THEN** the rejection is logged as a TMF-shaped error naming `teleportCustomer`, the event is acknowledged with no redelivery, no plan is stored, and no `OrchestrationPlanCreateEvent` is published

### Requirement: Dry run previews capability-target steps unresolved

A dry run of a pattern with a capability-target `callSystem` step MUST return a plan preview whose item for that step carries the `capability` attribute and the step's common preview attributes, and MUST NOT resolve the target adapter, call the integration hub, or create a task or event. Routing resolution MUST happen only at plan-item creation.

#### Scenario: Dry run previews a capability target unresolved

- **GIVEN** a valid draft pattern for `ss-1` with steps `prepare` (`callSystem` system `oso`, operation `createDesign`, completionMode `callback`) and `activate` (`callSystem` capability `activateService`, dependsOn `[prepare]`, timeout `P10D`, jeopardyAfter `P7D`, ponr true), and a sample order item for `ss-1`
- **WHEN** a service designer runs a dry run
- **THEN** the preview contains an item for `activate` reporting capability `activateService`, depended on by the `prepare` preview item, ponr true, timeout `P10D` and jeopardyAfter `P7D`, with no adapter id, routing-rule id, system id, operation or completion mode, and no hub call, outbound call, task or event is produced

#### Scenario: Dry run does not resolve routing even when a matching rule exists

- **GIVEN** an effective routing rule for capability `activateService` matching the sample order context
- **WHEN** the dry run runs
- **THEN** the preview item for `activate` still reports the unresolved capability `activateService` with no adapter id, routing-rule id, system id or operation, and no hub call or event is produced
