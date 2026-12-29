# Spec Delta

## ADDED Requirements

### Requirement: Capability vocabulary is a TMF630-style registry

The hub SHALL expose an abstract capability vocabulary as `capability` resources supporting create, read by id and collection retrieval, each with `id`, `href`, `@type`, a unique lowerCamelCase `name` and an optional description. Collections MUST support `offset`/`limit` with `X-Total-Count`/`X-Result-Count` and `fields=`. An unknown id returns a TMF-shaped 404; an invalid or duplicate name returns a 400 or 409 naming the value, and nothing is stored or changed.

#### Scenario: Register a capability

- **WHEN** an integration engineer registers a capability with name `activateService` and description `Activate a service at a site`
- **THEN** the response has status 201 with a `Location` header and a body carrying non-empty `id`, `href` and `@type`, name `activateService` and the description, and reading it by id returns the same entry

#### Scenario: Reading an unknown capability returns a TMF 404

- **WHEN** a client reads capability id `cap-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

#### Scenario: An invalid capability name is rejected

- **WHEN** an integration engineer creates a capability named `Activate Service`
- **THEN** the response has status 400 with a TMF-shaped error body naming `Activate Service`, and no entry is created

#### Scenario: A duplicate capability name is a conflict

- **GIVEN** capability `activateService` is registered
- **WHEN** an integration engineer creates another capability named `activateService`
- **THEN** the response has status 409 with a TMF-shaped error body naming `activateService`, and only one entry exists

#### Scenario: Capability collection retrieval is paginated with totals

- **GIVEN** more registered capabilities exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items with `X-Total-Count` and `X-Result-Count` headers consistent with the query

### Requirement: Capability and routing configuration requires integration-engineer authorization

Every capability, adapter and routing operation SHALL require a valid access token. Mutating capability definitions, capability adapters and routing rules MUST require the integration-engineer role: a missing or invalid token yields 401 and a caller without the role yields 403, each TMF-shaped and changing nothing. Reads and resolution MUST require hub read authorization; a caller lacking it yields 403.

#### Scenario: Unauthenticated capability management is rejected

- **WHEN** a request to create a capability carries no valid access token
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no capability is created

#### Scenario: A caller without the integration-engineer role is forbidden

- **GIVEN** an authenticated user who holds only the customer-project-manager role
- **WHEN** the user attempts to create a capability adapter and separately a routing rule
- **THEN** each response has status 403 with a TMF-shaped error body, and nothing is created or changed

#### Scenario: A caller without hub read authorization cannot read capability configuration

- **GIVEN** an authenticated user who holds only the customer-project-manager role
- **WHEN** the user reads the capability collection, a routing rule and a resolution query result
- **THEN** each response has status 403 with a TMF-shaped error body and no configuration data is returned

#### Scenario: An authorized integration engineer can read and write capability configuration

- **GIVEN** an authenticated caller holding the integration-engineer role and hub read authorization
- **WHEN** the caller creates a capability and then reads the capability collection
- **THEN** the creation returns status 201 and the collection read returns status 200 including the created capability

### Requirement: Capability adapters bind a capability to a registered system operation

A capability adapter SHALL be a TMF630-style resource binding one registered capability to one named operation of one registered system, declaring `capability`, `systemId` and `operation`, with create, read by id and collection retrieval. A save naming an unregistered capability, an unregistered system or an operation the system does not declare MUST be rejected with 400 naming the offending field and storing nothing; an unknown adapter id returns a TMF-shaped 404.

#### Scenario: Create a capability adapter

- **GIVEN** capability `provisionDevice` is registered and system `acme-fulfillment` is registered with operation `provisionDevice`
- **WHEN** an integration engineer creates an adapter with capability `provisionDevice`, systemId `acme-fulfillment` and operation `provisionDevice`
- **THEN** the response has status 201 with non-empty `id`, `href` and `@type`, and reading the adapter by id returns the declared capability, systemId and operation

#### Scenario: An adapter naming an unregistered capability is rejected

- **WHEN** an integration engineer creates an adapter with capability `teleportCustomer`, systemId `acme-fulfillment` and operation `provisionDevice`
- **THEN** the response has status 400 with a TMF-shaped error body naming `teleportCustomer`, and no adapter is created

#### Scenario: An adapter naming an unregistered system is rejected

- **GIVEN** capability `provisionDevice` is registered and no system `ghost-system` is registered
- **WHEN** an integration engineer creates an adapter with capability `provisionDevice`, systemId `ghost-system` and operation `provisionDevice`
- **THEN** the response has status 400 with a TMF-shaped error body naming `ghost-system`, and no adapter is created

#### Scenario: An adapter naming an undeclared operation is rejected

- **GIVEN** capability `provisionDevice` is registered and system `acme-fulfillment` declares only operation `activateService`
- **WHEN** an integration engineer creates an adapter with capability `provisionDevice`, systemId `acme-fulfillment` and operation `provisionDevice`
- **THEN** the response has status 400 with a TMF-shaped error body naming `provisionDevice` and `acme-fulfillment`, and no adapter is created

#### Scenario: Reading an unknown adapter returns a TMF 404

- **WHEN** a client reads capability adapter id `ca-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Routing rules are effective-dated, context-keyed configuration

The hub SHALL store capability routing rules as TMF630-style `capabilityRoute` resources with `capability`, `conditions`, `priority`, `adapterId`, required `effectiveFrom` and optional `effectiveTo`, supporting create, read by id, collection retrieval filtered by `capability`, and merge-patch. Conditions map context attributes `vendor`, `productSpecificationId`, `region` and `customerId` to non-empty string values; `{}` is a default rule. Priority is a positive integer unique per capability.

#### Scenario: Create a routing rule with conditions and an effective window

- **GIVEN** capability `provisionDevice` and adapter `ca-acme-provision` for that capability are registered
- **WHEN** an integration engineer creates a routing rule with capability `provisionDevice`, conditions `{"vendor": "ACME", "region": "US"}`, priority 10, adapterId `ca-acme-provision` and effectiveFrom `2026-12-01T00:00:00Z`
- **THEN** the response has status 201 with non-empty `id`, `href` and `@type`, and reading the rule by id returns the capability, both conditions, priority 10, the adapter id and the effective window

#### Scenario: Routing rule collection is filterable by capability and paginated

- **GIVEN** routing rules exist for capabilities `provisionDevice` and `activateService`
- **WHEN** a client requests the collection filtered by capability `provisionDevice` with `offset=0` and `limit=10`
- **THEN** every returned rule belongs to `provisionDevice`, and `X-Total-Count` and `X-Result-Count` are consistent with the query

#### Scenario: A default rule with no conditions is accepted

- **WHEN** an integration engineer creates a routing rule for capability `scheduleInstall` with an empty `conditions` object, priority 100, adapterId `ca-shared-schedule` and effectiveFrom `2026-12-01T00:00:00Z`
- **THEN** the response has status 201 and reading the rule returns an empty conditions object with the other declared fields

### Requirement: Routing rule validation rejects invalid configuration

A routing rule save MUST be rejected with a TMF-shaped 400 naming the offending value, storing nothing, for an unknown condition attribute, empty or non-string condition value, unregistered capability, unknown adapter, adapter of another capability, non-positive or non-integer priority, malformed `effectiveFrom` or `effectiveTo`, or `effectiveTo` not after `effectiveFrom`. A priority used by another rule of the same capability is a TMF-shaped 409.

#### Scenario: An unknown condition attribute is rejected

- **GIVEN** capability `provisionDevice` and adapter `ca-acme-provision` are registered
- **WHEN** an integration engineer creates a routing rule for `provisionDevice` with conditions `{"country": "US"}`
- **THEN** the response has status 400 with a TMF-shaped error body naming `country`, and no rule is stored

#### Scenario: An empty condition value is rejected

- **WHEN** an integration engineer creates a routing rule with conditions `{"vendor": ""}`
- **THEN** the response has status 400 with a TMF-shaped error body naming `vendor`, and no rule is stored

#### Scenario: An invalid effective window is rejected

- **WHEN** an integration engineer creates a routing rule with effectiveFrom `2026-12-01T00:00:00Z` and effectiveTo `2026-11-01T00:00:00Z`
- **THEN** the response has status 400 with a TMF-shaped error body naming `effectiveTo`, and no rule is stored

#### Scenario: An adapter of another capability is rejected

- **GIVEN** adapter `ca-acme-activate` is registered for capability `activateService`
- **WHEN** an integration engineer creates a routing rule for capability `provisionDevice` targeting `ca-acme-activate`
- **THEN** the response has status 400 with a TMF-shaped error body naming `provisionDevice` and `ca-acme-activate`, and no rule is stored

#### Scenario: A duplicate priority within a capability is a conflict

- **GIVEN** capability `provisionDevice` has a routing rule with priority 10
- **WHEN** an integration engineer creates another routing rule for `provisionDevice` with priority 10
- **THEN** the response has status 409 with a TMF-shaped error body naming the conflicting rule, and no second rule is stored

#### Scenario: An unregistered capability is rejected

- **WHEN** an integration engineer creates a routing rule for capability `teleportCustomer`
- **THEN** the response has status 400 with a TMF-shaped error body naming `teleportCustomer`, and no rule is stored

### Requirement: Routing rules are versioned, audited and capability-immutable

Every create or update of a routing rule SHALL produce a new immutable version and an audit record carrying the acting identity, timestamp and changed fields. Prior versions MUST remain readable and the current version MUST determine resolution. A merge-patch MUST reject changing `capability` with a TMF-shaped 400 naming the field, leaving the current version in force.

#### Scenario: Updating a routing rule creates a new version and an audit record

- **GIVEN** routing rule `route-1` version 1 has capability `provisionDevice`, conditions `{"vendor": "ACME"}`, priority 10 and effectiveFrom `2026-12-01T00:00:00Z`
- **WHEN** an integration engineer sends a merge-patch adding condition `region` `US` and setting effectiveTo `2027-01-01T00:00:00Z`
- **THEN** version 2 is readable with both conditions and the effective window, version 1 remains readable with its original content, and the audit trail contains a record with the acting identity, a timestamp and the changed fields, and subsequent resolution uses version 2

#### Scenario: Patching a routing rule's capability is refused

- **GIVEN** routing rule `route-1` for capability `provisionDevice`
- **WHEN** a client sends a merge-patch attempting to change `capability` to `activateService`
- **THEN** the response has status 400 with a TMF-shaped error body naming `capability`, and the rule remains unchanged

### Requirement: Capability routing resolution is deterministic and context-based

For a capability, context and resolution instant, the hub SHALL consider routing rules for that capability effective at the instant (`effectiveFrom` ≤ instant < `effectiveTo`) whose every declared condition equals the corresponding context value exactly; the matching rule with the smallest priority MUST win, a zero-condition rule matches every context, and no matching rule resolves to the generic manual adapter. The same capability, context and instant MUST always yield the same result.

#### Scenario: The matching rule with the smallest priority wins

- **GIVEN** capability `activateService` has an effective rule with priority 20 and condition `{"region": "US"}` targeting `ca-shared-activate`, and an effective rule with priority 5 and conditions `{"region": "US", "vendor": "ACME"}` targeting `ca-acme-activate`
- **WHEN** resolution runs for capability `activateService`, context `{"region": "US", "vendor": "ACME"}`, at an instant inside both rules' effective windows
- **THEN** the selected rule is the priority 5 rule and the resolution reports adapter `ca-acme-activate`

#### Scenario: A rule with a mismatching condition does not match

- **GIVEN** the only effective rule for capability `activateService` has condition `{"vendor": "ACME"}` targeting `ca-acme-activate`
- **WHEN** resolution runs for context `{"vendor": "BETA"}` at an instant inside the rule's effective window
- **THEN** the rule does not match and the resolution reports adapter kind `manual`

#### Scenario: A default rule matches any context

- **GIVEN** capability `scheduleInstall` has an effective default rule with no conditions, priority 100, targeting `ca-shared-schedule`, and an effective rule with condition `{"vendor": "ACME"}`, priority 10, targeting `ca-acme-schedule`
- **WHEN** resolution runs for context `{"vendor": "BETA"}`
- **THEN** the priority 100 default rule is selected and the resolution reports adapter `ca-shared-schedule`

#### Scenario: A rule applies only within its effective window

- **GIVEN** capability `provisionDevice` has one rule effective from `2027-01-01T00:00:00Z` to `2028-01-01T00:00:00Z` targeting `ca-acme-provision`
- **WHEN** resolution runs at `2026-12-31T23:59:59Z`
- **THEN** the resolution is `manual`
- **AND WHEN** resolution runs at `2027-06-01T00:00:00Z`
- **THEN** the resolution reports adapter `ca-acme-provision`
- **AND WHEN** resolution runs at `2028-01-01T00:00:00Z`
- **THEN** the resolution is `manual`

#### Scenario: The same input resolves identically on repetition

- **GIVEN** an effective rule matching capability `activateService`, context `{"vendor": "ACME", "region": "US"}` and instant `2026-12-15T10:00:00Z`
- **WHEN** resolution runs twice with those exact inputs
- **THEN** both results report the same adapter, routing rule and system operation

### Requirement: Capability routing resolution is queryable without side effects

The hub SHALL answer a resolution query given a capability, context and optional instant (default current time), returning the capability, instant, adapter kind (`automated` or `manual`), adapter id, routing-rule id, system id and operation for an automated adapter, and none of those for the manual fallback. The query MUST NOT change state, call a target or publish an event. An unregistered capability is 404; a malformed instant or context attribute is 400, TMF-shaped.

#### Scenario: Resolution query returns the selected automated adapter

- **GIVEN** an effective rule targeting adapter `ca-acme-activate` on system `acme-fulfillment`, operation `activateService`, with routing rule id `route-7`
- **WHEN** a caller with hub read authorization performs a resolution query for capability `activateService`, context `{"vendor": "ACME", "region": "US"}` and instant `2026-12-15T10:00:00Z`
- **THEN** the response has status 200 and reports capability `activateService`, resolvedAt `2026-12-15T10:00:00Z`, adapter kind `automated`, adapterId `ca-acme-activate`, routingRuleId `route-7`, systemId `acme-fulfillment` and operation `activateService`, and no plan, task, event or outbound call is produced

#### Scenario: Resolution query returns the manual fallback when no rule matches

- **GIVEN** capability `provisionDevice` has no routing rule matching context `{"vendor": "GAMMA"}`
- **WHEN** a caller with hub read authorization performs a resolution query for capability `provisionDevice` and context `{"vendor": "GAMMA"}`
- **THEN** the response has status 200 and reports adapter kind `manual`, with no adapter id, routing-rule id, system id or operation

#### Scenario: An invalid resolution query is rejected

- **WHEN** a caller performs a resolution query for capability `teleportCustomer` that is not registered, and separately for capability `activateService` with the instant value `tomorrow`
- **THEN** the first response has status 404 and the second status 400, each with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Every capability has a generic manual adapter fallback

Every registered capability SHALL have a generic manual adapter. When no automated routing rule matches a capability call at the resolution instant, resolution MUST select that capability's manual adapter, reporting the capability and the manual adapter kind with no adapter, routing rule, system or operation. A manual resolution for one capability MUST NOT alter how any other capability resolves for the same context.

#### Scenario: A capability with no matching route resolves to its manual adapter

- **GIVEN** capability `provisionDevice` is registered and has no routing rule matching context `{"vendor": "GAMMA"}`
- **WHEN** resolution runs for capability `provisionDevice` and context `{"vendor": "GAMMA"}`
- **THEN** the resolution reports capability `provisionDevice`, adapter kind `manual`, and no adapter id, routing-rule id, system id or operation

#### Scenario: Manual fallback is resolved per capability

- **GIVEN** capability `provisionDevice` has no rule matching context `{"vendor": "GAMMA"}`, capability `activateService` has an effective rule with condition `{"vendor": "GAMMA"}` targeting `ca-gamma-activate`, and capability `scheduleInstall` has an effective default rule targeting `ca-shared-schedule`
- **WHEN** resolution runs for each capability with context `{"vendor": "GAMMA"}`
- **THEN** `provisionDevice` resolves to `manual` while `activateService` resolves to `ca-gamma-activate` and `scheduleInstall` resolves to `ca-shared-schedule`, and the manual outcome for `provisionDevice` does not change the other two results

### Requirement: Routing configuration changes take effect by effective date with no deployment

Effective dates MUST be honoured at the resolution instant, so a scheduled routing rule takes effect without a deployment, and adding a new vendor for an existing capability MUST be satisfiable by a capability adapter plus a routing rule alone. A routing change MUST NOT require a change to any capability definition or call pattern.

#### Scenario: A scheduled rule takes effect at its effective instant

- **WHEN** an integration engineer creates a routing rule for capability `provisionDevice`, condition `{"vendor": "BETA"}`, priority 10, adapterId `ca-beta-provision` and effectiveFrom `2027-01-01T00:00:00Z`
- **THEN** a resolution before `2027-01-01T00:00:00Z` reports `manual`, and a resolution from `2027-01-01T00:00:00Z` onwards reports adapter `ca-beta-provision` on its registered system and operation, with no deployment performed

#### Scenario: A new vendor adapter is onboarded through adapter and routing configuration only

- **GIVEN** capability `activateService` is registered, system `vendor-b` is registered with operation `activateService` and an active mapping, and capability definition `activateService` is unchanged
- **WHEN** an integration engineer creates adapter `ca-vendor-b-activate` for capability `activateService`, systemId `vendor-b` and operation `activateService`, and creates a routing rule with capability `activateService`, condition `{"vendor": "VENDOR-B"}`, priority 10, adapterId `ca-vendor-b-activate` and effectiveFrom `2026-12-01T00:00:00Z`
- **THEN** resolution for capability `activateService` and context `{"vendor": "VENDOR-B"}` at `2026-12-15T10:00:00Z` reports automated adapter `ca-vendor-b-activate` on system `vendor-b` operation `activateService`, with no change to the capability definition and no deployment

#### Scenario: A scheduled routing rule swaps the adapter from its effective instant

- **GIVEN** capability `activateService` has an effective rule with condition `{"productSpecificationId": "ps-1"}`, priority 20, adapterId `ca-vendor-a-activate` and effectiveFrom `2026-01-01T00:00:00Z`
- **WHEN** an integration engineer creates a rule for capability `activateService` with the same condition `{"productSpecificationId": "ps-1"}`, priority 10, adapterId `ca-vendor-b-activate` and effectiveFrom `2027-01-01T00:00:00Z`
- **THEN** resolution for context `{"productSpecificationId": "ps-1"}` at `2026-12-31T23:59:59Z` reports adapter `ca-vendor-a-activate`
- **AND WHEN** resolution runs at `2027-01-01T00:00:00Z`
- **THEN** it reports adapter `ca-vendor-b-activate`, with no deployment performed

### Requirement: Capability and routing configuration creation is idempotent

Creating a capability definition, a capability adapter or a routing rule MUST accept an `Idempotency-Key` header. Re-submitting the same request with the same key MUST return the original status and resource identity and MUST NOT create a second entry or version; different keys with identical content MUST create separate entries where the resource type allows it.

#### Scenario: Re-submitting an adapter creation with the same key returns the original

- **GIVEN** a capability adapter creation with `Idempotency-Key` `key-1` returned status 201 with adapter id `ca-1`
- **WHEN** the request is re-submitted with `key-1`
- **THEN** the response carries adapter id `ca-1` and exactly one adapter exists

#### Scenario: Different keys create separate adapters

- **WHEN** two identical capability adapter creations are submitted with `Idempotency-Key` `key-2` and `Idempotency-Key` `key-3` respectively
- **THEN** two distinct adapters exist with different ids
