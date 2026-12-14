# Spec Delta

## ADDED Requirements

### Requirement: Unassigned queue and assignment actions in the portal

The portal SHALL show the unassigned queue to project-manager, program-manager and admin users, listing each unassigned project with its customer and creation time. It SHALL offer claim to project managers and assign and transfer to program managers and admins, with program-manager actions limited to their oversight scope. After an assignment the project SHALL leave the queue and show its owner, and the queue SHALL update live without a reload.

#### Scenario: New unassigned project appears in the queue

- **GIVEN** a project was created without an owner
- **WHEN** a project manager opens the unassigned queue
- **THEN** the project is listed with its customer and creation time, and a claim action is offered

#### Scenario: Claiming removes the project from the queue live

- **GIVEN** `pm-1` has the unassigned queue open
- **WHEN** `pm-1` claims the listed project `proj-1`
- **THEN** `proj-1` disappears from the queue without a reload and opens with `pm-1` shown as owner

#### Scenario: Program manager cannot assign outside the oversight scope

- **GIVEN** `pgm-1` does not oversee `pm-2`
- **WHEN** `pgm-1` attempts to assign a project owned by `pm-2` from the portal
- **THEN** the action is refused with an access-refused message and no assignment is made

### Requirement: My follow-ups view

The portal SHALL show every signed-in user a "my follow-ups" view listing: the projects they own, the tasks assigned to them that are open or in progress — including ad hoc tasks — and the checklist items they own that are not complete. Entries SHALL be flagged as overdue when past their due date, the view SHALL be scoped to the signed-in user, and it SHALL update live as assignments, tasks and checklist items change.

#### Scenario: Follow-ups aggregate projects, tasks and checklist items

- **GIVEN** `pm-1` owns project `proj-1`, has one open task `t-1` and owns one open handoff checklist item
- **WHEN** `pm-1` opens "my follow-ups"
- **THEN** the view lists `proj-1`, `t-1` and the checklist item, and nothing belonging to another user

#### Scenario: Transferred task moves between follow-up lists

- **GIVEN** task `t-1` is assigned to `pm-1`
- **WHEN** `pm-1` transfers `t-1` to `pm-2`
- **THEN** `t-1` leaves `pm-1`'s follow-ups and appears in `pm-2`'s follow-ups without either user reloading

#### Scenario: Overdue follow-up is flagged

- **GIVEN** `pm-1` has an open task whose due date has passed
- **WHEN** `pm-1` opens "my follow-ups"
- **THEN** the task is shown with an overdue flag and its due date

### Requirement: Handoff and closure checklists are actionable in the portal

The project detail view SHALL show the project's handoff and closure checklists with each item's state and, for completed items, the completing actor and timestamp. Authorized users SHALL be able to complete items from the view. Attempting to mark the project ready for execution or to close it while mandatory items are open SHALL present the named open items and SHALL NOT proceed; when the last mandatory item is completed the gate indication SHALL clear and the action SHALL become available.

#### Scenario: Gate feedback names the open items

- **GIVEN** `proj-1`'s handoff checklist has one open mandatory item
- **WHEN** `pm-1` attempts to mark `proj-1` ready for execution in the portal
- **THEN** the portal shows the open mandatory item by name and the project does not become ready

#### Scenario: Completing the last mandatory item clears the gate

- **GIVEN** `proj-1` has exactly one open mandatory handoff item
- **WHEN** `pm-1` completes that item
- **THEN** the item shows as complete with `pm-1` and a timestamp, the gate indication clears, and marking the project ready now succeeds from the portal

#### Scenario: Closure is offered only when the closure checklist is complete

- **GIVEN** `proj-1` has an open mandatory closure item
- **WHEN** `pm-1` views the closure action
- **THEN** the closure action reports the open items instead of closing, and after the items are completed the closure succeeds from the portal

### Requirement: Overdue tasks are visible in the portal

The portal SHALL show overdue tasks scoped to the viewer — the viewer's own tasks, the tasks of projects they manage, the tasks of the projects of the PMs a program manager oversees, or all tasks for an admin — each with its project, owner, due date and days past due, linking to the project.

#### Scenario: Project manager sees their projects' overdue tasks

- **GIVEN** `pm-1` manages `proj-1`, which has one overdue task
- **WHEN** `pm-1` opens the overdue-task view
- **THEN** the task is listed with its project, owner, due date and days past due, and opening the entry reaches `proj-1`

#### Scenario: Program manager sees the supervised scope

- **GIVEN** `pgm-1` oversees `pm-1` but not `pm-2`, and overdue tasks exist in both PMs' projects
- **WHEN** `pgm-1` opens the overdue-task view
- **THEN** only `pm-1`'s projects' overdue tasks are listed

### Requirement: Program managers see their oversight scope

The portal SHALL offer program managers a view of the projects of the project managers they oversee, each with its owner and state, and SHALL offer assignment and transfer actions within that scope. Projects of PMs outside the caller's oversight scope MUST NOT appear.

#### Scenario: Oversight view lists supervised projects

- **GIVEN** `pgm-1` oversees `pm-1`, who owns `proj-1` and `proj-2`
- **WHEN** `pgm-1` opens the oversight view
- **THEN** `proj-1` and `proj-2` are listed with their owner and state, and no project of another PM appears

#### Scenario: Transfer from the oversight view

- **GIVEN** `proj-1` is owned by `pm-1` and `pgm-1` oversees `pm-1`
- **WHEN** `pgm-1` transfers `proj-1` to `pm-3` from the oversight view
- **THEN** the transfer succeeds and `proj-1` shows `pm-3` as owner

### Requirement: Read-only users see data without mutating controls

For a caller holding the internal-read-only role, the portal SHALL render project data as read-only: no create, edit, assign, transfer or checklist-completion control SHALL be offered, and a direct attempt to perform such an action SHALL be refused without changing data.

#### Scenario: Read-only view offers no mutating controls

- **GIVEN** a user holding the internal-read-only role
- **WHEN** the user opens a project detail view
- **THEN** the project's data is visible and no task, assignment or checklist mutation control is offered

#### Scenario: Direct mutation attempt is refused

- **GIVEN** a user holding the internal-read-only role
- **WHEN** the user attempts to complete a checklist item through the portal
- **THEN** the attempt is refused with an access-refused message and the item remains open