# Spec Delta

## ADDED Requirements

### Requirement: Order-operations screen shows an order's plan graph from status projections

Galaxy Studio SHALL provide an order-operations screen where an order-operations user can pick an order from the plan projection list or open it by order identifier, and see the order's rolled-up status (plan state, jeopardy, item counts) and its plan graph — every plan item with step name, state, dependencies, point-of-no-return marker and the plan's generation — rendered only from event-fed status projections, never from workflow execution history.

#### Scenario: Selecting an order from the plan list opens its plan graph

- **GIVEN** the plan projection lists `po-1` (plan state `active`, no jeopardy) and `po-2` (plan state `active`, jeopardy raised)
- **WHEN** order-operations user `ops-1` opens the order-operations screen and selects `po-1`
- **THEN** the list shows both orders with their plan state and jeopardy, and the screen shows `po-1`'s plan graph

#### Scenario: Plan graph shows items, dependencies, states, point of no return and generation

- **GIVEN** order `po-1` has plan generation 2 with item `pi-1` `completed`, `pi-2` `waiting` with a point-of-no-return marker and jeopardy raised, and `pi-3` `pending` depending on `pi-2`; and the order-status projection reports plan state `active`, jeopardy raised, 3 items total, 1 completed and 0 failed
- **WHEN** `ops-1` opens order `po-1`
- **THEN** the screen shows plan state `active`, jeopardy on the order, 3 items total with 1 completed and 0 failed, each item's state as a label with an icon (`pi-1` completed, `pi-2` waiting, `pi-3` pending), the dependency of `pi-3` on `pi-2`, the point-of-no-return marker on `pi-2`, and plan generation 2

#### Scenario: Status is read from status projections only

- **WHEN** `ops-1` opens order `po-1`
- **THEN** the screen's requests are limited to the order's status-projection reads (plan, plan items, order status and fallout tasks), no workflow execution history is requested, and the displayed states equal the projection responses

### Requirement: Order-operations screen gates access and reports load failures

The order-operations screen SHALL be usable only by users holding the order-operations role or the platform admin role. A user without that role SHALL see an access-refused message and no order, plan or fallout data; a platform refusal with status 403 SHALL render as access refused with the reason and correlation id; a projection failure SHALL render an error state with the failure's correlation id and a retry action; an order with no plan SHALL render a not-found state.

#### Scenario: User without the order-operations role is refused with no data

- **GIVEN** user `u-2` does not hold the order-operations role or the platform admin role
- **WHEN** `u-2` navigates to the Studio order-operations screen
- **THEN** the screen shows an access-refused message and no order, plan or fallout data is displayed

#### Scenario: A platform refusal renders as access refused

- **GIVEN** `ops-1` opens order `po-1`
- **WHEN** the status-projection read is refused with status 403, reason `Forbidden` and correlation id `corr-3`
- **THEN** the screen shows an access-refused message with the reason `Forbidden` and `corr-3`, and displays no order, plan or fallout data

#### Scenario: A projection failure renders a retryable error with its correlation id

- **GIVEN** the plan projection read fails with status 503 and correlation id `corr-9`
- **WHEN** `ops-1` opens order `po-1`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, and confirming retry reads the projection again

#### Scenario: An order with no plan renders a not-found state

- **WHEN** `ops-1` opens an order identifier for which no plan and no order status exist
- **THEN** the screen shows a not-found state naming the order and no plan graph or status is fabricated

### Requirement: Plan graph, order status and fallout queue update live from events

While an order's screen is open, the plan graph, order status, jeopardy and fallout queue SHALL update in place, without a manual reload, when the events reporting those changes are delivered, with a live indicator while connected and a stale banner otherwise — including from the first load when no live connection is configured. The screen SHALL keep the last status visible and re-read the projections at most every 30 seconds, and a redelivered event SHALL NOT duplicate or regress the display.

#### Scenario: A plan-item completion updates the graph live

- **GIVEN** `ops-1` has `po-1`'s plan graph open with item `pi-2` shown `waiting`
- **WHEN** a `PlanItemStateChangeEvent` reporting `pi-2` `completed` is delivered on the live channel
- **THEN** `pi-2` is shown `completed` within a few seconds without a page reload

#### Scenario: A dependent item starting updates the graph live

- **GIVEN** `ops-1` has `po-1`'s plan graph open with `pi-3` shown `pending`
- **WHEN** a `PlanItemStateChangeEvent` reporting `pi-3` `running` is delivered on the live channel
- **THEN** `pi-3` is shown `running` without a page reload

#### Scenario: Jeopardy is raised and cleared live

- **GIVEN** `ops-1` has `po-1`'s plan graph open with no jeopardy shown
- **WHEN** a `PlanJeopardyRaisedEvent` for `pi-2` is delivered on the live channel
- **THEN** `pi-2` and the order show an in-jeopardy label and icon without a page reload
- **AND WHEN** a `PlanJeopardyClearedEvent` for `pi-2` is delivered on the live channel
- **THEN** the in-jeopardy label and icon are cleared from `pi-2` and the order

#### Scenario: A fallout event adds the item to the fallout queue live

- **GIVEN** `ops-1` has the fallout queue open with no task for `pi-7` listed and `po-1`'s plan graph open
- **WHEN** a `PlanItemFalloutEvent` for `pi-7` of `po-1` reporting reason `adapter-timeout` is delivered on the live channel
- **THEN** `pi-7` appears in the fallout queue with its step name from the plan-item projection and `adapter-timeout`, and the plan graph shows `pi-7` in fallout, without a page reload

#### Scenario: A redelivered event leaves the display unchanged

- **GIVEN** `pi-2` is shown `completed` after its state-change event was applied
- **WHEN** the same `PlanItemStateChangeEvent` is delivered again
- **THEN** `pi-2` appears once in `completed` and no other displayed state changes

#### Scenario: An event of another order changes nothing

- **GIVEN** `ops-1` has `po-1`'s plan graph open
- **WHEN** a `PlanItemStateChangeEvent` for an item of order `po-2` is delivered on the live channel
- **THEN** the displayed plan graph and order status of `po-1` are unchanged and the fallout queue shows no new or changed task

#### Scenario: A screen with no live connection shows the stale banner from first load

- **GIVEN** no live event endpoint is configured for the session
- **WHEN** `ops-1` opens order `po-1`
- **THEN** the screen loads the status from the status projections, shows the stale banner from the first load, and re-reads the projections no more often than every 30 seconds

#### Scenario: A lost live connection shows a stale banner and slow refresh

- **GIVEN** `ops-1` has `po-1`'s plan graph open while the live connection is established
- **WHEN** the live connection is lost
- **THEN** the screen shows a stale banner, keeps the last status visible and re-reads the projections no more often than every 30 seconds
- **AND WHEN** the live connection is restored
- **THEN** the live indicator shows again and updates resume

### Requirement: Fallout queue applies confirmed retry, skip and compensate actions

The order-operations screen SHALL show a global fallout queue of open fallout tasks from the fallout projection — order, plan item, step name from the plan-item projection, failure reason and attempt count — and let an order-operations user retry, skip or compensate an item only after a keyboard-operable confirmation. Actions SHALL carry an idempotency key; compensate SHALL be offered only before the point of no return; a refusal SHALL show its reason and correlation id and refresh the queue.

#### Scenario: Fallout queue lists open tasks across orders only

- **GIVEN** fallout task `ft-2` (order `po-1`, item `pi-2`, step name "Activate security", reason `adapter-timeout`, 3 attempts) and `ft-4` (order `po-2`, item `pi-4`, step name "Design connectivity", reason `callback-timeout`, 1 attempt) are open, and `ft-1` is resolved
- **WHEN** `ops-1` opens the fallout queue
- **THEN** the global queue lists `ft-2` and `ft-4` from both orders with their order, item, step name, failure reason and attempt count, and `ft-1` is not listed

#### Scenario: Retry is applied once after confirmation

- **GIVEN** fallout task `ft-2` for `pi-2` of `po-1` is open and `ops-1` has `po-1`'s plan graph open
- **WHEN** `ops-1` chooses retry for `ft-2`, confirms, and the platform accepts the action
- **THEN** the action is submitted with an idempotency key, `ft-2` leaves the open queue, `pi-2` is shown `running` when its state-change event is delivered, and the audit history records exactly one retry naming `ops-1`

#### Scenario: Dismissing the confirmation sends no action

- **GIVEN** fallout task `ft-2` is open
- **WHEN** `ops-1` chooses skip for `ft-2` and dismisses the confirmation
- **THEN** no action is submitted and `ft-2` remains in the open queue

#### Scenario: Skip releases dependent items

- **GIVEN** fallout task `ft-4` for `pi-4` of `po-2` is open, `pi-4` has a pending dependent `pi-5`, and `ops-1` has `po-2`'s plan graph open
- **WHEN** `ops-1` chooses skip for `ft-4` and confirms
- **THEN** the graph shows `pi-4` as `skipped`, `pi-5` leaves `pending` when its state-change event is delivered, and `ft-4` leaves the open queue

#### Scenario: Compensate is offered only before the point of no return

- **GIVEN** fallout task `ft-2` is for item `pi-2` before its point of no return and fallout task `ft-6` is for item `pi-6` past its point of no return
- **WHEN** `ops-1` views the actions offered for `ft-2` and for `ft-6`
- **THEN** compensate is offered for `ft-2` and not offered for `ft-6`
- **AND WHEN** `ops-1` compensates `ft-2` and confirms
- **THEN** the graph shows `pi-2` as `compensating` and then `compensated` or `cancelled` from the delivered events, and `ft-2` leaves the open queue

#### Scenario: A refused action shows the error and refreshes the queue

- **GIVEN** `ops-1` has a stale fallout queue showing `ft-2` as open and `ft-2` has already been resolved by another operator
- **WHEN** `ops-1` confirms retry for `ft-2` and the platform responds with status 409, reason `Conflict` and correlation id `corr-4`
- **THEN** the screen shows the reason `Conflict` and `corr-4` and refreshes the queue so `ft-2` is no longer listed as open

#### Scenario: A forbidden action leaves the item in fallout

- **GIVEN** fallout task `ft-2` is open and the platform refuses the action with status 403, reason `Forbidden` and correlation id `corr-5`
- **WHEN** `ops-1` confirms retry for `ft-2`
- **THEN** the screen shows the refusal reason `Forbidden` and `corr-5` and `ft-2` remains in the open queue

#### Scenario: Duplicate confirmation does not act twice

- **GIVEN** a retry for `ft-2` was accepted with idempotency key `key-1`
- **WHEN** the same confirmation is submitted again with `key-1`
- **THEN** the platform returns the original result and `pi-2` is not restarted a second time
