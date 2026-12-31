# project-portal Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the Project Portal, the user interface for customer project managers: a scoped, live view of the customer's projects — portfolio health, timelines, per-site status, jeopardy and RAID, tasks and appointments, documents, exportable status reports — plus a project-status agent chat. A project manager sees only the customers they are assigned to, and views update live as orders progress without manual refresh.

## Requirements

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

### Requirement: Portfolio health at a glance

The portal SHALL show the project manager's portfolio as a list of projects with an overall health indicator (red/amber/green), the next milestone and its date, and the count of open jeopardy and RAID items; selecting a project SHALL open its detail view.

#### Scenario: Health reflects underlying state

- **GIVEN** project `proj-1` has one milestone in jeopardy
- **WHEN** the portfolio view loads
- **THEN** `proj-1` shows a health indicator no better than amber, with the jeopardy count visible, and clicking it opens `proj-1`'s detail view

### Requirement: Project timeline and site status

The project detail view SHALL present a timeline (Gantt-style) of the project's orders, milestones and their dates, and a site-by-service status matrix showing each site's services and their current fulfillment status, with a per-site timeline on drill-down.

#### Scenario: Site matrix matches order state

- **GIVEN** project `proj-1` has site `site-a` with two services, one completed and one in progress
- **WHEN** the project detail view loads
- **THEN** the matrix shows `site-a` with one service marked complete and one in progress, matching the underlying order item states

### Requirement: Jeopardy, RAID, tasks and appointments are actionable

The detail view SHALL list jeopardy items with reasons, RAID entries, tasks and appointments; the project manager SHALL be able to add and update tasks and appointments and change RAID item status, and the changes SHALL be saved and visible to other authorized viewers.

#### Scenario: Task is completed and persists

- **WHEN** `pm-1` marks task `t-5` of `proj-1` as done
- **THEN** the task shows as done, the change persists after a page reload, and an audit entry records who changed it and when

### Requirement: Documents are viewable and downloadable

The portal SHALL list documents attached to the project, its sites and its orders, and the project manager SHALL be able to view and download them.

#### Scenario: Document downloads

- **GIVEN** project `proj-1` has an attached site-survey document
- **WHEN** `pm-1` opens the documents list and selects the document
- **THEN** the document can be previewed or downloaded, and a document belonging to another customer is not listed

### Requirement: Status reports are generated and exported

The portal SHALL let the project manager generate a status report for a project (covering health, per-site progress, milestones, jeopardy and RAID) and export it as a downloadable document.

#### Scenario: Report export

- **WHEN** `pm-1` generates and exports a status report for `proj-1`
- **THEN** a document file is downloaded containing the project's current health, site progress and jeopardy information

### Requirement: Live updates without refresh

Project, milestone and order status changes SHALL appear in the portal without a manual page reload, within a few seconds of the underlying change.

#### Scenario: Completion appears live

- **GIVEN** `pm-1` has the project detail view of `proj-1` open
- **WHEN** the last order item of `site-b` completes in the backend
- **THEN** the site matrix and timeline update to show `site-b` complete without `pm-1` reloading the page

### Requirement: Project-status agent chat

The portal SHALL offer a chat panel where the project manager can ask questions about their projects in natural language and receive answers grounded in the projects' data, scoped to their assignments.

#### Scenario: Chat answers a status question

- **WHEN** `pm-1` asks the chat "is site-a on track?"
- **THEN** the agent answers using `proj-1`'s current site and milestone data, and asks a clarifying question or refuses if asked about a customer `pm-1` is not assigned to

### Requirement: Documents are uploaded, typed and versioned in the portal

The portal SHALL let a project manager attach a document to a project, one of its sites or one of its orders by selecting the type and uploading a file, and SHALL list a project's documents with name, type, scope, current version, author and upload date, filterable by type and scope. When an upload is rejected, the portal SHALL show the reason (for example file too large or unsupported type) and SHALL NOT list the document.

#### Scenario: Project manager attaches a project document

- **WHEN** `pm-1` attaches a PDF named `SOW-2027` of type `sow` to project `proj-1` from the portal
- **THEN** the documents list shows `SOW-2027` with type `sow`, scope "project", version 1, and the list persists after a page reload

#### Scenario: Rejected upload shows the reason

- **GIVEN** the configured maximum file size is 25 MB
- **WHEN** `pm-1` uploads a 30 MB file to project `proj-1`
- **THEN** the portal shows an error stating the size limit, and no document appears in the list

#### Scenario: Documents are filtered by type

- **GIVEN** project `proj-1` has one `sow` and one `permit` document
- **WHEN** `pm-1` filters the documents list by type `permit`
- **THEN** only the `permit` document is listed

### Requirement: Document versions and downloads are visible in the portal

The portal SHALL show, for a document with multiple versions, its version history, and SHALL let a project manager download the current version and any previous version. A document belonging to another customer SHALL never be listed or reachable.

#### Scenario: Version history and previous-version download

- **GIVEN** document `SOW-2027` has versions 1 and 2
- **WHEN** `pm-1` opens the document and downloads version 1
- **THEN** the portal shows both versions with version 2 marked current, and the downloaded file contains version 1's content

#### Scenario: Another customer's document is unreachable

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` navigates directly to a document id belonging to a project of customer `c-2`
- **THEN** the portal shows an access-refused message and no document metadata or content is displayed

### Requirement: Required-document gaps are shown per project and site

Where product specifications of a project's orders configure required document types, the portal SHALL show, per project and per site, the required-document checklist status: each required type with a satisfied or missing indication, missing types clearly distinguished. The indication SHALL reflect the backend status without manual refresh beyond normal portal live updates.

#### Scenario: Missing required type is flagged

- **GIVEN** project `proj-1` delivers a product specification requiring types `sow` and `signedHandoffForm`, and only `sow` is attached
- **WHEN** `pm-1` opens the project's documents area
- **THEN** `sow` is shown as satisfied and `signedHandoffForm` as missing

#### Scenario: Per-site gap indicator

- **GIVEN** site `site-a` of project `proj-1` lacks a required `permit` document while `site-b` has one
- **WHEN** `pm-1` views the site list or site detail
- **THEN** `site-a` shows the missing `permit` and `site-b` shows all required types satisfied

### Requirement: Notes are addable and visible per project, site and order

The portal SHALL let a project manager add a free-text note to a project, one of its sites or one of its orders, and SHALL show existing notes for that target newest first with author and timestamp. A note added in the portal SHALL be visible to other authorized viewers without a manual page reload, within a few seconds.

#### Scenario: Note is added and persists

- **WHEN** `pm-1` adds the note "permit inspection moved to Tuesday" to site `site-a` of project `proj-1`
- **THEN** the note appears in the site's notes list with `pm-1` as author and a timestamp, and persists after a page reload

#### Scenario: Note appears live to another viewer

- **GIVEN** a second authorized viewer has the notes view of `site-a` open
- **WHEN** `pm-1` adds a note to `site-a`
- **THEN** the note appears in the second viewer's view within a few seconds without a page reload

### Requirement: Project status view shows sites, services and milestones from projections

The Project Portal SHALL provide a project status view that, for a project of an assigned customer, lists each site with its rolled-up fulfillment status, the services (order items) delivered at the site with their fulfillment status and order reference, and the project's milestones with due date, state and jeopardy reason. It SHALL read only the project's scoped status projections, need no order-operations access, and show every status as a label with an icon in addition to colour.

#### Scenario: Project shows per-site service status

- **GIVEN** project `proj-1` has site `site-a` with services "OTT Security" `completed` and "DIA" `inProgress`, and site `site-b` with "OTT Security" `pending`
- **WHEN** project manager `pm-1`, assigned to `proj-1`'s customer and holding only the customer-project-manager role, opens the project status view
- **THEN** `site-a` shows its rolled-up status with both services and their status labels and icons, and `site-b` shows its pending service

#### Scenario: Milestone due date, state and jeopardy reason are shown

- **GIVEN** milestone `ms-2` of `proj-1` is due on `2027-03-31` and in jeopardy with reason "Order item oi-9 is in jeopardy"
- **WHEN** `pm-1` opens the project status view
- **THEN** `ms-2` is shown with due date `2027-03-31`, an in-jeopardy label and icon, and the reason naming `oi-9`

#### Scenario: An achieved milestone and completed services are shown

- **GIVEN** every service of `proj-1` is `completed` and milestone `ms-1` is `achieved` with achieved date `2027-02-20T10:00:00Z`
- **WHEN** `pm-1` opens the project status view
- **THEN** the sites show their services as completed and `ms-1` is shown achieved with its achieved date

#### Scenario: Status is read from the project projections only

- **WHEN** `pm-1` opens the project status view
- **THEN** the view's requests are limited to the project's scoped project-management reads (project, sites and milestones), no workflow execution history or orchestration-operation resource is requested, and the displayed states equal the projection responses

### Requirement: Project status view reports empty, failed and refused loads explicitly

The project status view SHALL render an empty state when the project has no sites, an error state with the failure's correlation id and a retry action when a projection read fails, and an access-refused message with no project, site, service or milestone data when the signed-in project manager is not assigned to the project's customer or the platform refuses the read with status 403.

#### Scenario: A project with no sites shows an empty state

- **GIVEN** project `proj-2` has no registered sites
- **WHEN** `pm-1`, assigned to `proj-2`'s customer, opens its status view
- **THEN** the view shows an empty state saying no sites are registered for the project and no services or statuses are fabricated

#### Scenario: A projection failure shows a retryable error with its correlation id

- **GIVEN** the site projection read fails with status 503 and correlation id `corr-7`
- **WHEN** `pm-1` opens the project status view
- **THEN** the view shows an error state displaying `corr-7` and a retry action, and confirming retry reads the projection again

#### Scenario: An unassigned customer's project is access refused

- **GIVEN** `pm-1` is assigned to customer `c-1` only and project `proj-9` belongs to customer `c-2`
- **WHEN** `pm-1` navigates directly to `proj-9`'s status view
- **THEN** the portal shows an access-refused message and no project, site, service or milestone data is displayed

### Requirement: Project order and site status updates live without a reload

While a project status view is open, the portal SHALL update the shown site, service, milestone and jeopardy status in place, without manual reload, when events reporting those changes are delivered, with a live indicator while connected and a stale banner otherwise — including from the first load when no live connection is configured. The view SHALL keep the last status visible and re-read the projections at most every 30 seconds; a redelivered event SHALL NOT duplicate or regress the display.

#### Scenario: A service moving to in progress updates live

- **GIVEN** `pm-1` has `proj-1`'s status view open with `site-b`'s "OTT Security" service shown `pending`
- **WHEN** a `ProductOrderStateChangeEvent` reporting its order `inProgress` is delivered on the live channel
- **THEN** `site-b` and its "OTT Security" service show in progress within a few seconds without a page reload

#### Scenario: A milestone entering jeopardy appears live

- **GIVEN** `pm-1` has `proj-1`'s status view open with `ms-2` not in jeopardy
- **WHEN** a `MilestoneStateChangeEvent` reporting `ms-2` in jeopardy with reason "Order item oi-9 is in jeopardy" is delivered on the live channel
- **THEN** `ms-2` shows the in-jeopardy label and icon with the reason without a page reload
- **AND WHEN** a `MilestoneStateChangeEvent` reporting jeopardy cleared for `ms-2` is delivered
- **THEN** the in-jeopardy label and icon are removed from `ms-2`

#### Scenario: Completion appears live

- **GIVEN** `pm-1` has `proj-1`'s status view open with `site-b`'s "OTT Security" service `inProgress` and `ms-1` pending
- **WHEN** a `ProductOrderStateChangeEvent` reporting its order `completed` and a `MilestoneStateChangeEvent` reporting `ms-1` achieved are delivered on the live channel
- **THEN** `site-b`'s service shows completed and `ms-1` shows achieved with its achieved date, within a few seconds and without a page reload

#### Scenario: A redelivered event leaves the display unchanged

- **GIVEN** `site-b`'s "OTT Security" service is shown completed after its event was applied
- **WHEN** the same event is delivered again
- **THEN** the service is shown once as completed and no other displayed status changes

#### Scenario: An event of another project changes nothing

- **GIVEN** `pm-1` has `proj-1`'s status view open
- **WHEN** an event for a project of another customer is delivered on the live channel
- **THEN** the displayed sites, services and milestones of `proj-1` are unchanged and no data of the other customer appears

#### Scenario: A view with no live connection shows the stale banner from first load

- **GIVEN** no live event endpoint is configured for the session
- **WHEN** `pm-1` opens `proj-1`'s status view
- **THEN** the view loads the status from the project projections, shows the stale banner from the first load, and re-reads the projections no more often than every 30 seconds

#### Scenario: A lost live connection shows a stale banner and slow refresh

- **GIVEN** `pm-1` has `proj-1`'s status view open while the live connection is established
- **WHEN** the live connection is lost
- **THEN** the portal shows a stale banner, keeps the last status visible and re-reads the project's projections no more often than every 30 seconds
- **AND WHEN** the live connection is restored
- **THEN** the live indicator shows again and updates resume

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

### Requirement: The Project Portal is served at a public address
The Project Portal SHALL be available at a public address over an encrypted connection only. Every screen SHALL open directly from its own address. The address SHALL also serve the interfaces The Project Portal calls, which SHALL keep refusing requests without a valid sign-in.

#### Scenario: A screen opens from its own address

- **WHEN** someone opens the address of a screen inside The Project Portal directly
- **THEN** The Project Portal loads

#### Scenario: Data still needs a sign-in

- **WHEN** a request for data reaches the public address without a sign-in token
- **THEN** it is refused as unauthorized, with the interface's own error response

#### Scenario: Unencrypted requests are redirected

- **WHEN** someone opens the address without encryption
- **THEN** they are sent to the encrypted address

### Requirement: The Project Portal sign-in returns to the hosted app
The Project Portal SHALL send people to the Galaxy sign-in page and SHALL bring them back to its own public address signed in. The app SHALL hold no secret, and the browser SHALL refuse to run scripts from other sites or to show the app inside another site's page.

#### Scenario: Sign-in returns to the app

- **WHEN** a person signs in from The Project Portal's public address
- **THEN** they return to that address signed in

#### Scenario: Another site cannot embed the app

- **WHEN** another site tries to show The Project Portal inside its own page
- **THEN** the browser refuses

### Requirement: Documents transfer from the hosted portal
The browser SHALL be able to upload and download a project document from the portal's public address, and only from that address.

#### Scenario: Upload is allowed from the portal

- **WHEN** the portal's address asks to upload a document with a valid upload link
- **THEN** the document store accepts the request from that address

#### Scenario: Upload is refused from another site

- **WHEN** a page on another site tries the same from a browser
- **THEN** the browser blocks it
