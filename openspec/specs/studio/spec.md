# studio Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of Galaxy Studio, the internal user interface: the product and service catalog designers with a visual fulfillment-pattern designer (graph editing, dry-run, promotion), the integration registry and onboarding wizard, the order-operations cockpit (live plan graph, fallout queue, dead-letter redrive, audit), and the administration of users, roles, assignments and model profiles. Access is role-based: catalog managers, service designers, integration engineers, order operations and platform admins each see the areas their role grants.

## Requirements

### Requirement: Product and service catalog design with lifecycle

Authorized users SHALL be able to create and edit product specifications and their characteristics, service specifications, decomposition rules, and move product specifications through the lifecycle draft → test → active → retired; only an active version SHALL be usable for order validation, and every change SHALL be versioned.

#### Scenario: Publishing makes a version usable

- **GIVEN** product specification `ps-1` has a version in `test`
- **WHEN** an authorized user promotes it to `active`
- **THEN** orders referencing that version validate successfully, and the previously active version (if any) is no longer the default for new orders

#### Scenario: Editing an active version is refused

- **GIVEN** product specification `ps-1` has an `active` version
- **WHEN** a user attempts to edit that version's characteristics in place
- **THEN** the edit is refused with a message that active versions are immutable and a new draft version must be created

### Requirement: Visual fulfillment-pattern designer with dry-run and promotion

Service designers SHALL be able to design a fulfillment pattern as a graph of steps (call system, wait for event, per-site fan-out, manual task, approval, timer, compensation) with retry, timeout and point-of-no-return settings per step; the designer SHALL offer a dry-run that simulates an order through the pattern showing the resulting plan, and a promotion action that makes a pattern version usable.

#### Scenario: Dry-run shows the plan before promotion

- **GIVEN** service designer draws a pattern with two call-system steps and one wait-for-event step
- **WHEN** they run a dry-run with a sample order
- **THEN** the designer displays the generated plan graph with the three steps and their dependencies, and nothing is published until promotion is confirmed

#### Scenario: Unpromoted pattern cannot be used

- **GIVEN** a pattern version exists only in draft
- **WHEN** an order is decomposed against its service specification
- **THEN** the draft pattern is not used and the order reports that no usable pattern version exists

### Requirement: Integration registry and onboarding wizard

Integration engineers SHALL be able to register an external system (endpoint, auth type, secret reference, timeouts, retry policy, rate limit, health check), upload its OpenAPI description, have an agent propose field mappings, test a call against the registered system, and bind a mapping to a fulfillment-pattern step. Switching a registered system's endpoint from a simulator to a live URL SHALL take effect without a deployment.

#### Scenario: Simulator-to-live switch without deploy

- **GIVEN** system `oso` is registered pointing at its simulator endpoint
- **WHEN** an integration engineer changes its endpoint to the live URL and saves
- **THEN** subsequent calls for `oso` go to the live URL, with no deployment step, and a test call confirms connectivity

#### Scenario: Test call reports failures clearly

- **GIVEN** a registered system's endpoint is unreachable
- **WHEN** the engineer runs a test call
- **THEN** the wizard shows the failure (timeout, auth error or rejection) with the system's error detail, and the mapping is not marked verified

### Requirement: Order-operations cockpit

Order operations staff SHALL see a cockpit with: a live plan graph per order (plan items, dependencies, states, PONR markers), a fallout queue where they can retry, skip or compensate failed items, a dead-letter view with redrive, and an audit trail of order and plan changes.

#### Scenario: Fallout item is retried from the cockpit

- **GIVEN** plan item `pi-4` of order `po-1` is in fallout after a failed system call
- **WHEN** an operator selects retry in the fallout queue
- **THEN** the item re-runs, the plan graph updates its state live, and the action is recorded in the audit trail with operator and timestamp

### Requirement: Administration of users, roles, assignments and models

Platform admins SHALL be able to manage users and roles, assign project managers to customers, and view and manage model profiles (name, provider, model, secret reference, fallback) — with credential values never displayed after being stored.

#### Scenario: Assignment takes effect in the portal

- **WHEN** an admin assigns project manager `pm-2` to customer `c-3`
- **THEN** `pm-2`'s portal session shows `c-3`'s projects after next load, without any other change

### Requirement: Role-based access across Studio

Each Studio area SHALL be visible and usable only by the roles it is granted to; a user without a role for an area SHALL be refused, and the refusal SHALL be recorded.

#### Scenario: Catalog manager cannot open the integration registry

- **GIVEN** user `u-1` holds only the catalog-manager role
- **WHEN** `u-1` navigates to the integration registry
- **THEN** access is refused with an access-denied message, and no registry data is disclosed

### Requirement: Order-operations screen shows an order's plan graph from status projections

Galaxy Studio SHALL provide an order-operations screen where an order-operations user can pick an order from the plan projection list or open it by order identifier, and see the order's rolled-up status (plan state, jeopardy, item counts) and its plan graph — every plan item with step name, state, dependencies, point-of-no-return marker and the plan's generation — rendered only from event-fed status projections, never from workflow execution history.

#### Scenario: Selecting an order from the plan list opens its plan graph

- **GIVEN** the plan projection lists `po-1` (plan state `active`, no jeopardy) and `po-2` (plan state `active`, jeopardy raised)
- **WHEN** order-operations user `ops-1` opens the order-operations screen and selects `po-1`
- **THEN** the list shows both orders with their plan state and jeopardy, and the screen shows `po-1`'s plan graph

#### Scenario: Plan graph shows items, dependencies, states, point of no return and generation

- **GIVEN** order `po-1` has plan generation 2 with item `pi-1` `completed`, `pi-2` `waiting` with a point-of-no-return marker and jeopardy raised, and `pi-3` `pending` depending on `pi-2`; and the order-status projection reports plan state `active`, jeopardy raised, 3 items total, 1 completed and 0 failed
- **WHEN** `ops-1` opens order `po-1`
- **THEN** the screen shows plan state `active`, jeopardy on the order, 3 items total with 1 completed and 0 failed, each item's state as a label with an icon (`pi-1` completed, `pi-2` waiting, `pi-3` pending), the dependency of `pi-3` on `pi-2`, the point-of-no-return marker on `pi-2`, and plan generation 2

#### Scenario: Status is read from status projections only

- **WHEN** `ops-1` opens order `po-1`
- **THEN** the screen's requests are limited to the order's status-projection reads (plan, plan items, order status and fallout tasks), no workflow execution history is requested, and the displayed states equal the projection responses

### Requirement: Order-operations screen gates access and reports load failures

The order-operations screen SHALL be usable only by users holding the order-operations role or the platform admin role. A user without that role SHALL see an access-refused message and no order, plan or fallout data; a platform refusal with status 403 SHALL render as access refused with the reason and correlation id; a projection failure SHALL render an error state with the failure's correlation id and a retry action; an order with no plan SHALL render a not-found state.

#### Scenario: User without the order-operations role is refused with no data

- **GIVEN** user `u-2` does not hold the order-operations role or the platform admin role
- **WHEN** `u-2` navigates to the Studio order-operations screen
- **THEN** the screen shows an access-refused message and no order, plan or fallout data is displayed

#### Scenario: A platform refusal renders as access refused

- **GIVEN** `ops-1` opens order `po-1`
- **WHEN** the status-projection read is refused with status 403, reason `Forbidden` and correlation id `corr-3`
- **THEN** the screen shows an access-refused message with the reason `Forbidden` and `corr-3`, and displays no order, plan or fallout data

#### Scenario: A projection failure renders a retryable error with its correlation id

- **GIVEN** the plan projection read fails with status 503 and correlation id `corr-9`
- **WHEN** `ops-1` opens order `po-1`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, and confirming retry reads the projection again

#### Scenario: An order with no plan renders a not-found state

- **WHEN** `ops-1` opens an order identifier for which no plan and no order status exist
- **THEN** the screen shows a not-found state naming the order and no plan graph or status is fabricated

### Requirement: Plan graph, order status and fallout queue update live from events

While an order's screen is open, the plan graph, order status, jeopardy and fallout queue SHALL update in place, without a manual reload, when the events reporting those changes are delivered, with a live indicator while connected and a stale banner otherwise — including from the first load when no live connection is configured. The screen SHALL keep the last status visible and re-read the projections at most every 30 seconds, and a redelivered event SHALL NOT duplicate or regress the display.

#### Scenario: A plan-item completion updates the graph live

- **GIVEN** `ops-1` has `po-1`'s plan graph open with item `pi-2` shown `waiting`
- **WHEN** a `PlanItemStateChangeEvent` reporting `pi-2` `completed` is delivered on the live channel
- **THEN** `pi-2` is shown `completed` within a few seconds without a page reload

#### Scenario: A dependent item starting updates the graph live

- **GIVEN** `ops-1` has `po-1`'s plan graph open with `pi-3` shown `pending`
- **WHEN** a `PlanItemStateChangeEvent` reporting `pi-3` `running` is delivered on the live channel
- **THEN** `pi-3` is shown `running` without a page reload

#### Scenario: Jeopardy is raised and cleared live

- **GIVEN** `ops-1` has `po-1`'s plan graph open with no jeopardy shown
- **WHEN** a `PlanJeopardyRaisedEvent` for `pi-2` is delivered on the live channel
- **THEN** `pi-2` and the order show an in-jeopardy label and icon without a page reload
- **AND WHEN** a `PlanJeopardyClearedEvent` for `pi-2` is delivered on the live channel
- **THEN** the in-jeopardy label and icon are cleared from `pi-2` and the order

#### Scenario: A fallout event adds the item to the fallout queue live

- **GIVEN** `ops-1` has the fallout queue open with no task for `pi-7` listed and `po-1`'s plan graph open
- **WHEN** a `PlanItemFalloutEvent` for `pi-7` of `po-1` reporting reason `adapter-timeout` is delivered on the live channel
- **THEN** `pi-7` appears in the fallout queue with its step name from the plan-item projection and `adapter-timeout`, and the plan graph shows `pi-7` in fallout, without a page reload

#### Scenario: A redelivered event leaves the display unchanged

- **GIVEN** `pi-2` is shown `completed` after its state-change event was applied
- **WHEN** the same `PlanItemStateChangeEvent` is delivered again
- **THEN** `pi-2` appears once in `completed` and no other displayed state changes

#### Scenario: An event of another order changes nothing

- **GIVEN** `ops-1` has `po-1`'s plan graph open
- **WHEN** a `PlanItemStateChangeEvent` for an item of order `po-2` is delivered on the live channel
- **THEN** the displayed plan graph and order status of `po-1` are unchanged and the fallout queue shows no new or changed task

#### Scenario: A screen with no live connection shows the stale banner from first load

- **GIVEN** no live event endpoint is configured for the session
- **WHEN** `ops-1` opens order `po-1`
- **THEN** the screen loads the status from the status projections, shows the stale banner from the first load, and re-reads the projections no more often than every 30 seconds

#### Scenario: A lost live connection shows a stale banner and slow refresh

- **GIVEN** `ops-1` has `po-1`'s plan graph open while the live connection is established
- **WHEN** the live connection is lost
- **THEN** the screen shows a stale banner, keeps the last status visible and re-reads the projections no more often than every 30 seconds
- **AND WHEN** the live connection is restored
- **THEN** the live indicator shows again and updates resume

### Requirement: Fallout queue applies confirmed retry, skip and compensate actions

The order-operations screen SHALL show a global fallout queue of open fallout tasks from the fallout projection — order, plan item, step name from the plan-item projection, failure reason and attempt count — and let an order-operations user retry, skip or compensate an item only after a keyboard-operable confirmation. Actions SHALL carry an idempotency key; compensate SHALL be offered only before the point of no return; a refusal SHALL show its reason and correlation id and refresh the queue.

#### Scenario: Fallout queue lists open tasks across orders only

- **GIVEN** fallout task `ft-2` (order `po-1`, item `pi-2`, step name "Activate security", reason `adapter-timeout`, 3 attempts) and `ft-4` (order `po-2`, item `pi-4`, step name "Design connectivity", reason `callback-timeout`, 1 attempt) are open, and `ft-1` is resolved
- **WHEN** `ops-1` opens the fallout queue
- **THEN** the global queue lists `ft-2` and `ft-4` from both orders with their order, item, step name, failure reason and attempt count, and `ft-1` is not listed

#### Scenario: Retry is applied once after confirmation

- **GIVEN** fallout task `ft-2` for `pi-2` of `po-1` is open and `ops-1` has `po-1`'s plan graph open
- **WHEN** `ops-1` chooses retry for `ft-2`, confirms, and the platform accepts the action
- **THEN** the action is submitted with an idempotency key, `ft-2` leaves the open queue, `pi-2` is shown `running` when its state-change event is delivered, and the audit history records exactly one retry naming `ops-1`

#### Scenario: Dismissing the confirmation sends no action

- **GIVEN** fallout task `ft-2` is open
- **WHEN** `ops-1` chooses skip for `ft-2` and dismisses the confirmation
- **THEN** no action is submitted and `ft-2` remains in the open queue

#### Scenario: Skip releases dependent items

- **GIVEN** fallout task `ft-4` for `pi-4` of `po-2` is open, `pi-4` has a pending dependent `pi-5`, and `ops-1` has `po-2`'s plan graph open
- **WHEN** `ops-1` chooses skip for `ft-4` and confirms
- **THEN** the graph shows `pi-4` as `skipped`, `pi-5` leaves `pending` when its state-change event is delivered, and `ft-4` leaves the open queue

#### Scenario: Compensate is offered only before the point of no return

- **GIVEN** fallout task `ft-2` is for item `pi-2` before its point of no return and fallout task `ft-6` is for item `pi-6` past its point of no return
- **WHEN** `ops-1` views the actions offered for `ft-2` and for `ft-6`
- **THEN** compensate is offered for `ft-2` and not offered for `ft-6`
- **AND WHEN** `ops-1` compensates `ft-2` and confirms
- **THEN** the graph shows `pi-2` as `compensating` and then `compensated` or `cancelled` from the delivered events, and `ft-2` leaves the open queue

#### Scenario: A refused action shows the error and refreshes the queue

- **GIVEN** `ops-1` has a stale fallout queue showing `ft-2` as open and `ft-2` has already been resolved by another operator
- **WHEN** `ops-1` confirms retry for `ft-2` and the platform responds with status 409, reason `Conflict` and correlation id `corr-4`
- **THEN** the screen shows the reason `Conflict` and `corr-4` and refreshes the queue so `ft-2` is no longer listed as open

#### Scenario: A forbidden action leaves the item in fallout

- **GIVEN** fallout task `ft-2` is open and the platform refuses the action with status 403, reason `Forbidden` and correlation id `corr-5`
- **WHEN** `ops-1` confirms retry for `ft-2`
- **THEN** the screen shows the refusal reason `Forbidden` and `corr-5` and `ft-2` remains in the open queue

#### Scenario: Duplicate confirmation does not act twice

- **GIVEN** a retry for `ft-2` was accepted with idempotency key `key-1`
- **WHEN** the same confirmation is submitted again with `key-1`
- **THEN** the platform returns the original result and `pi-2` is not restarted a second time

### Requirement: Galaxy Studio is served at a public address
Galaxy Studio SHALL be available at a public address over an encrypted connection only. Every screen SHALL open directly from its own address. The address SHALL also serve the interfaces Galaxy Studio calls, which SHALL keep refusing requests without a valid sign-in.

#### Scenario: A screen opens from its own address

- **WHEN** someone opens the address of a screen inside Galaxy Studio directly
- **THEN** Galaxy Studio loads

#### Scenario: Data still needs a sign-in

- **WHEN** a request for data reaches the public address without a sign-in token
- **THEN** it is refused as unauthorized, with the interface's own error response

#### Scenario: Unencrypted requests are redirected

- **WHEN** someone opens the address without encryption
- **THEN** they are sent to the encrypted address

### Requirement: Galaxy Studio sign-in returns to the hosted app
Galaxy Studio SHALL send people to the Galaxy sign-in page and SHALL bring them back to its own public address signed in. The app SHALL hold no secret, and the browser SHALL refuse to run scripts from other sites or to show the app inside another site's page.

#### Scenario: Sign-in returns to the app

- **WHEN** a person signs in from Galaxy Studio's public address
- **THEN** they return to that address signed in

#### Scenario: Another site cannot embed the app

- **WHEN** another site tries to show Galaxy Studio inside its own page
- **THEN** the browser refuses

### Requirement: Users and groups screen configures groups, memberships and user access

Galaxy Studio SHALL provide a separate Users and groups screen listing user groups and users. A platform admin SHALL see every group's name, admins, members and covered customers and every user's email, roles, direct customers and group memberships, and SHALL create, rename and delete groups, set admins, members and covered customers, and assign and remove roles and direct customers. Saving MUST persist the change and the screen MUST show the saved state.

#### Scenario: Admin creates a group from the Users and groups screen

- **GIVEN** `galaxy-admin` holds the `admin` role and no group named "Connectivity PMs" exists
- **WHEN** `galaxy-admin` opens the Users and groups screen, starts a new group, enters the name "Connectivity PMs", selects covered customer Customer B and admin `pm-1` from the pickers, and saves
- **THEN** the groups list shows "Connectivity PMs" with admin `pm-1`, no members and covered customer Customer B, and re-opening the screen still shows the saved group

#### Scenario: Admin sets a user's roles and direct customers

- **GIVEN** user `pm-3` holds no roles and has no direct customer assignment
- **WHEN** `galaxy-admin` selects the `customerProjectManager` role and Customer A as a direct customer for `pm-3` in the users list and saves
- **THEN** `pm-3`'s row shows the `customerProjectManager` role and direct customer Customer A, and re-opening the screen shows the same roles and direct customer

#### Scenario: Admin sees a user's group memberships

- **GIVEN** user `pm-2` is a member of group `g-1` named "Connectivity PMs"
- **WHEN** `galaxy-admin` opens the users list on the Users and groups screen
- **THEN** `pm-2`'s row lists group "Connectivity PMs"

#### Scenario: Admin deletes a group

- **GIVEN** user group `g-1` named "Connectivity PMs" exists
- **WHEN** `galaxy-admin` chooses delete for `g-1`, confirms, and the platform accepts the action
- **THEN** "Connectivity PMs" no longer appears in the groups list, and re-opening the screen shows it absent

#### Scenario: A refused save shows the reason and leaves the change unapplied

- **GIVEN** user group `g-1` is named "Connectivity PMs" and another group is already named "Field Services"
- **WHEN** `galaxy-admin` renames `g-1` to "Field Services" and saves, and the platform responds with status 409, reason `Conflict` and correlation id `corr-2`
- **THEN** the screen shows the reason `Conflict` and `corr-2`, the groups list still shows `g-1` as "Connectivity PMs", and no group carries the name "Field Services" twice

#### Scenario: A failed save shows an error state with its correlation id and a retry

- **GIVEN** `galaxy-admin` has entered a new group name, covered customer Customer B and admin `pm-1`
- **WHEN** `galaxy-admin` saves and the platform fails with status 503 and correlation id `corr-9`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, and the entered name, covered customer and admin remain in the form
- **AND WHEN** `galaxy-admin` confirms retry and the platform now accepts the save
- **THEN** the group is created and appears in the groups list

### Requirement: Users and groups screen uses searchable pickers with no typed identifiers

Every choice in the Users and groups screen — group admins, members, covered customers, roles and direct customers — MUST be made through a searchable picker that lists selectable entries by name and filters as the person types. A picker MUST offer only selectable entries, and the screen MUST NOT include any field where the identifier of a user, customer, role or group is typed, or accept an identifier as a selection.

#### Scenario: Covered-customers picker filters as the person types

- **GIVEN** customers Customer A (`customer-a`) and Customer B (`customer-b`) exist
- **WHEN** `galaxy-admin` opens the covered-customers picker on a group and types "B"
- **THEN** the picker lists Customer B and not Customer A, selecting Customer B adds it to the group's covered customers, and no field on the screen accepts a customer identifier typed by hand

#### Scenario: Member picker filters users by email

- **GIVEN** users `pm-1@example.internal`, `pm-2@example.internal` and `pm-3@example.internal` exist and `pm-1` administers group `g-1`
- **WHEN** `pm-1` opens the member picker for `g-1` and types "pm-2@"
- **THEN** the picker lists only `pm-2@example.internal` among matches, and selecting that entry adds `pm-2@example.internal` as a member of `g-1`

#### Scenario: Role picker lists roles by name

- **GIVEN** roles `customerProjectManager`, `programManager`, `internalReadOnly` and `orderOperations` exist
- **WHEN** `galaxy-admin` opens the role picker for user `pm-3`
- **THEN** the picker lists the roles by name, and selecting `customerProjectManager` assigns that role to `pm-3` with no role identifier typed anywhere

#### Scenario: A picker with no match offers nothing to select

- **GIVEN** no customer is named "Zzz"
- **WHEN** `galaxy-admin` types "Zzz" in the covered-customers picker
- **THEN** the picker lists no entries and no customer can be added to the group's covered customers from that search

#### Scenario: No text field on the screen accepts a typed identifier

- **WHEN** the Users and groups screen is opened by a platform admin and by a group admin
- **THEN** every user, customer, role, admin and member choice is a picker listing entries by label, and no text input on the screen accepts a user, customer, role or group identifier as a value

### Requirement: Users and groups screen gates access by platform admin and group administration

The Users and groups screen SHALL be usable only by platform admins and by users who administer at least one user group. Any other authenticated user MUST see an access-refused message, no group or user data, and the screen MUST NOT request group or user data. A platform 403 MUST render as access refused with the reason and correlation id. An access change MUST take effect on the next load: a newly appointed group admin sees their group; a removed group admin sees access refused.

#### Scenario: User without admin role and no group administration is refused

- **GIVEN** `cat-1` holds only the catalog-manager role and administers no user group
- **WHEN** `cat-1` opens the Users and groups screen
- **THEN** the screen shows an access-refused message, displays no group or user data, and issues no request for group or user data

#### Scenario: Group admin access follows an appointment or removal on the next load

- **GIVEN** `pm-1` administers no user group and opening the Users and groups screen is refused
- **WHEN** an administrator appoints `pm-1` as an admin of group `g-1` and `pm-1` reloads the screen
- **THEN** the screen shows `g-1`
- **AND WHEN** an administrator removes `pm-1` as an admin of `g-1` and `pm-1` reloads the screen
- **THEN** the screen shows access refused and no group or user data

#### Scenario: Platform 403 renders as access refused with reason and correlation id

- **GIVEN** `pm-1` was removed as an admin of group `g-1` while the screen was open
- **WHEN** a group or user read is refused with status 403, reason `Forbidden` and correlation id `corr-3`
- **THEN** the screen shows an access-refused message with reason `Forbidden` and `corr-3`, and displays no group or user data

#### Scenario: Admin sees every group and user

- **GIVEN** group `g-1` has admin `pm-1`, group `g-2` has admin `pm-3`, and users `galaxy-pm`, `pm-1`, `pm-2` and `pm-3` exist
- **WHEN** `galaxy-admin` opens the Users and groups screen
- **THEN** the groups list shows both `g-1` and `g-2`, and the users list shows `galaxy-pm`, `pm-1`, `pm-2` and `pm-3`

### Requirement: Group admin view is limited to members of administered groups

The group admin view SHALL list only the groups the caller administers, with each group's name, admins, members and covered customers. It SHALL allow adding and removing members and MUST NOT offer changing the group's name, admins or covered customers, which SHALL be read-only or absent. User roles and direct customers MUST NOT be shown or editable; the view has no role or direct-customer field or control. A refused change MUST show its reason and correlation id and remain unapplied.

#### Scenario: Group admin sees only administered groups

- **GIVEN** group `g-1` has admin `pm-1` and group `g-2` has admin `pm-3`
- **WHEN** `pm-1` opens the Users and groups screen
- **THEN** the groups list shows `g-1` only, with its name, admins, members and covered customers; `g-2` does not appear

#### Scenario: Group admin opens the address of a group they do not administer

- **GIVEN** group `g-2` has admin `pm-3` and `pm-1` administers `g-1` only
- **WHEN** `pm-1` opens the address of `g-2`
- **THEN** the screen shows access refused and no data of `g-2`

#### Scenario: Group admin adds a member from the screen

- **GIVEN** `pm-1` administers group `g-1` and user `pm-2` exists and is not a member of `g-1`
- **WHEN** `pm-1` opens `g-1`, picks `pm-2` in the member picker and saves
- **THEN** the change is saved and `g-1` shows `pm-2` as a member

#### Scenario: Group admin removes a member from the screen

- **GIVEN** `pm-1` administers group `g-1` and `pm-2` is a member of `g-1`
- **WHEN** `pm-1` removes `pm-2` in `g-1` and saves
- **THEN** the change is saved and `g-1` no longer lists `pm-2` as a member

#### Scenario: Group admin has no user roles or direct customers and no controls for them

- **GIVEN** `pm-1` administers group `g-1`, user `pm-3` holds `customerProjectManager`, and `pm-3` is assigned directly to `customer-a`
- **WHEN** `pm-1` opens the Users and groups screen
- **THEN** no role or direct-customer value is shown for any user (those fields are absent, not read-only), and the screen offers no control to assign or remove roles or to change direct customers

#### Scenario: Group admin controls for group admins, customers and name are absent or read-only

- **GIVEN** `pm-1` administers group `g-1`
- **WHEN** `pm-1` views `g-1` on the Users and groups screen
- **THEN** `g-1`'s admins and covered customers are shown read-only or not at all, and the screen offers no control to rename `g-1` or to change its admins or covered customers

#### Scenario: A stale group admin change is refused and left unapplied

- **GIVEN** `pm-1` opened group `g-1` as its admin, and an administrator then removed `pm-1` as an admin of `g-1`
- **WHEN** `pm-1` picks `pm-3` in the member picker and saves, and the platform responds with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5`, refreshes the view, and `g-1` does not list `pm-3` as a member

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
