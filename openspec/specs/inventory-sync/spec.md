# inventory-sync Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the inventory-sync component: Galaxy updates the customer's sources of truth for product, service and resource inventory (TMF637, TMF638, TMF639) but does not own them, and keeps a local projection of inventory state so order and project views can answer inventory questions without querying external systems. Until the real inventory systems are onboarded, simulators stand in for them, and the same behavior must hold against either.

## Requirements

### Requirement: Inventory updates are applied to the source of truth

When fulfillment reports that an order item's inventory-affecting work has completed, the component SHALL send the update to the source of truth assigned for that inventory type (product, service or resource), in the TMF637/638/639 resource shape, referencing the originating order item. The target is resolved from the per-type assignment, never hard-coded. If no source of truth is assigned for the type, the submission MUST be rejected with a TMF-shaped 400 and no instruction created.

#### Scenario: Product activation updates product inventory

- **GIVEN** a product inventory source of truth is assigned
- **WHEN** an order's fulfillment completes a product activation step and the update is submitted
- **THEN** an update in the TMF637 product-inventory shape is sent to the assigned system, and the update references the originating order item

#### Scenario: Update targets the registered system, not a hard-coded one

- **GIVEN** the product inventory source-of-truth assignment is switched from one registered system to another
- **WHEN** a subsequent product activation completes and its update is submitted
- **THEN** the update is sent to the newly assigned system and no call is made to the previous one

#### Scenario: Service assignment updates service inventory

- **GIVEN** a service inventory source of truth is assigned
- **WHEN** a service is assigned to a site and the update is submitted
- **THEN** an update in the TMF638 service-inventory shape is sent to the assigned system, referencing the order item and the site

#### Scenario: Unassigned inventory type is rejected at submission

- **GIVEN** no source of truth is assigned for resource inventory
- **WHEN** an update for a resource inventory item is submitted
- **THEN** the response has status 400 with a TMF-shaped error body naming the unassigned inventory type, and no instruction is created

### Requirement: Local projection reflects confirmed inventory state

The component MUST maintain a local projection of inventory state that is updated only after the source of truth confirms the update. Each projection entry SHALL be queryable by order, order item, site and inventory type, and SHALL carry the last confirmed state (`pending` before the first confirmation, then `active` or `terminated`), the timestamp of the last confirmed change, and the in-flight update while one is pending. A failed update MUST NOT change the projection's confirmed state.

#### Scenario: Projection updates after confirmation

- **GIVEN** an inventory update has been sent to the source of truth
- **WHEN** the source of truth confirms the update
- **THEN** the local projection shows the new inventory state for the affected order item with the confirmation timestamp, and no in-flight update is shown

#### Scenario: Projection is unchanged while confirmation is pending

- **GIVEN** an inventory update has been sent but not yet confirmed
- **WHEN** a consumer queries the projection for that order item
- **THEN** the projection still shows the previous state (or `pending` before the first confirmation), and the pending update is visible as in-flight

#### Scenario: Failed update does not change the projection

- **GIVEN** an inventory update has failed
- **WHEN** a consumer queries the projection for the affected order item
- **THEN** the confirmed state is unchanged and no in-flight update is shown

#### Scenario: Projection is queryable by order and site

- **GIVEN** confirmed updates exist for a multi-site order
- **WHEN** a consumer queries the projection filtered by order and site
- **THEN** only that order's entries for that site are returned, with paging and totals headers consistent with the query

### Requirement: Duplicate updates are idempotent

Resending the same inventory update — same idempotency key, over either entry — or redelivering a confirmation MUST NOT produce a second change in the source of truth or in the projection; the original result SHALL be returned. Confirmation processing MUST be idempotent on the confirmation identifier.

#### Scenario: Resent update does not double-apply

- **GIVEN** an inventory update for order item `oi-1` has been confirmed
- **WHEN** the same update is sent again with the same idempotency key
- **THEN** the source of truth records the change exactly once and the projection is unchanged by the resend

#### Scenario: Redelivered confirmation is applied once

- **GIVEN** a confirmation for instruction `iu-1` has been processed
- **WHEN** the same confirmation is delivered again
- **THEN** the projection state and the confirmation timestamp are unchanged

### Requirement: Downstream failure raises fallout, not silent loss

When the source of truth rejects or times out on an inventory update, the component SHALL retry within the configured policy using the same idempotency key. When the policy is exhausted, the instruction MUST become `failed`, a fallout item naming the order item, target system and failure reason MUST be recorded, and the projection MUST NOT be marked as updated. Fallout items SHALL be retrievable, and an authorized operator SHALL be able to retry a failed update.

#### Scenario: Rejected update creates a fallout item

- **GIVEN** the source of truth is configured to reject updates for a given product
- **WHEN** an inventory update for that product is sent and the retry policy is exhausted
- **THEN** the instruction becomes `failed`, a fallout item names the order item, the system and the rejection reason, and the projection remains at the previous state

#### Scenario: Timed-out update is retried within policy

- **GIVEN** the source of truth times out on an update
- **WHEN** the retry policy allows another attempt
- **THEN** the update is re-sent with the same idempotency key, and at most one confirmed change results

#### Scenario: Operator retries a failed update

- **GIVEN** a failed update with a recorded fallout item
- **WHEN** an authorized operator retries it
- **THEN** the update is re-sent with the same idempotency key and, on confirmation, the projection updates and the fallout item is resolved

#### Scenario: Retry by an unauthorized caller is forbidden

- **GIVEN** an authenticated caller without the operator permission
- **WHEN** the caller retries a failed update
- **THEN** the response has status 403 with a TMF-shaped error body and the update is unchanged

### Requirement: Inventory state is visible to order and project views

Consumers (order and project status views) SHALL retrieve, for any order item, the current inventory state (`pending`, `active` or `terminated`) and the last confirmed change timestamp, through a TMF630-style projection collection filterable by order, order item, site and inventory type, with `offset`/`limit` paging and `X-Total-Count`/`X-Result-Count` headers. Reads MUST require a valid token; unauthenticated reads MUST be rejected with status 401.

#### Scenario: Order view shows inventory state

- **WHEN** a consumer queries inventory state for an order item whose activation was confirmed
- **THEN** the response contains the inventory state `active` and the confirmation timestamp

#### Scenario: Collection retrieval is paginated with totals

- **GIVEN** more projection entries exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** at most 10 entries are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Unauthenticated read is rejected

- **WHEN** a projection query arrives without a token
- **THEN** the response has status 401 with a TMF-shaped error body

### Requirement: Update instructions are accepted over sync and async entry with one idempotent handler

The component SHALL accept an inventory update instruction synchronously (REST create with an `Idempotency-Key`) and asynchronously (a message on the platform's asynchronous channel with the same payload and key), sharing one idempotent handler: a duplicate submission on either entry MUST return the original result without creating a second instruction. Invalid payloads MUST be rejected with a TMF-shaped 400; unauthenticated callers with 401; callers without the required permission with 403.

#### Scenario: Sync submission creates the instruction

- **WHEN** a caller submits a valid update instruction over REST with idempotency key `key-1`
- **THEN** the response has status 201 with an instruction resource carrying non-empty `id`, `href` and `@type` and state `accepted`, and the instruction is retrievable by that id

#### Scenario: Async submission with the same key returns the original result

- **GIVEN** an instruction with idempotency key `key-1` was created synchronously
- **WHEN** the same instruction arrives over the asynchronous channel with `key-1`
- **THEN** no second instruction is created and the asynchronous entry receives the result of the original instruction

#### Scenario: Invalid payload is rejected

- **WHEN** a submission omits the inventory type
- **THEN** the response has status 400 with a TMF-shaped error body naming the missing field, and no instruction is created

#### Scenario: Unauthenticated caller is rejected

- **WHEN** a submission arrives without a token
- **THEN** the response has status 401 with a TMF-shaped error body and no instruction is created

#### Scenario: Caller without the required permission is forbidden

- **GIVEN** an authenticated caller that holds neither the order-operations role nor a system credential
- **WHEN** the caller submits an update instruction
- **THEN** the response has status 403 with a TMF-shaped error body and no instruction is created

### Requirement: Update instructions are TMF630-style resources with a defined state machine

Each inventory update instruction SHALL be a TMF630-style resource carrying `id`, `href` and `@type`, with state `accepted`, `sent`, `confirmed`, `failed` or `cancelled`, moving only along `accepted → sent → confirmed | failed`, or to `cancelled` before dispatch. Instructions SHALL be readable by id and as a paginated collection filterable by order, state and inventory type.

#### Scenario: Instruction carries the TMF630 resource shape

- **WHEN** an instruction is created and read back
- **THEN** the resource carries non-empty `id`, `href` and `@type`, and its state is one of `accepted`, `sent`, `confirmed`, `failed` or `cancelled`

#### Scenario: Collection is filterable by state

- **GIVEN** instructions exist in states `accepted` and `failed`
- **WHEN** a client requests the collection filtered by `state=failed`
- **THEN** only `failed` instructions are returned, with totals headers consistent with the query

### Requirement: The source of truth is assigned per inventory type and switchable

The component SHALL maintain a source-of-truth assignment for each inventory type (product, service, resource), naming the registered system that is the source of truth for that type, managed as a TMF630-style resource. Changing an assignment MUST take effect for subsequent updates with no code change. Assignment changes MUST require an authorized caller (admin or order-operations); an unauthorized change MUST be rejected with status 403 and leave the assignment unchanged.

#### Scenario: Assignment is read and changed

- **GIVEN** assignments exist for the three inventory types
- **WHEN** an authorized caller replaces the product assignment with a different registered system
- **THEN** the response has status 200 and subsequent product updates are sent to the new system

#### Scenario: Unauthorized assignment change is forbidden

- **GIVEN** an authenticated caller without the admin or order-operations role
- **WHEN** the caller changes an assignment
- **THEN** the response has status 403 with a TMF-shaped error body and the assignment is unchanged

#### Scenario: Assignment collection reports every type

- **WHEN** a caller reads the assignment collection
- **THEN** one entry per inventory type is returned, each naming the assigned system or an explicit unassigned marker

### Requirement: Cancellation before dispatch cancels; after the point of no return, termination is instructed

An inventory update instruction MUST be cancellable before dispatch: cancellation moves it to `cancelled` and no call is made to the source of truth. Once dispatched or confirmed — the point of no return — the update MUST NOT be recalled: cancellation is reported as past the point of no return, and when the order is cancelled after confirmation, a termination instruction SHALL be sent and, on confirmation, the projection moves to `terminated`.

#### Scenario: Cancellation before dispatch

- **GIVEN** an instruction in state `accepted`, not yet sent
- **WHEN** cancellation is requested for the instruction
- **THEN** the instruction becomes `cancelled`, no call is made to the source of truth, and the projection is unchanged

#### Scenario: Cancellation after confirmation terminates inventory

- **GIVEN** an update for order item `oi-1` has been confirmed `active`
- **WHEN** the order is cancelled after the point of no return
- **THEN** a termination update is sent to the source of truth for `oi-1` and, on confirmation, the projection shows `terminated` with a new confirmation timestamp

#### Scenario: Cancellation of a dispatched update is reported past the point of no return

- **GIVEN** an instruction in state `sent`
- **WHEN** cancellation is requested
- **THEN** the instruction is not recalled, the cancellation is reported as past the point of no return, and if the update confirms, termination follows

### Requirement: Inventory state changes are announced as events

Every instruction state transition SHALL be published as an `InventoryUpdateStateChangeEvent`; every confirmed projection state change SHALL be published as the corresponding TMF637/638/639 event — `ProductStateChangeEvent`, `ServiceStateChangeEvent` or `ResourceStateChangeEvent` — in the platform envelope convention (CloudEvents 1.0, type `galaxy.inventory-sync.<EventType>`, subject = affected resource id, `orderid` and `correlationid` extensions), through the transactional outbox.

#### Scenario: Instruction transition publishes an event

- **WHEN** an instruction moves from `accepted` to `sent`
- **THEN** exactly one `InventoryUpdateStateChangeEvent` is published with subject equal to the instruction id and the `orderid` and `correlationid` extensions populated

#### Scenario: Confirmed activation publishes the inventory state change event

- **GIVEN** an update for a product inventory item has been confirmed
- **WHEN** the projection updates to `active`
- **THEN** exactly one `ProductStateChangeEvent` is published carrying the order item, the site, the new state and the confirmation timestamp, with the `orderid` and `correlationid` extensions populated

#### Scenario: Confirmed termination publishes the inventory state change event

- **GIVEN** a termination update has been confirmed
- **WHEN** the projection updates to `terminated`
- **THEN** the event for that inventory type (`ProductStateChangeEvent`, `ServiceStateChangeEvent` or `ResourceStateChangeEvent`) is published with state `terminated`

#### Scenario: Failed update publishes a failure event

- **WHEN** an instruction becomes `failed`
- **THEN** an `InventoryUpdateStateChangeEvent` is published carrying the failure reason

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
