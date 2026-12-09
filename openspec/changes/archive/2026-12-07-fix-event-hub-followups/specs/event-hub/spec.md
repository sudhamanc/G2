# Spec Delta

## MODIFIED Requirements

### Requirement: TMF688 hub and listener registration

The component SHALL expose hub and listener registration in the TMF688 style: a consumer SHALL register a listener with a callback and a query over event types and subjects, matching events SHALL be delivered to that consumer, and unregistration SHALL stop further delivery. Registrations SHALL be listable with paging. Unregistration SHALL remove the hub-owned delivery rule for that registration from the bus.

#### Scenario: Listener receives matching events only

- **GIVEN** listener `lst-1` is registered with a query for product-order events of order `po-1`
- **WHEN** an event for `po-1` and an event for a different order are both published
- **THEN** the consumer of `lst-1` receives the event for `po-1` and does not receive the other event

#### Scenario: Registration returns the subscription resource

- **WHEN** an authorized consumer registers a listener with a callback and a valid query
- **THEN** the response has status 201 and contains a subscription resource with a non-empty `id`, `href` and `@type`, and the registration appears in the paginated listener collection

#### Scenario: Unregistered listener stops receiving

- **GIVEN** listener `lst-1` is registered and receiving
- **WHEN** the listener is unregistered and a matching event is published
- **THEN** no further delivery is made to that listener

#### Scenario: Unregistration removes the hub-owned delivery rule

- **GIVEN** listener `lst-1` is registered with a hub-owned delivery rule on the bus
- **WHEN** the listener is unregistered
- **THEN** no delivery rule for that registration remains on the bus (the rule is removed, not left disabled), and no further delivery is made to that listener

## ADDED Requirements

### Requirement: Registration is acknowledged only when delivery is active

A listener registration SHALL be acknowledged (status 201) only after its delivery rule has been verified active on the bus. A listener registered with an event-type filter SHALL receive every event of that type published after the registration is acknowledged — no matching event SHALL be silently missed. A consumer SHALL be able to register again after unregistration, including with a different query.

#### Scenario: Event-type-filtered listener receives every matching event published after acknowledgment

- **GIVEN** listener `lst-2` is registered with the query `eventType=ProductSpecificationStateChangeEvent` and the registration was acknowledged with status 201
- **WHEN** two events of type `galaxy.product-catalog.ProductSpecificationStateChangeEvent` are published immediately after the acknowledgment
- **THEN** the consumer of `lst-2` receives both events, and no matching event is silently missed

#### Scenario: Acknowledged registration has an active delivery rule

- **WHEN** an authorized consumer registers a listener and receives status 201
- **THEN** the delivery rule for that registration is verified active on the bus at the moment of acknowledgment, and an event published immediately afterwards that matches the registration's query is delivered to the consumer

#### Scenario: Re-registration after unregistration with a different query succeeds

- **GIVEN** consumer `c-1` registered listener `lst-1` with the query `eventType=ProductSpecificationStateChangeEvent`, and `lst-1` was unregistered
- **WHEN** consumer `c-1` registers a new listener with the query `eventType=ProductOrderStateChangeEvent`
- **THEN** the registration succeeds with status 201, and the consumer receives events of type `galaxy.product-ordering.ProductOrderStateChangeEvent` but not events of type `galaxy.product-catalog.ProductSpecificationStateChangeEvent`

### Requirement: A failed registration leaves no delivery behind

If a listener registration's delivery rule cannot be verified active within a bounded activation window, the registration SHALL fail with a TMF-shaped 503 error whose `code` and `reason` are non-empty, no active registration SHALL remain for that consumer, and no delivery rule SHALL remain on the bus for that registration.

#### Scenario: Activation timeout fails the registration and leaves nothing behind

- **GIVEN** the delivery rule for a registration cannot be verified active within the bounded activation window
- **WHEN** the consumer attempts the registration
- **THEN** the response has status 503 with a TMF-shaped body whose `code` and `reason` are non-empty, the paginated listener collection shows no active registration for that consumer, and no delivery rule for that registration remains on the bus
