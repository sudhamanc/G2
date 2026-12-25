# notifications Specification

## Purpose

Defines the observable behavior of the shared notification service: how hub events and scheduled deadline checks become in-app and email notifications for internal users, how notification rules are configured as data, and how delivery, deduplication, propagation and operations visibility are guaranteed.

## Requirements

### Requirement: The service consumes hub events and notifies within the propagation bound

The service SHALL consume platform events as a registered event-hub listener restricted to the event types referenced by its rules. Every consumed event MUST be deduplicated on its event id so a redelivery never produces a second notification. When an event matches an enabled rule, the resulting notifications MUST be created within the propagation bound: within 30 seconds of the event being published, under normal conditions. Events matching no enabled rule MUST produce no notification.

#### Scenario: Jeopardy event produces a notification within the propagation bound

- **GIVEN** an enabled rule for event type `PlanJeopardyRaisedEvent` with recipient resolution `projectPm`
- **WHEN** `galaxy.orchestration.PlanJeopardyRaisedEvent` is published for plan item `pi-1` of order `po-1` at time T
- **THEN** by T+30s the assigned project PM has a notification whose category is jeopardy and whose links reference order `po-1`

#### Scenario: Redelivered event produces no duplicate notification

- **GIVEN** event `ev-1` was consumed and produced notification `n-1`
- **WHEN** `ev-1` is redelivered to the service (queue redelivery or hub republish)
- **THEN** the service recognizes the event id, creates no second notification, and the recipient's notification count is unchanged

#### Scenario: Event with no matching rule is ignored

- **GIVEN** no enabled rule references event type `ProductSpecificationStateChangeEvent`
- **WHEN** `galaxy.product-catalog.ProductSpecificationStateChangeEvent` is consumed
- **THEN** no notification is created and the event is acknowledged without effect

#### Scenario: Correlation id is carried into the notification

- **GIVEN** event `ev-3` was published for order `po-9` with `correlationid` `corr-abc-123`
- **WHEN** the event matches an enabled rule and notifications are created
- **THEN** each created notification records `correlationId` `corr-abc-123` and `orderId` `po-9`, retrievable with the notification

### Requirement: Notification rules are managed configuration

Notification rules SHALL be manageable through a TMF630-style REST API (create, paginated read, update, enable/disable). A rule declares an event type or deadline-sweep trigger, an optional payload filter, channels (in-app, email), recipient resolution, severity and template. Rule commands MUST accept an `Idempotency-Key`; re-submission returns the original result. Invalid rules are rejected with a TMF-shaped 400; management requires authorization (TMF-shaped 401/403 otherwise).

#### Scenario: Rule creation is idempotent under Idempotency-Key

- **GIVEN** rule `rule-1` was created with `Idempotency-Key` `key-1`
- **WHEN** the same creation is re-submitted with the same key and payload
- **THEN** the response carries the original rule `id` and no second rule exists in the collection

#### Scenario: Invalid rule is rejected with a TMF error

- **WHEN** a caller creates a rule with an unknown channel value
- **THEN** the response has status 400 with a TMF-shaped body whose `code` and `reason` are non-empty, and no rule is stored

#### Scenario: Rule update takes effect without a deploy

- **GIVEN** an enabled jeopardy rule notifying channel in-app only
- **WHEN** an authorized caller updates the rule to add channel email and disables nothing else
- **THEN** the next matching jeopardy event produces both an in-app and an email notification, with no deployment

#### Scenario: Unauthorized rule management is forbidden

- **GIVEN** a caller holds a valid token but has no policy granting notification-rule management
- **WHEN** the caller attempts to create a rule
- **THEN** the response has status 403 with a TMF-shaped body, and no rule is stored

### Requirement: Seed rules cover the six notification categories

The service SHALL ship seeded rules for the six OM-PM-81 categories — jeopardy (`PlanJeopardyRaisedEvent`), milestone reached (`PlanMilestoneReachedEvent`, `MilestoneStateChangeEvent`), PO sent (`ProductOrderCreateEvent`, accepting `ProductOrderStateChangeEvent`), task due and overdue (sweep triggers), and at risk (`PlanItemAtRiskRaisedEvent`). All six rules SHALL be seeded enabled. A disabled rule MUST produce no notifications.

#### Scenario: Seed rules exist after deployment

- **WHEN** an authorized administrator lists the notification rules on a freshly deployed service
- **THEN** the collection contains one enabled rule per category for jeopardy, milestone reached, PO sent, task due, overdue and at risk, each referencing the event types or sweep trigger above (the at-risk rule referencing `PlanItemAtRiskRaisedEvent`)

#### Scenario: At-risk event produces a notification

- **GIVEN** the seeded at-risk rule is enabled with recipient resolution `projectPm` and event type `PlanItemAtRiskRaisedEvent`, and order `po-3`'s project is assigned to PM `pm-1`
- **WHEN** `galaxy.orchestration.PlanItemAtRiskRaisedEvent` is published for plan item `pi-3` of order `po-3`
- **THEN** `pm-1` has an at-risk notification whose links reference order `po-3` within the propagation bound

#### Scenario: Disabled rule produces no notification

- **GIVEN** a rule is disabled
- **WHEN** a matching event is published
- **THEN** no notification is created

#### Scenario: PO accepted from CPQ notifies order operations

- **GIVEN** the seeded PO-sent rule with recipient resolution `role:orderOperations` and channels in-app and email
- **WHEN** `galaxy.product-ordering.ProductOrderCreateEvent` is published for order `po-2`
- **THEN** every user holding the `orderOperations` role has an in-app notification and an email notification that order `po-2` was accepted, within the propagation bound

### Requirement: Recipient resolution is evaluated at event time

A rule's recipients SHALL be resolved when the event is consumed, against current assignments, from resolution specifiers: the task owner, the assigned project PM, holders of a named role, or named users. When a specifier resolves to no one, that specifier MUST produce no notification and the unresolved resolution MUST be recorded observably for diagnosis. A specifier resolving to the same user twice for one event MUST produce one notification per channel.

#### Scenario: Jeopardy notifies the currently assigned PM

- **GIVEN** order `po-1`'s project is assigned to PM `pm-1`, and project `pm-2` was the assignee when the order was created
- **WHEN** `PlanJeopardyRaisedEvent` for `po-1` matches the jeopardy rule with specifier `projectPm`
- **THEN** `pm-1`, not `pm-2`, receives the jeopardy notification

#### Scenario: Unresolved specifier produces no notification and is recorded

- **GIVEN** a rule with specifier `taskOwner`, and task `t-1` has no owner
- **WHEN** the task-due sweep evaluates task `t-1`
- **THEN** no notification is created for `t-1`, and an operations-visible record shows the unresolved specifier for task `t-1`

#### Scenario: Duplicate resolution yields one notification

- **GIVEN** a rule whose specifiers are `role:orderOperations` and `user:pm-1`, and `pm-1` holds the `orderOperations` role
- **WHEN** a matching event is consumed
- **THEN** `pm-1` has exactly one in-app notification for the event, not two

### Requirement: The deadline sweep produces due and overdue notifications once per due date

The service SHALL run a scheduled sweep over tasks with due dates: a task whose due date falls within the rule's configured look-ahead window produces a task-due notification, and a task past its due date and still open produces an overdue notification. Each task MUST be notified at most once per category per due date; a sweep restart or rescheduling MUST NOT re-notify an item already swept for that due date. Changing a task's due date re-opens notification for the new due date.

#### Scenario: Task within the window produces one due notification

- **GIVEN** task `t-2` is owned by `pm-3`, due in 2 days, and the task-due rule's window is 3 days
- **WHEN** the sweep runs
- **THEN** `pm-3` receives one task-due notification naming task `t-2` and its project

#### Scenario: Second sweep does not re-notify the same due date

- **GIVEN** the sweep notified `pm-3` for task `t-2` due on date D
- **WHEN** the sweep runs again before date D passes
- **THEN** `pm-3` has no additional task-due notification for `t-2`

#### Scenario: Overdue task is notified once

- **GIVEN** task `t-3` is open and past its due date, with the overdue rule enabled
- **WHEN** the sweep runs
- **THEN** the task's recipients receive one overdue notification, and subsequent sweeps produce no further overdue notification for the same due date

#### Scenario: Due-date change re-opens notification

- **GIVEN** task `t-2` was due-notified for due date D
- **WHEN** the task's due date is changed to D+5 and the task falls within the look-ahead window again
- **THEN** the next sweep produces one further task-due notification for the new due date

### Requirement: Recipients read only their own in-app notifications

The service SHALL expose, to the signed-in user, a paginated list of that user's notifications (newest first), filterable by unread state, with an unread count, and a mark-as-read action. Marking a notification read MUST be idempotent. A user MUST NOT read, mark read or count another user's notifications; an attempt to access another user's notification resource is rejected. All endpoints require a valid token (401 without one).

#### Scenario: User lists own unread notifications

- **GIVEN** `pm-1` has three notifications, two unread
- **WHEN** `pm-1` requests the notification collection filtered to unread
- **THEN** the response lists exactly the two unread notifications with paging headers, and the unread count is 2

#### Scenario: Mark-as-read is idempotent

- **GIVEN** notification `n-1` belongs to `pm-1` and is unread
- **WHEN** `pm-1` marks `n-1` read, and then marks it read again
- **THEN** `n-1` is read, no error occurs on the second call, and the unread count decreased by exactly one

#### Scenario: Reading another user's notification is forbidden

- **GIVEN** notification `n-9` belongs to `pm-2`
- **WHEN** `pm-1` requests notification `n-9` by id
- **THEN** the response has status 404 with a TMF-shaped body whose `code` and `reason` are non-empty, and no content of `n-9` is returned

### Requirement: Email delivery has bounded retries and operations visibility

The service SHALL deliver email notifications through the configured email transport and record the delivery outcome per notification. A failing send MUST be retried a bounded number of times, then marked delivery-failed, listed for operations and eligible for authorized resend — never retried forever. A delivery failure MUST NOT prevent the in-app notification from existing.

#### Scenario: Successful email delivery is recorded

- **GIVEN** a matching event with channels in-app and email, and a working transport
- **WHEN** the service processes the event
- **THEN** the in-app notification exists, an email whose subject and body match the rule's template and which links the affected order is recorded as sent, and the notification shows the sent outcome

#### Scenario: Failing transport exhausts bounded retries

- **GIVEN** the email transport rejects every send
- **WHEN** a matching event is processed
- **THEN** the in-app notification exists, and after the bounded retry attempts the notification's email delivery is marked failed with the last error reason, and no further automatic attempts occur

#### Scenario: Operations resends a failed delivery

- **GIVEN** notification `n-5` has a failed email delivery and the transport now works
- **WHEN** an authorized operator resends the delivery
- **THEN** the email is sent, `n-5`'s delivery outcome becomes sent, and the resend is recorded with operator and time

#### Scenario: Recipient without an email address gets in-app only

- **GIVEN** a matching event whose only resolved recipient has no email address on file
- **WHEN** the service processes the event with channels in-app and email
- **THEN** the in-app notification is delivered, and no send is attempted for the missing address

### Requirement: Notifications are announced for live UI updates

Every created notification and every state change of a notification (read, delivery outcome) SHALL be published on the platform event hub as `NotificationCreateEvent` or `NotificationStateChangeEvent` respectively, in the platform envelope convention with a populated `correlationid` extension, through the transactional outbox. A connected notification view MUST update without a page reload. The connected view belongs to the owning UI change and is a normative interface carried forward.

#### Scenario: Created notification is announced

- **GIVEN** event `ev-4` produced notification `n-6` for user `pm-1`
- **WHEN** `n-6` is created
- **THEN** exactly one `NotificationCreateEvent` is published with subject `n-6`, and a connected view for `pm-1` shows the notification without a page reload

#### Scenario: Read state change is announced

- **GIVEN** notification `n-6` is unread
- **WHEN** `pm-1` marks it read
- **THEN** exactly one `NotificationStateChangeEvent` is published for `n-6` with the new read state

### Requirement: Agents query notifications through a scoped read-only tool

The service SHALL expose a read-only query of the calling user's own notifications as an agent tool: results are always scoped to the authenticated calling user, the tool performs no side effects, and it MUST NOT be able to query another user's notifications or alter any notification. Gateway registration belongs to the owning agent-runtime change; a normative interface carried forward.

#### Scenario: Agent lists the calling user's notifications

- **GIVEN** an agent session authenticated as `pm-1`
- **WHEN** the agent invokes the notification query tool
- **THEN** only `pm-1`'s notifications are returned, and no notification state changes

#### Scenario: Tool cannot reach another user's data

- **GIVEN** a notification belonging to `pm-2`
- **WHEN** an agent acting as `pm-1` invokes the notification query tool with a filter naming `pm-2`
- **THEN** the result contains no notification owned by `pm-2`
