# event-hub Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the event-hub component: the platform's TMF688 hub and listener registration, the event bus every component publishes through, the transactional outbox with its sweeper, per-consumer delivery queues with dead-letter handling and redrive, and the idempotent-consumption contract. It is the guarantee that a state change in one component reliably reaches every interested consumer exactly once in effect, with correlation preserved end to end.

## Requirements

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

### Requirement: Event envelope follows the platform convention

Every event on the bus MUST be a CloudEvents 1.0 envelope with a `type` of `galaxy.<component>.<TmfEventType>`, a `source` that is the publishing component, a `subject` that is the affected resource id, and a `correlationid` extension. An order-scoped event (its `type` or `subject` is an order resource) MUST additionally carry an `orderid` extension. An envelope missing a required extension MUST be rejected at the hub boundary with an error naming the missing field, and MUST NOT be delivered.

#### Scenario: Well-formed event passes

- **WHEN** product ordering publishes `galaxy.product-ordering.ProductOrderStateChangeEvent` for order `po-1` with `correlationid` and `orderid` extensions
- **THEN** the hub accepts it and delivers it to matching listeners with the envelope intact

#### Scenario: Malformed envelope is rejected

- **GIVEN** a publisher sends an envelope without the `correlationid` extension
- **WHEN** the hub receives it
- **THEN** the hub rejects it with an error naming the missing field, and the event is not delivered to any listener

#### Scenario: Non-order event without orderid is accepted

- **GIVEN** a publisher sends a non-order event (e.g. a catalog change) that carries `correlationid` but no `orderid`
- **WHEN** the hub receives it
- **THEN** the hub accepts it and delivers it to matching listeners, because `orderid` is required only on order-scoped events

### Requirement: Each consumer has an isolated delivery queue with a dead-letter

Each registered consumer SHALL get its own delivery queue, and each queue SHALL have a dead-letter: a message that fails processing `maxReceiveCount` times (exactly 5) MUST move to the dead-letter instead of being retried forever. One consumer's backlog or failures MUST NOT delay or block another consumer's delivery.

#### Scenario: Poison message lands in the dead-letter after five attempts

- **GIVEN** a consumer's handler always fails on event `ev-1`
- **WHEN** `ev-1` is delivered to that consumer
- **THEN** after exactly 5 failed receive attempts the message is moved to the consumer's dead-letter, and no further automatic delivery is attempted

#### Scenario: A slow consumer does not block others

- **GIVEN** consumer A's queue is backed up and consumer B is idle
- **WHEN** an event matching both listeners is published
- **THEN** consumer B receives and processes it immediately while consumer A's delivery is unaffected by B's state

### Requirement: The outbox sweeper republishes unpublished events

Events are written to an outbox in the same transaction as the state change that produced them and published right after commit. A scheduled sweeper SHALL republish any outbox record still unpublished after a bounded delay, and republishing an already-published event MUST NOT cause a duplicate effect at consumers.

#### Scenario: Unpublished event is recovered

- **GIVEN** a state change committed with its outbox record, but the immediate publish failed
- **WHEN** the sweeper runs
- **THEN** the event is published to the bus and its outbox record is marked published

#### Scenario: Sweeper does not duplicate published events

- **GIVEN** an event was published successfully but its outbox record update was delayed
- **WHEN** the sweeper runs
- **THEN** the event is not published a second time, or if published, consumers deduplicate it by event id with no double effect

### Requirement: Consumers are idempotent on event id

Every consumer of the bus MUST deduplicate on the event's `eventId`: redelivery of an event already processed (by redrive, sweeper republish or queue redelivery) MUST NOT cause the consumer to apply its effect twice.

#### Scenario: Redelivered event has no double effect

- **GIVEN** consumer C processed event `ev-2` and updated its projection
- **WHEN** `ev-2` is redelivered to C
- **THEN** C recognizes the event id, skips reprocessing, and its projection is unchanged

### Requirement: Operators can redrive dead-lettered messages

An authorized operator SHALL be able to list dead-lettered messages, inspect them, and redrive a message back to its consumer's queue for reprocessing; the redrive action SHALL be recorded with operator, time and message id.

#### Scenario: Redrive after fixing the consumer

- **GIVEN** event `ev-1` sits in consumer A's dead-letter after 5 failed attempts
- **WHEN** an operator redrives `ev-1` after consumer A's fault is fixed
- **THEN** `ev-1` is delivered again, processed successfully, and the redrive is visible in the audit record with operator, time and message id

#### Scenario: Redrive of an unknown message is rejected

- **WHEN** an operator redrives a message id that is not in any dead-letter
- **THEN** the response has status 404 with a TMF-shaped body whose `code` and `reason` are non-empty

#### Scenario: Unauthorized redrive is forbidden

- **GIVEN** a caller holds a valid token but has no policy granting redrive operations
- **WHEN** the caller attempts to redrive a dead-lettered message
- **THEN** the response has status 403 with a TMF-shaped body, and the message remains in the dead-letter

### Requirement: Correlation survives the whole event path

The `correlationid` extension of every event, and the `orderid` extension of order-scoped events, MUST be preserved from publisher through bus, delivery queue and consumer processing, so a trace of one order can follow events across components.

#### Scenario: Correlation id reaches consumer logs

- **GIVEN** an order-handling request with correlation id `corr-abc-123` produced event `ev-3`
- **WHEN** a consumer processes `ev-3`
- **THEN** the consumer's processing logs carry `correlation_id` equal to `corr-abc-123`

#### Scenario: Order id reaches the consumer alongside the correlation id

- **GIVEN** event `ev-3` was published for order `po-9` with `correlationid` `corr-abc-123` and `orderid` `po-9`
- **WHEN** a consumer processes `ev-3`
- **THEN** the consumer receives `orderid` equal to `po-9` together with `correlationid` equal to `corr-abc-123`

### Requirement: Listener registration is idempotent and validated

Listener registration commands SHALL accept an `Idempotency-Key`; a re-submission with the same key and payload SHALL return the original registration result. An invalid query or callback SHALL be rejected with a TMF-shaped 400 error whose `code` and `reason` are non-empty.

#### Scenario: Duplicate registration returns the original result

- **GIVEN** listener registration `reg-1` was accepted with `Idempotency-Key` `key-1`
- **WHEN** the same registration is re-submitted with the same `Idempotency-Key` and payload
- **THEN** the response carries the original subscription `id` and no second registration is created

#### Scenario: Invalid query is rejected with a TMF error

- **WHEN** a consumer registers a listener whose query references an unknown event-type field
- **THEN** the response has status 400 with a TMF-shaped body whose `code` and `reason` are non-empty, and no listener is registered

### Requirement: Hub APIs are authenticated and authorized from day one

Every hub API endpoint MUST require a valid access token and a policy-service authorization decision; there are no anonymous endpoints. When the policy service is unavailable, the request MUST be denied with a TMF-shaped 503 (fail closed), never allowed.

#### Scenario: Missing token is rejected with a TMF error

- **WHEN** a client calls a hub endpoint without an access token
- **THEN** the response has status 401 with a TMF-shaped body whose `code` and `reason` are non-empty, and no registration data is returned

#### Scenario: Caller without hub permission is forbidden

- **GIVEN** a caller holds a valid token but has no policy granting hub operations
- **WHEN** the caller attempts to register a listener
- **THEN** the response has status 403 with a TMF-shaped body, and no listener is registered

#### Scenario: Policy-service outage fails closed

- **GIVEN** the policy service is unavailable
- **WHEN** a caller with a valid token attempts a hub operation
- **THEN** the request is denied with status 503 and no operation takes effect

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
