# billing-bridge Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the billing-bridge component: the integration between Galaxy and NRM (the revenue-management system, not built here — integrated and simulated). When fulfillment activates or terminates a billable product, the bridge instructs NRM to start or stop charges against the customer's billing account, in TMF666/TMF678 shapes, and tracks the billing state of every order item so operations can see what is billing, what is pending, and what failed.

## Requirements

### Requirement: Charge start on activation

When fulfillment confirms activation of a billable product for an order item, the component SHALL send a charge-start instruction to the billing system resolved from the integration-hub registry (a registered system of kind `billing`, never hard-coded), in the TMF666/TMF678 resource shapes, referencing the order item, the order's billing account and the agreed charge start date. If no billing system is registered, the instruction MUST be rejected with a TMF-shaped 400 and no instruction created.

#### Scenario: Activation triggers charge start

- **GIVEN** order item `oi-9` is billable, the order references billing account `ba-77`, and a billing system is registered
- **WHEN** fulfillment confirms activation of `oi-9`
- **THEN** a charge-start instruction for `oi-9` against `ba-77` is sent to the registered billing system, carrying the charge start date from the order

#### Scenario: Non-billable items are skipped

- **GIVEN** an order item is marked non-billable in the catalog data it references
- **WHEN** its activation is confirmed
- **THEN** no charge-start instruction is sent and the item's billing state remains `not-billable`

#### Scenario: No registered billing system rejects the instruction

- **GIVEN** no system of kind `billing` is registered
- **WHEN** a charge-start instruction for `oi-9` is submitted
- **THEN** the response has status 400 with a TMF-shaped error body naming the missing billing-system registration, and no instruction is created

### Requirement: Charge stop on cancellation or termination

When an active billable product is cancelled or terminated — including via a mid-flight cancellation that reverses an activation — the component SHALL send a charge-stop instruction to the billing system referencing the original charge (the external charge reference returned when the charge started). The item's billing state becomes `stopped` only after the billing system confirms the stop.

#### Scenario: Cancellation stops the charge

- **GIVEN** order item `oi-9` has an active charge started under account `ba-77`
- **WHEN** the product is terminated
- **THEN** a charge-stop instruction referencing the original charge is sent, and the item's billing state becomes `stopped` after confirmation

#### Scenario: Stop before confirmation keeps the charge active

- **GIVEN** a charge-stop for `oi-9` has been sent but not yet confirmed
- **WHEN** a consumer queries the billing state of `oi-9`
- **THEN** the state is still `active` with the stop instruction visible as in-flight

### Requirement: Billing state is tracked per order item

The component MUST track a billing state per order item — at minimum `not-billable`, `pending`, `active`, `stopped`, `failed` — with the timestamp of the last transition, queryable per order item and per billing account through a TMF630-style collection with `offset`/`limit` paging and totals headers. Reads MUST require a valid token; unauthenticated reads MUST be rejected with status 401.

#### Scenario: Billing state visible after confirmation

- **WHEN** a charge-start instruction has been confirmed by the billing system
- **THEN** the order item's billing state is `active` with the confirmation timestamp recorded

#### Scenario: Collection retrieval reports totals

- **GIVEN** more billing-state entries exist than the requested page size
- **WHEN** a client requests the collection with `offset=0` and `limit=10`
- **THEN** at most 10 entries are returned with `X-Total-Count` and `X-Result-Count` headers consistent with the query

#### Scenario: Unauthenticated read is rejected

- **WHEN** a billing-state query arrives without a token
- **THEN** the response has status 401 with a TMF-shaped error body

### Requirement: Duplicate instructions are idempotent

Re-sending a charge-start or charge-stop instruction (for example after a redelivery or retry) MUST NOT create a second charge or stop in the billing system; the original result SHALL be returned. Processing of a billing-system confirmation MUST be idempotent on the confirmation identifier.

#### Scenario: Resent charge start does not double-bill

- **GIVEN** a charge-start for `oi-9` has been confirmed
- **WHEN** the same instruction is sent again with the same idempotency key
- **THEN** the billing system holds exactly one active charge for `oi-9` and the resend returns the original result

#### Scenario: Redelivered confirmation is applied once

- **GIVEN** a confirmation for instruction `bi-1` has been processed
- **WHEN** the same confirmation is delivered again
- **THEN** the billing state and the confirmation timestamp are unchanged

### Requirement: Billing failures raise fallout with bounded retries

When the billing system rejects or times out on an instruction, the component SHALL retry within the configured policy using the same idempotency key. When the policy is exhausted, the instruction and the item's billing state MUST become `failed` and a fallout item naming the order item, the instruction and the failure reason MUST be recorded; the instruction MUST NOT be silently dropped. Fallout items SHALL be retrievable, and an authorized operator SHALL be able to retry a failed instruction.

#### Scenario: Rejected charge start raises fallout

- **GIVEN** the billing system rejects charge starts for account `ba-77`
- **WHEN** a charge-start for `oi-9` against `ba-77` is sent and the retry policy is exhausted
- **THEN** the billing state becomes `failed`, a fallout item names the order item, the instruction and the rejection reason, and no charge exists in the billing system

#### Scenario: Timeout is retried within policy

- **GIVEN** the billing system times out on a charge-start
- **WHEN** the retry policy allows another attempt
- **THEN** the instruction is re-sent with the same idempotency key and at most one charge results

#### Scenario: Operator retries a failed instruction

- **GIVEN** a failed instruction with a recorded fallout item
- **WHEN** an authorized operator retries it
- **THEN** the instruction is re-sent with the same idempotency key and, on confirmation, the billing state becomes `active` and the fallout item is resolved

#### Scenario: Retry by an unauthorized caller is forbidden

- **GIVEN** an authenticated caller without the order-operations permission
- **WHEN** the caller retries a failed instruction
- **THEN** the response has status 403 with a TMF-shaped error body and the instruction is unchanged

### Requirement: Billing state changes are announced as events

Every billing-state transition SHALL be announced as an event in the platform event convention, so order and project views update without polling the billing system: a `BillingInstructionStateChangeEvent` per instruction transition and a `CustomerBillStateChangeEvent` (TMF678) per confirmed billing-state change, each with subject = the affected resource id and the `orderid`/`correlationid` extensions, committed through the transactional outbox.

#### Scenario: State change event is published

- **WHEN** the billing state of `oi-9` changes from `pending` to `active`
- **THEN** an event is published whose type names the billing-bridge component and a billing state change, whose subject is the order item id, and whose payload carries the old and new states

#### Scenario: Instruction transition publishes an event

- **WHEN** an instruction moves from `accepted` to `sent`
- **THEN** exactly one `BillingInstructionStateChangeEvent` is published with subject equal to the instruction id and the `orderid` and `correlationid` extensions populated

#### Scenario: Confirmed charge start publishes the billing state change event

- **GIVEN** a charge-start for `oi-9` has been confirmed
- **WHEN** the billing state moves from `pending` to `active`
- **THEN** exactly one `CustomerBillStateChangeEvent` is published carrying the order item, the billing account, the new state and the confirmation timestamp, with the `orderid` and `correlationid` extensions populated

#### Scenario: Failed instruction publishes a failure event

- **WHEN** an instruction becomes `failed`
- **THEN** a `BillingInstructionStateChangeEvent` is published carrying the failure reason

### Requirement: Billing instructions are accepted over sync and async entry with one idempotent handler

The component SHALL accept a billing instruction synchronously (REST create with an `Idempotency-Key`) and asynchronously (a message on the platform's asynchronous channel with the same payload and key), sharing one idempotent handler: a duplicate on either entry MUST return the original result without creating a second instruction.

#### Scenario: Sync submission creates the instruction

- **WHEN** a caller submits a valid charge-start instruction over REST with idempotency key `key-1`
- **THEN** the response has status 201 with an instruction resource carrying non-empty `id`, `href` and `@type` and state `accepted`, and the instruction is retrievable by that id

#### Scenario: Async submission with the same key returns the original result

- **GIVEN** an instruction with idempotency key `key-1` was created synchronously
- **WHEN** the same instruction arrives over the asynchronous channel with `key-1`
- **THEN** no second instruction is created and the asynchronous entry receives the result of the original instruction

#### Scenario: Invalid payload is rejected

- **WHEN** a submission omits the billing account reference
- **THEN** the response has status 400 with a TMF-shaped error body naming the missing field, and no instruction is created

#### Scenario: Unauthenticated caller is rejected

- **WHEN** a submission arrives without a token
- **THEN** the response has status 401 with a TMF-shaped error body and no instruction is created

#### Scenario: Caller without the required permission is forbidden

- **GIVEN** an authenticated caller that holds neither the order-operations role nor a system credential
- **WHEN** the caller submits a billing instruction
- **THEN** the response has status 403 with a TMF-shaped error body and no instruction is created

### Requirement: Billing instructions are TMF630-style resources with a defined state machine

Each billing instruction SHALL be a TMF630-style resource carrying `id`, `href` and `@type`, with a kind (`charge-start` or `charge-stop`), the order item, the billing account and the external charge reference where applicable, moving only along `accepted → sent → confirmed | failed`, or to `cancelled` before dispatch.

#### Scenario: Instruction carries the TMF630 resource shape

- **WHEN** an instruction is created and read back
- **THEN** the resource carries non-empty `id`, `href` and `@type`, its kind is `charge-start` or `charge-stop`, and its state is one of `accepted`, `sent`, `confirmed`, `failed` or `cancelled`

#### Scenario: Collection is filterable by state and kind

- **GIVEN** instructions exist in states `confirmed` and `failed`
- **WHEN** a client requests the collection filtered by `state=failed` and `kind=charge-start`
- **THEN** only matching instructions are returned, with totals headers consistent with the query

### Requirement: Cancellation before dispatch cancels; after the point of no return, termination is instructed

A billing instruction MUST be cancellable before dispatch: cancellation moves it to `cancelled` and no call is made to the billing system. Once dispatched or confirmed — the point of no return — the instruction MUST NOT be recalled: cancellation is reported as past the point of no return, and when the product is cancelled after confirmation, a charge-stop instruction SHALL be sent for the active charge and, on confirmation, the billing state moves to `stopped`.

#### Scenario: Cancellation before dispatch

- **GIVEN** an instruction in state `accepted`, not yet sent
- **WHEN** cancellation is requested for the instruction
- **THEN** the instruction becomes `cancelled`, no call is made to the billing system, and the billing state is unchanged

#### Scenario: Cancellation after confirmation stops the charge

- **GIVEN** a charge-start for order item `oi-9` has been confirmed `active`
- **WHEN** the order is cancelled after the point of no return
- **THEN** a charge-stop instruction is sent for the active charge and, on confirmation, the billing state shows `stopped` with a new confirmation timestamp

#### Scenario: Cancellation of a dispatched instruction is reported past the point of no return

- **GIVEN** an instruction in state `sent`
- **WHEN** cancellation is requested
- **THEN** the instruction is not recalled, the cancellation is reported as past the point of no return, and if the instruction confirms, a charge-stop follows for the started charge
