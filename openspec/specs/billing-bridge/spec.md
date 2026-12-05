# billing-bridge Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the billing-bridge component: the integration between Galaxy and NRM (the revenue-management system, not built here — integrated and simulated). When fulfillment activates or terminates a billable product, the bridge instructs NRM to start or stop charges against the customer's billing account, in TMF666/TMF678 shapes, and tracks the billing state of every order item so operations can see what is billing, what is pending, and what failed.

## Requirements

### Requirement: Charge start on activation

When fulfillment confirms activation of a billable product for an order item, the component SHALL send a charge-start instruction to the registered billing system, referencing the order item, the billing account and the agreed charge start date, in the TMF666/TMF678 resource shapes.

#### Scenario: Activation triggers charge start

- **GIVEN** order item `oi-9` is billable and its billing account is `ba-77`
- **WHEN** fulfillment confirms activation of `oi-9`
- **THEN** a charge-start instruction for `oi-9` against `ba-77` is sent to the billing system, carrying the charge start date from the order

#### Scenario: Non-billable items are skipped

- **GIVEN** an order item is marked non-billable in the catalog data it references
- **WHEN** its activation is confirmed
- **THEN** no charge-start instruction is sent and the item's billing state remains `not-billable`

### Requirement: Charge stop on cancellation or termination

When an active billable product is cancelled or terminated — including via a mid-flight cancellation that reverses an activation — the component SHALL send a charge-stop instruction to the billing system referencing the original charge.

#### Scenario: Cancellation stops the charge

- **GIVEN** order item `oi-9` has an active charge started under account `ba-77`
- **WHEN** the product is terminated
- **THEN** a charge-stop instruction referencing the original charge is sent, and the item's billing state becomes `stopped`

### Requirement: Billing state is tracked per order item

The component MUST track a billing state per order item — at minimum `not-billable`, `pending`, `active`, `stopped`, `failed` — and the state SHALL be queryable per order item and per billing account, with the timestamp of the last transition.

#### Scenario: Billing state visible after confirmation

- **WHEN** a charge-start instruction has been confirmed by the billing system
- **THEN** the order item's billing state is `active` with the confirmation timestamp recorded

### Requirement: Duplicate instructions are idempotent

Re-sending a charge-start or charge-stop instruction (for example after a redelivery or retry) MUST NOT create a second charge or stop in the billing system; the original result SHALL be returned.

#### Scenario: Resent charge start does not double-bill

- **GIVEN** a charge-start for `oi-9` has been confirmed
- **WHEN** the same instruction is sent again with the same idempotency key
- **THEN** the billing system holds exactly one active charge for `oi-9` and the resend returns the original result

### Requirement: Billing failures raise fallout with bounded retries

When the billing system rejects or times out on an instruction, the component SHALL set the item's billing state to `failed`, record a fallout item naming the order item, the instruction and the failure, and retry within the configured policy; it MUST NOT silently drop the instruction.

#### Scenario: Rejected charge start raises fallout

- **GIVEN** the billing system rejects charge starts for account `ba-77`
- **WHEN** a charge-start for `oi-9` against `ba-77` is sent
- **THEN** the billing state becomes `failed`, a fallout item names the order item and rejection reason, and no charge exists in the billing system

#### Scenario: Timeout is retried within policy

- **GIVEN** the billing system times out on a charge-start
- **WHEN** the retry policy allows another attempt
- **THEN** the instruction is re-sent with the same idempotency key and at most one charge results

### Requirement: Billing state changes are announced as events

Every billing-state transition SHALL be announced as an event in the platform event convention, so order and project views update without polling the billing system.

#### Scenario: State change event is published

- **WHEN** the billing state of `oi-9` changes from `pending` to `active`
- **THEN** an event is published whose type names the billing-bridge component and a billing state change, whose subject is the order item id, and whose payload carries the old and new states
