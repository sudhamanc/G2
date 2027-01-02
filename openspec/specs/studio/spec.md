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

### Requirement: Studio shell groups navigation by area and shows admin entries only to permitted roles

The Studio shell SHALL group its primary navigation into an Operations area and an Admin area, every entry opening its screen from its own address. Role definitions, Model registry and Audit trail SHALL appear only to callers holding the platform admin role; Orders, Umbrella orders and Fallout only to order-operations or admin callers; Dead letter only to event-operator or admin callers; Reference data and Users and groups to every signed-in caller.

#### Scenario: An administrator sees every area and the Admin entries

- **GIVEN** `galaxy-admin` holds the `admin` role
- **WHEN** `galaxy-admin` opens any Studio screen
- **THEN** the primary navigation shows Reference data (`/operations/reference-data`), Users and groups (`/admin/users-and-groups`), Orders (`/operations/orders`), Umbrella orders (`/operations/umbrella-orders`), Fallout (`/operations/fallout`), Dead letter (`/operations/dead-letter`), Role definitions (`/admin/roles`), Model registry (`/admin/model-registry`) and Audit trail (`/admin/audit`), with the Admin area listing Users and groups, Role definitions, Model registry and Audit trail

#### Scenario: A catalog manager sees no admin-only entry

- **GIVEN** `cat-1` holds only the `catalogManager` role
- **WHEN** `cat-1` opens any Studio screen
- **THEN** the primary navigation shows Reference data and Users and groups, and shows no link to Role definitions, Model registry, Audit trail, Orders, Umbrella orders, Fallout or Dead letter

#### Scenario: An order-operations user sees the operations entries and no admin-only entry

- **GIVEN** `ops-1` holds only the `orderOperations` role
- **WHEN** `ops-1` opens any Studio screen
- **THEN** the primary navigation shows Reference data, Users and groups, Orders, Umbrella orders and Fallout, and shows no link to Role definitions, Model registry, Audit trail or Dead letter

#### Scenario: An event operator sees the Dead letter entry and no admin-only entry

- **GIVEN** `ev-1` holds only the `eventOperator` role
- **WHEN** `ev-1` opens any Studio screen
- **THEN** the primary navigation shows Reference data, Users and groups and Dead letter, and shows no link to Role definitions, Model registry, Audit trail, Orders, Umbrella orders or Fallout

#### Scenario: Every admin screen opens from its own address

- **GIVEN** `galaxy-admin` holds the `admin` role
- **WHEN** `galaxy-admin` opens `/admin/roles`, `/admin/model-registry` and `/admin/audit` directly
- **THEN** the Role definitions, Model registry and Audit trail screens load respectively

### Requirement: Admin screens are usable only by platform admins

The Role definitions, Model registry and Audit trail screens SHALL be usable only by callers holding the platform admin role. Any other authenticated caller SHALL see an access-refused message naming that role and no role, profile, binding or audit data, and the screen MUST issue no request for it. A platform 403 SHALL render as access refused with the reason and correlation id, and an access change MUST take effect for a caller holding a new access token.

#### Scenario: A non-admin is refused with no admin reads

- **GIVEN** `cat-1` holds only the `catalogManager` role
- **WHEN** `cat-1` opens `/admin/roles`, `/admin/model-registry` and `/admin/audit`
- **THEN** each screen shows an access-refused message naming the platform admin role, displays no role, model profile, binding or audit entry, and issues no request to the role, model-registry or audit interface

#### Scenario: A platform refusal renders as access refused with reason and correlation id

- **GIVEN** `galaxy-admin` opens the Audit trail screen
- **WHEN** the platform audit read is refused with status 403, reason `Forbidden` and correlation id `corr-3`
- **THEN** the screen shows an access-refused message with reason `Forbidden` and `corr-3` and displays no audit entry

#### Scenario: An access change takes effect with a new access token

- **GIVEN** `pm-4` holds no admin role and `/admin/roles` shows access refused
- **WHEN** an administrator assigns the `admin` role to `pm-4`, and `pm-4` signs in again (obtaining a new access token) and reopens `/admin/roles`
- **THEN** the screen lists the roles
- **AND WHEN** an administrator removes the `admin` role from `pm-4`, and `pm-4` signs in again (obtaining a new access token) and reloads `/admin/roles`
- **THEN** the screen shows access refused and no role data

### Requirement: Admin screens show loading, empty and retryable failure states

Each admin screen SHALL show a loading state while it reads, an empty state when the list it shows has no entries, and MUST NOT show an empty list in place of a failed read. A failed read SHALL render an error state displaying the failure's correlation id with a retry action that re-reads the failed interface.

#### Scenario: A screen shows a loading state while its read is pending

- **GIVEN** the role collection read has not answered yet
- **WHEN** `galaxy-admin` opens `/admin/roles`
- **THEN** the screen shows a loading state and no role row

#### Scenario: An empty role collection shows the empty state

- **GIVEN** the platform reports no roles
- **WHEN** `galaxy-admin` opens `/admin/roles`
- **THEN** the screen shows an empty state and no role row

#### Scenario: A read failure renders a retryable error with its correlation id

- **GIVEN** the model-profile read fails with status 503 and correlation id `corr-9`
- **WHEN** `galaxy-admin` opens `/admin/model-registry`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, shows no empty-list state and no model profile
- **AND WHEN** `galaxy-admin` confirms retry and the read now returns profiles `reasoning` and `fast`
- **THEN** the screen lists `reasoning` and `fast`

### Requirement: Role definitions screen lists, creates and updates roles

The Role definitions screen SHALL list every role with its name, description and whether it is a system role, and SHALL let a platform admin create a role with a name and description and update a role's description and, for a non-system role, its name. Saving MUST persist the change and the screen MUST show the saved state. A system role's name MUST NOT be offered for editing.

#### Scenario: Admin sees every role

- **GIVEN** roles `admin` (system, description "Platform administrator — sees all customers and all admin APIs."), `customerProjectManager` (system, description "Customer project manager — sees only assigned customers' data.") and `billingClerk` (not a system role) exist
- **WHEN** `galaxy-admin` opens `/admin/roles`
- **THEN** the roles list shows all three with their names and descriptions, marking `admin` and `customerProjectManager` as system roles and `billingClerk` as not a system role

#### Scenario: Admin creates a role

- **GIVEN** `galaxy-admin` holds the `admin` role and no role named `billingClerk` exists
- **WHEN** `galaxy-admin` opens `/admin/roles`, starts a new role, enters the name `billingClerk` and the description "Can read billing-bridge records.", and saves
- **THEN** the roles list shows `billingClerk` with that description and as not a system role, and re-opening the screen still shows it

#### Scenario: Admin updates a non-system role's name and description

- **GIVEN** role `billingClerk` exists with description "Can read billing-bridge records."
- **WHEN** `galaxy-admin` changes its name to `billingOfficer` and its description to "Can read billing-bridge and inventory records.", and saves
- **THEN** the roles list shows `billingOfficer` with the new description, and re-opening the screen shows the same

#### Scenario: A system role's description changes but its name is not editable

- **GIVEN** role `admin` is a system role with description "Platform administrator — sees all customers and all admin APIs."
- **WHEN** `galaxy-admin` opens the edit for `admin` and changes its description to "Platform administrator."
- **THEN** the name `admin` is shown read-only with no control to change it, and saving persists the new description, which re-opening the screen shows with the name unchanged

#### Scenario: A refused save shows the reason and leaves the change unapplied

- **GIVEN** roles `billingClerk` and `billingOfficer` exist
- **WHEN** `galaxy-admin` renames `billingClerk` to `billingOfficer` and saves, and the platform responds with status 409, reason `Conflict` and correlation id `corr-2`
- **THEN** the screen shows `Conflict` and `corr-2`, the roles list still shows `billingClerk`, and exactly one role named `billingOfficer` exists

#### Scenario: A blank role name is rejected before any request

- **GIVEN** `galaxy-admin` starts a new role
- **WHEN** `galaxy-admin` leaves the name blank and saves
- **THEN** the screen shows a validation message naming the name field and submits no create request

#### Scenario: A forbidden role save shows the refusal and leaves the list unchanged

- **GIVEN** `galaxy-admin` has the Role definitions screen open with new role `billingClerk`
- **WHEN** `galaxy-admin` saves and the platform refuses with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5` and the roles list is unchanged

#### Scenario: A failed save shows an error state with its correlation id and a retry

- **GIVEN** `galaxy-admin` has entered the name `billingClerk` and the description "Can read billing-bridge records." for a new role
- **WHEN** `galaxy-admin` saves and the platform fails with status 503 and correlation id `corr-9`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, and the entered name and description remain in the form
- **AND WHEN** `galaxy-admin` confirms retry and the platform now accepts the save
- **THEN** the role is created and appears in the roles list

### Requirement: Admin commands carry an idempotency key and apply once

Every command an admin screen submits — creating or updating a role, creating or updating a model profile, activating or deactivating a profile, binding or rebinding an agent — SHALL carry an `Idempotency-Key` created once per submission or confirmation and re-used when the same submission is retried. A repeated submission SHALL return the original result and MUST apply the change once. The connectivity test SHALL send no idempotency key.

#### Scenario: A retried save sends the same idempotency key

- **GIVEN** `galaxy-admin` saves a new role and the platform fails with status 503 and correlation id `corr-9`
- **WHEN** `galaxy-admin` confirms the retry and the platform accepts the save
- **THEN** the accepted request carried the same `Idempotency-Key` header as the failed attempt

#### Scenario: A duplicate submission with the same key applies once

- **GIVEN** a rebind of agent `order-intake` from profile `reasoning` to profile `fast` was accepted with `Idempotency-Key` `key-1`
- **WHEN** the same submission is sent again with `key-1`
- **THEN** the platform returns the original result and the binding shows `order-intake` bound to `fast` with no further change

#### Scenario: The connectivity test sends no idempotency key

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `fast`
- **WHEN** the test request is submitted
- **THEN** the request carries no `Idempotency-Key` header

### Requirement: Model registry screen lists profiles and agent bindings without credentials

The Model registry screen SHALL list every model profile — name, provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens, fallback profile name and state — and every agent-to-profile binding with its agent name and profile name. It SHALL show the secret reference only: no credential value SHALL be displayed, and the screen SHALL offer no field for entering a credential value.

#### Scenario: Admin sees the profiles and their bindings

- **GIVEN** profiles `reasoning` (provider `openai`, model identifier `gpt-4o`, base URL `https://api.openai.com/v1`, auth type `apiKey`, secret reference `galaxy-model-openai-primary`, timeout 60, maximum tokens 4096, fallback `fast`, state `active`) and `fast` (provider `anthropic`, model identifier `claude-3-5-haiku-20241022`, base URL `https://api.anthropic.com`, auth type `apiKey`, secret reference `galaxy-model-anthropic-fast`, timeout 30, maximum tokens 2048, no fallback, state `active`) exist, and binding `order-intake` to `reasoning` exists
- **WHEN** `galaxy-admin` opens `/admin/model-registry`
- **THEN** the screen lists both profiles with their name, provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens, fallback and state, and lists binding `order-intake` bound to profile `reasoning`

#### Scenario: The screen shows the secret reference and never a credential value

- **GIVEN** the profile read for `fast` returns secret reference `galaxy-model-anthropic-fast`
- **WHEN** `galaxy-admin` opens `/admin/model-registry` and the profile form for `fast`
- **THEN** the secret reference is shown as text, no credential value appears on the screen, and the screen offers no field for entering a credential value

#### Scenario: The profile form offers the existing profiles as fallback choices

- **GIVEN** profiles `reasoning` and `fast` exist
- **WHEN** `galaxy-admin` opens the form for a new profile and the fallback choice
- **THEN** the fallback choice lists `reasoning`, `fast` and an option for no fallback, and selecting `fast` sets the fallback to `fast` with no profile name typed

### Requirement: Model registry screen creates and edits model profiles

The Model registry screen SHALL let a platform admin create a model profile with name, provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens and optional fallback, and edit a profile's provider, base URL, model identifier, authentication type, secret reference, timeout, maximum tokens and fallback. Saving MUST persist the change and re-opening MUST show it; a profile's name and state are not editable in the form.

#### Scenario: Admin creates a model profile

- **GIVEN** no profile named `slowpoke` exists
- **WHEN** `galaxy-admin` creates a profile named `slowpoke` with provider `vllm`, base URL `https://vllm.example.test/v1`, model identifier `llama-3`, auth type `apiKey`, secret reference `galaxy-model-slowpoke`, timeout 90, maximum tokens 2048 and no fallback, and saves
- **THEN** the profiles list shows `slowpoke` with those values and state `active`, and re-opening the screen shows the same

#### Scenario: Admin edits a profile's model identifier and secret reference

- **GIVEN** profile `fast` has model identifier `claude-3-5-haiku-20241022` and secret reference `galaxy-model-sec-old`
- **WHEN** `galaxy-admin` changes its model identifier to `claude-3-5-sonnet-20241022` and its secret reference to `galaxy-model-sec-new`, and saves
- **THEN** the profiles list shows `claude-3-5-sonnet-20241022` and `galaxy-model-sec-new`, every other field of `fast` is unchanged, and re-opening the screen shows the same

#### Scenario: A profile's name and state are not editable in the profile form

- **GIVEN** profile `fast` exists and is active
- **WHEN** `galaxy-admin` opens the edit form for `fast`
- **THEN** the name is shown read-only with no control to change it, and no field in the form sets the state

#### Scenario: A profile with a missing base URL is refused naming the field

- **GIVEN** `galaxy-admin` has the profile form open for a new profile
- **WHEN** `galaxy-admin` saves and the platform responds with status 400, reason `InvalidInput`, message `baseUrl is required` and correlation id `corr-3`
- **THEN** the screen shows `InvalidInput`, `baseUrl is required` and `corr-3`, and the profiles list is unchanged

#### Scenario: A duplicate profile name is refused and leaves the list unchanged

- **GIVEN** profile `reasoning` exists
- **WHEN** `galaxy-admin` creates a profile named `reasoning` and saves, and the platform responds with status 409, reason `Conflict`, message `Model profile 'reasoning' already exists` and correlation id `corr-2`
- **THEN** the screen shows `Conflict` and `corr-2`, and the profiles list holds exactly one profile named `reasoning`

#### Scenario: A fallback cycle is refused with the reason the platform reports

- **GIVEN** profile `reasoning` declares fallback `fast`, and profile `fast` declares no fallback
- **WHEN** `galaxy-admin` edits `fast` to declare fallback `reasoning` and saves, and the platform responds with status 400, reason `InvalidInput`, message `fallbackProfileName would create a cycle: fast → reasoning → fast` and correlation id `corr-4`
- **THEN** the screen shows `InvalidInput`, the message and `corr-4`, and `fast` still declares no fallback

#### Scenario: A failed profile save keeps the entered values and retries

- **GIVEN** `galaxy-admin` has entered the values for a new profile named `slowpoke`
- **WHEN** `galaxy-admin` saves and the platform fails with status 503 and correlation id `corr-9`
- **THEN** the screen shows an error state displaying `corr-9` and a retry action, and the entered values remain in the form
- **AND WHEN** `galaxy-admin` confirms retry and the platform now accepts the save
- **THEN** `slowpoke` appears in the profiles list

### Requirement: Model registry screen activates and deactivates profiles with confirmation

The Model registry screen SHALL let a platform admin deactivate an active profile and activate an inactive profile only after a keyboard-operable confirmation. A dismissed confirmation MUST send no request; on success the profile SHALL show its new state and keep it on re-opening; a refusal SHALL show the reason and correlation id and refresh the profile's state.

#### Scenario: A confirmed deactivation shows the inactive state

- **GIVEN** profile `fast` is active and `galaxy-admin` opens its deactivate confirmation
- **WHEN** `galaxy-admin` confirms and the platform accepts the deactivation, announcing a `ModelProfileStateChangeEvent` naming profile `fast` with state `inactive`
- **THEN** the profiles list shows `fast` as `inactive`, offers activation for `fast` and no deactivation, and re-opening the screen shows `fast` as `inactive`

#### Scenario: Dismissing the confirmation sends no state change

- **GIVEN** profile `fast` is active
- **WHEN** `galaxy-admin` opens the deactivate confirmation for `fast` and dismisses it
- **THEN** no activation or deactivation request is submitted and `fast` stays active

#### Scenario: A profile already inactive is reported and its state refreshes

- **GIVEN** the profiles list shows `fast` as active and another administrator has deactivated it in the meantime
- **WHEN** `galaxy-admin` confirms deactivate for `fast` and the platform responds with status 409, reason `Conflict` and correlation id `corr-4`
- **THEN** the screen shows `Conflict` and `corr-4` and the profiles list refreshes so `fast` is shown as `inactive`

#### Scenario: A forbidden state change is reported and leaves the state unchanged

- **GIVEN** the profiles list shows `fast` as active
- **WHEN** `galaxy-admin` confirms deactivate for `fast` and the platform refuses with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5` and `fast` remains shown as `active`

### Requirement: Model registry screen tests a profile's connectivity

The Model registry screen SHALL let a platform admin run a connectivity test for a profile and show the result: `healthy`, or `unhealthy` with the reason the platform states. The result SHALL name the tested profile and MUST NOT display a credential value; a test MUST NOT change the profile's stored configuration.

#### Scenario: A healthy profile reports healthy

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `fast`
- **WHEN** the platform returns status `healthy` with test time `2026-12-08T10:05:00Z`
- **THEN** the screen shows profile `fast` as `healthy` with that test time and no credential value

#### Scenario: An unhealthy profile reports the platform's reason

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `slowpoke`
- **WHEN** the platform returns status `unhealthy` with reason `timeout`
- **THEN** the screen shows profile `slowpoke` as `unhealthy` with reason `timeout`, and the listed configuration of `slowpoke` is unchanged

#### Scenario: A refused test shows the reason and correlation id

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `fast`
- **WHEN** the platform refuses with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5` and shows no result status for that test

#### Scenario: A failed test renders a retryable error with its correlation id

- **GIVEN** `galaxy-admin` runs the connectivity test for profile `fast`
- **WHEN** the platform fails with status 503 and correlation id `corr-8`
- **THEN** the screen shows an error state displaying `corr-8` and a retry action
- **AND WHEN** `galaxy-admin` confirms retry and the platform now returns status `healthy`
- **THEN** the screen shows profile `fast` as `healthy`

### Requirement: Model registry screen binds and rebinds agents to profiles

The Model registry screen SHALL let a platform admin bind an unbound agent to a profile and rebind a bound agent to another profile, each chosen from the active profiles. Saving MUST persist the change and the binding list SHALL show the new profile after re-opening; closing the form without saving MUST send no change; a refusal SHALL show the reason and correlation id and keep the binding as it was.

#### Scenario: Admin rebinds an agent to another profile

- **GIVEN** binding `order-intake` to profile `reasoning` exists and profiles `reasoning` and `fast` are active
- **WHEN** `galaxy-admin` opens the rebind for `order-intake`, chooses `fast` from the profile choices, saves, and the platform accepts
- **THEN** exactly one binding-change request was submitted carrying an `Idempotency-Key` header, the bindings list shows `order-intake` bound to `fast`, and re-opening the screen shows the same

#### Scenario: The profile choice lists only active profiles

- **GIVEN** profiles `reasoning` and `fast` are active and profile `slowpoke` is inactive
- **WHEN** `galaxy-admin` opens the rebind for `order-intake`
- **THEN** the profile choice lists `reasoning` and `fast` and not `slowpoke`, and selecting `fast` sets it with no profile name typed

#### Scenario: Closing the rebind form without saving sends no change

- **GIVEN** binding `order-intake` to profile `reasoning` exists and profile `fast` is active
- **WHEN** `galaxy-admin` opens the rebind for `order-intake`, chooses `fast` and closes the form without saving
- **THEN** no binding-change request is submitted and the bindings list still shows `order-intake` bound to `reasoning`

#### Scenario: Rebinding to a profile the platform reports missing is refused

- **GIVEN** binding `order-intake` to profile `reasoning` exists, the profile choices list the active profile `fast`, and `fast` has since been removed
- **WHEN** `galaxy-admin` rebinds `order-intake` to `fast` and the platform responds with status 400, reason `InvalidInput`, message `profile 'fast' was not found` and correlation id `corr-6`
- **THEN** the screen shows `InvalidInput`, the message and `corr-6`, and the bindings list still shows `order-intake` bound to `reasoning`

#### Scenario: Admin binds an unbound agent

- **GIVEN** agent `catalog-design` has no binding and profiles `reasoning` and `fast` are active
- **WHEN** `galaxy-admin` binds agent `catalog-design` to profile `reasoning` and saves
- **THEN** the bindings list shows `catalog-design` bound to `reasoning`, and re-opening the screen shows the same

#### Scenario: A binding for an already-bound agent is refused

- **GIVEN** binding `order-intake` to profile `reasoning` exists
- **WHEN** `galaxy-admin` creates a binding for agent `order-intake` and the platform responds with status 409, reason `Conflict` and correlation id `corr-7`
- **THEN** the screen shows `Conflict` and `corr-7`, and `order-intake` has one binding

#### Scenario: A forbidden rebind leaves the binding unchanged

- **GIVEN** binding `order-intake` to profile `reasoning` exists and profile `fast` is active
- **WHEN** `galaxy-admin` rebinds `order-intake` to `fast` and the platform refuses with status 403, reason `Forbidden` and correlation id `corr-5`
- **THEN** the screen shows `Forbidden` and `corr-5` and the bindings list still shows `order-intake` bound to `reasoning`

#### Scenario: A rebind from the screen takes effect with no deploy

- **GIVEN** agent `order-intake` is bound to profile `reasoning`, profile `fast` is active, and `galaxy-admin` has the Model registry screen open
- **WHEN** `galaxy-admin` rebinds `order-intake` to `fast` and the platform accepts
- **THEN** the next resolution of `order-intake`'s effective model configuration returns profile `fast`'s configuration, the platform announces an `AgentModelBindingChangeEvent` naming agent `order-intake`, old profile `reasoning` and new profile `fast`, and no deployment occurred

### Requirement: Audit trail screen lists and filters platform audit entries

The Audit trail screen SHALL list platform audit entries newest first, each with actor, action, target, outcome, timestamp and correlation id, and SHALL filter the list by actor, action, outcome and creation-time window passed to the audit read. An empty result SHALL show an empty state, and opening one entry SHALL show its full record.

#### Scenario: Admin sees the platform audit entries newest first

- **GIVEN** audit entry `e-2` (actor `admin-demo-sub`, action `assignment.create`, target `9c4e8a1b-0000-4000-8000-000000000002`, outcome `success`, correlation id `corr-b-2`, created at `2026-12-04T10:10:00Z`) and audit entry `e-1` (actor `pm-1`, action `request.denied`, target `customer-b`, outcome `denied`, correlation id `corr-a-1`, created at `2026-12-04T10:00:00Z`) exist
- **WHEN** `galaxy-admin` opens `/admin/audit`
- **THEN** the list shows `e-2` before `e-1`, and each entry shows its actor, action, target, outcome, timestamp and correlation id

#### Scenario: Filtering by outcome narrows the list and is passed to the read

- **GIVEN** entries `e-2` (outcome `success`) and `e-1` (outcome `denied`) exist
- **WHEN** `galaxy-admin` selects outcome `denied`
- **THEN** the audit list shows only `e-1`, the audit read carried outcome `denied`, and clearing the filter shows both entries again

#### Scenario: Filtering by actor, action and time window narrows the list

- **GIVEN** entries `e-2` (actor `admin-demo-sub`, action `assignment.create`, created at `2026-12-04T10:10:00Z`) and `e-1` (actor `pm-1`, action `request.denied`, created at `2026-12-04T10:00:00Z`) exist
- **WHEN** `galaxy-admin` enters actor `admin-demo-sub`, action `assignment.create`, and a time window from `2026-12-04T10:05:00Z` to `2026-12-04T10:15:00Z`
- **THEN** the audit read carried those filter values and the list shows only `e-2`

#### Scenario: No matching entry shows the empty state

- **GIVEN** no audit entry has outcome `failed`
- **WHEN** `galaxy-admin` selects outcome `failed`
- **THEN** the screen shows an empty state and no audit entry row

#### Scenario: Opening an entry shows its full record

- **GIVEN** entry `e-2` (actor `admin-demo-sub`, actor kind `user`, action `assignment.create`, target `9c4e8a1b-0000-4000-8000-000000000002`, outcome `success`, correlation id `corr-b-2`, created at `2026-12-04T10:10:00Z`) is listed
- **WHEN** `galaxy-admin` opens `e-2`
- **THEN** the screen shows actor `admin-demo-sub`, actor kind `user`, action `assignment.create`, target `9c4e8a1b-0000-4000-8000-000000000002`, outcome `success`, correlation id `corr-b-2` and the creation time

### Requirement: Audit trail screen shows model-registry audit entries with changed fields

The Audit trail screen SHALL show the model-registry audit entries newest first — actor, action, target type, target name, each changed field with its old and new value, correlation id and timestamp — and MUST NOT display a credential value. A failed read of one audit list SHALL show an error state with its correlation id and retry for that list alone, keeping the other list's entries.

#### Scenario: A registry audit entry shows the changed fields

- **GIVEN** registry audit entry `r-1` (actor `admin-user-sub`, action `binding.rebind`, target type `agentModelBinding`, target name `order-intake`, changed field `profileName` from `reasoning` to `fast`, correlation id `corr-rebind-123`, created at `2026-12-08T10:20:00Z`) exists
- **WHEN** `galaxy-admin` opens `/admin/audit`
- **THEN** the registry audit list shows `r-1` with actor `admin-user-sub`, action `binding.rebind`, target type `agentModelBinding`, target name `order-intake`, the change `profileName` from `reasoning` to `fast`, `corr-rebind-123` and its timestamp

#### Scenario: A profile update entry shows the changed model and no credential value

- **GIVEN** registry audit entry `r-2` (actor `admin-user-sub`, action `profile.update`, target type `modelProfile`, target name `reasoning`, changed field `modelId` from `model-a` to `model-b`, correlation id `corr-2`, created at `2026-12-08T10:30:00Z`) exists
- **WHEN** `galaxy-admin` opens `/admin/audit`
- **THEN** the registry audit list shows the change `modelId` from `model-a` to `model-b`, and no credential value appears in the entry

#### Scenario: A failed registry audit read shows a retryable error and keeps the platform entries

- **GIVEN** platform audit entries `e-2` and `e-1` are listed on `/admin/audit`
- **WHEN** the model-registry audit read fails with status 503 and correlation id `corr-9`
- **THEN** the registry audit list shows an error state displaying `corr-9` and a retry action, the platform audit entries `e-2` and `e-1` remain listed
- **AND WHEN** `galaxy-admin` confirms retry and the read now returns entry `r-1`
- **THEN** the registry audit list shows `r-1`

### Requirement: The hosted Studio serves the event hub interface on its own address

The hosted Studio's public address SHALL serve the event hub's interface — hub, publish, dead-letter resources and the dead-letter redrive command — by forwarding `/tmf-api/event/*` to the event hub, as it does for the interfaces the app already calls. The Studio runtime configuration MUST give the event hub base address as the Studio's own origin (`/`), so the browser reaches it only through that address and no cross-origin access is added. Requests without a valid token MUST still be refused.

#### Scenario: A dead-letter request from the hosted Studio is answered by the event hub

- **GIVEN** a signed-in user opens Galaxy Studio at its public address
- **WHEN** the browser requests `/tmf-api/event/v4/deadLetter` through the Studio's public address with the sign-in token
- **THEN** the request is forwarded to the event hub API and its status and body are returned unchanged, and the browser made no request to another origin

#### Scenario: The event hub address in the Studio's configuration is its own origin

- **WHEN** the hosted Studio loads and its runtime configuration is inspected
- **THEN** the event hub interface's base address is `/`, the Studio's own origin, and the configuration carries no secret

#### Scenario: The Studio address does not open the event hub without a sign-in

- **WHEN** a request for `/tmf-api/event/v4/deadLetter` reaches the Studio's public address without a valid sign-in token
- **THEN** it is refused as unauthorized with the event hub's own error response

#### Scenario: The event hub is not reachable from the Studio by another origin

- **GIVEN** the hosted Studio page is loaded at its public address
- **WHEN** the page's permitted connections are inspected
- **THEN** the event hub is reached only on the Studio's own origin and no event hub origin was added to the page's permissions

#### Scenario: A redrive command submitted through the Studio address reaches the event hub

- **GIVEN** a dead-lettered message exists and its identifier is known to a signed-in operator
- **WHEN** the operator submits `POST /tmf-api/event/v4/deadLetter/{id}/redrive` through the Studio's public address with an `Idempotency-Key`
- **THEN** the request is forwarded to the event hub API, the event hub's response is returned, and a repeated submission with the same key returns the original result
