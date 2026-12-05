# inventory-sync Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the inventory-sync component: Galaxy updates the customer's sources of truth for product, service and resource inventory (TMF637, TMF638, TMF639) but does not own them, and keeps a local projection of inventory state so order and project views can answer inventory questions without querying external systems. Until the real inventory systems are onboarded, simulators stand in for them, and the same behavior must hold against either.

## Requirements

### Requirement: Inventory updates are applied to the source of truth

When fulfillment reaches a step that changes inventory (for example a product is activated or a service is assigned to a site), the component SHALL send the corresponding update to the inventory system registered as the source of truth for that inventory type (product, service or resource), using the TMF637, TMF638 or TMF639 resource shapes.

#### Scenario: Product activation updates product inventory

- **GIVEN** a product inventory source of truth is registered for the customer
- **WHEN** an order's fulfillment completes a product activation step
- **THEN** an inventory update is sent to the registered source of truth for that product, and the update references the originating order item

#### Scenario: Update targets the registered system, not a hard-coded one

- **GIVEN** the product inventory source of truth is switched from one registered system to another
- **WHEN** a subsequent product activation completes
- **THEN** the update is sent to the newly registered system and no call is made to the previous one

### Requirement: Local projection reflects confirmed inventory state

The component MUST maintain a local projection of inventory state that is updated only after the source of truth confirms the update, and the projection SHALL be queryable by order, site and inventory type.

#### Scenario: Projection updates after confirmation

- **GIVEN** an inventory update has been sent to the source of truth
- **WHEN** the source of truth confirms the update
- **THEN** the local projection shows the new inventory state for the affected order item

#### Scenario: Projection is unchanged while confirmation is pending

- **GIVEN** an inventory update has been sent but not yet confirmed
- **WHEN** a consumer queries the projection for that order item
- **THEN** the projection still shows the previous state, and the pending update is visible as in-flight

### Requirement: Duplicate updates are idempotent

Resending the same inventory update — for example because a delivery was retried — MUST NOT produce a second change in the source of truth or in the projection; the original result SHALL be returned.

#### Scenario: Resent update does not double-apply

- **GIVEN** an inventory update for order item `oi-1` has been confirmed
- **WHEN** the same update is sent again with the same idempotency key
- **THEN** the source of truth records the change exactly once and the projection is unchanged by the resend

### Requirement: Downstream failure raises fallout, not silent loss

When the source of truth rejects or times out on an inventory update, the component SHALL record a fallout item identifying the order item, the target system and the failure, and MUST NOT mark the projection as updated.

#### Scenario: Rejected update creates a fallout item

- **GIVEN** the inventory source of truth is configured to reject updates for a given product
- **WHEN** an inventory update for that product is sent
- **THEN** a fallout item is recorded naming the order item, the system and the rejection reason, and the projection remains at the previous state

#### Scenario: Timed-out update is retried within policy

- **GIVEN** the source of truth times out on an update
- **WHEN** the retry policy allows another attempt
- **THEN** the update is re-sent with the same idempotency key, and at most one confirmed change results

### Requirement: Inventory state is visible to order and project views

Consumers of the projection (order status views, project status views) SHALL be able to retrieve, for any order item, the current inventory state (for example `pending`, `active`, `terminated`) and the timestamp of the last confirmed change.

#### Scenario: Order view shows inventory state

- **WHEN** a consumer queries inventory state for an order item whose activation was confirmed
- **THEN** the response contains the inventory state `active` and the confirmation timestamp
