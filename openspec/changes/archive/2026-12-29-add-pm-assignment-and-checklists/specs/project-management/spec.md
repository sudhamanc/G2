# Spec Delta

## ADDED Requirements

### Requirement: Unassigned projects land in the unassigned queue

A project created without an owner SHALL appear in the shared unassigned queue. Callers holding `customerProjectManager`, `programManager` or `admin` SHALL be able to read it; other roles MUST be refused with 403 and unauthenticated requests with 401. Queue entries carry the project summary (id, name, description, customer reference, state, readiness, timestamps) and no sites, tasks or other detail. Assigning an owner SHALL remove the project from the queue.

#### Scenario: New project appears in the unassigned queue

- **GIVEN** project manager `pm-1` holds `customerProjectManager` and is assigned to customer `c-1` only
- **WHEN** a project for customer `c-2` is created from an accepted order with no matching assignment rule, and `pm-1` reads the unassigned queue
- **THEN** the queue lists the project with its id, name, customer reference `c-2`, state and creation timestamp, and no sites or tasks

#### Scenario: Queue entry does not grant project access

- **GIVEN** `pm-1` is assigned to customer `c-1` only and unassigned project `proj-9` belongs to customer `c-2`
- **WHEN** `pm-1` requests `proj-9` by id
- **THEN** the response is 403 with a TMF `Error` body and no project data is disclosed

#### Scenario: Assignment removes the project from the queue

- **GIVEN** project `proj-1` is in the unassigned queue
- **WHEN** `proj-1` is assigned to project manager `pm-1`
- **THEN** the unassigned queue no longer lists `proj-1`, and `proj-1` shows `pm-1` as its owner

#### Scenario: Queue is refused for unauthorized readers

- **WHEN** a caller without the `customerProjectManager`, `programManager` or `admin` role (for example a caller holding only `internalReadOnly` or `orderOperations`) requests the unassigned queue
- **THEN** the response is 403 with a TMF `Error` body, and no queue entries are disclosed

#### Scenario: Unauthenticated queue request is refused

- **WHEN** a request arrives for the unassigned queue without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no queue data is disclosed

### Requirement: Projects are claimed, assigned and transferred through authorized modes

Assignment SHALL support claim of an unassigned project by an active `customerProjectManager`, manual assign and transfer by a `programManager` within oversight scope or an `admin`, and transfer by the owning project manager. Every target MUST be an active `customerProjectManager` assigned to the project's customer, else 400 `InvalidTarget`. Commands require an `Idempotency-Key`, duplicates return the original result, and the previous owner loses modify rights immediately.

#### Scenario: Project manager claims an unassigned project

- **GIVEN** project `proj-1` is unassigned for customer `c-1` and `pm-1` is an active `customerProjectManager` assigned to `c-1`
- **WHEN** `pm-1` claims `proj-1` with an `Idempotency-Key`
- **THEN** the response is 200, `proj-1` shows `pm-1` as owner, and the change is recorded with `pm-1` and a timestamp

#### Scenario: Concurrent claims resolve to one winner

- **GIVEN** project `proj-1` is unassigned and `pm-1` and `pm-2` are active `customerProjectManager` users assigned to its customer
- **WHEN** `pm-1` and `pm-2` claim `proj-1` concurrently
- **THEN** exactly one claim succeeds, the other is rejected with 409 carrying a TMF `Error` body, and `proj-1` has exactly one owner

#### Scenario: Claim by a project manager who does not cover the project's customer is rejected

- **GIVEN** project `proj-1` is unassigned for customer `c-1` and `pm-2` is an active `customerProjectManager` assigned to `c-2` only
- **WHEN** `pm-2` claims `proj-1`
- **THEN** the response is 400 with a TMF `Error` body (reason `InvalidTarget`), `proj-1` remains unassigned, and no assignment event is published

#### Scenario: Program manager assigns a project manually

- **GIVEN** program manager `pgm-1` oversees `pm-1`, and `pm-1` is an active `customerProjectManager` assigned to the project's customer
- **WHEN** `pgm-1` assigns project `proj-1` to `pm-1`
- **THEN** the response is 200 and `proj-1` shows `pm-1` as owner

#### Scenario: Owning project manager transfers a project

- **GIVEN** `proj-1` is owned by `pm-1` and `pm-2` is an active `customerProjectManager` assigned to the project's customer
- **WHEN** `pm-1` transfers `proj-1` to `pm-2`
- **THEN** the response is 200, the project shows `pm-2` as owner, and `pm-1` can no longer modify `proj-1`

#### Scenario: Transfer by a project manager who does not own it is refused

- **GIVEN** `proj-1` is owned by `pm-1` and `pm-2` is neither the owner nor a program manager overseeing `pm-1` nor an admin
- **WHEN** `pm-2` attempts to transfer `proj-1`
- **THEN** the response is 403 with a TMF `Error` body and `proj-1`'s owner is unchanged

#### Scenario: Assignment to an invalid target is rejected

- **WHEN** an assignment command names a user who is deactivated or does not hold the `customerProjectManager` role
- **THEN** the response is 400 with a TMF `Error` body carrying non-empty `code` and `reason`, and the project's owner is unchanged

#### Scenario: Assignment to a target outside the project's customer coverage is rejected

- **GIVEN** project `proj-1` belongs to customer `c-1` and `pm-2` is an active `customerProjectManager` assigned to `c-2` only
- **WHEN** an assign or transfer command names `pm-2` as the target for `proj-1`
- **THEN** the response is 400 with a TMF `Error` body (reason `InvalidTarget`), `proj-1`'s owner is unchanged, and no assignment event is published

#### Scenario: Assignment fails closed when the identity directory is unreachable

- **GIVEN** the identity directory cannot be read
- **WHEN** an authorized user submits a claim, assign or transfer for `proj-1`
- **THEN** the response is 503 with a TMF `Error` body and `proj-1`'s owner is unchanged

#### Scenario: Duplicate assignment submission is idempotent

- **GIVEN** an assignment of `proj-1` to `pm-1` with `Idempotency-Key` `k-1` returned 200
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the second submission receives the same status and body, and the ownership history records exactly one change

### Requirement: Rule-based automatic assignment applies at project creation

Configurable, ordered rules SHALL map a project's customer to a target project manager; the first matching rule MUST apply at project creation. If no rule matches, or the target is not an active `customerProjectManager` assigned to that customer, the project SHALL stay unassigned and creation MUST NOT fail. Rules are maintained by `admin`, or by `programManager` within its oversight scope; out-of-scope changes MUST be refused with 403.

#### Scenario: Matching rule assigns the owner at creation

- **GIVEN** an active rule maps customer `c-1` to `pm-1`, who is an active `customerProjectManager` assigned to `c-1`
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

#### Scenario: Rule target not covering the project's customer leaves the project unassigned

- **GIVEN** an active rule maps customer `c-3` to `pm-9`, an active `customerProjectManager` assigned to `c-8` only
- **WHEN** a project is created from an accepted order for customer `c-3`
- **THEN** project creation succeeds, the project remains in the unassigned queue, and no assignment is recorded

#### Scenario: Rule change takes effect for the next project

- **GIVEN** an existing rule is updated to map customer `c-1` to `pm-2`, who is an active `customerProjectManager` assigned to `c-1`
- **WHEN** a new project is created for customer `c-1` after the update
- **THEN** the new project is owned by `pm-2` without any redeployment

#### Scenario: Unauthorized rule maintenance is refused

- **WHEN** a user without the `admin` or `programManager` role attempts to create, update or delete an assignment rule
- **THEN** the response is 403 with a TMF `Error` body and the rules are unchanged

#### Scenario: Program manager maintains a rule within the oversight scope

- **GIVEN** `pgm-1` oversees `pm-1`, who is assigned to customer `c-1`
- **WHEN** `pgm-1` creates a rule mapping customer `c-1` to `pm-1`
- **THEN** the response is 201, the rule is stored, and a subsequently created project for `c-1` is owned by `pm-1`

#### Scenario: Program manager rule maintenance outside the oversight scope is refused

- **GIVEN** `pgm-1` oversees `pm-1` (assigned to `c-1` only) and does not oversee `pm-2` (assigned to `c-2`)
- **WHEN** `pgm-1` attempts to create a rule for customer `c-2` or a rule targeting `pm-2`
- **THEN** the response is 403 with a TMF `Error` body and the rules are unchanged

### Requirement: Tasks default to the project's project manager and are reassignable

A task created on a project SHALL default its owner to the project's current owner; a task created while the project is unassigned SHALL have no owner. Ownership SHALL be reassignable to another active user by the owning project manager, supervising program manager or admin; an inactive target MUST be rejected with 400 `InvalidTarget`. Every owner change MUST record actor and timestamp and publish exactly one `ProjectTaskAssignmentChangeEvent`.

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
- **WHEN** `pgm-1` reassigns `t-1` to `pm-2`, an active user
- **THEN** the response is 200, `t-1` shows `pm-2` as owner, the change is recorded with `pgm-1` and a timestamp, and exactly one `ProjectTaskAssignmentChangeEvent` is published

#### Scenario: Task reassignment to an active target is evented via the task update

- **GIVEN** task `t-1` of `proj-1` is open with owner `pm-1`
- **WHEN** `pm-1` updates the task's owner to `pm-2` through the task update command with an `Idempotency-Key`
- **THEN** the response is 200, `t-1` shows `pm-2` as owner, the change is recorded with `pm-1` and a timestamp, and exactly one `ProjectTaskAssignmentChangeEvent` is published

#### Scenario: Task reassignment to an inactive target is rejected

- **GIVEN** task `t-1` of `proj-1` is owned by `pm-1` and user `u-9` is deactivated
- **WHEN** `pm-1` transfers `t-1` to `u-9`
- **THEN** the response is 400 with a TMF `Error` body (reason `InvalidTarget`) and the task's owner is unchanged

#### Scenario: Unauthorized reassignment is refused

- **GIVEN** task `t-1` of `proj-1` belongs to a project `pm-3` does not manage and does not oversee
- **WHEN** `pm-3` attempts to reassign `t-1`
- **THEN** the response is 403 with a TMF `Error` body and the task's owner is unchanged

### Requirement: Tasks can be recalled and bypassed

Owning project manager, supervising program manager or admin SHALL be able to recall an open or in-progress task to the project's unassigned pool, or bypass it with a mandatory reason to a bypassed state. Bypass without reason MUST be 400; recall or bypass of a final-state task SHALL be 409. Bypassed tasks leave open/overdue counts, never deleted. Each action MUST record actor and timestamp; recall SHALL publish one `ProjectTaskAssignmentChangeEvent` and one `ProjectTaskStateChangeEvent`.

#### Scenario: Recalled task returns to the open pool

- **GIVEN** task `t-1` of `proj-1` is in progress with owner `pm-1`
- **WHEN** `pm-1` recalls `t-1`
- **THEN** `t-1` is open with no owner, it no longer appears in `pm-1`'s follow-ups, and the recall is recorded with `pm-1` and a timestamp

#### Scenario: Recall publishes a task-assignment event and a task-state event

- **GIVEN** task `t-1` of `proj-1` is in progress with owner `pm-1`
- **WHEN** `pm-1` recalls `t-1` with an `Idempotency-Key`
- **THEN** exactly one `ProjectTaskAssignmentChangeEvent` (subject `t-1`, owner `null`, status `open`, actor `pm-1`) and exactly one `ProjectTaskStateChangeEvent` (subject `t-1`, status `open`) are published, both committed in the same transaction as the change

#### Scenario: Bypassed task with a reason leaves open counts

- **GIVEN** task `t-1` of `proj-1` is open and past its due date
- **WHEN** `pm-1` bypasses `t-1` with reason "superseded by task t-2"
- **THEN** `t-1` is in state bypassed, it no longer appears in open-task or overdue-task reporting, the recorded entry names the actor, timestamp and reason, and exactly one `ProjectTaskStateChangeEvent` reporting status `bypassed` is published

#### Scenario: Bypass without a reason is rejected

- **WHEN** a bypass command is submitted without a reason
- **THEN** the response is 400 with a TMF `Error` body and the task's state is unchanged

#### Scenario: Bypassing a completed task is refused

- **GIVEN** task `t-1` is completed
- **WHEN** an authorized user attempts to bypass `t-1`
- **THEN** the response is 409 with a TMF `Error` body and the task remains completed

#### Scenario: Recalling a completed task is refused

- **GIVEN** task `t-1` is completed
- **WHEN** an authorized user attempts to recall `t-1`
- **THEN** the response is 409 with a TMF `Error` body and the task remains completed

#### Scenario: Unauthorized recall is refused

- **GIVEN** task `t-1` belongs to a project the caller neither manages nor oversees
- **WHEN** the caller attempts to recall `t-1`
- **THEN** the response is 403 with a TMF `Error` body and the task's state is unchanged

### Requirement: Checklist templates are configurable

Handoff and closure checklist templates SHALL be configurable with named items flagged mandatory or optional. Only `admin` and `programManager` callers may maintain them; others MUST be refused with 403. Every closure template MUST include a mandatory item with the reserved customer-acceptance key, else 400. Template changes apply to subsequent projects only; deleting an instantiated template SHALL be 409.

#### Scenario: Admin creates a handoff template with mandatory and optional items

- **GIVEN** an authenticated `admin` caller
- **WHEN** the admin creates a handoff template named `Sales handoff` with item `Signed order form` (mandatory) and item `Kickoff notes` (optional)
- **THEN** the response is 201 with the template carrying both items and their mandatory flags

#### Scenario: Program manager creates a closure template with the customer-acceptance item

- **GIVEN** a caller holding `programManager`
- **WHEN** the program manager creates a closure template whose items include `Customer acceptance` with the reserved customer-acceptance key and the mandatory flag
- **THEN** the response is 201 and the template is stored with those items

#### Scenario: Closure template without a mandatory customer-acceptance item is rejected

- **WHEN** a closure template is created or updated so that it has no mandatory item with the reserved customer-acceptance key
- **THEN** the response is 400 with a TMF `Error` body and the template is not created or changed

#### Scenario: Unauthorized template maintenance is refused

- **WHEN** a caller holding only `customerProjectManager` or `internalReadOnly` attempts to create, update or delete a checklist template
- **THEN** the response is 403 with a TMF `Error` body and the templates are unchanged

#### Scenario: Template change affects only subsequent projects

- **GIVEN** project `proj-1` was created with a checklist instantiated from template `ht-1`
- **WHEN** the admin changes the default handoff template to `ht-2` with different items and a new project `proj-2` is created
- **THEN** `proj-1`'s checklist still holds `ht-1`'s items unchanged and `proj-2`'s checklist copies `ht-2`'s items

#### Scenario: Deleting an instantiated template is refused

- **GIVEN** template `ht-1` has been instantiated on a project
- **WHEN** the admin deletes `ht-1`
- **THEN** the response is 409 with a TMF `Error` body (reason `TemplateInUse`) and the template still exists

### Requirement: Checklists are instantiated per project from templates

Creating a project SHALL instantiate one handoff checklist and one closure checklist in the same operation, from the default active template of each kind — the lowest-priority active template — unless manual creation names a template explicitly. Instances SHALL copy every template item as open. When no active template of a kind exists, no checklist of that kind SHALL be instantiated for the project.

#### Scenario: Order-derived project instantiates the default templates

- **GIVEN** an active handoff template `ht-1` with two items is the lowest-priority active handoff template, and an active closure template `ct-1` with a mandatory customer-acceptance item
- **WHEN** project `proj-1` is created from an accepted order
- **THEN** `proj-1` has a handoff checklist containing `ht-1`'s two items, each open, and a closure checklist containing `ct-1`'s items, each open

#### Scenario: Lowest-priority active template is the default

- **GIVEN** active handoff templates `ht-1` (priority 1) and `ht-2` (priority 2) exist
- **WHEN** a project is created without naming a handoff template
- **THEN** the project's handoff checklist copies the items of `ht-1`

#### Scenario: Manual creation uses the named template

- **GIVEN** closure template `ct-2` exists with items including the mandatory customer-acceptance item
- **WHEN** a project is created manually naming `ct-2` as its closure template
- **THEN** the project's closure checklist copies the items of `ct-2`

#### Scenario: Unknown named template is rejected

- **WHEN** a manual project creation names a handoff template id that does not exist
- **THEN** the response is 404 with a TMF `Error` body and no project is created

#### Scenario: No active template of a kind creates no checklist instance

- **GIVEN** no active handoff template exists
- **WHEN** a project is created
- **THEN** the project exists without a handoff checklist and the readiness gate has no open mandatory handoff items to block

### Requirement: Handoff checklist gates execution readiness

While any mandatory handoff item is open, marking a project ready for execution SHALL be refused with 409 naming the open items and readiness MUST stay pending; once all mandatory items complete the transition SHALL succeed and readiness MUST be reported on the project. Optional items never block. Owning project manager, supervising program manager or admin SHALL complete items, recording actor and timestamp; re-completing is a no-op. This gate is project-level only.

#### Scenario: Readiness is refused while mandatory items are open

- **GIVEN** project `proj-1`'s handoff checklist has one open mandatory item `ci-1` labelled `Confirm site access`
- **WHEN** an authorized user marks `proj-1` ready for execution
- **THEN** the response is 409 with a TMF `Error` body naming `ci-1`, the project's readiness state remains `pending`, and no event is published

#### Scenario: Readiness succeeds once all mandatory items are complete

- **GIVEN** every mandatory item of `proj-1`'s handoff checklist is complete
- **WHEN** an authorized user marks `proj-1` ready for execution
- **THEN** the response is 200 and `proj-1` reports its readiness state as ready for execution

#### Scenario: Open optional item does not block readiness

- **GIVEN** `proj-1`'s handoff checklist has all mandatory items complete and one open optional item
- **WHEN** an authorized user marks `proj-1` ready for execution
- **THEN** the transition succeeds

#### Scenario: Readiness state is reported on the project

- **GIVEN** project `proj-1` was created and not yet marked ready for execution
- **WHEN** an authorized caller reads `proj-1`
- **THEN** `proj-1` reports its readiness state as `pending`, and after the readiness transition it reports `ready`

#### Scenario: Marking an already-ready project ready is idempotent

- **GIVEN** project `proj-1` is already ready for execution
- **WHEN** an authorized user submits the readiness command again with a different `Idempotency-Key`
- **THEN** the response is 200, the project remains ready for execution, and no event is published

#### Scenario: Completing an already complete item is an idempotent no-op

- **GIVEN** checklist item `ci-1` was completed by `pm-1` at time `t1`
- **WHEN** an authorized user completes `ci-1` again with a different `Idempotency-Key`
- **THEN** the response is 200, `ci-1` still shows `pm-1` and `t1`, and no second checklist event is published

#### Scenario: Unauthorized item completion is refused

- **GIVEN** checklist item `ci-1` of `proj-1` belongs to a project the caller neither manages nor oversees
- **WHEN** the caller completes `ci-1`
- **THEN** the response is 403 with a TMF `Error` body and `ci-1` remains open

#### Scenario: Unauthorized readiness transition is refused

- **GIVEN** `proj-1` is owned by `pm-1` and `pm-2` neither owns nor oversees `proj-1`
- **WHEN** `pm-2` attempts to mark `proj-1` ready for execution
- **THEN** the response is 403 with a TMF `Error` body and the readiness state is unchanged

#### Scenario: Completing an item records actor and timestamp

- **GIVEN** `proj-1`'s handoff checklist has open item `ci-1`
- **WHEN** `pm-1` completes `ci-1` with an `Idempotency-Key`
- **THEN** `ci-1` shows state complete, `pm-1` as the completing actor and a completion timestamp, and exactly one `ProjectChecklistStateChangeEvent` is published

### Requirement: Closure checklist gates project closure

A project SHALL have a configurable closure checklist. Closing a project SHALL be refused with 409 naming the open mandatory closure items until every mandatory item is complete, and SHALL also be refused with 409 when the project has no captured customer-acceptance record or no closure checklist. Once closed, the project SHALL reject every further mutation with 409.

#### Scenario: Closure is refused while mandatory items are open

- **GIVEN** project `proj-1` has an open mandatory closure item `cc-1` labelled `Supplier invoice clearance`
- **WHEN** an authorized user closes `proj-1`
- **THEN** the response is 409 with a TMF `Error` body naming `cc-1`, and `proj-1` remains active

#### Scenario: Closure is refused when no customer acceptance record exists

- **GIVEN** project `proj-1`'s closure checklist items are all complete and no customer-acceptance record exists for `proj-1`
- **WHEN** an authorized user closes `proj-1`
- **THEN** the response is 409 with a TMF `Error` body naming the missing customer acceptance, and `proj-1` remains active

#### Scenario: Closing a project with no closure checklist is refused

- **GIVEN** project `proj-1` has no closure checklist
- **WHEN** an authorized user closes `proj-1`
- **THEN** the response is 409 with a TMF `Error` body, and `proj-1` remains active

#### Scenario: Closure succeeds when the checklist is complete and acceptance is captured

- **GIVEN** every mandatory closure item of `proj-1` is complete and a customer-acceptance record has been captured for `proj-1`
- **WHEN** an authorized user closes `proj-1`
- **THEN** the response is 200 and `proj-1` reports state closed

#### Scenario: Closed project rejects mutations

- **GIVEN** project `proj-1` is closed
- **WHEN** a user attempts any mutation of `proj-1` (assignment, task action, checklist completion or readiness)
- **THEN** the response is 409 with a TMF `Error` body and the project is unchanged

### Requirement: Customer acceptance is captured and archived

Completing the mandatory customer-acceptance item of a closure checklist SHALL capture the accepting actor, the acceptance timestamp and an evidence reference, and SHALL be the only way an acceptance record is created. The acceptance record SHALL be immutable, SHALL remain retrievable after project closure, and MUST NOT be alterable or deletable. A project MUST NOT be closed without a captured acceptance record.

#### Scenario: Acceptance is captured with actor, time and evidence

- **GIVEN** `proj-1`'s closure checklist has its mandatory customer-acceptance item open
- **WHEN** `pm-1` completes the item with evidence reference `ev-1`
- **THEN** an acceptance record exists naming `pm-1` as actor, the completion time, and evidence reference `ev-1`

#### Scenario: Acceptance stays retrievable after closure

- **GIVEN** project `proj-1` is closed with a captured acceptance record
- **WHEN** an authorized caller retrieves the acceptance record of `proj-1`
- **THEN** the record is returned with its actor, timestamp and evidence reference unchanged

#### Scenario: Acceptance record cannot be altered

- **GIVEN** `proj-1` has a captured acceptance record
- **WHEN** a caller attempts to modify or delete the acceptance record
- **THEN** the response is 409 with a TMF `Error` body (reason `ImmutableRecord`) and the record is unchanged

#### Scenario: Acceptance cannot be captured twice

- **GIVEN** `proj-1` has a captured acceptance record
- **WHEN** a user completes the customer-acceptance item again with a different `Idempotency-Key`
- **THEN** the response is 409 with a TMF `Error` body (reason `ImmutableRecord`) and no second acceptance record is created

#### Scenario: Acceptance of an unassigned customer's project is refused

- **GIVEN** `pm-2` is assigned to customer `c-2` only and project `proj-1` belongs to customer `c-1`
- **WHEN** `pm-2` requests the acceptance record of `proj-1`
- **THEN** the response is 403 with a TMF `Error` body and no record is disclosed

### Requirement: Overdue tasks are reported

The component SHALL derive overdue tasks without manual curation: a task whose due date has passed and is neither completed, bypassed nor cancelled is overdue. The collection is scoped to the caller: a `customerProjectManager` sees the overdue tasks of projects they own, a `programManager` those of projects of project managers they oversee, and an `admin` or `internalReadOnly` caller sees all. Each entry MUST carry the task, its project, its owner, its due date and days past due.

#### Scenario: Past-due open task becomes overdue

- **GIVEN** task `t-1` of `proj-1` is open with due date `2027-01-10`
- **WHEN** the date `2027-01-11` passes
- **THEN** `t-1` appears in the overdue collection with 1 day past due

#### Scenario: Completed task is never overdue

- **GIVEN** task `t-1` was completed on `2027-01-09`, before its due date `2027-01-10`
- **WHEN** the due date passes
- **THEN** `t-1` does not appear in the overdue collection

#### Scenario: Bypassed task is not overdue

- **GIVEN** task `t-1` is open and past its due date
- **WHEN** an authorized user bypasses `t-1` with a reason
- **THEN** `t-1` does not appear in the overdue collection

#### Scenario: Overdue report is scoped to the caller

- **GIVEN** `pm-1` owns `proj-1`, `pm-2` owns `proj-2`, and both projects each have one overdue task
- **WHEN** `pm-1` retrieves the overdue collection
- **THEN** the result contains only `t-1` of `proj-1`, and `pm-2` retrieving it receives only the task of `proj-2`

#### Scenario: Program manager sees the supervised scope

- **GIVEN** `pgm-1` oversees `pm-1` but not `pm-2`, and `proj-1` (owned by `pm-1`) has an overdue task
- **WHEN** `pgm-1` retrieves the overdue collection
- **THEN** the result includes `proj-1`'s overdue task and no task of `pm-2`'s projects

#### Scenario: Read-only caller sees all overdue tasks

- **GIVEN** overdue tasks exist in projects owned by `pm-1` and `pm-2`
- **WHEN** a caller holding only `internalReadOnly` retrieves the overdue collection
- **THEN** the result includes the overdue tasks of both projects, and any mutation attempt by that caller is refused with 403

### Requirement: Assignment and checklist changes are announced as events

Assignment, task owner, task status and checklist state changes SHALL each publish one event per event type: `CustomerProjectAssignmentChangeEvent`, `ProjectTaskAssignmentChangeEvent`, `ProjectTaskStateChangeEvent`, `ProjectChecklistStateChangeEvent`. Recall SHALL publish both a `ProjectTaskAssignmentChangeEvent` and a `ProjectTaskStateChangeEvent`. Each MUST use type `galaxy.project-management.<EventType>`, the resource id as subject, a populated `correlationid`, and commit with the change.

#### Scenario: Project assignment publishes exactly one event

- **WHEN** project `proj-1` is assigned to `pm-1`
- **THEN** exactly one `CustomerProjectAssignmentChangeEvent` is published with subject `proj-1`, type `galaxy.project-management.CustomerProjectAssignmentChangeEvent`, the new owner and the actor, and a populated `correlationid`

#### Scenario: Task recall publishes a task-assignment and a task-state event

- **WHEN** task `t-1` of project `proj-1` is recalled
- **THEN** exactly one `ProjectTaskAssignmentChangeEvent` is published with subject `t-1` reporting the task as open and unassigned, and exactly one `ProjectTaskStateChangeEvent` is published with subject `t-1` reporting status open

#### Scenario: Task bypass publishes a task-state event

- **WHEN** task `t-1` of project `proj-1` is bypassed with a reason
- **THEN** exactly one `ProjectTaskStateChangeEvent` is published with subject `t-1` reporting status bypassed

#### Scenario: Checklist completion publishes a checklist event

- **WHEN** mandatory checklist item `ci-1` of `proj-1`'s handoff checklist is completed
- **THEN** exactly one `ProjectChecklistStateChangeEvent` is published with subject tied to `proj-1`'s checklist, naming `ci-1`, its completed state and the completing actor

#### Scenario: Rejected command publishes nothing

- **WHEN** an assignment command is rejected with 400
- **THEN** no assignment or checklist event is published

## MODIFIED Requirements

### Requirement: Project data is scoped to assigned customers

A project manager MUST only be able to read or modify projects, sites, milestones, RAID items, tasks, appointments and reports for customers they are assigned to; access to any other customer's project SHALL be refused with a forbidden response in the TMF `Error` shape, and no project data SHALL be disclosed. Enforcement MUST go through the platform policy service and MUST fail closed. The unassigned queue read is its sole exception.

#### Scenario: Unassigned customer is refused

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` requests project `proj-9`, which belongs to customer `c-2`
- **THEN** the request is refused with a forbidden response in the platform error shape, and no project data is disclosed

#### Scenario: Assigned customer is allowed

- **GIVEN** project manager `pm-1` is assigned to customer `c-1`
- **WHEN** `pm-1` requests a project belonging to `c-1`
- **THEN** the request succeeds with the project data

#### Scenario: Policy decision unavailable fails closed

- **GIVEN** the platform policy service is unavailable
- **WHEN** `pm-1` requests a project
- **THEN** the request is refused with a forbidden response and no project data is disclosed

#### Scenario: Appointment of an unassigned customer is refused

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` requests an appointment belonging to a project of customer `c-2`
- **THEN** the request is refused with a forbidden response in the TMF `Error` shape, and no appointment data is disclosed

#### Scenario: Unassigned queue entry does not grant project access

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only and sees unassigned project `proj-9` of customer `c-2` in the unassigned queue
- **WHEN** `pm-1` requests `proj-9`, its sites, tasks, milestones, RAID items, appointments or checklists
- **THEN** each request is refused with 403 and a TMF `Error` body, and no project data is disclosed

### Requirement: RAID and tasks are manageable

Project managers and order operations SHALL be able to create, update, close and list risks, assumptions, issues, dependencies and tasks against a project or site, each with an owner, a due date where applicable and a status. Every status transition MUST be recorded with a timestamp, and commands MUST be idempotent under `Idempotency-Key`. Risks, assumptions, issues and dependencies MUST have an owner; a task MAY have no owner while in the project's open, unassigned pool.

#### Scenario: Risk is raised and closed

- **WHEN** a risk is created on `proj-1` with owner `pm-1` and status `open`, then updated to status `closed`
- **THEN** the risk appears in the project's RAID list as open, then as closed, with both transitions recorded with timestamps

#### Scenario: Task is assigned and completed

- **WHEN** a task is created on `proj-1` with owner `pm-1` and a due date, then updated to status `completed`
- **THEN** the task shows its owner, due date and completed status, with timestamps for both transitions

#### Scenario: Duplicate creation is idempotent

- **GIVEN** a RAID item creation with `Idempotency-Key` `k-2` returned 201
- **WHEN** the same request is submitted again with `k-2`
- **THEN** the second submission receives the same status and body, and exactly one RAID item exists

#### Scenario: Task in the open pool has no owner

- **GIVEN** project `proj-1` is unassigned
- **WHEN** a task is created on `proj-1` without an explicit owner
- **THEN** the task exists with no owner and its creation is recorded with a timestamp
