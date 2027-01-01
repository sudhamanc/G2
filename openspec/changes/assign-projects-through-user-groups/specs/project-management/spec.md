# Spec Delta

## MODIFIED Requirements

### Requirement: Unassigned projects land in the unassigned queue

A project created without an owner or user group SHALL appear in the shared unassigned queue; one assigned to a group MUST appear only in that group's queue. Callers holding `customerProjectManager`, `programManager` or `admin` SHALL be able to read it; other roles MUST get 403 and unauthenticated requests 401. Entries carry the summary (id, name, description, customer reference, state, readiness, timestamps), no sites or tasks. Assigning an owner or group SHALL remove it from the shared queue.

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

#### Scenario: A group assignment moves the project to the group's queue

- **GIVEN** project `proj-1` is in the shared unassigned queue for customer `c-1` and user group `g-1` named "Connectivity PMs" exists
- **WHEN** `galaxy-admin` assigns `proj-1` to `g-1`
- **THEN** the shared unassigned queue no longer lists `proj-1`, and `g-1`'s queue lists `proj-1` with its name, customer reference `c-1`, owning group name "Connectivity PMs" and creation timestamp

### Requirement: Projects are claimed, assigned and transferred through authorized modes

Assignment SHALL support claim by an active `customerProjectManager`, manual assign and transfer by a `programManager` within oversight scope or an `admin`, transfer by the owning project manager, and assignment of a project to a user group. A person target MUST be an active `customerProjectManager` covering the project's customer, else 400 `InvalidTarget`. Commands require an `Idempotency-Key`, duplicates return the original result, and the previous owner loses modify rights immediately.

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

#### Scenario: Admin assigns a project to a user group

- **GIVEN** `galaxy-admin` holds the `admin` role, user group `g-1` named "Connectivity PMs" exists, and project `proj-1` for customer `c-1` is unassigned
- **WHEN** `galaxy-admin` assigns `proj-1` to `g-1` with an `Idempotency-Key`
- **THEN** the response is 200, `proj-1` reports the group "Connectivity PMs" as its owner with no person owner, and exactly one `CustomerProjectAssignmentChangeEvent` is published with subject `proj-1`, new owner `g-1`, previous owner `null` and actor `galaxy-admin`

#### Scenario: Admin assigns a project to themselves when eligible

- **GIVEN** `galaxy-admin` holds the `admin` role and the `customerProjectManager` role, covers customer `c-1`, and project `proj-1` of customer `c-1` is unassigned
- **WHEN** `galaxy-admin` assigns `proj-1` to themselves with an `Idempotency-Key`
- **THEN** the response is 200 and `proj-1` shows `galaxy-admin` as its owner

#### Scenario: A project manager claims a project waiting in their group's queue

- **GIVEN** `proj-1` for customer `c-1` is assigned to user group `g-1` covering `c-1`, `pm-2` is an active `customerProjectManager` and member of `g-1`, and `pm-2` has no direct customer assignment
- **WHEN** `pm-2` claims `proj-1`
- **THEN** the response is 200, `proj-1` shows `pm-2` as owner and no group owner, and exactly one `CustomerProjectAssignmentChangeEvent` is published with `pm-2` as the new owner

### Requirement: Rule-based automatic assignment applies at project creation

Configurable, ordered rules SHALL map a project's customer to a project manager or a user group; the first match MUST apply at creation. If no rule matches, the person target is not an active `customerProjectManager` covering that customer, or the group target no longer exists, the project SHALL stay unassigned and creation MUST NOT fail. Rules are maintained by `admin` or a `programManager` within oversight scope, a group target only by `admin`; out-of-scope changes MUST be refused with 403.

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

#### Scenario: A rule targeting a user group assigns the project to the group's queue

- **GIVEN** active rule `r-1` maps customer `c-1` to user group `g-1` named "Connectivity PMs"
- **WHEN** a project is created from an accepted order for customer `c-1`
- **THEN** the project is created with the group "Connectivity PMs" as its owner, appears in `g-1`'s queue, appears in no user's follow-ups, and exactly one `CustomerProjectAssignmentChangeEvent` names `g-1` as the new owner and the rule as the mode

#### Scenario: A rule whose target group was deleted leaves the project unassigned

- **GIVEN** rule `r-2` maps customer `c-2` to user group `g-2`, and `g-2` has since been deleted
- **WHEN** a project is created from an accepted order for customer `c-2`
- **THEN** project creation succeeds, the project appears in the shared unassigned queue, and no assignment is recorded

#### Scenario: A program manager cannot maintain a rule targeting a user group

- **GIVEN** `pgm-1` holds `programManager` and does not hold `admin`
- **WHEN** `pgm-1` attempts to create or change a rule whose target is user group `g-1`
- **THEN** the response is 403 with a TMF `Error` body and the rules are unchanged

### Requirement: Tasks default to the project's project manager and are reassignable

A task created on a project SHALL default its owner to the project's current owner when it is a person; a task created while the project is unassigned or owned by a user group SHALL have no owner. Ownership SHALL be reassignable to another active user by the owning project manager, supervising program manager or admin; an inactive target MUST be rejected with 400 `InvalidTarget`. Every owner change MUST record actor and timestamp and publish exactly one `ProjectTaskAssignmentChangeEvent`.

#### Scenario: Task defaults to the project's project manager

- **GIVEN** project `proj-1` is owned by `pm-1`
- **WHEN** a task is created on `proj-1` without an explicit owner
- **THEN** the task's owner is `pm-1`

#### Scenario: Task on an unassigned project has no owner

- **GIVEN** project `proj-1` is unassigned
- **WHEN** a task is created on `proj-1` without an explicit owner
- **THEN** the task exists with no owner and does not appear in any user's follow-ups

#### Scenario: Task on a group-owned project has no owner

- **GIVEN** project `proj-1` is owned by user group `g-1` named "Connectivity PMs"
- **WHEN** a task is created on `proj-1` without an explicit owner
- **THEN** the task exists with no owner, the group is not recorded as its owner, and it does not appear in any user's follow-ups

#### Scenario: Task ownership cannot be given to a user group

- **GIVEN** task `t-1` of `proj-1` is owned by `pm-1` and user group `g-1` exists
- **WHEN** a task transfer names `g-1` as the target owner
- **THEN** the response is 400 with a TMF `Error` body whose message says a task can only be assigned to a person, `t-1`'s owner is unchanged, and no event is published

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

#### Scenario: A group admin cannot reassign a task on a group-owned project

- **GIVEN** project `proj-1` is owned by user group `g-1` and has task `t-1`, `pm-1` administers `g-1`, `pm-2` is an active user, and `galaxy-admin` holds the `admin` role
- **WHEN** `pm-1` attempts to reassign `t-1` to `pm-2`
- **THEN** the response is 403 with a TMF `Error` body, `t-1`'s owner is unchanged, and no event is published
- **AND WHEN** `galaxy-admin` reassigns `t-1` to `pm-2`
- **THEN** the response is 200, `t-1` shows `pm-2` as owner, and exactly one `ProjectTaskAssignmentChangeEvent` is published

## ADDED Requirements

### Requirement: Projects assigned to a user group wait in that group's queue

A project SHALL be owned by no one, a user group or a person, one at a time. Assigning it to a group SHALL make that group its owner, clear any person owner, place it in the group's queue and remove it from the shared unassigned queue; assigning it to a person MUST clear the group. A group's queue lists each waiting project's summary and the group's name. Its members, its admins and platform admins SHALL read it; other callers MUST get 403. Reading the queue MUST grant no project access.

#### Scenario: Group queue lists the waiting project to a member

- **GIVEN** project `proj-1` for customer `c-1` is assigned to user group `g-1` named "Connectivity PMs" and `pm-2` is a member of `g-1` with no direct customer assignment
- **WHEN** `pm-2` reads `g-1`'s queue
- **THEN** the response is 200 with one entry carrying `proj-1`'s id, name, customer reference `c-1`, owning group name "Connectivity PMs", state and creation timestamp, and no sites, tasks or other detail

#### Scenario: Group admin reads the queue of the group they administer

- **GIVEN** `pm-1` administers user group `g-1`, is not a member of `g-1`, and `proj-1` waits in `g-1`'s queue
- **WHEN** `pm-1` reads `g-1`'s queue
- **THEN** the response is 200 and lists `proj-1` with the owning group name "Connectivity PMs"

#### Scenario: A caller outside the group cannot read its queue

- **GIVEN** `pm-3` is neither a member nor an admin of user group `g-1` and is not a platform admin
- **WHEN** `pm-3` reads `g-1`'s queue
- **THEN** the response is 403 with a TMF `Error` body and no queue entries are disclosed

#### Scenario: Unauthenticated group queue request is refused

- **WHEN** a request arrives for a group's queue without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no queue data is disclosed

#### Scenario: Reading a group's queue does not grant project access

- **GIVEN** `proj-9` belongs to customer `c-2`, waits in the queue of user group `g-1` which covers `c-1` only, and `pm-2` is a member of `g-1` with no direct customer assignment
- **WHEN** `pm-2` reads `g-1`'s queue and then requests `proj-9` by id
- **THEN** the queue lists `proj-9`'s summary, and the direct request for `proj-9` is 403 with a TMF `Error` body and no project data

#### Scenario: Assigning a project to another group moves it between queues

- **GIVEN** `proj-1` waits in the queue of user group `g-1` and user group `g-2` exists
- **WHEN** `galaxy-admin` assigns `proj-1` to `g-2`
- **THEN** `g-1`'s queue no longer lists `proj-1`, `g-2`'s queue lists it with owning group `g-2`'s name, and exactly one `CustomerProjectAssignmentChangeEvent` is published naming `g-2` as the new owner and `g-1` as the previous owner

#### Scenario: Idempotent re-submission of a group assignment returns the original result

- **GIVEN** an assignment of `proj-1` to user group `g-1` with `Idempotency-Key` `k-group-1` returned 200
- **WHEN** the same request is submitted again with `k-group-1`
- **THEN** the second submission receives the same status and body, and `proj-1` has exactly one ownership change recorded

#### Scenario: Assigning a person-owned project to a group clears the person owner

- **GIVEN** `proj-1` is owned by `pm-1` and user group `g-1` exists
- **WHEN** `galaxy-admin` assigns `proj-1` to `g-1`
- **THEN** `proj-1` reports the group "Connectivity PMs" as owner and no person owner, `pm-1` can no longer modify `proj-1`, and exactly one `CustomerProjectAssignmentChangeEvent` names `g-1` as the new owner and `pm-1` as the previous owner

### Requirement: Platform admins assign any project to any user group or eligible person

A platform admin SHALL assign any project — unassigned, group-owned or person-owned — to any user group or to any eligible person, themselves included when eligible. A person target MUST be active, hold the project-manager role and cover the project's customer, else 400 `InvalidTarget`. Assigning a person SHALL clear any group ownership, and the previous owner MUST lose modify rights on its next request. Commands accept an `Idempotency-Key` and a repeat MUST return the original result.

#### Scenario: Admin assigns a group-owned project to an eligible person

- **GIVEN** `proj-1` is owned by user group `g-1` and `pm-3` is an active `customerProjectManager` covering `proj-1`'s customer
- **WHEN** `galaxy-admin` assigns `proj-1` to `pm-3` with an `Idempotency-Key`
- **THEN** the response is 200, `proj-1` shows `pm-3` as owner and no group owner, `g-1`'s queue no longer lists `proj-1`, and exactly one `CustomerProjectAssignmentChangeEvent` names `pm-3` as the new owner and `g-1` as the previous owner

#### Scenario: Admin reassigns a project between two groups

- **GIVEN** `proj-1` is owned by user group `g-1` and user group `g-2` exists
- **WHEN** `galaxy-admin` assigns `proj-1` to `g-2`
- **THEN** the response is 200 and `proj-1` reports `g-2` as its owner

#### Scenario: Admin is not offered as a target when they are not eligible

- **GIVEN** `galaxy-admin` holds the `admin` role but not the `customerProjectManager` role, and project `proj-1` belongs to customer `c-1`
- **WHEN** `galaxy-admin` assigns `proj-1` to themselves
- **THEN** the response is 400 with a TMF `Error` body whose message names that `galaxy-admin` does not hold the project-manager role, and `proj-1`'s owner is unchanged

#### Scenario: Admin cannot assign to a user who is not an active project manager

- **GIVEN** user `ops-1` holds only the `orderOperations` role and project `proj-1` is unassigned
- **WHEN** `galaxy-admin` assigns `proj-1` to `ops-1`
- **THEN** the response is 400 with a TMF `Error` body (reason `InvalidTarget`) whose message names the failing condition, and `proj-1` remains unassigned

#### Scenario: Admin assignment of a closed project is refused

- **GIVEN** project `proj-1` is closed
- **WHEN** `galaxy-admin` assigns `proj-1` to user group `g-1`
- **THEN** the response is 409 with a TMF `Error` body (reason `ProjectClosed`) and `proj-1`'s owner is unchanged

#### Scenario: Duplicate admin assignment is idempotent

- **GIVEN** an assignment of `proj-1` to user group `g-1` with `Idempotency-Key` `k-1` returned 200
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the second submission receives the same status and body, and exactly one ownership change is recorded

### Requirement: Group admins assign their groups' projects to group members

An admin of a user group SHALL assign a project in that group's queue to a member of the group. A target who is not a member MUST get 403; a member target who is not active, lacks the project-manager role or does not cover the project's customer MUST get 400 `InvalidTarget`. A group admin MUST NOT assign a project outside their groups' queues or a project owned by a person; each MUST get 403. Commands accept an `Idempotency-Key`; repeats MUST return the original result.

#### Scenario: Group admin assigns a queued project to a member

- **GIVEN** `proj-1` for customer `c-1` waits in the queue of user group `g-1`, `pm-1` administers `g-1`, and `pm-2` is a member of `g-1` who is an active `customerProjectManager` covering `c-1`
- **WHEN** `pm-1` assigns `proj-1` to `pm-2` with an `Idempotency-Key`
- **THEN** the response is 200, `proj-1` shows `pm-2` as owner with no group owner, `g-1`'s queue no longer lists `proj-1`, and exactly one `CustomerProjectAssignmentChangeEvent` names `pm-2` as the new owner and `pm-1` as the actor

#### Scenario: A group admin who is a member assigns a queued project to themselves

- **GIVEN** `pm-1` administers user group `g-1`, is a member of `g-1`, is an active `customerProjectManager` covering `proj-1`'s customer, and `proj-1` waits in `g-1`'s queue
- **WHEN** `pm-1` assigns `proj-1` to themselves
- **THEN** the response is 200 and `proj-1` shows `pm-1` as owner

#### Scenario: Group admin cannot assign to a user who is not a member of the group

- **GIVEN** `proj-1` waits in the queue of user group `g-1`, `pm-1` administers `g-1`, and `pm-3` is an active `customerProjectManager` covering `proj-1`'s customer but not a member of `g-1`
- **WHEN** `pm-1` assigns `proj-1` to `pm-3`
- **THEN** the response is 403 with a TMF `Error` body whose message names that `pm-3` is not a member of "Connectivity PMs", and `proj-1` still waits in `g-1`'s queue

#### Scenario: Group admin cannot assign a project waiting in another group's queue

- **GIVEN** `pm-1` administers user group `g-1`, `pm-3` administers user group `g-2`, and `proj-2` waits in `g-2`'s queue
- **WHEN** `pm-1` assigns `proj-2` to a member of `g-1`
- **THEN** the response is 403 with a TMF `Error` body, `proj-2` still waits in `g-2`'s queue, and no event is published

#### Scenario: Group admin cannot assign a project owned by a person

- **GIVEN** `proj-1` is owned by `pm-2`, a member of user group `g-1` that `pm-1` administers
- **WHEN** `pm-1` assigns `proj-1` to another member of `g-1`
- **THEN** the response is 403 with a TMF `Error` body, `proj-1`'s owner is unchanged, and no event is published

#### Scenario: Group admin assigning to an ineligible member is refused

- **GIVEN** `proj-1` for customer `c-1` waits in the queue of user group `g-1`, `pm-1` administers `g-1`, and `pm-2` is a member of `g-1` who is either deactivated, does not hold the `customerProjectManager` role, or does not cover `c-1`
- **WHEN** `pm-1` assigns `proj-1` to `pm-2`
- **THEN** the response is 400 with a TMF `Error` body (reason `InvalidTarget`) whose message names the failing condition, `proj-1` still waits in `g-1`'s queue, and no event is published

#### Scenario: A caller who is neither admin nor group admin is refused

- **GIVEN** `pm-4` is not an admin of any user group and does not hold the `admin` role, and `proj-1` waits in the queue of user group `g-1`
- **WHEN** `pm-4` assigns `proj-1` to a member of `g-1`
- **THEN** the response is 403 with a TMF `Error` body and `proj-1` still waits in `g-1`'s queue

#### Scenario: A removed group admin is refused on the next request

- **GIVEN** `pm-1` administers user group `g-1` and `proj-1` waits in `g-1`'s queue
- **WHEN** an administrator removes `pm-1` as an admin of `g-1` and `pm-1` assigns `proj-1` to a member of `g-1`
- **THEN** the response is 403 with a TMF `Error` body and `proj-1` still waits in `g-1`'s queue

#### Scenario: Duplicate group-admin assignment is idempotent

- **GIVEN** an assignment of `proj-1` to `pm-2` by `pm-1` with `Idempotency-Key` `k-2` returned 200
- **WHEN** the same request is submitted again with `k-2`
- **THEN** the second submission receives the same status and body, and exactly one ownership change is recorded

### Requirement: Assignment targets are offered as searchable eligible lists

A caller who may assign or transfer a project SHALL be offered the eligible targets as a list searchable by name: eligible people with their display name and the names of the user groups they belong to, and for a platform admin the user groups by name. Only eligible entries MUST appear — active project managers covering the project's customer, and for a group admin the eligible members of that group; a task transfer offers active users. Other callers MUST get 403 and a directory failure 503.

#### Scenario: Eligible person list for a project offers only eligible people with names and groups

- **GIVEN** project `proj-1` belongs to customer `c-1`, user group `g-1` named "Connectivity PMs" covers `c-1` and has member `pm-2`, `pm-1` covers `c-1` directly with no group, `pm-3` covers `c-2` only, `ops-1` holds only `orderOperations`, and `u-9` is deactivated
- **WHEN** `galaxy-admin` reads the eligible targets for `proj-1`
- **THEN** the response is 200 and lists `pm-1` with display name `pm-1@example.internal` and no group names, and `pm-2` with display name `pm-2@example.internal` and group name "Connectivity PMs", and lists no entry for `pm-3`, `ops-1` or `u-9`

#### Scenario: The platform admin is a listed target only when eligible

- **GIVEN** `galaxy-admin` holds the `admin` role, project `proj-1` belongs to customer `c-1`, and `galaxy-admin` does not hold the project-manager role
- **WHEN** `galaxy-admin` reads the eligible targets for `proj-1`
- **THEN** the response lists no entry for `galaxy-admin`
- **AND WHEN** `galaxy-admin` is given the `customerProjectManager` role and covers `c-1` and reads the eligible targets again
- **THEN** the response lists `galaxy-admin` among the eligible people

#### Scenario: Group admin's eligible list offers only eligible members of the group

- **GIVEN** `proj-1` waits in the queue of user group `g-1`, `pm-1` administers `g-1`, `pm-2` is an eligible member of `g-1`, `pm-3` is an eligible project manager who is not a member of `g-1`, and `pm-4` is a member of `g-1` who is deactivated
- **WHEN** `pm-1` reads the eligible targets for `proj-1`
- **THEN** the response lists `pm-2` with its display name and group name "Connectivity PMs", and lists no entry for `pm-3` or `pm-4`

#### Scenario: The owning project manager's transfer list offers the eligible people

- **GIVEN** `pm-1` owns `proj-1` of customer `c-1` and `pm-2` is an active `customerProjectManager` covering `c-1`
- **WHEN** `pm-1` reads the eligible targets for `proj-1`
- **THEN** the response lists `pm-2` with its display name and the names of its user groups

#### Scenario: Platform admin's group list offers every user group by name

- **GIVEN** user groups "Connectivity PMs" and "Field Services" exist
- **WHEN** `galaxy-admin` reads the eligible group targets for a project
- **THEN** the response lists both groups by their names with their identifiers as values, and no group identifier is required as typed input

#### Scenario: Task transfer list offers active users with names and groups

- **GIVEN** task `t-1` of `proj-1` is owned by `pm-1`, `pm-2` is an active user and member of group "Connectivity PMs", and `u-9` is deactivated
- **WHEN** `pm-1` reads the transfer targets for `t-1`
- **THEN** the response lists `pm-2` with its display name and group name "Connectivity PMs", and lists no entry for `u-9` or for the task's current owner `pm-1`

#### Scenario: Searching the list matches display names and group names

- **GIVEN** eligible targets include `pm-1` (`pm-1@example.internal`, no groups) and `pm-2` (`pm-2@example.internal`, group "Connectivity PMs")
- **WHEN** the eligible targets for `proj-1` are read with the search term "Connectivity"
- **THEN** the response lists only `pm-2`
- **AND WHEN** the search term is "pm-1@"
- **THEN** the response lists only `pm-1`

#### Scenario: A caller who may not assign or transfer is refused the list

- **GIVEN** `pm-4` neither owns `proj-1`, nor oversees its owner, nor administers a group whose queue holds it, and is not a platform admin
- **WHEN** `pm-4` reads the eligible targets for `proj-1`
- **THEN** the response is 403 with a TMF `Error` body and no target data is disclosed

#### Scenario: An unreadable directory refuses the list

- **GIVEN** the identity directory cannot be read
- **WHEN** `galaxy-admin` reads the eligible targets for `proj-1`
- **THEN** the response is 503 with a TMF `Error` body and no target data is disclosed

### Requirement: Owners are reported by display name

Every response that reports a project's or a task's owner SHALL carry the owner's display name in its own field — a person's directory display name (the email address when no name is recorded, and the user identifier when neither is recorded) or the owning group's name — on projects, tasks, queue entries, the oversight view, my follow-ups and overdue tasks. The identifier MUST NOT stand in for the display name when the directory records a name or an email.

#### Scenario: A project read reports its owner's display name

- **GIVEN** project `proj-1` is owned by `pm-2`, whose directory display name is `pm-2@example.internal` and whose user identifier is `sub-pm-2`
- **WHEN** an authorized caller reads `proj-1`
- **THEN** the response carries the owner display name `pm-2@example.internal` in its own field alongside the owner identifier `sub-pm-2`

#### Scenario: A person with neither a name nor an email address is reported by identifier

- **GIVEN** project `proj-1` is owned by `pm-noemail`, for whom the directory records neither a name nor an email address
- **WHEN** an authorized caller reads `proj-1`
- **THEN** the response carries the display name `pm-noemail` in its display-name field, and no email address is fabricated

#### Scenario: A group-owned project reports the group's name

- **GIVEN** project `proj-1` is owned by user group `g-1` named "Connectivity PMs"
- **WHEN** an authorized caller reads `proj-1` or its entry in the shared unassigned queue or in `g-1`'s queue
- **THEN** the response reports the owning group as "Connectivity PMs" with no person owner

#### Scenario: A task read reports its owner's display name

- **GIVEN** task `t-1` of `proj-1` is owned by `pm-2`, whose directory display name is `pm-2@example.internal`
- **WHEN** an authorized caller reads `t-1`
- **THEN** the response reports the owner as `pm-2@example.internal`

#### Scenario: Queue, follow-up and overdue entries carry owner display names

- **GIVEN** `pm-2` (display name `pm-2@example.internal`) owns `proj-1` and has an open overdue task `t-1` on it
- **WHEN** an authorized caller reads the oversight view, `pm-2`'s follow-ups and the overdue collection
- **THEN** each entry reports `pm-2@example.internal` as the owner in its display-name field

### Requirement: Assignment refusals name the failing condition

Every refused claim, assign, transfer, task transfer and group assignment SHALL return a TMF `Error` whose `reason` identifies the failing condition and whose `message` names the target and the condition in words: the user is not active, lacks the project-manager role, or does not cover the project's customer; the target is not a member of the group; or the project is not in a group the caller administers. A refusal MUST leave ownership unchanged and publish no event.

#### Scenario: An inactive target is named in the refusal

- **GIVEN** user `u-9` is deactivated and project `proj-1` is unassigned
- **WHEN** `galaxy-admin` assigns `proj-1` to `u-9`
- **THEN** the response is 400 with a TMF `Error` body whose message names `u-9` and says the user is not active, and `proj-1` remains unassigned

#### Scenario: A target without the project-manager role is named in the refusal

- **GIVEN** user `ops-1` is active and holds only the `orderOperations` role
- **WHEN** `galaxy-admin` assigns `proj-1` to `ops-1`
- **THEN** the response is 400 with a TMF `Error` body whose message names `ops-1` and says the user does not hold the project-manager role, and `proj-1`'s owner is unchanged

#### Scenario: A target outside the project's customer coverage is named in the refusal

- **GIVEN** project `proj-1` belongs to customer `c-1` and `pm-2` covers `c-2` only
- **WHEN** `galaxy-admin` assigns `proj-1` to `pm-2`
- **THEN** the response is 400 with a TMF `Error` body (reason `InvalidTarget`) whose message names `pm-2` and customer `c-1` as not covered, `proj-1`'s owner is unchanged, and no event is published

#### Scenario: A claim outside the caller's coverage is named in the refusal

- **GIVEN** `proj-1` of customer `c-1` waits in the queue of user group `g-1` covering `c-2` only, and `pm-3` is a member of `g-1` covering `c-2` only
- **WHEN** `pm-3` claims `proj-1`
- **THEN** the response is 400 with a TMF `Error` body whose message names customer `c-1` as not covered, and `proj-1` still waits in `g-1`'s queue

#### Scenario: A non-member target is named in the group refusal

- **GIVEN** `pm-1` administers user group `g-1` named "Connectivity PMs" and `pm-3` is not a member of `g-1`
- **WHEN** `pm-1` assigns a project waiting in `g-1`'s queue to `pm-3`
- **THEN** the response is 403 with a TMF `Error` body whose message names `pm-3` and "Connectivity PMs" as not a member of the group, and the project still waits in `g-1`'s queue

#### Scenario: An assignment outside the caller's groups is named in the refusal

- **GIVEN** `pm-1` administers user group `g-1` and `proj-2` waits in the queue of user group `g-2`
- **WHEN** `pm-1` assigns `proj-2` to a member of `g-1`
- **THEN** the response is 403 with a TMF `Error` body whose message says `proj-2` is not in the queue of a group `pm-1` administers, `proj-2`'s ownership is unchanged, and no event is published

#### Scenario: A transfer by a non-owner names the failing authority

- **GIVEN** `proj-1` is owned by `pm-1` and `pm-2` is neither its owner nor an overseeing program manager nor an administrator
- **WHEN** `pm-2` transfers `proj-1` to `pm-3`
- **THEN** the response is 403 with a TMF `Error` body whose message says `pm-2` may not transfer a project it does not own or oversee, and `proj-1`'s owner is unchanged
