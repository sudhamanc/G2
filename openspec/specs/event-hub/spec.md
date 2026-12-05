# event-hub Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the event-hub component: the platform's TMF688 hub and listener registration, the event bus every component publishes through, the transactional outbox with its sweeper, per-consumer delivery queues with dead-letter handling and redrive, and the idempotent-consumption contract. It is the guarantee that a state change in one component reliably reaches every interested consumer exactly once in effect, with correlation preserved end to end.

## Requirements

### Requirement: TMF688 hub and listener registration

The component SHALL expose hub and listener registration in the TMF688 style: a consumer SHALL register a listener with a query (filter) over event types and subjects, matching events SHALL be delivered to that consumer, and unregistration SHALL stop further delivery.

#### Scenario: Listener receives matching events only

- **GIVEN** listener `lst-1` is registered with a filter for product-order events of order `po-1`
- **WHEN** an event for `po-1` and an event for a different order are both published
- **THEN** the consumer of `lst-1` receives the event for `po-1` and does not receive the other event

#### Scenario: Unregistered listener stops receiving

- **GIVEN** listener `lst-1` is registered and receiving
- **WHEN** the listener is unregistered and a matching event is published
- **THEN** no further delivery is made to that listener

### Requirement: Event envelope follows the platform convention

Every event on the bus MUST be a CloudEvents 1.0 envelope whose `type` is `galaxy.<component>.<TmfEventType>`, whose `source` identifies the publishing component, whose `subject` is the affected resource id, and which carries the extensions `correlationid` and `orderid`. An envelope missing any of these MUST be rejected at the hub boundary and reported to the publisher, not silently dropped.

#### Scenario: Well-formed event passes

- **WHEN** product ordering publishes `galaxy.product-ordering.ProductOrderStateChangeEvent` for order `po-1` with `correlationid` and `orderid` extensions
- **THEN** the hub accepts it and delivers it to matching listeners with the envelope intact

#### Scenario: Malformed envelope is rejected

- **GIVEN** a publisher sends an envelope without the `correlationid` extension
- **WHEN** the hub receives it
- **THEN** the hub rejects it with an error naming the missing field, and the event is not delivered to any listener

### Requirement: Each consumer has an isolated delivery queue with a dead-letter

Each registered consumer SHALL get its own delivery queue, and each queue SHALL have a dead-letter: a message that fails processing `maxReceiveCount` times (5) MUST move to the dead-letter instead of being retried forever. One consumer's backlog or failures MUST NOT delay or block another consumer's delivery.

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
- **THEN** `ev-1` is delivered again, processed successfully, and the redrive is visible in the audit record

### Requirement: Correlation survives the whole event path

The `correlationid` and `orderid` extensions of an event MUST be preserved from publisher through bus, queue and consumer processing, so a trace of one order can follow events across components.

#### Scenario: Correlation id reaches consumer logs

- **GIVEN** an order-handling request with correlation id `corr-abc-123` produced event `ev-3`
- **WHEN** a consumer processes `ev-3`
- **THEN** the consumer's processing logs carry `correlation_id` equal to `corr-abc-123`
