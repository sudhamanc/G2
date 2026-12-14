# Spec Delta

## ADDED Requirements

### Requirement: Order and order-item changes are recorded in an immutable audit trail

Every change to a product order or its items SHALL produce an audit entry carrying: entity type and id, action (create, update, stateChange, revise, reject), actor (identity plus type: human, system or agent), timestamp, changed fields with old and new values, the request's correlation id, and the order id. Entries MUST be written in the same transaction as the change, MUST be append-only, MUST NOT contain secret values, and PII-classified values SHALL be redacted.

#### Scenario: An item date change is auditable

- **GIVEN** product order `po-1001` with item `po-1001-item-2` in state `inProgress`
- **WHEN** user `pm-1` patches the item's requested completion date from `2027-03-01` to `2027-03-15`
- **THEN** exactly one audit entry exists for `po-1001-item-2` with action `update`, actor `pm-1` of type `human`, the field name with old value `2027-03-01` and new value `2027-03-15`, a timestamp, and the request's correlation id

#### Scenario: A PII-bearing field is redacted, not stored

- **WHEN** an order update changes a characteristic value classified as PII (for example a contact telephone number)
- **THEN** the audit entry records the field with both old and new values shown as `[redacted]`, and the real values appear nowhere in the entry

#### Scenario: Entries cannot be modified or deleted

- **WHEN** a caller issues any update or delete operation against an audit entry
- **THEN** the request is refused with a TMF `Error` body and the entry is unchanged

### Requirement: Audit entries cover sync and async intake once and only once

Audit entries SHALL be produced for orders submitted through both the synchronous and the asynchronous entry, with the submitting system recorded as the actor of type `system` for the async path. A duplicate submission — replayed with the same idempotency key or the same `externalId` — MUST return the original result and MUST NOT produce a second audit entry.

#### Scenario: An async order records the submitting system

- **WHEN** order `po-2002` is accepted through the asynchronous entry from system `cpq-sim`
- **THEN** exactly one `create` audit entry exists for `po-2002` naming actor `cpq-sim` of type `system`, with the correlation id of the accepted message

#### Scenario: A replayed submission does not duplicate the entry

- **GIVEN** order `po-1001` was created through the synchronous entry and returned 201
- **WHEN** the identical request is submitted again with the same `Idempotency-Key`
- **THEN** the second submission receives the original result, and exactly one `create` audit entry exists for `po-1001`

### Requirement: Cancellation, revision and rejection history is audited

The full TMF622 lifecycle SHALL be visible in the trail: every state transition of an order (including each step of `assessingCancellation` → `pendingCancellation` → `cancelled`), every revision of an in-flight order (with the changed items and fields per revision), and every rejection with its reason. Each entry records the actor responsible for that transition.

#### Scenario: A cancellation is fully traceable

- **WHEN** user `pm-1` cancels order `po-1001`, which moves through `assessingCancellation` and `pendingCancellation` to `cancelled`
- **THEN** the trail for `po-1001` contains one `stateChange` entry per transition with its actor and timestamp, the last naming the cancellation reason

#### Scenario: A revision records what changed

- **GIVEN** order `po-1001` in state `inProgress`
- **WHEN** a revision arrives that changes the completion date of item `po-1001-item-2` and adds item `po-1001-item-3`
- **THEN** the trail contains a `revise` entry referencing the revision, with per-item changes: the date change of item 2 (old and new values) and the addition of item 3

#### Scenario: A rejected order records its reason

- **WHEN** order `po-3003` is rejected at intake because it references an unpublished catalog version
- **THEN** a `reject` audit entry exists for `po-3003` carrying the rejection reason and the validating actor

### Requirement: Order and item audit history is queryable following TMF630 conventions

The component SHALL expose read-only audit-history collections queryable by entity (order or order item), action, actor and time window, following TMF630 conventions: `offset`/`limit` paging with `X-Total-Count` and `X-Result-Count` headers, and `fields=` attribute selection. Entries SHALL be ordered by timestamp descending. Reads SHALL require the same order-read authorization as order retrieval.

#### Scenario: An auditor retrieves an item's history

- **WHEN** an authorized caller requests the audit history of order item `po-1001-item-2` filtered to action `update`
- **THEN** the response is 200 with only `update` entries for that item, newest first, and `X-Total-Count` and `X-Result-Count` headers matching the result set

#### Scenario: History is filtered by time window

- **WHEN** a caller requests the history of order `po-1001` for the window `2027-01-01T00:00Z` to `2027-01-31T23:59Z`
- **THEN** only entries with timestamps inside that window are returned, and entries outside it are not

#### Scenario: An unauthorized caller is refused

- **WHEN** a caller without order-read authorization requests an audit history
- **THEN** the response is 403 with a TMF `Error` body and no entries are disclosed

#### Scenario: History of an unknown entity is not found

- **WHEN** a caller requests the audit history of order item `po-9999-item-9` that does not exist
- **THEN** the response is 404 with a TMF `Error` body