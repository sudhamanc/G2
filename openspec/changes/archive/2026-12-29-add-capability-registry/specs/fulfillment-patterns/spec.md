# Spec Delta

## ADDED Requirements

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

## MODIFIED Requirements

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
