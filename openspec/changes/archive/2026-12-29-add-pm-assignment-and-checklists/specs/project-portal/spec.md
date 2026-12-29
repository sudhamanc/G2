# Spec Delta

## ADDED Requirements

### Requirement: Unassigned queue and assignment actions in the portal

The portal SHALL show the shared unassigned queue to `customerProjectManager`, `programManager` and `admin` callers, listing each unassigned project with name, customer reference and creation time; `internalReadOnly` callers MUST NOT see it. It SHALL offer claim to project managers and assign or transfer to program managers (within oversight scope) and admins, enforcing target customer coverage. After assignment the project SHALL leave the queue, show its owner, and update live without reload.

#### Scenario: New unassigned project appears in the queue

- **GIVEN** a project was created without an owner
- **WHEN** a `customerProjectManager` opens the unassigned queue
- **THEN** the project is listed with its name, customer and creation time, and a claim action is offered

#### Scenario: Claiming removes the project from the queue live

- **GIVEN** `pm-1` has the unassigned queue open and is assigned to the listed project's customer
- **WHEN** `pm-1` claims the listed project `proj-1`
- **THEN** `proj-1` disappears from the queue without a reload and opens with `pm-1` shown as owner

#### Scenario: Program manager cannot assign outside the oversight scope

- **GIVEN** `pgm-1` does not oversee `pm-2`
- **WHEN** `pgm-1` attempts to assign a project owned by `pm-2` from the portal
- **THEN** the action is refused with an access-refused message and no assignment is made

#### Scenario: Claim is refused when the caller does not cover the project's customer

- **GIVEN** `pm-1` is assigned to customer `c-1` only and unassigned project `proj-9` belongs to customer `c-2`
- **WHEN** `pm-1` attempts to claim `proj-9` from the queue
- **THEN** the portal shows the refusal and `proj-9` remains unassigned

#### Scenario: Read-only caller cannot open the unassigned queue

- **GIVEN** a user holding only `internalReadOnly`
- **WHEN** the user navigates to the unassigned queue view
- **THEN** the portal shows an access-refused message and no queue entries

### Requirement: My follow-ups view

The portal SHALL show every signed-in user a "my follow-ups" view listing the projects they own and the tasks assigned to them that are open or in progress — including ad hoc tasks. Checklist items SHALL NOT be listed. Entries SHALL be flagged as overdue when past their due date, the view SHALL be scoped to the signed-in user, and it SHALL update live as ownership and task assignments change.

#### Scenario: Follow-ups aggregate owned projects and tasks

- **GIVEN** `pm-1` owns project `proj-1`, has one open task `t-1`, and `proj-1` has open checklist items
- **WHEN** `pm-1` opens "my follow-ups"
- **THEN** the view lists `proj-1` and `t-1`, lists no checklist items, and shows nothing belonging to another user

#### Scenario: Transferred task moves between follow-up lists

- **GIVEN** task `t-1` is assigned to `pm-1`
- **WHEN** `pm-1` transfers `t-1` to `pm-2`
- **THEN** `t-1` leaves `pm-1`'s follow-ups and appears in `pm-2`'s follow-ups without either user reloading

#### Scenario: Overdue follow-up is flagged

- **GIVEN** `pm-1` has an open task whose due date has passed
- **WHEN** `pm-1` opens "my follow-ups"
- **THEN** the task is shown with an overdue flag and its due date

#### Scenario: Completed or bypassed task leaves follow-ups

- **GIVEN** task `t-1` is open and assigned to `pm-1`
- **WHEN** `t-1` is completed or bypassed with a reason
- **THEN** `t-1` no longer appears in `pm-1`'s follow-ups

### Requirement: Handoff and closure checklists are actionable in the portal

The project detail view SHALL show the handoff and closure checklists with each item's state and, for completed items, the completing actor and timestamp. Authorized users SHALL be able to complete items and supply an acceptance evidence reference. Attempting to mark the project ready or close it while mandatory items are open or customer acceptance is missing SHALL present the named blockers without proceeding; once cleared the gate indication SHALL clear and the action become available.

#### Scenario: Gate feedback names the open items

- **GIVEN** `proj-1`'s handoff checklist has one open mandatory item
- **WHEN** `pm-1` attempts to mark `proj-1` ready for execution in the portal
- **THEN** the portal shows the open mandatory item by name and the project does not become ready

#### Scenario: Completing the last mandatory item clears the gate

- **GIVEN** `proj-1` has exactly one open mandatory handoff item
- **WHEN** `pm-1` completes that item
- **THEN** the item shows as complete with `pm-1` and a timestamp, the gate indication clears, and marking the project ready now succeeds from the portal

#### Scenario: Closure is offered only when the checklist is complete and acceptance is captured

- **GIVEN** `proj-1` has an open mandatory closure item
- **WHEN** `pm-1` views the closure action
- **THEN** the closure action reports the open items instead of closing, and after the items are completed and customer acceptance is captured the closure succeeds from the portal

#### Scenario: Closure refusal names the missing customer acceptance

- **GIVEN** `proj-1` has no captured customer-acceptance record
- **WHEN** `pm-1` attempts to close `proj-1` in the portal
- **THEN** the portal shows a refusal naming the missing customer acceptance and the project remains open

#### Scenario: Customer acceptance evidence is captured from the portal

- **GIVEN** `proj-1`'s closure checklist has its mandatory customer-acceptance item open
- **WHEN** `pm-1` completes the item supplying evidence reference `ev-1`
- **THEN** the item shows as complete with `pm-1` and a timestamp, and the acceptance record is retrievable with evidence reference `ev-1`

### Requirement: Overdue tasks are visible in the portal

The portal SHALL show overdue tasks scoped to the viewer — a `customerProjectManager` sees the overdue tasks of the projects they own, a `programManager` sees those of the projects of the project managers they oversee, and an `admin` or `internalReadOnly` caller sees all — each with its project, owner, due date and days past due, linking to the project. Read-only viewers MUST see no mutating controls.

#### Scenario: Project manager sees their projects' overdue tasks

- **GIVEN** `pm-1` owns `proj-1`, which has one overdue task
- **WHEN** `pm-1` opens the overdue-task view
- **THEN** the task is listed with its project, owner, due date and days past due, and opening the entry reaches `proj-1`

#### Scenario: Program manager sees the supervised scope

- **GIVEN** `pgm-1` oversees `pm-1` but not `pm-2`, and overdue tasks exist in both PMs' projects
- **WHEN** `pgm-1` opens the overdue-task view
- **THEN** only `pm-1`'s projects' overdue tasks are listed

#### Scenario: Read-only caller sees all overdue tasks without mutating controls

- **GIVEN** overdue tasks exist in projects owned by two project managers
- **WHEN** a caller holding only `internalReadOnly` opens the overdue-task view
- **THEN** all overdue tasks are listed with no mutating controls offered

### Requirement: Program managers see their oversight scope

The portal SHALL offer program managers a view of the projects of the project managers they oversee, each with its owner and state, and SHALL offer assignment and transfer actions within that scope. Projects of PMs outside the caller's oversight scope MUST NOT appear.

#### Scenario: Oversight view lists supervised projects

- **GIVEN** `pgm-1` oversees `pm-1`, who owns `proj-1` and `proj-2`
- **WHEN** `pgm-1` opens the oversight view
- **THEN** `proj-1` and `proj-2` are listed with their owner and state, and no project of another PM appears

#### Scenario: Transfer from the oversight view

- **GIVEN** `proj-1` is owned by `pm-1`, `pgm-1` oversees `pm-1`, and `pm-3` is an active `customerProjectManager` assigned to the project's customer
- **WHEN** `pgm-1` transfers `proj-1` to `pm-3` from the oversight view
- **THEN** the transfer succeeds and `proj-1` shows `pm-3` as owner

### Requirement: Read-only users see data without mutating controls

For a caller holding the `internalReadOnly` role, the portal SHALL render project data as read-only: readable for any customer with no customer assignment, with no create, edit, assign, transfer, task-action or checklist-completion control offered, and a direct attempt to perform such an action SHALL be refused without changing data.

#### Scenario: Read-only view offers no mutating controls

- **GIVEN** a user holding the `internalReadOnly` role
- **WHEN** the user opens a project detail view of a customer they are not assigned to
- **THEN** the project's data is visible and no task, assignment or checklist mutation control is offered

#### Scenario: Direct mutation attempt is refused

- **GIVEN** a user holding the `internalReadOnly` role
- **WHEN** the user attempts to complete a checklist item through the portal
- **THEN** the attempt is refused with an access-refused message and the item remains open

## MODIFIED Requirements

### Requirement: Scoped login and access

A project manager SHALL sign in and see only the projects of the customers they are assigned to; any attempt to reach another customer's project SHALL be refused, and the session SHALL end after inactivity per the platform's security policy. The unassigned queue view is the sole cross-customer view: it lists unassigned projects with their name, customer and creation time to callers holding `customerProjectManager`, `programManager` or `admin`.

#### Scenario: Only assigned customers are visible

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` signs in and opens the project list
- **THEN** only `c-1`'s projects are listed, and navigating directly to another customer's project id shows an access-refused message with no project data

#### Scenario: Unassigned queue shows a project outside the caller's customer assignments

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only and project `proj-9` of customer `c-2` is unassigned
- **WHEN** `pm-1` opens the unassigned queue
- **THEN** `proj-9` is listed with customer `c-2` and its creation time, and opening `proj-9`'s detail shows an access-refused message with no project data
