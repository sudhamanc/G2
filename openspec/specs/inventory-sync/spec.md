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
