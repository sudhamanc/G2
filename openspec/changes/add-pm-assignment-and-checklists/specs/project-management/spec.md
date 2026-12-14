# Spec Delta

## ADDED Requirements

### Requirement: Unassigned projects land in the unassigned queue

A project created without an owner SHALL appear in an unassigned queue. The queue SHALL be readable by callers holding the project-manager, program-manager or admin role, and MUST be refused for callers without a valid token or without one of these roles. Assigning an owner SHALL remove the project from the queue. Queue entries MUST carry the project id, its customer reference and its creation timestamp.

#### Scenario: New project appears in the unassigned queue

- **GIVEN** a project was created from an accepted order and no assignment rule matched
- **WHEN** a user holding the project-manager role reads the unassigned queue
- **THEN** the queue lists the project with its id, customer reference and creation timestamp

#### Scenario: Assignment removes the project from the queue

- **GIVEN** project `proj-1` is in the unassigned queue
- **WHEN** `proj-1` is assigned to project manager `pm-1`
- **THEN** the unassigned queue no longer lists `proj-1`, and `proj-1` shows `pm-1` as its owner

#### Scenario: Queue is refused for unauthorized readers

- **WHEN** a caller without the project-manager, program-manager or admin role requests the unassigned queue
- **THEN** the response is 403 with a TMF `Error` body, and no queue entries are disclosed

#### Scenario: Unauthenticated queue request is refused

- **WHEN** a request arrives for the unassigned queue without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no queue data is disclosed

### Requirement: Projects are claimed, assigned and transferred through authorized modes

Assignment SHALL support: claim of an unassigned project by any active project manager; manual assignment and transfer by a program manager within its oversight scope or an admin; transfer by the owning project manager. The target SHALL be an active project manager, else 400. Commands SHALL require an `Idempotency-Key`; duplicates return the original result. Every change SHALL record actor and timestamp; the previous owner loses modify rights immediately.

#### Scenario: Project manager claims an unassigned project

- **GIVEN** project `proj-1` is unassigned and `pm-1` is an active project manager
- **WHEN** `pm-1` claims `proj-1` with an `Idempotency-Key`
- **THEN** the response is 200, `proj-1` shows `pm-1` as owner, and the change is recorded with `pm-1` and a timestamp

#### Scenario: Concurrent claims resolve to one winner

- **GIVEN** project `proj-1` is unassigned
- **WHEN** `pm-1` and `pm-2` claim `proj-1` concurrently
- **THEN** exactly one claim succeeds, the other is rejected with 409 carrying a TMF `Error` body, and `proj-1` has exactly one owner

#### Scenario: Program manager assigns a project manually

- **GIVEN** program manager `pgm-1` oversees `pm-1`
- **WHEN** `pgm-1` assigns project `proj-1` to `pm-1`
- **THEN** the response is 200 and `proj-1` shows `pm-1` as owner

#### Scenario: Owning project manager transfers a project

- **GIVEN** `proj-1` is owned by `pm-1`
- **WHEN** `pm-1` transfers `proj-1` to `pm-2`
- **THEN** the response is 200, the project shows `pm-2` as owner, and `pm-1` can no longer modify `proj-1`

#### Scenario: Transfer by a project manager who does not own it is refused

- **GIVEN** `proj-1` is owned by `pm-1` and `pm-2` is neither the owner nor a program manager overseeing `pm-1` nor an admin
- **WHEN** `pm-2` attempts to transfer `proj-1`
- **THEN** the response is 403 with a TMF `Error` body and `proj-1`'s owner is unchanged

#### Scenario: Assignment to an invalid target is rejected

- **WHEN** an assignment command names a user who is deactivated or does not hold the project-manager role
- **THEN** the response is 400 with a TMF `Error` body carrying non-empty `code` and `reason`, and the project's owner is unchanged

#### Scenario: Duplicate assignment submission is idempotent

- **GIVEN** an assignment of `proj-1` to `pm-1` with `Idempotency-Key` `k-1` returned 200
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the second submission receives the same status and body, and the ownership history records exactly one change

### Requirement: Rule-based automatic assignment applies at project creation

Configurable, ordered assignment rules SHALL map a condition on a project's customer — optionally further attributes — to a target project manager, and the first matching rule SHALL be applied when a project is created. If no rule matches or the target is not an active project manager, the project SHALL remain unassigned; assignment failure MUST NOT block project creation. Rules SHALL be maintainable by admins and program managers and take effect for subsequent projects without redeployment.

#### Scenario: Matching rule assigns the owner at creation

- **GIVEN** an active rule maps customer `c-1` to `pm-1`
- **WHEN** a project is created from an accepted order for customer `c-1`
- **THEN** the project is created with `pm-1` as owner and does not appear in the unassigned queue

#### Scenario: No matching rule leaves the project unassigned

- **GIVEN** no rule matches customer `c-2`
- **WHEN** a project is created from an accepted order for customer `c-2`
- **THEN** project creation succeeds and the project appears in the unassigned queue

#### Scenario: Rule with an invalid target leaves the project unassigned

- **GIVEN** a rule maps customer `c-3` to user `u-9`, who is deactivated
- **WHEN** a project is created from an accepted order for customer `c-3`
- **THEN** project creation succeeds, the project remains in the unassigned queue, and no assignment is recorded

#### Scenario: Rule change takes effect for the next project

- **GIVEN** an existing rule is updated to map customer `c-1` to `pm-2`
- **WHEN** a new project is created for customer `c-1` after the update
- **THEN** the new project is owned by `pm-2` without any redeployment

#### Scenario: Unauthorized rule maintenance is refused

- **WHEN** a user without the admin or program-manager role attempts to create, update or delete an assignment rule
- **THEN** the response is 403 with a TMF `Error` body and the rules are unchanged

### Requirement: Tasks default to the project's project manager and are reassignable

A task created on a project SHALL default its owner to the project's current project manager; a task created while the project is unassigned SHALL have no owner. Task ownership SHALL be reassignable to another active user by the project's project manager, the supervising program manager or an admin. Every owner change MUST be recorded with actor and timestamp and MUST publish a `ProjectTaskAssignmentChangeEvent`.

#### Scenario: Task defaults to the project's project manager

- **GIVEN** project `proj-1` is owned by `pm-1`
- **WHEN** a task is created on `proj-1` without an explicit owner
- **THEN** the task's owner is `pm-1`

#### Scenario: Task on an unassigned project has no owner

- **GIVEN** project `proj-1` is unassigned
- **WHEN** a task is created on `proj-1` without an explicit owner
- **THEN** the task exists with no owner and does not appear in any user's follow-ups

#### Scenario: Program manager reassigns a task

- **GIVEN** `pgm-1` oversees `pm-1`, who owns project `proj-1` and its task `t-1`
- **WHEN** `pgm-1` reassigns `t-1` to `pm-2`
- **THEN** the response is 200, `t-1` shows `pm-2` as owner, the change is recorded with `pgm-1` and a timestamp, and exactly one `ProjectTaskAssignmentChangeEvent` is published

#### Scenario: Unauthorized reassignment is refused

- **GIVEN** task `t-1` of `proj-1` belongs to a project `pm-3` does not manage and does not oversee
- **WHEN** `pm-3` attempts to reassign `t-1`
- **THEN** the response is 403 with a TMF `Error` body and the task's owner is unchanged

### Requirement: Tasks can be recalled and bypassed

The project's project manager, the supervising program manager or an admin SHALL be able to **recall** an open or in-progress task — returning it to the project's open, unassigned pool — or **bypass** it with a mandatory reason. A bypassed task leaves open and overdue counts and is never deleted. Bypass without a reason SHALL be 400; recall or bypass of a task in a final state SHALL be 409. Each action SHALL record actor and timestamp.

#### Scenario: Recalled task returns to the open pool

- **GIVEN** task `t-1` of `proj-1` is in progress with owner `pm-1`
- **WHEN** `pm-1` recalls `t-1`
- **THEN** `t-1` is open with no owner, it no longer appears in `pm-1`'s follow-ups, and the recall is recorded with `pm-1` and a timestamp

#### Scenario: Bypassed task with a reason leaves open counts

- **GIVEN** task `t-1` of `proj-1` is open and past its due date
- **WHEN** `pm-1` bypasses `t-1` with reason "superseded by task t-2"
- **THEN** `t-1` is in state bypassed, it no longer appears in open-task or overdue-task reporting, and the recorded entry names the actor, timestamp and reason

#### Scenario: Bypass without a reason is rejected

- **WHEN** a bypass command is submitted without a reason
- **THEN** the response is 400 with a TMF `Error` body and the task's state is unchanged

#### Scenario: Bypassing a completed task is refused

- **GIVEN** task `t-1` is completed
- **WHEN** an authorized user attempts to bypass `t-1`
- **THEN** the response is 409 with a TMF `Error` body and the task remains completed

#### Scenario: Unauthorized recall is refused

- **GIVEN** task `t-1` belongs to a project the caller neither manages nor oversees
- **WHEN** the caller attempts to recall `t-1`
- **THEN** the response is 403 with a TMF `Error` body and the task's state is unchanged

### Requirement: Handoff checklist gates execution readiness

The component SHALL support configurable handoff checklists — templates of named items flagged mandatory or optional — instantiated per project. Items SHALL be completable by the project's project manager, the supervising program manager or an admin, recording actor and timestamp. While any mandatory item is open, marking the project ready for execution SHALL be refused with 409 naming the open items; once all are complete the transition SHALL succeed and the readiness state be exposed.

#### Scenario: Readiness is refused while mandatory items are open

- **GIVEN** project `proj-1`'s handoff checklist has one open mandatory item
- **WHEN** an authorized user marks `proj-1` ready for execution
- **THEN** the response is 409 with a TMF `Error` body naming the open mandatory item, and the project's readiness state is unchanged

#### Scenario: Readiness succeeds once all mandatory items are complete

- **GIVEN** every mandatory item of `proj-1`'s handoff checklist is complete
- **WHEN** an authorized user marks `proj-1` ready for execution
- **THEN** the response is 200 and `proj-1` reports its readiness state as ready for execution

#### Scenario: Open optional item does not block readiness

- **GIVEN** `proj-1`'s handoff checklist has all mandatory items complete and one open optional item
- **WHEN** an authorized user marks `proj-1` ready for execution
- **THEN** the transition succeeds

#### Scenario: Checklist instance is created with the project

- **WHEN** a project is created from an accepted order with handoff template `ht-1` selected
- **THEN** a checklist instance for `proj-1` exists containing every item of `ht-1`, each open

#### Scenario: Unauthorized item completion is refused

- **GIVEN** checklist item `ci-1` of `proj-1` belongs to a project the caller neither manages nor oversees
- **WHEN** the caller completes `ci-1`
- **THEN** the response is 403 with a TMF `Error` body and `ci-1` remains open

### Requirement: Closure checklist gates project closure

The component SHALL support configurable closure checklists with items such as customer acceptance, supplier invoice clearance, final drawings and delivery report, instantiated per project. Closing a project SHALL be refused with 409 naming the open mandatory closure items until every mandatory closure item is complete; once closed, the project SHALL reject further mutations with 409.

#### Scenario: Closure is refused while mandatory items are open

- **GIVEN** project `proj-1` has an open mandatory closure item
- **WHEN** an authorized user closes `proj-1`
- **THEN** the response is 409 with a TMF `Error` body naming the open item, and `proj-1` remains open

#### Scenario: Closure succeeds when the checklist is complete

- **GIVEN** every mandatory closure item of `proj-1` is complete
- **WHEN** an authorized user closes `proj-1`
- **THEN** the response is 200 and `proj-1` reports state closed

#### Scenario: Closed project rejects mutations

- **GIVEN** project `proj-1` is closed
- **WHEN** a user attempts any mutation of `proj-1`
- **THEN** the response is 409 with a TMF `Error` body and the project is unchanged

### Requirement: Customer acceptance is captured and archived

Completing the customer-acceptance closure item SHALL capture the accepting actor, the acceptance timestamp and an evidence reference. The acceptance record SHALL be immutable, SHALL remain retrievable after project closure, and MUST NOT be alterable or deletable.

#### Scenario: Acceptance is captured with actor, time and evidence

- **GIVEN** `proj-1`'s closure checklist has its customer-acceptance item open
- **WHEN** `pm-1` completes the item with evidence reference `ev-1`
- **THEN** an acceptance record exists naming `pm-1` as actor, the completion time, and evidence reference `ev-1`

#### Scenario: Acceptance stays retrievable after closure

- **GIVEN** project `proj-1` is closed with a captured acceptance record
- **WHEN** an authorized caller retrieves the acceptance record of `proj-1`
- **THEN** the record is returned with its actor, timestamp and evidence reference unchanged

#### Scenario: Acceptance record cannot be altered

- **GIVEN** `proj-1` has a captured acceptance record
- **WHEN** a caller attempts to modify or delete the acceptance record
- **THEN** the response is 409 with a TMF `Error` body and the record is unchanged

### Requirement: Overdue tasks are reported

The component SHALL derive overdue tasks without manual curation: a task whose due date has passed and which is neither completed, bypassed nor cancelled SHALL be reported as overdue. The overdue collection SHALL be scoped to the caller: a project manager sees the overdue tasks of the projects they manage, a program manager sees those of the projects of the PMs they oversee, and an admin sees all. Each entry MUST carry the task, its project, its owner, its due date and the elapsed days past due.

#### Scenario: Past-due open task becomes overdue

- **GIVEN** task `t-1` of `proj-1` is open with due date `2027-01-10`
- **WHEN** the date `2027-01-11` passes
- **THEN** `t-1` appears in the overdue collection with 1 day past due

#### Scenario: Completed task is never overdue

- **GIVEN** task `t-1` was completed on `2027-01-09`, before its due date `2027-01-10`
- **WHEN** the due date passes
- **THEN** `t-1` does not appear in the overdue collection

#### Scenario: Overdue report is scoped to the caller

- **GIVEN** `pm-1` manages `proj-1`, `pm-2` manages `proj-2`, and both projects each have one overdue task
- **WHEN** `pm-1` retrieves the overdue collection
- **THEN** the result contains only `t-1` of `proj-1`, and `pm-2` retrieving it receives only the task of `proj-2`

#### Scenario: Program manager sees the supervised scope

- **GIVEN** `pgm-1` oversees `pm-1` but not `pm-2`, and `proj-1` (owned by `pm-1`) has an overdue task
- **WHEN** `pgm-1` retrieves the overdue collection
- **THEN** the result includes `proj-1`'s overdue task and no task of `pm-2`'s projects

### Requirement: Assignment and checklist changes are announced as events

Ownership changes on projects and tasks and checklist state changes SHALL each publish exactly one event: `CustomerProjectAssignmentChangeEvent`, `ProjectTaskAssignmentChangeEvent` and `ProjectChecklistStateChangeEvent`. Each MUST use type `galaxy.project-management.<EventType>`, the affected resource id as subject, a populated `correlationid` extension, and MUST be committed in the same transaction as the change.

#### Scenario: Project assignment publishes exactly one event

- **WHEN** project `proj-1` is assigned to `pm-1`
- **THEN** exactly one `CustomerProjectAssignmentChangeEvent` is published with subject `proj-1`, type `galaxy.project-management.CustomerProjectAssignmentChangeEvent`, the new owner and the actor, and a populated `correlationid`

#### Scenario: Task recall publishes a task assignment event

- **WHEN** task `t-1` of project `proj-1` is recalled
- **THEN** exactly one `ProjectTaskAssignmentChangeEvent` is published with subject `t-1` reporting the task as open and unassigned

#### Scenario: Checklist completion publishes a checklist event

- **WHEN** mandatory checklist item `ci-1` of `proj-1`'s handoff checklist is completed
- **THEN** exactly one `ProjectChecklistStateChangeEvent` is published with subject tied to `proj-1`'s checklist, naming `ci-1`, its completed state and the completing actor

#### Scenario: Rejected command publishes nothing

- **WHEN** an assignment command is rejected with 400
- **THEN** no assignment or checklist event is published