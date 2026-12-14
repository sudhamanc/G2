# Spec Delta

## ADDED Requirements

### Requirement: The installed base is readable from the assigned source of truth

The component SHALL provide read access to the installed base by querying the source of truth assigned for each inventory type, in the TMF637/638/639 shape. Reads SHALL be filterable by customer, site, product-specification reference and state, support `offset`/`limit` paging with totals headers, and each returned entry MUST identify its source system and read timestamp. Reads MUST NOT be served from the local projection.

#### Scenario: Read returns the live entries for a customer and site

- **GIVEN** the product inventory source of truth holds an `active` entry for customer `cust-1` at site `site-1`
- **WHEN** an authorized caller reads the installed base filtered by customer `cust-1` and site `site-1`
- **THEN** the response returns that entry in the TMF637 shape with state `active`, and names the source system and the read timestamp

#### Scenario: Reads follow the assignment switch

- **GIVEN** the product inventory assignment is switched from one registered system to another
- **WHEN** a subsequent installed-base read for the product inventory type is made
- **THEN** the read is served by the newly assigned system and no call is made to the previous one

#### Scenario: Read of an unassigned inventory type is rejected

- **GIVEN** no source of truth is assigned for resource inventory
- **WHEN** a caller reads the installed base for the resource inventory type
- **THEN** the response has status 400 with a TMF-shaped error body naming the unassigned inventory type

#### Scenario: Collection read is paginated with totals

- **GIVEN** the assigned source of truth holds more matching entries than the requested page size
- **WHEN** a client requests the installed-base collection with `offset=0` and `limit=10`
- **THEN** at most 10 entries are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Unauthenticated read is rejected

- **WHEN** an installed-base read arrives without a token
- **THEN** the response has status 401 with a TMF-shaped error body

#### Scenario: Caller without the read permission is forbidden

- **GIVEN** an authenticated caller without the required read permission
- **WHEN** the caller reads the installed base
- **THEN** the response has status 403 with a TMF-shaped error body

### Requirement: Installed-base read failures surface cleanly without projection fallback

When the assigned source of truth times out or cannot be read, an installed-base read MUST fail with a TMF-shaped 503 naming the source system and the reason. The component MUST NOT substitute stale projection data or an empty result for an unavailable source, and a retry after the source becomes readable again MUST return the current entries.

#### Scenario: Source timeout fails the read with 503

- **GIVEN** the assigned product inventory source of truth does not respond within the read timeout
- **WHEN** an installed-base read for the product inventory type is made
- **THEN** the response has status 503 with a TMF-shaped error body naming the source system, and no projection-derived entries are returned

#### Scenario: Retry after recovery returns current entries

- **GIVEN** an installed-base read failed with 503 because the source was unavailable
- **WHEN** the same read is made again after the source becomes readable
- **THEN** the response returns the current entries from the source of truth

### Requirement: Bulk adoption loads existing services into the installed base without fulfillment work

The component SHALL accept a bulk-adoption request that loads existing service entries into the assigned installed base as a lifecycle action that creates inventory only. Adoption MUST NOT create product orders, service orders, orchestration plans or fulfillment instructions. Each entry SHALL receive a result of `adopted`, `rejected` (invalid input, with reason) or `failed` (downstream rejection or exhausted retries, with a fallout item).

#### Scenario: Valid batch is adopted with no fulfillment work

- **GIVEN** a bulk-adoption request with three valid existing-service entries submitted with `Idempotency-Key` `key-1`
- **WHEN** the request is processed and the source of truth confirms each entry
- **THEN** the batch reaches state `completed`, all three entries are readable in the installed base as `active` with an adoption reference, and no product order, service order, orchestration plan or fulfillment instruction was created for them

#### Scenario: Invalid entry is rejected while valid entries proceed

- **GIVEN** a bulk-adoption request whose second entry omits a required field
- **WHEN** the batch is processed
- **THEN** the second entry's result is `rejected` with a reason naming the missing field, the other entries are adopted, and the batch reaches state `partial`

#### Scenario: Downstream rejection fails the entry with fallout

- **GIVEN** the source of truth is configured to reject adoption for a given product
- **WHEN** an entry for that product is sent and the retry policy is exhausted
- **THEN** that entry's result is `failed`, a fallout item names the entry, the target system and the rejection reason, and an authorized operator retry re-sends it with the same idempotency key

#### Scenario: Resubmission with the same key returns the original result

- **GIVEN** a bulk-adoption request with `Idempotency-Key` `key-1` was accepted and processed
- **WHEN** the same request is submitted again with `Idempotency-Key` `key-1`
- **THEN** the original batch result is returned and the entries are applied exactly once in the source of truth

#### Scenario: Cancellation before dispatch cancels the batch

- **GIVEN** a bulk-adoption request in state `accepted` whose entries have not been sent
- **WHEN** cancellation is requested
- **THEN** the batch becomes `cancelled` and no call is made to the source of truth

#### Scenario: Cancellation after dispatch is reported past the point of no return

- **GIVEN** a bulk-adoption batch whose entries have been dispatched
- **WHEN** cancellation is requested
- **THEN** the dispatched entries are not recalled and the cancellation is reported as past the point of no return

#### Scenario: Unauthenticated adoption is rejected

- **WHEN** a bulk-adoption request arrives without a token
- **THEN** the response has status 401 with a TMF-shaped error body and no batch is created

#### Scenario: Caller without the adoption permission is forbidden

- **GIVEN** an authenticated caller without the adoption permission
- **WHEN** the caller submits a bulk-adoption request
- **THEN** the response has status 403 with a TMF-shaped error body and no batch is created

### Requirement: Bulk adoption batches are TMF630-style resources with a defined state machine

Each bulk-adoption batch SHALL be a TMF630-style resource carrying `id`, `href`, `@type` and state `accepted`, `inProgress`, `completed`, `partial`, `failed` or `cancelled`, moving only along `accepted → inProgress → completed | partial | failed`, or to `cancelled` before dispatch. Batches SHALL be readable by id and as a paginated collection filterable by state.

#### Scenario: Batch carries the TMF630 resource shape

- **WHEN** a bulk-adoption batch is created and read back
- **THEN** the resource carries non-empty `id`, `href` and `@type`, and its state is one of `accepted`, `inProgress`, `completed`, `partial`, `failed` or `cancelled`

#### Scenario: Batch collection is filterable by state

- **GIVEN** adoption batches exist in states `inProgress` and `failed`
- **WHEN** a client requests the batch collection filtered by `state=failed`
- **THEN** only `failed` batches are returned, with totals headers consistent with the query

### Requirement: Adopted entries are visible to subsequent installed-base reads

Once an adopted entry is confirmed by the source of truth, it SHALL be returned by installed-base reads matching its customer, site or product-specification reference, and SHALL be referenceable as the target of a later lifecycle order. An entry whose adoption failed or was rejected MUST NOT appear as adopted.

#### Scenario: Adopted entry is returned by a filtered read

- **GIVEN** an adoption batch containing an entry for customer `cust-2` at site `site-7` has been confirmed
- **WHEN** an installed-base read filtered by customer `cust-2` is made
- **THEN** the adopted entry is returned with state `active` and its adoption reference

#### Scenario: Failed adoption does not appear as adopted

- **GIVEN** an adoption batch whose only entry for site `site-9` failed
- **WHEN** an installed-base read filtered by site `site-9` is made
- **THEN** no adopted entry for `site-9` is returned and the local projection shows no confirmed state for it

### Requirement: Adoption batch state changes are announced as events

Every bulk-adoption batch state transition SHALL be published as an `InventoryAdoptionStateChangeEvent` in the platform envelope convention: CloudEvents 1.0, type `galaxy.inventory-sync.InventoryAdoptionStateChangeEvent`, subject = batch id, `correlationid` extension populated. Confirmed entries SHALL additionally publish the per-type inventory state event carrying the batch reference, through the transactional outbox.

#### Scenario: Batch transition publishes an event

- **WHEN** a bulk-adoption batch moves from `accepted` to `inProgress`
- **THEN** exactly one `InventoryAdoptionStateChangeEvent` is published with subject equal to the batch id and the `correlationid` extension populated

#### Scenario: Confirmed entry publishes the per-type state event with the batch reference

- **GIVEN** an adopted service entry has been confirmed by the source of truth
- **WHEN** the local projection updates that entry to `active`
- **THEN** exactly one `ServiceStateChangeEvent` is published carrying the entry, the batch reference and the confirmation timestamp, with the `correlationid` extension populated

### Requirement: Bulk adoption is accepted over sync and async entry with one idempotent handler

The component SHALL accept a bulk-adoption request synchronously (REST create with an `Idempotency-Key`) and asynchronously (the platform's asynchronous channel with the same payload and key), sharing one idempotent handler: a duplicate submission on either entry MUST return the original result without creating a second batch. Invalid payloads MUST be rejected with a TMF-shaped 400; unauthenticated callers with 401; callers without the required permission with 403.

#### Scenario: Async submission with the same key returns the original batch

- **GIVEN** a bulk-adoption request with `Idempotency-Key` `key-1` was created synchronously
- **WHEN** the same request arrives over the asynchronous channel with `key-1`
- **THEN** no second batch is created and the asynchronous entry receives the result of the original batch

#### Scenario: Invalid batch payload is rejected

- **WHEN** a bulk-adoption request omits the inventory type of an entry
- **THEN** the response has status 400 with a TMF-shaped error body naming the missing field, and no batch is created