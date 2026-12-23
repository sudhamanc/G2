# Spec Delta

## ADDED Requirements

### Requirement: Site changes are recorded in an immutable audit trail

Every change to a project site — attribute changes, readiness or lifecycle state changes, and milestone date changes — SHALL produce an audit entry carrying entity type and id, action, actor (identity plus type: human, system or agent), timestamp, changed fields with old and new values, and the correlation id. Entries MUST be written in the same transaction as the change, MUST be append-only, and MUST NOT contain secret or PII values (PII is redacted).

#### Scenario: An address change is auditable

- **GIVEN** project `proj-1` with site `site-a`
- **WHEN** user `pm-1` changes the address of `site-a`
- **THEN** exactly one audit entry exists for `site-a` with action `update`, actor `pm-1` of type `human`, the changed address field with old and new values, a timestamp and the correlation id

#### Scenario: A readiness change is auditable

- **WHEN** the readiness state of `site-a` changes from `notReady` to `ready` as a result of an enrichment write submitted by system `cpq-sim`
- **THEN** an audit entry exists for `site-a` naming action `stateChange`, actor `cpq-sim` of type `system`, and the old and new readiness states

#### Scenario: Entries cannot be modified or deleted

- **WHEN** a caller issues any update or delete operation against a site audit entry
- **THEN** the request is refused with a TMF `Error` body and the entry is unchanged

### Requirement: Task and RAID changes are recorded in an immutable audit trail

Every change to a project task or RAID item — creation, owner assignment, status transition (including completion and closure), due-date change and recall — SHALL produce an audit entry with the same shape as site entries: entity type and id, action, actor with type, timestamp, changed fields with old and new values, correlation id. Entries are written with the change, are append-only, and a command replayed under the same `Idempotency-Key` MUST NOT produce a second entry.

#### Scenario: A task assignment is auditable

- **GIVEN** task `task-1` on project `proj-1` with no owner
- **WHEN** user `pm-2` assigns `task-1` to owner `pm-3`
- **THEN** exactly one audit entry exists for `task-1` with action `update`, actor `pm-2`, the owner field with old value empty and new value `pm-3`, and a timestamp

#### Scenario: A task completion is auditable

- **WHEN** `pm-3` moves `task-1` to status `completed`
- **THEN** an audit entry exists recording the status transition from its previous status to `completed` with actor `pm-3` and timestamp

#### Scenario: An idempotent replay does not duplicate the entry

- **GIVEN** the creation of `task-2` returned 201 under `Idempotency-Key` `k-9`
- **WHEN** the same creation request is submitted again with `k-9`
- **THEN** the original result is returned and exactly one `create` audit entry exists for `task-2`

### Requirement: Project-side audit history is queryable and scoped to assigned customers

The component SHALL expose read-only audit-history collections for sites, tasks and RAID items, queryable by entity, action, actor and time window, following TMF630 conventions (`offset`/`limit` with `X-Total-Count` and `X-Result-Count`, `fields=` selection, newest first). Reads MUST respect project scoping: a caller SHALL only receive entries for entities under customers assigned to them, and entries for other customers' entities MUST NOT be disclosed.

#### Scenario: A PM reads their site's history

- **GIVEN** `pm-1` is assigned to the customer owning project `proj-1` and site `site-a`
- **WHEN** `pm-1` requests the audit history of `site-a`
- **THEN** the response is 200 with the entries for `site-a`, newest first, and the paging headers matching the result set

#### Scenario: Another customer's history is not disclosed

- **GIVEN** `pm-1` is assigned only to the customer owning project `proj-1`
- **WHEN** `pm-1` requests the audit history of `site-b`, which belongs to a customer not assigned to `pm-1`
- **THEN** the response is 403 or 404 with a TMF `Error` body and no entries are disclosed

#### Scenario: An unauthenticated request is refused

- **WHEN** a request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no audit data is disclosed

#### Scenario: History of an unknown entity is not found

- **WHEN** a caller requests the audit history of task `task-999` that does not exist
- **THEN** the response is 404 with a TMF `Error` body