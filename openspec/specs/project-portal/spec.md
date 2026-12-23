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
