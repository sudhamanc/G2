# Spec Delta

## ADDED Requirements

### Requirement: Plan and plan-item changes are recorded in an immutable audit trail

Every state transition of a plan or plan item SHALL produce an audit entry carrying the entity type and id, action, actor (identity plus type: human, system or agent), timestamp, old and new states, correlation id and order id. Entries MUST be written in the same transaction as the state change, MUST be append-only, and redelivery of an already-processed event MUST NOT duplicate an entry.

#### Scenario: An item completion is auditable

- **GIVEN** plan item `pi-1` of plan `plan-1` for order `po-1001` in state `running`
- **WHEN** the item's fulfillment callback moves it to `completed`
- **THEN** exactly one audit entry exists for `pi-1` recording the transition from `running` to `completed`, actor of type `system`, a timestamp, the correlation id and order id `po-1001`

#### Scenario: An event redelivery does not duplicate the entry

- **GIVEN** the completion of `pi-1` produced its audit entry
- **WHEN** the same completion event is delivered again
- **THEN** the entry count for `pi-1` remains one and the plan state is unchanged

#### Scenario: Entries cannot be modified or deleted

- **WHEN** a caller issues any update or delete operation against a plan audit entry
- **THEN** the request is refused with a TMF `Error` body and the entry is unchanged

### Requirement: Fallout operator actions and jeopardy changes are recorded with the acting operator

Operator actions on fallout items (retry, skip, compensate) and jeopardy changes (raised, cleared) SHALL each produce an audit entry naming the acting user for human actions and the failure or timer context for system-raised jeopardy. A fallout action replayed under the same `Idempotency-Key` MUST NOT produce a second entry.

#### Scenario: An operator retry is auditable

- **GIVEN** plan item `pi-2` is in fallout with failure reason `adapter-timeout`
- **WHEN** order-operations user `ops-1` retries it
- **THEN** exactly one audit entry exists for `pi-2` with action `retry`, actor `ops-1` of type `human`, a timestamp, and reference to the failure reason

#### Scenario: A skip is auditable

- **WHEN** `ops-1` skips fallout item `pi-2`
- **THEN** an audit entry records the skip with actor `ops-1`, the timestamp, and the old state `failed` and new state `skipped`

#### Scenario: System-raised jeopardy is auditable

- **WHEN** the jeopardy timer for `pi-1` fires and jeopardy is raised
- **THEN** an audit entry exists for `pi-1` with action `jeopardyRaised`, actor of type `system`, and the timer context, and no human is named

#### Scenario: A replayed fallout action does not duplicate the entry

- **GIVEN** a retry of `pi-2` under `Idempotency-Key` `key-4` was accepted for `ops-1`
- **WHEN** the same action is re-submitted with `key-4`
- **THEN** the original result is returned and exactly one `retry` audit entry exists for `pi-2`

### Requirement: Amendment diffs and PONR rejections are auditable

The revision diff against the running plan SHALL be recorded as audit entries: one entry per item affected by the revision stating whether it was untouched, added, amended in place (before PONR, with the changed fields old and new) or cancelled, and one entry per post-PONR change that was rejected with its reason. Each entry SHALL reference the plan generation the diff produced and the actor who submitted the revision.

#### Scenario: A pre-PONR amendment is auditable

- **GIVEN** order `po-1001` in flight with item `pi-1` before PONR
- **WHEN** a revision amends `pi-1`'s characteristics and adds item `pi-5`
- **THEN** audit entries exist referencing the new plan generation: one for `pi-1` stating `amended` with the changed fields old and new, and one for `pi-5` stating `added`, both naming the revision's submitting actor

#### Scenario: A post-PONR change is audited as rejected

- **GIVEN** item `pi-3` past PONR in order `po-1001`
- **WHEN** a revision attempts to amend `pi-3` in place and the amendment is rejected
- **THEN** an audit entry exists for `pi-3` stating the change was rejected with its reason, referencing the plan generation and the submitting actor

#### Scenario: Unchanged items are visibly untouched

- **WHEN** a revision affects only item `pi-1` of a plan with items `pi-1` through `pi-4`
- **THEN** the diff record identifies `pi-2`, `pi-3` and `pi-4` as untouched in the new plan generation, without fabricating field-level changes

### Requirement: Plan audit history is queryable following TMF630 conventions

The component SHALL expose read-only audit-history collections for plans and plan items, queryable by entity, action, actor, order id and time window, following TMF630 conventions (`offset`/`limit` with `X-Total-Count` and `X-Result-Count`, `fields=` selection, newest first). Reads SHALL require the same orchestration-read authorization as plan retrieval.

#### Scenario: An operator reads a plan item's history

- **WHEN** an authorized caller requests the audit history of plan item `pi-2` filtered to action `retry`
- **THEN** the response is 200 with only `retry` entries for `pi-2`, newest first, and the paging headers matching the result set

#### Scenario: History is filtered by order

- **WHEN** a caller requests the audit history filtered by order id `po-1001`
- **THEN** entries for all plans and plan items of `po-1001` are returned and entries of other orders are not

#### Scenario: A caller without orchestration authorization is refused

- **WHEN** a caller without orchestration-read authorization requests a plan audit history
- **THEN** the response is 403 with a TMF-shaped `Error` body and no entries are disclosed

#### Scenario: History of an unknown plan is not found

- **WHEN** a caller requests the audit history of plan `plan-999` that does not exist
- **THEN** the response is 404 with a TMF-shaped `Error` body