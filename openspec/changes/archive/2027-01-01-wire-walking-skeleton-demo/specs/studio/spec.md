# Spec Delta — studio

## ADDED Requirements

### Requirement: Order-operations dead-letter view lists and inspects dead-lettered messages

When an event-hub address is configured for the app, Galaxy Studio SHALL provide
an order-operations dead-letter view that lists the dead-lettered messages of
active consumer registrations through the event hub's dead-letter interface —
each message's consumer, message id, receive count and the event type read from
its returned body — and lets an authorized user inspect one message's full
body. Every value SHALL come from the interface; an empty dead-letter queue
SHALL show an empty state.

#### Scenario: Dead-letter list shows the messages of active consumers

- **GIVEN** an event-hub address is configured for the app, active consumer
  registration `walking-skeleton-demo` holds dead-lettered message `dl-1`
  (receive count 5; its body is an EventBridge event whose CloudEvents envelope
  type `detail.type` is
  `galaxy.product-ordering.ProductOrderStateChangeEvent`), active registration
  `project-management` holds dead-lettered message `dl-2` (body envelope type
  `galaxy.orchestration.PlanItemFalloutEvent`), and no other active
  registration holds a dead-lettered message
- **WHEN** event operator `ev-1` opens the dead-letter view
- **THEN** the view lists `dl-1` and `dl-2` with their consumer ids, message
  ids, receive counts and the event types read from their bodies, and lists no
  other message

#### Scenario: A message whose body is not a parseable envelope shows no event type

- **GIVEN** an event-hub address is configured for the app and active consumer
  registration `walking-skeleton-demo` holds dead-lettered message `dl-3` whose
  body is not a parseable event envelope (the interface returns
  `{"raw": "not-json"}`)
- **WHEN** `ev-1` opens the dead-letter view
- **THEN** the row for `dl-3` shows its consumer, message id and receive count
  and an explicit unknown placeholder for the event type, the request still
  succeeds, and no event type is fabricated

#### Scenario: An empty dead-letter queue shows the empty state

- **GIVEN** an event-hub address is configured for the app and no active
  registration's dead-letter queue holds a message
- **WHEN** `ev-1` opens the dead-letter view
- **THEN** the view shows the empty state and no message row

#### Scenario: Inspecting a message shows its body exactly as returned

- **GIVEN** an event-hub address is configured for the app, and dead-lettered
  message `dl-1` of consumer `walking-skeleton-demo` has a body carrying a
  CloudEvents envelope
- **WHEN** `ev-1` opens `dl-1`'s detail
- **THEN** the detail shows consumer `walking-skeleton-demo`, message id `dl-1`,
  receive count 5 and the body rendered as text exactly as the interface
  returned it, with no part of the body interpreted as markup

### Requirement: Dead-letter view reports refusals, failures and unknown messages

A platform refusal SHALL render as access refused with the reason and
correlation id and no dead-letter data; a listing or detail failure SHALL render
an error state with the failure's correlation id and a retry action; opening the
detail of a dead-letter id that the interface reports as not found SHALL render
a not-found state naming the id.

#### Scenario: A listing failure renders a retryable error with its correlation id

- **GIVEN** the dead-letter listing fails with status 503 and correlation id
  `corr-9`
- **WHEN** `ev-1` opens the dead-letter view
- **THEN** the view shows an error state displaying `corr-9` and a retry action,
  and confirming retry reads the dead-letter interface again

#### Scenario: A platform refusal renders as access refused

- **GIVEN** `ev-1` opens the dead-letter view
- **WHEN** the dead-letter listing is refused with status 403, reason
  `Forbidden` and correlation id `corr-3`
- **THEN** the view shows an access-refused message with reason `Forbidden` and
  `corr-3` and displays no dead-letter message

#### Scenario: An unknown dead-letter id renders a not-found state

- **WHEN** `ev-1` opens a dead-letter detail whose id the interface reports as
  not found
- **THEN** the view shows a not-found state naming the id and no message body

### Requirement: Dead-letter view is usable only by the eventOperator and admin roles

The dead-letter view SHALL be usable only by users holding the `eventOperator`
role or the platform `admin` role; this gate governs the dead-letter view named
in the planned-baseline "Order-operations cockpit" requirement, whose
dead-letter clause follows it. A user without either role SHALL see an
access-refused message and no dead-letter data, and the screen SHALL issue no
dead-letter read.

#### Scenario: A user without either role is refused with no reads

- **GIVEN** user `u-2` holds neither the `eventOperator` role nor the `admin`
  role
- **WHEN** `u-2` opens the dead-letter view
- **THEN** the view shows an access-refused message naming the allowed roles and
  issues no dead-letter request

#### Scenario: An order-operations user without the eventOperator role is refused

- **GIVEN** user `ops-1` holds the `orderOperations` role and not `eventOperator`
  or `admin`
- **WHEN** `ops-1` opens the dead-letter view
- **THEN** the view shows an access-refused message and no dead-letter message

### Requirement: Dead-letter redrive requires confirmation and is idempotent

The dead-letter view SHALL let an authorized user redrive a dead-lettered
message only after a keyboard-operable confirmation. The redrive request MUST
carry an idempotency key created once per confirmation and re-used on
resubmission, with no other payload. On success it SHALL report the result and
refresh the list so the message leaves it; on any refusal — including one because
the message is no longer dead-lettered — it SHALL show the reason, message and
correlation id and refresh the list.

#### Scenario: Confirmed redrive submits once with an idempotency key and removes the message

- **GIVEN** `ev-1` has dead-lettered message `dl-1` of consumer
  `walking-skeleton-demo` listed and opens its redrive confirmation
- **WHEN** `ev-1` confirms and the platform accepts the redrive with status 200
  returning message id `dl-1`, consumer `walking-skeleton-demo`, event id
  `evt-1` and a redrive time
- **THEN** exactly one redrive request was submitted carrying an
  `Idempotency-Key` header and no other payload, the view reports the redrive
  result, and `dl-1` leaves the list after the refresh

#### Scenario: Dismissing the confirmation sends no redrive

- **GIVEN** dead-lettered message `dl-1` is listed
- **WHEN** `ev-1` opens the redrive confirmation for `dl-1` and dismisses it
- **THEN** no redrive request is submitted and `dl-1` stays listed

#### Scenario: A message already redriven elsewhere is reported as not found and refreshes

- **GIVEN** the view lists `dl-1` as dead-lettered and another operator has
  already redriven it, so `dl-1` is no longer in any active registration's
  dead-letter queue
- **WHEN** `ev-1` confirms redrive for `dl-1` and the platform responds with
  status 404, reason `NotFound`, message `Dead-lettered message not found` and
  correlation id `corr-4`
- **THEN** the view shows the refusal reason `NotFound`, its message and
  `corr-4` in the refusal banner (not the detail not-found state), and refreshes
  the list so `dl-1` is no longer listed as dead-lettered

#### Scenario: A forbidden redrive leaves the message listed

- **GIVEN** `ev-1` confirms redrive for `dl-1`
- **WHEN** the platform refuses the redrive with status 403, reason `Forbidden`
  and correlation id `corr-5`
- **THEN** the view shows `Forbidden` and `corr-5` and `dl-1` remains listed

#### Scenario: A duplicate confirmation redrives once

- **GIVEN** a redrive for `dl-1` was accepted with idempotency key `key-1`
- **WHEN** the same confirmation is submitted again with `key-1`
- **THEN** the platform returns the original result and `dl-1` is redriven no
  second time

#### Scenario: A network failure shows an error without a correlation id

- **GIVEN** `ev-1` confirms redrive for `dl-1`
- **WHEN** the request fails before the platform answers
- **THEN** the view shows an error message with no correlation id and refreshes
  the list

### Requirement: Dead-letter view says when no event-hub address is configured

When no event-hub address is configured for the app, the dead-letter view SHALL
say plainly that the dead-letter view is not configured — following the Studio
treatment of a not-configured optional endpoint, a clear message in place of
data — and SHALL issue no dead-letter request. It SHALL NOT show the empty-list
state and SHALL NOT fabricate an empty list.

#### Scenario: No event-hub address shows a clear notice and no empty list

- **GIVEN** Galaxy Studio runs with no event-hub address configured for the app
- **WHEN** event operator `ev-1` opens the dead-letter view
- **THEN** the view says plainly that the dead-letter view is not configured,
  shows no empty-list state and no message row, and issues no dead-letter
  request

#### Scenario: Configuring the address replaces the notice with the list

- **GIVEN** Galaxy Studio is running with no event-hub address configured for
  the app
- **WHEN** the event-hub address is configured and `ev-1` opens the dead-letter
  view
- **THEN** the view reads the dead-letter interface and shows the message list
  or its empty state, and no not-configured notice is shown
