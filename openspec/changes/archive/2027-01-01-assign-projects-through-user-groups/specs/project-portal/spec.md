# Spec Delta

## MODIFIED Requirements

### Requirement: Unassigned queue and assignment actions in the portal

The portal SHALL show the shared unassigned queue to `customerProjectManager`, `programManager` and `admin` callers, listing each with name, customer reference and creation time; `internalReadOnly` callers MUST NOT see it. It SHALL offer claim to project managers, and assign or transfer to program managers within oversight scope, admins and group admins within their groups, enforcing target eligibility. After assignment, the project SHALL leave the queue, show its owner by name, and update live.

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

#### Scenario: Group admin is offered assign on their group's queue

- **GIVEN** `pm-1` administers user group `g-1` named "Connectivity PMs" and `proj-1` waits in `g-1`'s queue
- **WHEN** `pm-1` opens `g-1`'s queue in the portal
- **THEN** `proj-1` is listed with its name, customer reference, "Connectivity PMs" and creation time, and an assign action is offered

## ADDED Requirements

### Requirement: Group queues and group assignment in the portal

The portal SHALL show a group's queue of waiting projects — name, customer reference, owning group and creation time — for each group the caller belongs to or administers. Members SHALL be offered claim, group admins assign to a member, and platform admins every queue with assignment to any eligible person or group; others MUST see no group queue. An assignment SHALL remove the row in the assigning user's own view without a reload; another viewer's open queue refreshes at most every 30 seconds.

#### Scenario: A member sees their group's queue

- **GIVEN** `pm-2` is a member of user group `g-1` named "Connectivity PMs" and `proj-1` for customer `c-1` waits in `g-1`'s queue
- **WHEN** `pm-2` opens the group queue view in the portal
- **THEN** `proj-1` is listed with its name, customer reference `c-1`, owning group "Connectivity PMs" and creation time, and a claim action is offered

#### Scenario: Group admin assigns a queued project to a member and the member sees it in my follow-ups

- **GIVEN** `pm-1` administers user group `g-1` named "Connectivity PMs", `pm-2` is an eligible member of `g-1`, and `proj-1` waits in `g-1`'s queue
- **WHEN** `pm-1` chooses assign for `proj-1` in the group queue, picks `pm-2` from the list, and confirms
- **THEN** `proj-1` leaves `g-1`'s queue and shows `pm-2` as owner in `pm-1`'s view without a reload
- **AND WHEN** `pm-2` opens my follow-ups (or already has it open), `proj-1` is listed as owned by `pm-2`

#### Scenario: A group admin sees only the queues they administer

- **GIVEN** `pm-1` administers user group `g-1`, `pm-3` administers user group `g-2`, and `proj-2` waits in `g-2`'s queue
- **WHEN** `pm-1` opens the group queue view
- **THEN** only `g-1`'s queue is shown and `proj-2` does not appear

#### Scenario: A platform admin sees every group's queue

- **GIVEN** `galaxy-admin` holds the `admin` role and both `g-1` and `g-2` have waiting projects
- **WHEN** `galaxy-admin` opens the group queue view
- **THEN** both groups' queues are shown with their waiting projects and each project's owning group name

#### Scenario: Other callers see no group queue

- **GIVEN** a user holding only `internalReadOnly` who is not a member or an admin of any group
- **WHEN** the user navigates to the group queue view
- **THEN** the portal shows an access-refused message and no group queue entries

#### Scenario: A member is offered claim in a group whose members do not cover the project's customer

- **GIVEN** `proj-1` of customer `c-1` waits in the queue of user group `g-1` that covers `c-2` only, and `pm-3` is a member of `g-1`
- **WHEN** `pm-3` attempts to claim `proj-1` from the group queue
- **THEN** the portal shows the refusal naming customer `c-1` as not covered, and `proj-1` still waits in `g-1`'s queue

### Requirement: A platform admin assigns a project to a user group from a searchable list

The portal SHALL offer a platform admin the assignment of any project to a user group chosen from a searchable list of user groups listed by name, in place of any field where a group identifier is typed, and SHALL offer the same action for a project waiting in a group's queue. Selecting a group SHALL assign the project to it and the project MUST appear in that group's queue.

#### Scenario: Admin picks a user group from a list for a new project

- **GIVEN** `galaxy-admin` holds the `admin` role, user groups "Connectivity PMs" and "Field Services" exist, and project `proj-1` is unassigned
- **WHEN** `galaxy-admin` opens the assign action for `proj-1`, types "Conn" in the group list, and selects "Connectivity PMs"
- **THEN** the list shows "Connectivity PMs" and not "Field Services", the assignment succeeds, `proj-1` leaves the unassigned queue and appears in "Connectivity PMs"'s queue without a reload, and no field in the action accepts a typed group identifier

#### Scenario: A group list with no match offers nothing to select

- **GIVEN** no user group has a name containing "Zzz"
- **WHEN** `galaxy-admin` types "Zzz" in the group list while assigning a project
- **THEN** the list shows no entries and no group can be selected as the owner

#### Scenario: A platform admin reassigns a project from one group to another from the list

- **GIVEN** `proj-1` waits in the queue of "Connectivity PMs" and group "Field Services" exists
- **WHEN** `galaxy-admin` selects "Field Services" from the group list for `proj-1`
- **THEN** `proj-1` leaves "Connectivity PMs"'s queue and appears in "Field Services"'s queue without a reload

### Requirement: Assign, transfer and task transfer choose from searchable lists of eligible people

The portal SHALL offer project assign, project transfer, group assign and task transfer as a searchable list of eligible people in place of any field where a user identifier is typed: each option shows the person's display name and the names of the user groups they belong to, only eligible people are offered, and typing filters the list. No dialog and no other screen MUST accept a typed user identifier as a selection.

#### Scenario: Assign dialog lists eligible people with their names and groups

- **GIVEN** `proj-1` belongs to customer `c-1`, `pm-2` is an eligible project manager covering `c-1` and member of group "Connectivity PMs", and `pm-3` covers `c-2` only
- **WHEN** `galaxy-admin` opens the assign action for `proj-1` and types "pm-2"
- **THEN** the list shows `pm-2` with its display name and "Connectivity PMs", shows no entry for `pm-3`, selecting the entry sets the target to `pm-2`, and the dialog has no field where a user identifier is typed

#### Scenario: Group admin's assign dialog lists only members of the group

- **GIVEN** `proj-1` waits in the queue of user group `g-1`, `pm-1` administers `g-1`, `pm-2` is an eligible member of `g-1`, and `pm-4` is an eligible project manager who is not a member of `g-1`
- **WHEN** `pm-1` opens the assign action for `proj-1` in the group queue
- **THEN** the list offers `pm-2` with its display name and "Connectivity PMs", and offers no entry for `pm-4`

#### Scenario: Transfer from the oversight view lists eligible people

- **GIVEN** `pgm-1` oversees `pm-1`, who owns `proj-1`, and `pm-3` is an eligible project manager covering `proj-1`'s customer
- **WHEN** `pgm-1` opens the transfer action for `proj-1` from the oversight view
- **THEN** the list offers the eligible people including `pm-3` with their display names and group names, and the transfer completes by selecting `pm-3` from the list

#### Scenario: Task transfer dialog lists active users with names and groups

- **GIVEN** task `t-1` of `proj-1` is owned by `pm-1`, `pm-2` is an active user and member of group "Connectivity PMs", and `u-9` is deactivated
- **WHEN** `pm-1` opens the task transfer action for `t-1`
- **THEN** the list offers `pm-2` with its display name and "Connectivity PMs", offers no entry for `u-9` or for the current owner `pm-1`, and the transfer completes by selecting `pm-2` from the list

#### Scenario: A list with no match offers nothing to select

- **GIVEN** no eligible person has a display name or group name containing "Zzz"
- **WHEN** the caller types "Zzz" in the assign list
- **THEN** the list shows no entries and no target can be set from that search

#### Scenario: No dialog accepts a typed user identifier

- **WHEN** the assign, transfer, group assign and task transfer dialogs are opened in the portal
- **THEN** every target choice is a searchable list of entries labelled with names and groups, and no text input in any dialog accepts a user identifier as a value

### Requirement: Owners are shown by name in the portal

Wherever the portal shows a project's or task's owner — the project detail, the unassigned and group queues, the oversight view, my follow-ups, overdue tasks and task lists — it SHALL show the owner's display name from the response's display-name field, or the owning group's name. Where the directory records neither a name nor an email address for a person, that display name is the person's identifier; the portal MUST NOT show the identifier in place of a display name the directory records.

#### Scenario: The project detail shows the owner by name

- **GIVEN** `proj-1` is owned by `pm-2`, whose directory display name is `pm-2@example.internal`
- **WHEN** `pm-1` opens `proj-1`'s detail view
- **THEN** the owner is shown as `pm-2@example.internal`, taken from the response's owner display-name field

#### Scenario: A person with neither a name nor an email address is shown by identifier

- **GIVEN** `proj-1` is owned by `pm-noemail`, for whom the directory records neither a name nor an email address, so its display name is its identifier `pm-noemail`
- **WHEN** `pm-1` opens `proj-1`'s detail view
- **THEN** the owner is shown as `pm-noemail` from the response's owner display-name field, and the portal does not substitute a name or email address for it

#### Scenario: The oversight view shows each project's owner by name

- **GIVEN** `pgm-1` oversees `pm-1`, who owns `proj-1`, and `pm-1`'s directory display name is `pm-1@example.internal`
- **WHEN** `pgm-1` opens the oversight view
- **THEN** `proj-1` is listed showing `pm-1@example.internal` as its owner

#### Scenario: My follow-ups and overdue tasks show owners by name

- **GIVEN** `pm-1` owns `proj-1` with an open overdue task `t-1` and `pm-1`'s display name is `pm-1@example.internal`
- **WHEN** `pm-1` opens my follow-ups and the overdue view
- **THEN** the owner shown for `t-1` is `pm-1@example.internal`, taken from the response's owner display-name field

#### Scenario: A group-owned project is shown by group name

- **GIVEN** `proj-1` is owned by user group `g-1` named "Connectivity PMs"
- **WHEN** a caller who covers `g-1` opens the group queue and the project detail
- **THEN** both show "Connectivity PMs" as the owning group

#### Scenario: A new owner is shown by name after an assignment made elsewhere

- **GIVEN** `pm-1` has `proj-1`'s detail open with `pm-1` as owner
- **WHEN** an assignment in another browser makes `pm-2` (display name `pm-2@example.internal`) the owner
- **THEN** the open view shows `pm-2@example.internal` as owner without a reload

### Requirement: Assignment refusals say what is wrong in the portal

When a claim, assign, transfer, task transfer or group assignment is refused, the portal SHALL show the refusal message that names what is wrong (for example that the person does not cover the project's customer, is not a member of the group, is not active or does not hold the project-manager role) and MUST NOT show only a bare status. The project's owner MUST remain as it was.

#### Scenario: Claim refused for missing coverage names the customer

- **GIVEN** `proj-1` of customer `c-1` waits in the queue of user group `g-1` covering `c-2` only and `pm-3` is a member of `g-1`
- **WHEN** `pm-3` attempts to claim `proj-1` from the group queue
- **THEN** the portal shows a message naming customer `c-1` as not covered and not only a status code, and `proj-1` still waits in `g-1`'s queue

#### Scenario: Group assign refused for a non-member names the group

- **GIVEN** `pm-1` administers group "Connectivity PMs" and `pm-3` is not a member of it
- **WHEN** `pm-1` attempts to assign a waiting project to `pm-3` by naming `pm-3` in a request
- **THEN** the portal shows the refusal message naming `pm-3` and "Connectivity PMs" as not a member of the group, and the project still waits in the queue

#### Scenario: A refused transfer shows that the caller may not transfer

- **GIVEN** `proj-1` is owned by `pm-1` and `pm-2` neither owns nor oversees it
- **WHEN** `pm-2` attempts to transfer `proj-1` in the portal
- **THEN** the portal shows a message saying `pm-2` may not transfer a project it does not own or oversee, and `proj-1`'s owner is unchanged

#### Scenario: A 403 refusal renders as access refused with reason and correlation id

- **GIVEN** a claim is refused with status 403, reason `Forbidden` and correlation id `corr-5`
- **WHEN** the caller sees the result in the portal
- **THEN** the portal shows an access-refused message with `Forbidden` and `corr-5`, and the project remains unassigned

### Requirement: The hosted Project Portal connects to its live channel

The Project Portal served at its public address SHALL be given the live channel's address when it loads, so the caller's own follow-ups and the projects the caller covers show the live indicator instead of the not-configured banner and update within a few seconds without a reload; another viewer's open queue refreshes at the delivered fallback of at most every 30 seconds. The address MUST be a public identifier only; no publishing key or secret MUST appear in the app's configuration or code.

#### Scenario: The hosted portal shows the live indicator instead of the not-configured banner

- **WHEN** a user signs in to the Project Portal at its public address and opens a project status view
- **THEN** the live indicator is shown, the not-configured banner is absent, and the view has opened a live connection to the configured channel address

#### Scenario: A backend change appears without a reload in the hosted portal

- **GIVEN** `pm-1` has a project status view open in the hosted Project Portal and the live connection is established
- **WHEN** a backend change is reported on the project channel
- **THEN** the view shows the change within a few seconds without a page reload and no not-configured banner appears

#### Scenario: The claimant's open My follow-ups view shows the claimed project live

- **GIVEN** `pm-2` covers customer `c-1`, has my follow-ups open in the hosted Project Portal in one browser with the live connection established, and unassigned project `proj-1` of customer `c-1` is listed in the unassigned queue
- **WHEN** `pm-2` claims `proj-1` in a second browser
- **THEN** the open my follow-ups view shows `proj-1` within a few seconds without a reload, and the not-configured banner is not shown

#### Scenario: An open project view of a viewer covering the customer shows the new owner live

- **GIVEN** `pm-1` covers customer `c-1`, has `proj-1`'s project view open in the hosted Project Portal with the live connection established, and `proj-1` is owned by user group "Connectivity PMs"
- **WHEN** the group's admin assigns `proj-1` to `pm-2` in another browser
- **THEN** the open project view shows `pm-2` as owner within a few seconds without a reload, and the not-configured banner is not shown

#### Scenario: A third-party viewer's open queue refreshes at the delivered fallback

- **GIVEN** `pm-1` covers customer `c-1` only and has the unassigned queue open in the hosted Project Portal with the live connection established, and `proj-1` of customer `c-2` is listed
- **WHEN** `pm-2`, who covers `c-2`, claims `proj-1` in another browser
- **THEN** the claim is not delivered to `pm-1`'s open queue (the queue has no live channel for a project the viewer does not cover), and the row is removed only by the fallback refresh of at most every 30 seconds

#### Scenario: The published configuration and loaded code carry no publishing key

- **WHEN** the hosted Project Portal loads, and its configuration and loaded scripts are inspected
- **THEN** they carry the live channel address as a public identifier and carry no publishing key or secret for the live channel

#### Scenario: A deployment with no channel address keeps the banner and slow refresh

- **GIVEN** the portal is served without a live channel address in its configuration
- **WHEN** a user opens a project status view
- **THEN** the not-configured banner is shown, the view re-reads at most every 30 seconds, and no live connection is attempted
