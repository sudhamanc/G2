# Spec Delta

## ADDED Requirements

### Requirement: Capability call steps resolve to an adapter at plan-item creation

A plan item whose pattern call step invokes a capability (a capability name from the integration hub's registry instead of a fixed system operation) SHALL resolve its target when the item is created, using the capability and the order context: customer, product specification, site region and vendor when present. The item MUST record the capability, the adapter kind (`automated` or `manual`), and for an automated adapter the adapter id, routing-rule id, system id and operation.

#### Scenario: An automated capability call resolves by order context

- **GIVEN** a published fulfillment pattern for service specification `ss-sdwan` whose call step `activate` invokes capability `activateService`, and an effective routing rule for `activateService` with conditions `{"vendor": "ACME", "region": "US"}` targeting adapter `ca-acme-activate` on system `acme-fulfillment`, operation `activateService`
- **WHEN** plan building runs for a service order whose item carries customer `cust-1`, product specification `ps-sdwan-100`, site country `US` and vendor `ACME`
- **THEN** the plan item for step `activate` records capability `activateService`, adapter kind `automated`, adapter id `ca-acme-activate`, the routing-rule id, system id `acme-fulfillment` and operation `activateService`, and its execution invokes that system operation through the integration hub

#### Scenario: Order context selects between vendor adapters

- **GIVEN** effective routing rules for capability `activateService`: condition `{"vendor": "ACME"}` priority 10 targeting `ca-acme-activate`, and condition `{"vendor": "BETA"}` priority 20 targeting `ca-beta-activate`
- **WHEN** plan building runs for two service orders whose items carry vendor `ACME` and vendor `BETA` respectively
- **THEN** the `ACME` order's item resolves to `ca-acme-activate` and the `BETA` order's item resolves to `ca-beta-activate`

#### Scenario: Fixed-system call steps keep working unchanged

- **GIVEN** a published pattern whose call step targets fixed system `oso` and operation `createDesign`
- **WHEN** plan building runs for a service order using that pattern
- **THEN** the plan item records no capability or adapter kind and invokes `oso` operation `createDesign` as before

#### Scenario: A second vendor is onboarded without a workflow change

- **GIVEN** a published pattern version 2 for service specification `ss-sdwan` whose call step invokes capability `activateService`, with routing rules mapping vendor `ACME` to `ca-acme-activate` and vendor `BETA` to `ca-beta-activate`
- **WHEN** plan building runs for a vendor `BETA` order that cites the same published pattern version 2
- **THEN** its capability item resolves to `ca-beta-activate`, the plan still reports pattern version 2 with unchanged steps, and no new pattern, catalog entry or deployment is required

### Requirement: Plan building rejects unregistered capabilities and resolves deterministically

Synchronous plan building MUST reject a pattern step invoking an unregistered capability with a TMF-shaped 400 naming it, storing no plan and publishing no event; the asynchronous plan build from the service-order creation event MUST log that rejection and acknowledge the event with no redelivery, storing no plan and publishing no event. For the same capability, context and routing rules, resolution MUST yield the same adapter, and both entries MUST resolve identically for valid capabilities.

#### Scenario: The synchronous trigger rejects an unregistered capability with a 400

- **GIVEN** a published pattern containing a step that invokes capability `teleportCustomer`, which is not registered in the capability registry
- **WHEN** the synchronous plan-building trigger is submitted for a service order using that pattern
- **THEN** the response has status 400 with a TMF-shaped error body naming `teleportCustomer`, no plan is stored, and no `OrchestrationPlanCreateEvent` is published

#### Scenario: The asynchronous plan build logs an unregistered capability and acknowledges the event

- **GIVEN** the same published pattern containing a step that invokes capability `teleportCustomer` and a service order whose creation event is delivered from the platform event hub
- **WHEN** the coordinator's plan build runs and finds capability `teleportCustomer` unregistered
- **THEN** the rejection is logged as a TMF-shaped error naming `teleportCustomer`, the event is acknowledged with no redelivery, no plan is stored, and no `OrchestrationPlanCreateEvent` is published

#### Scenario: Synchronous and asynchronous plan building resolve to the same adapter

- **GIVEN** service order `so-1` whose pattern invokes capability `activateService` and an effective routing rule matching its order context
- **WHEN** plan building runs from the platform event hub's service-order creation event for `so-1` and then the synchronous plan-building trigger is submitted for `so-1`
- **THEN** the single plan's item records the same resolved capability target from both entries, and the synchronous call returns the original plan without a second resolution

#### Scenario: Identical context resolves to the same adapter

- **GIVEN** two service orders whose items share the same customer, product specification, site region and vendor context and the same effective routing rules
- **WHEN** plan building runs for each order
- **THEN** both capability items record the same adapter id, routing-rule id, system id and operation

### Requirement: A plan item keeps its resolved routing for its lifetime

A plan item's resolved capability target MUST NOT change after the item is created. A routing configuration change, including an effective-dated rule, applies only to plan items created at or after the rule's effective instant. Plan items added by an accepted amendment resolve when they are added using the rules effective then; existing items and PONR rules are unchanged.

#### Scenario: An in-flight item keeps manual routing after an automated route takes effect

- **GIVEN** plan item `pi-3` created on `2026-12-20T00:00:00Z` resolved capability `provisionDevice` to the manual adapter because no rule matched its context
- **WHEN** a routing rule for that capability and context targeting adapter `ca-acme-provision` takes effect at `2027-01-01T00:00:00Z`
- **THEN** `pi-3` continues to run as a manual task and reads with adapter kind `manual`
- **AND WHEN** plan building runs on `2027-01-02T00:00:00Z` for a new order with the same context
- **THEN** that order's plan item resolves capability `provisionDevice` to adapter `ca-acme-provision`

#### Scenario: An amendment-added item resolves with the routing effective at addition

- **GIVEN** plan `plan-1` built on `2026-12-15T00:00:00Z` with item `pi-1` resolved to the manual adapter for capability `provisionDevice`
- **WHEN** an amendment accepted on `2027-01-02T00:00:00Z` adds a site and creates item `pi-9` for the same capability, and an automated rule effective `2027-01-01T00:00:00Z` matches `pi-9`'s context
- **THEN** `pi-1` keeps its manual resolution, `pi-9` resolves to the automated adapter, and the plan generation increments

#### Scenario: A past-PONR change leaves the resolved routing unchanged

- **GIVEN** plan item `pi-4` past PONR resolved to adapter `ca-acme-activate`
- **WHEN** an amendment attempts to change it in place
- **THEN** the amendment is rejected with a TMF-shaped error naming `pi-4`, and `pi-4`'s adapter kind, adapter id and routing-rule id are unchanged

### Requirement: Resolved capability routing is exposed on plan-item reads

Reading a plan item MUST report its capability and resolved target: `capability`, `adapterKind` (`automated` or `manual`), `adapterId`, `routingRuleId`, `systemId` and `operation` for an automated adapter, and `manualTaskId` for a manual adapter. Fixed-system call steps report no capability or adapter kind. Reads remain subject to the orchestration read authorization.

#### Scenario: An automated item read reports its capability and adapter

- **GIVEN** plan item `pi-1` resolved to adapter `ca-acme-activate` on system `acme-fulfillment`, operation `activateService`, by routing rule `route-1`
- **WHEN** an authorized caller reads `pi-1`
- **THEN** the response has status 200 and reports `capability` `activateService`, `adapterKind` `automated`, `adapterId` `ca-acme-activate`, `routingRuleId` `route-1`, `systemId` `acme-fulfillment` and `operation` `activateService`

#### Scenario: A manual item read reports manual kind and its task

- **GIVEN** plan item `pi-7` resolved to the manual adapter and manual task `mt-7` exists for it
- **WHEN** an authorized caller reads `pi-7`
- **THEN** the response has status 200 and reports `capability` `provisionDevice`, `adapterKind` `manual` and `manualTaskId` `mt-7`, with no adapter id, routing-rule id, system id or operation

#### Scenario: A caller without orchestration read authorization cannot read resolved routing

- **GIVEN** plan item `pi-1` resolved to adapter `ca-acme-activate`
- **WHEN** an authenticated caller holding only the customer-project-manager role reads `pi-1`
- **THEN** the response has status 403 with a TMF-shaped error body, and no capability, adapter or routing-rule data is returned

### Requirement: Manual fallback runs a capability as a manual task

When a plan item resolves to the manual adapter, the component SHALL run it as a manual task exposed to order operations as a `manualTask` resource with `id`, `href`, `@type`, state (`open`, `completed` or `cancelled`), plan-item, order and site references, the capability and the order item's characteristics, and MUST NOT call any external system. The item enters `waiting`; its pattern version, steps, dependencies, retry, timeout, jeopardy and PONR rules are unchanged.

#### Scenario: A capability with no matching route becomes a manual task

- **GIVEN** a plan item `pi-7` whose pattern call step invokes capability `provisionDevice`, and no routing rule matches its vendor context
- **WHEN** the plan item runs
- **THEN** `pi-7` enters state `waiting` with adapter kind `manual`, a manual task `mt-7` exists in state `open` for order operations carrying capability `provisionDevice`, the order, item and site references and characteristics `{"model": "X100"}`, no external system is called, and the plan still reports the pattern's original version and steps

#### Scenario: Manual fallback is resolved per capability within one plan

- **GIVEN** a plan whose items invoke `provisionDevice` and `activateService` for the same vendor context, where `activateService` has an effective routing rule to adapter `ca-beta-activate` on system `beta-fulfillment` and `provisionDevice` has none
- **WHEN** the plan runs
- **THEN** the `activateService` item calls system `beta-fulfillment` through the integration hub while the `provisionDevice` item waits on manual task `mt-7`, and the plan's steps and dependencies remain those of the published pattern

#### Scenario: Manual task creation publishes exactly one state-change event

- **GIVEN** the transition of plan item `pi-7` of order `po-1001` to `waiting` with manual task `mt-7` commits with correlation id `corr-7`
- **WHEN** the transition is committed
- **THEN** exactly one `PlanItemStateChangeEvent` is published with subject `pi-7`, state `waiting`, payload naming capability `provisionDevice` and adapter kind `manual`, and extensions `orderid` `po-1001` and `correlationid` `corr-7`

### Requirement: Manual task completion captures completion data and advances the plan

Completing an open manual task SHALL require a non-empty `completionData` object, record it on the plan item, mark the task and item completed, make dependent items eligible, and publish exactly one `PlanItemStateChangeEvent` with state `completed`. The workflow MUST continue with the same pattern version and steps as after an automated call. Completion data MUST be stored on the item and MUST NOT appear in logs or published events.

#### Scenario: Completing a manual task records data and starts dependents

- **GIVEN** open manual task `mt-7` for waiting plan item `pi-7` resolved to the manual adapter for capability `provisionDevice`, with dependent item `pi-8` pending
- **WHEN** an order-operations caller with orchestration command authorization completes `mt-7` with `Idempotency-Key` `key-7` and completion data `{"serialNumber": "SN-12345"}`
- **THEN** the response has status 200, `mt-7` reports state `completed`, reading `pi-7` reports state `completed` with the recorded completion data `{"serialNumber": "SN-12345"}`, `pi-8` becomes eligible and is started by the plan coordinator, the plan still reports the same pattern version and steps, and exactly one `PlanItemStateChangeEvent` is published with subject `pi-7`, state `completed`, extensions `orderid` and `correlationid` populated, and a payload that does not contain the completion data value

### Requirement: Manual task completion commands are validated, authorized and idempotent

Completing a manual task MUST require orchestration command authorization: a missing or invalid token yields 401 and a caller holding only the customer-project-manager role 403, each TMF-shaped with no change. Missing or empty `completionData` is a 400; an unknown task id is a 404; completing a task that is not open is a 409. Completion MUST accept `Idempotency-Key`: re-submission with the same key returns the original result without a second completion or event; rejections publish nothing.

#### Scenario: Missing or empty completion data is rejected

- **WHEN** an authorized order-operations caller completes `mt-7` with no `completionData` and separately with `{}`
- **THEN** each response has status 400 with a TMF-shaped error body whose `code` and `reason` are non-empty, `mt-7` remains open, `pi-7` remains waiting, and no event is published

#### Scenario: Unauthenticated completion is rejected

- **WHEN** a caller without a valid access token submits completion for manual task `mt-7`
- **THEN** the response has status 401 with a TMF-shaped error body, and the task and item are unchanged

#### Scenario: A caller without orchestration command authorization is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller completes manual task `mt-7` with valid completion data
- **THEN** the response has status 403 with a TMF-shaped error body, `mt-7` remains open, `pi-7` remains waiting, and no event is published

#### Scenario: Completing an unknown manual task returns a TMF 404

- **WHEN** an authorized caller completes manual task id `mt-does-not-exist`
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

#### Scenario: Re-submission with the same key returns the original result

- **GIVEN** completion of `mt-7` with `Idempotency-Key` `key-7` succeeded, `pi-7` completed and dependent `pi-8` started
- **WHEN** the same completion is re-submitted with `key-7`
- **THEN** the response is the original status 200 result, `mt-7` remains completed, `pi-8` is not started a second time, and exactly one completion `PlanItemStateChangeEvent` exists for `pi-7`

#### Scenario: Completing a task that is not open is a conflict

- **GIVEN** manual task `mt-7` is already completed
- **WHEN** completion is submitted with a new `Idempotency-Key` `key-8` and valid completion data
- **THEN** the response has status 409 with a TMF-shaped error body, no state changes, and no event is published

### Requirement: Manual tasks follow plan-item timing, jeopardy, fallout and cancellation rules

A manual task item MUST keep its pattern step's timeout and jeopardy-after policy: when the jeopardy threshold passes without completion, jeopardy is raised on the item and its order; when the step timeout elapses without completion, the item becomes fallout with the timeout reason. Cancellation before PONR cancels the waiting item and its manual task; a waiting item past PONR is not cancelled and is reported per the existing rule.

#### Scenario: A waiting manual task raises jeopardy when its threshold passes

- **GIVEN** waiting manual-task item `pi-7` of order `po-1001` with jeopardy-after `P7D` and no completion
- **WHEN** the jeopardy check finds the threshold passed
- **THEN** jeopardy is raised on `pi-7` and its order, visible in the status projection, and exactly one `PlanJeopardyRaisedEvent` is published with subject `pi-7` and extensions `orderid` `po-1001` and `correlationid` populated

#### Scenario: A manual task whose timeout elapses becomes fallout

- **GIVEN** waiting manual-task item `pi-7` of order `po-1001` whose step timeout elapses without completion
- **WHEN** the timeout is recorded
- **THEN** `pi-7` becomes fallout with the timeout as its failure reason, a fallout task exists for order operations naming `pi-7`, and exactly one `PlanItemFalloutEvent` is published with subject `pi-7` and extensions `orderid` and `correlationid` populated

#### Scenario: Cancellation before PONR cancels a waiting manual task

- **GIVEN** a plan with waiting manual-task item `pi-7` before PONR and manual task `mt-7` in state `open`
- **WHEN** cancellation for the service order is processed
- **THEN** `pi-7` is cancelled, `mt-7` reports state `cancelled`, and a completion submission for `mt-7` is rejected with a 409 TMF-shaped error, changing nothing

#### Scenario: Cancellation past PONR reports a waiting manual task

- **GIVEN** waiting manual-task item `pi-7` past PONR with manual task `mt-7` in state `open`
- **WHEN** cancellation for the service order is processed
- **THEN** `pi-7` is not cancelled in place, the situation is reported for follow-on handling, and `mt-7` remains open and completable
