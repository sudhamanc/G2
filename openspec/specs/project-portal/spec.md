# project-portal Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the Project Portal, the user interface for customer project managers: a scoped, live view of the customer's projects — portfolio health, timelines, per-site status, jeopardy and RAID, tasks and appointments, documents, exportable status reports — plus a project-status agent chat. A project manager sees only the customers they are assigned to, and views update live as orders progress without manual refresh.

## Requirements

### Requirement: Scoped login and access

A project manager SHALL sign in and see only the projects of the customers they are assigned to; any attempt to reach another customer's project SHALL be refused, and the session SHALL end after inactivity per the platform's security policy.

#### Scenario: Only assigned customers are visible

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` signs in and opens the project list
- **THEN** only `c-1`'s projects are listed, and navigating directly to another customer's project id shows an access-refused message with no project data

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
