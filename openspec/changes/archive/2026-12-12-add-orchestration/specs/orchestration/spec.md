# Spec Delta: orchestration

## MODIFIED Requirements

### Requirement: An orchestration plan is built from decomposition and patterns and stored

For each service order, the component SHALL build and persist an orchestration plan: the dependency graph of plan items produced by expanding each service item's published fulfillment pattern, including per-site fan-out. Each plan item MUST record its service order item, pattern version, dependencies, PONR position and due date. The plan MUST be retrievable as a graph for display.

#### Scenario: Plan is built and persisted

- **GIVEN** a service order whose service specification references a published pattern with three dependent steps
- **WHEN** plan building runs
- **THEN** a persisted plan exists with three plan items wired in the pattern's dependency order, each recording its pattern version and PONR position

#### Scenario: Multi-site fan-out produces per-site items

- **GIVEN** a service order covering three sites
- **WHEN** a pattern with a per-site fan-out step is expanded
- **THEN** the plan contains one item per site for that step, each independently trackable

#### Scenario: Service-order creation event triggers plan building asynchronously

- **GIVEN** a service order `so-1` created by service ordering, whose creation event is published on the platform event hub
- **WHEN** the creation event is consumed
- **THEN** a plan exists for `so-1` and exactly one `OrchestrationPlanCreateEvent` is published with subject the plan id and extensions `orderid` and `correlationid` populated

#### Scenario: Synchronous trigger returns the original result

- **GIVEN** plan building for service order `so-1` has completed
- **WHEN** the synchronous plan-building command is submitted for `so-1`
- **THEN** the command returns the original plan and no second plan is created

#### Scenario: Duplicate creation event creates no duplicate plan

- **GIVEN** a plan for service order `so-1` exists
- **WHEN** the same service-order creation event is delivered again
- **THEN** the set of plans for `so-1` is unchanged and no further `OrchestrationPlanCreateEvent` is published

### Requirement: Each plan item runs as its own durable execution coordinated by events

Each plan item MUST execute as its own long-lived durable execution — weeks, never years — and the plan coordinator MUST be event-driven: when an item completes or fails, the coordinator updates the plan and starts newly eligible items. No execution MAY live at order level, so an order open for more than 12 months MUST keep making progress and remain trackable.

#### Scenario: Completing an item starts its dependents

- **GIVEN** a plan with item B depending on item A
- **WHEN** item A reports completion
- **THEN** the coordinator updates the plan and starts item B, without any order-level execution existing

#### Scenario: An order open over 12 months keeps progressing

- **GIVEN** an order whose plan has been running for more than 12 months
- **WHEN** a plan item completes
- **THEN** the coordinator starts the next eligible item and the order remains trackable with no age-based closure

#### Scenario: A redelivered completion event does not double-start dependents

- **GIVEN** item A's completion event has been processed and item B has been started
- **WHEN** the same completion event is delivered again
- **THEN** item B is not started a second time and the plan state is unchanged

#### Scenario: Starting an item is idempotent

- **GIVEN** item B has been started for the current generation and attempt
- **WHEN** the coordinator processes another trigger that makes item B eligible again
- **THEN** item B is not started a second execution and its state remains running

### Requirement: Waits use callbacks with polling fallback and a one-year guardrail

A plan item that needs an external completion MUST wait for a callback correlated to the item, and MUST fall back to polling the target system when the callback is late. A plan item whose wait approaches the one-year durable-execution limit MUST persist its state and restart as a fresh execution without losing its position in the plan.

#### Scenario: Callback completes the wait

- **GIVEN** a plan item waiting for a callback from a fulfillment system
- **WHEN** the system delivers a valid completion callback correlated to the item
- **THEN** the wait resolves and the item proceeds to its next step

#### Scenario: Late callback falls back to polling

- **GIVEN** a plan item waiting for a callback whose deadline passes without one
- **WHEN** the wait times out
- **THEN** the item switches to polling the target system for its status and continues from there

#### Scenario: Polling exhausted falls out

- **GIVEN** a plan item polling after a late callback
- **WHEN** polling reaches the step timeout with no completion
- **THEN** the item fails and becomes fallout with the timeout as its failure reason

#### Scenario: Callback for an unknown item changes nothing

- **GIVEN** a completion callback arrives for an external reference with no matching wait
- **WHEN** the callback is received
- **THEN** it is stored for audit and no plan item changes state

#### Scenario: Wait near the one-year limit restarts safely

- **GIVEN** a plan item whose wait has approached the one-year durable limit
- **WHEN** the guardrail triggers
- **THEN** the item's state is persisted, a fresh execution continues the wait, and the plan shows the item as still running with no duplicated work

### Requirement: PONR governs cancellation and amendment of plan items

A plan item MUST honour its point of no return: items before PONR MUST accept control callbacks to cancel or amend in place when the coordinator processes a revision or cancellation, running their compensations in reverse order on cancellation; items past PONR MUST NOT be changed in place — the coordinator MUST instead create follow-on items to realize the change, or the amendment MUST be rejected with a TMF-shaped report explaining why.

#### Scenario: Pre-PONR item is cancelled in place

- **GIVEN** a running plan item before PONR and a cancellation for its service order
- **WHEN** the coordinator processes the cancellation
- **THEN** the item receives a cancel control callback, stops, and the plan reflects the cancellation

#### Scenario: Pre-PONR cancellation runs compensations in reverse order

- **GIVEN** a running plan item before PONR whose pattern declares compensations for two of its completed steps
- **WHEN** the cancellation is processed
- **THEN** the compensations run in reverse order and the item ends in a compensated or cancelled state

#### Scenario: Post-PONR amendment creates follow-on work

- **GIVEN** a plan item past PONR and an amendment affecting it
- **WHEN** the coordinator processes the amendment
- **THEN** the existing item is unchanged and follow-on items are created to realize the amended outcome, or the amendment is rejected with a report

#### Scenario: Post-PONR cancellation is reported, not silently dropped

- **GIVEN** a plan item past PONR and a cancellation for its service order
- **WHEN** the coordinator processes the cancellation
- **THEN** the item is not cancelled in place and the situation is reported for follow-on handling

### Requirement: Jeopardy is raised on timers and visible

The component SHALL raise jeopardy on a plan item or order when a step timer or a scheduled check indicates it is at risk of missing its due date, and jeopardy MUST be visible in the order's status projection and to order operations. Jeopardy MUST clear when the item recovers or the due date is met, and raising or clearing MUST be published as an event.

#### Scenario: At-risk item raises jeopardy

- **GIVEN** a plan item whose remaining time budget falls below its due-date threshold
- **WHEN** the jeopardy timer evaluates it
- **THEN** jeopardy is raised on the item and its order, visible in the status projection

#### Scenario: Jeopardy clears on recovery

- **GIVEN** an item in jeopardy
- **WHEN** the item completes within its due date
- **THEN** jeopardy is cleared on the item and its order

#### Scenario: Scheduled check raises jeopardy for items without timers

- **GIVEN** a plan item with no step jeopardy timer whose due date has passed the risk threshold
- **WHEN** the scheduled jeopardy check runs
- **THEN** jeopardy is raised on the item and its order

#### Scenario: Jeopardy transitions are published

- **GIVEN** jeopardy is raised on item `pi-1` of order `po-1`
- **WHEN** the raise is committed
- **THEN** exactly one `PlanJeopardyRaisedEvent` is published with subject `pi-1` and extensions `orderid` `po-1` and `correlationid` populated
- **AND WHEN** jeopardy later clears on `pi-1`
- **THEN** exactly one `PlanJeopardyClearedEvent` is published with the same subject and extensions

### Requirement: Failed items become fallout with human actions

When a plan item exhausts its step retries, it MUST become fallout: a task visible to order operations carrying the failure reason. Order operations SHALL be able to retry the item, skip it, or trigger its compensations (saga, only before PONR), and each action MUST be reflected in the plan and published as an event. Retries MUST be layered — durable step retries, then event redelivery, then fallout — and the same failure MUST NOT be retried in two layers at once.

#### Scenario: Exhausted retries create a fallout task

- **GIVEN** a plan item whose step retries are exhausted
- **WHEN** the failure is recorded
- **THEN** a fallout task exists for order operations naming the item and the failure reason, and exactly one `PlanItemFalloutEvent` is published with subject the item id and extensions `orderid` and `correlationid` populated

#### Scenario: Operator retries a fallout item

- **GIVEN** a fallout task for a failed item
- **WHEN** order operations retries it
- **THEN** the item re-runs from its failed step, the plan reflects the retry, and an event is published

#### Scenario: Operator skips a fallout item

- **GIVEN** a fallout task for a failed item with dependent items pending
- **WHEN** order operations skips it
- **THEN** the item is marked skipped, its dependents become eligible to start, and an event is published

#### Scenario: Duplicate fallout action returns the original result

- **GIVEN** a retry action with `Idempotency-Key` `key-1` was accepted for item `pi-1`
- **WHEN** the same action is re-submitted with `key-1`
- **THEN** the original result is returned and the item is not restarted twice

#### Scenario: Action on an unknown fallout task is rejected

- **WHEN** order operations submits an action for a fallout task id that does not exist
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Status comes from event-fed projections

Order, plan and plan-item status shown to users MUST be served from projections fed by events, and MUST NOT be computed by querying durable executions. A projection update MUST be idempotent under event redelivery, and the projections MUST expose the plan graph, item states, jeopardy flags and fallout tasks that order operations and customer-facing screens consume.

#### Scenario: Status reflects events, not execution queries

- **WHEN** a client requests the status of an order whose plan items have been completing
- **THEN** the status is served from the projection, and redelivering an already-processed event does not change it

#### Scenario: Projection update is idempotent

- **GIVEN** a projection consumer has processed event `e-1`
- **WHEN** event `e-1` is delivered again
- **THEN** the projection state is unchanged

#### Scenario: Plan graph is served from the projection

- **WHEN** a client requests the plan graph for order `po-1`
- **THEN** the graph with item states, dependencies, jeopardy flags and fallout tasks is returned from the projection, without querying any execution

## ADDED Requirements

### Requirement: Order state is rolled up from plan-item states

The component SHALL report plan progress upstream so product and service orders follow the TMF622 and TMF641 state machines: any item running or waiting implies `inProgress`; all items completed implies `completed`; items failed with no work left implies `partial` or `failed`; a hold freezes progress. Reports MUST be idempotent, and a report MUST NOT move an order against its state machine.

#### Scenario: All items complete and the order completes

- **GIVEN** a plan whose items all complete
- **WHEN** the final completion is reported upstream
- **THEN** the product order is in state `completed` and no item remains running or waiting

#### Scenario: Failed items with no work left yield a partial order

- **GIVEN** a plan where two items have failed, one completed, and no work remains
- **WHEN** the failure is reported upstream
- **THEN** the product order reaches `partial` or `failed`, and the situation is reported rather than silently completed

#### Scenario: A hold freezes progress

- **GIVEN** a hold on an order whose plan has eligible pending items
- **WHEN** an item completes while the hold is in place
- **THEN** no new item is started until the hold is released

#### Scenario: A redelivered progress report changes nothing

- **GIVEN** a progress report that advanced an order to `inProgress` has been applied
- **WHEN** the same report is delivered again
- **THEN** the order state remains `inProgress` and no further state-change event is published for that report

### Requirement: Amendments diff against the running plan

On a revision of an in-flight order, the component SHALL diff the revision against the running plan and increment the plan generation: unchanged items MUST be untouched, new items MUST be added as pending, items before PONR MUST be amended or cancelled in place via control callbacks, and changes past PONR MUST be realized as follow-on items or rejected with a TMF-shaped report. The diff MUST be auditable.

#### Scenario: Revision adds a site

- **GIVEN** a running plan and a revision adding one site to an existing item
- **WHEN** the revision is processed
- **THEN** new per-site items are added as pending with their dependencies, existing items are untouched, and the plan generation is incremented

#### Scenario: Pre-PONR change amends in place

- **GIVEN** a running item before PONR and a revision changing its characteristics
- **WHEN** the revision is processed
- **THEN** the item receives an amend control callback and continues with the amended inputs

#### Scenario: Post-PONR change is realized or rejected

- **GIVEN** an item past PONR and a revision affecting it
- **WHEN** the revision is processed
- **THEN** the item is unchanged and either follow-on items are created or the revision is rejected with a TMF-shaped error report naming the item

#### Scenario: Duplicate revision notification changes nothing

- **GIVEN** a revision notification has been applied to the plan
- **WHEN** the same notification is redelivered
- **THEN** the plan generation and items are unchanged and no further event is published

#### Scenario: Sync and async entries share one result

- **GIVEN** a revision has been processed from the hub's revision notification
- **WHEN** the synchronous amendment command is submitted for the same revision
- **THEN** the original result is returned and the plan is not diffed twice

### Requirement: Cancellation stops the plan

When a cancellation for a service order is accepted — consumed from the platform event hub or submitted synchronously — the component SHALL stop the plan: pending items MUST be cancelled, running items before PONR MUST receive a cancel control callback and run their compensations, and items past PONR MUST be reported rather than silently cancelled. The plan MUST end in a cancelled state visible in the projection, traceable to the cancellation request.

#### Scenario: Cancellation before any item starts

- **GIVEN** a plan whose items are all pending
- **WHEN** the cancellation is processed
- **THEN** every item is cancelled, no execution is started, and the plan shows cancelled

#### Scenario: Cancellation mid-flight

- **GIVEN** a running item before PONR and pending items
- **WHEN** the cancellation is processed
- **THEN** the running item receives a cancel control callback and ends compensated or cancelled, pending items are cancelled, and the plan reflects the cancellation

#### Scenario: Duplicate cancellation changes nothing

- **GIVEN** a cancellation has been processed for a plan
- **WHEN** the same cancellation event is redelivered
- **THEN** the plan state is unchanged and no further event is published

### Requirement: Plans and plan items are exposed as TMF701 resources with TMF630 retrieval

The component SHALL expose each orchestration plan as a TMF701 process-flow resource and each plan item as a TMF701 job resource, following TMF630 conventions: read by id, collection retrieval with `offset`/`limit` paging, `X-Total-Count` and `X-Result-Count` headers, `fields=` attribute selection and filtering by order id and state. Unknown ids MUST return a TMF-shaped 404. The plan view MUST include the dependency graph, item states, PONR positions, jeopardy flags and pattern version.

#### Scenario: Read plan by id returns the graph

- **GIVEN** a plan exists for order `po-1`
- **WHEN** a client reads the process flow by id
- **THEN** the response contains the items with their dependencies, states, pattern version and PONR positions, with non-empty `id`, `href` and `@type`

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more plans exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** the response returns at most 10 items and headers `X-Total-Count` and `X-Result-Count` consistent with the query

#### Scenario: Collection is filterable by order

- **GIVEN** plans exist for orders `po-1` and `po-2`
- **WHEN** a client requests the collection filtered by order id `po-1`
- **THEN** every returned item belongs to `po-1` and no item of `po-2` is returned

#### Scenario: Unknown id returns 404

- **WHEN** a client reads a plan id that does not exist
- **THEN** the response has status 404 with a TMF-shaped error body whose `code` and `reason` are non-empty

### Requirement: Orchestration publishes its events in the platform convention

Every plan or plan-item state change, fallout, jeopardy raise or clear, and milestone MUST publish exactly one event on the platform event hub in the platform CloudEvents convention: type `galaxy.orchestration.<EventType>`, subject the affected resource id, extensions `correlationid` and `orderid` populated, committed in the same transaction as the change. A rejected command MUST publish nothing.

#### Scenario: Item completion publishes exactly one event

- **WHEN** item `pi-1` of order `po-1` completes
- **THEN** exactly one `PlanItemStateChangeEvent` is published with subject `pi-1`, state `completed`, and extensions `orderid` `po-1` and `correlationid` populated

#### Scenario: Plan completion publishes exactly one event

- **WHEN** the last item of a plan completes
- **THEN** exactly one `OrchestrationPlanStateChangeEvent` is published with the plan as subject and state `completed`

#### Scenario: A milestone step publishes a milestone event

- **GIVEN** a pattern defines a milestone on step `activate-security`
- **WHEN** the plan item for that step completes
- **THEN** exactly one `PlanMilestoneReachedEvent` is published naming the milestone

#### Scenario: A rejected command publishes nothing

- **WHEN** an amendment is rejected with a TMF-shaped error
- **THEN** no event is published

### Requirement: Orchestration commands and reads require orchestration authorization

Submitting plan-building triggers, amendments, cancellations, holds and fallout actions MUST require an authenticated caller authorized for orchestration commands; reading plans, plan items, projections and fallout tasks MUST require a distinct authorization for orchestration reads. A missing or invalid token MUST be rejected with status 401; an authenticated caller without the applicable authorization MUST be rejected with status 403, each with a TMF-shaped error body and no state change.

#### Scenario: Unauthenticated command is rejected

- **WHEN** a client without a token submits a plan-building command
- **THEN** the response has status 401 with a TMF-shaped error body whose `code` and `reason` are non-empty, and no plan is created

#### Scenario: Caller without orchestration authorization is forbidden

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller submits a valid amendment command
- **THEN** the response has status 403 with a TMF-shaped error body, and the plan is unchanged

#### Scenario: Authorized caller is accepted

- **GIVEN** an authenticated caller authorized for orchestration
- **WHEN** the caller submits a valid amendment command for an in-flight order
- **THEN** the command succeeds and the plan is diffed against the revision

#### Scenario: Caller without read authorization cannot read

- **GIVEN** an authenticated caller holding only the customer-project-manager role
- **WHEN** the caller reads the plan collection, a plan by id, order-status projections or fallout tasks
- **THEN** each response has status 403 with a TMF-shaped error body and no plan, item, projection or fallout data is returned

#### Scenario: Caller authorized for reads can read

- **GIVEN** an authenticated caller authorized for orchestration reads
- **WHEN** the caller reads the plan collection
- **THEN** the response is 200 with the plans matching the caller's filters

### Requirement: New products need catalog data and patterns, not code

A plan MUST be buildable for any service specification whose published fulfillment pattern is valid, with no code change or redeployment: a newly published pattern version and an order citing it MUST produce a plan from that version, while in-flight plans keep their original pattern version.

#### Scenario: New pattern drives a new plan without deploy

- **GIVEN** pattern version 2 is published for service specification `ss-1`
- **WHEN** a new order citing `ss-1` is decomposed and plan building runs
- **THEN** its plan is built from version 2 with no redeployment, and reading the plan reports pattern version 2

#### Scenario: In-flight plan keeps its pattern version

- **GIVEN** a plan built from pattern version 1
- **WHEN** pattern version 2 is published while the plan is running
- **THEN** the running plan continues to resolve and execute its items from version 1