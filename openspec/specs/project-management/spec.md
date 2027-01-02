# project-management Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the project-management component: customer projects grouping orders across sites, with milestones, RAID (risks, assumptions, issues, dependencies), tasks, appointments and exportable status reports (TMF701, TMF697, TMF646 plus the custom `customerProject` resource). It aggregates order, jeopardy and inventory signals into the customer-project-manager's view of the world, and enforces that a project manager only ever sees their assigned customers.

## Requirements

### Requirement: Customer projects aggregate orders per site

A customer project SHALL group its orders by site and the project view MUST show, per site, the services and rolled-up fulfillment status of the site's released execution orders only — umbrella-order items MUST NOT appear as site services or contribute to the roll-up. The roll-up MUST update from order state change events without manual curation; items of cancelled orders SHALL be shown as cancelled and MUST stop contributing to the active roll-up.

#### Scenario: Project shows per-site status

- **GIVEN** customer project `proj-1` has released sites `site-a` and `site-b` with released execution orders covering them
- **WHEN** a project manager views project `proj-1`
- **THEN** the view lists both sites with the services and rolled-up fulfillment status derived from their released execution orders

#### Scenario: A new order joins the project

- **GIVEN** a new child order for an existing released site of `proj-1` is accepted
- **WHEN** the project view is refreshed
- **THEN** the new order's items appear under their site with their current status, without manual curation

#### Scenario: An umbrella order adds no site services

- **GIVEN** project `proj-1` has released site `site-a` with released child order `po-c` in progress, and umbrella order `po-u` whose items also name `site-a`
- **WHEN** a project manager views project `proj-1`
- **THEN** `site-a` lists only `po-c`'s services, items of `po-u` do not appear under `site-a`, and the rolled-up status is unchanged by `po-u`

#### Scenario: Cancellation is reflected in the roll-up

- **GIVEN** released site `site-a` has an item of its released execution order `po-2` in progress
- **WHEN** `po-2` is cancelled and the cancellation event is consumed
- **THEN** the site view shows `po-2`'s items as cancelled and the rolled-up site status no longer counts them as in progress

### Requirement: Milestones carry dates and roll up jeopardy

The component SHALL support milestones with due dates per project. A milestone SHALL be in jeopardy when any underlying order item is in jeopardy or projected to miss the milestone date, and jeopardy MUST clear when items recover or complete. When all underlying items reach a final successful state, the milestone SHALL be marked achieved. An umbrella order's milestone draws its underlying items from its child orders, not its own; with none yet it is neither in jeopardy nor achieved.

#### Scenario: Jeopardy propagates to the milestone

- **GIVEN** milestone `ms-2` of `proj-1` is due in 10 days and depends on order item `oi-9`
- **WHEN** `oi-9` is flagged in jeopardy by orchestration
- **THEN** milestone `ms-2` is shown as in jeopardy with the reason naming `oi-9`

#### Scenario: Jeopardy clears on recovery

- **GIVEN** milestone `ms-2` is in jeopardy because order item `oi-9` is in jeopardy
- **WHEN** `oi-9` recovers and all underlying items are on track
- **THEN** milestone `ms-2` is no longer shown as in jeopardy

#### Scenario: Milestone is achieved when all items complete

- **GIVEN** milestone `ms-2` depends on order items `oi-9` and `oi-10`
- **WHEN** the completion event of the last underlying item is consumed
- **THEN** milestone `ms-2` is marked achieved with a completion timestamp

#### Scenario: An umbrella order's milestone tracks its child orders' items

- **GIVEN** milestone `ms-u` derived from umbrella order `po-u` with due date `2027-03-31` and no child order yet
- **WHEN** the project's milestones are read
- **THEN** `ms-u` is neither in jeopardy nor achieved
- **AND WHEN** child order `po-c` referencing `po-u` has an item `oi-1` flagged in jeopardy
- **THEN** `ms-u` is in jeopardy with the reason naming `oi-1`
- **AND WHEN** every item of `po-u`'s child orders reaches `completed`
- **THEN** `ms-u` is marked achieved with a completion timestamp

### Requirement: Status reports are generated from live data

The component SHALL generate a status report for a project on demand, covering project health, per-site progress, milestones, the jeopardy roll-up, open RAID items and upcoming appointments. Each generation MUST be recorded as a report instance with a generation timestamp and be retrievable; regenerating MUST produce a new instance. The report SHALL be exportable as a downloadable document.

#### Scenario: Report reflects current state

- **GIVEN** `proj-1` has one site complete, one in progress and one milestone in jeopardy
- **WHEN** a status report is generated for `proj-1`
- **THEN** the report shows the completed site as complete, the in-progress site with its current status, and the milestone flagged as in jeopardy, and a document download is offered

#### Scenario: Report includes jeopardy roll-up and upcoming appointments

- **GIVEN** `proj-1` has milestone `ms-2` in jeopardy because order item `oi-9` is in jeopardy, one open RAID item, and an appointment on `site-a` in the future
- **WHEN** a status report is generated for `proj-1`
- **THEN** the report lists `ms-2` in jeopardy with the reason naming `oi-9`, the open RAID item, and the upcoming appointment with its time window

#### Scenario: Report generation is recorded and retrievable

- **GIVEN** a status report was generated for `proj-1` at time `t1`
- **WHEN** a second report is generated for `proj-1` at a later time `t2`
- **THEN** two report instances exist, each with its own generation timestamp, and the instance generated at `t1` is unchanged

#### Scenario: Report export is a document download

- **GIVEN** a generated report instance for `proj-1`
- **WHEN** the report is exported
- **THEN** the response delivers the report as a downloadable document

#### Scenario: Report for an unassigned customer is refused

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` requests a status report for a project belonging to customer `c-2`
- **THEN** the request is refused with a forbidden response in the TMF `Error` shape, and no report data is disclosed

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

### Requirement: Project state changes are announced as events

Creations, status changes and jeopardy transitions on projects, milestones, RAID items and tasks SHALL each publish exactly one event: CustomerProjectCreateEvent, CustomerProjectStateChangeEvent, MilestoneStateChangeEvent, RaItemStateChangeEvent and ProjectTaskStateChangeEvent. Each MUST use type galaxy.project-management.<EventType>, the resource id as subject, and correlationid and orderid extensions where tied to an order, committed in the same transaction as the change.

#### Scenario: Milestone jeopardy event reaches the portal

- **WHEN** milestone `ms-2` transitions to in jeopardy
- **THEN** exactly one `MilestoneStateChangeEvent` is published with type `galaxy.project-management.MilestoneStateChangeEvent`, subject `ms-2` and a populated `correlationid`, and a connected project portal view updates without a page reload

#### Scenario: Project creation publishes exactly one create event

- **WHEN** the project for customer `c-1` is created from accepted order `po-1`
- **THEN** exactly one `CustomerProjectCreateEvent` is published with the project id as subject and the `orderid` extension equal to `po-1`

#### Scenario: Rejected change publishes nothing

- **WHEN** a `PATCH` on a project is rejected with 400
- **THEN** no project event is published

### Requirement: Customer projects are created and fed from accepted orders

When a product order is accepted, the component SHALL ensure a customer project for the order's customer, register its sites from its place references, link the order to the project and derive one milestone per order from the order's requested completion date; feeding MUST NOT block or fail acceptance and MUST be idempotent under redelivery. A transactional-path order auto-releases its sites (`released`); an umbrella order registers them `unreleased`; a child order joins its referenced project.

#### Scenario: Accepted order creates project with sites and milestone

- **GIVEN** customer `c-1` has no project
- **WHEN** the acceptance event of transactional-path order `po-1` (customer `c-1`, places `site-a` and `site-b`, requested completion date `2027-03-31`) is consumed
- **THEN** a customer project exists for `c-1` with `site-a` and `site-b` registered `released` in one release under a default rollout group, `po-1` linked to the project and both sites, and one milestone with due date `2027-03-31`

#### Scenario: Accepted agreement-path order registers its sites unreleased

- **GIVEN** customer `c-1` has no project
- **WHEN** the acceptance event of umbrella order `po-u` (agreement path, agreement `agr-1`, places `site-a` and `site-b`) is consumed
- **THEN** the project exists for `c-1` with `site-a` and `site-b` registered `unreleased`, `po-u` linked to the project as its umbrella order, no release holding either site, and neither site released

#### Scenario: Second order joins the existing project and site

- **GIVEN** the project of `c-1` already has site `site-a`
- **WHEN** an accepted order for `c-1` naming `site-a` is consumed
- **THEN** no duplicate project or site is created, and the order is linked to the existing site `site-a`

#### Scenario: Child order joins the project and its parent's released site

- **GIVEN** umbrella order `po-u`, project `proj-1`, and released site `site-a` of `proj-1`
- **WHEN** the acceptance event of child order `po-c` (parent `po-u`, project `proj-1`, place `site-a`) is consumed
- **THEN** `po-c` is linked to `proj-1`, `site-a` and its items appear on the site, the site's release state remains `released`, and no new site or release is created

#### Scenario: Umbrella order items do not appear as site services

- **GIVEN** umbrella order `po-u` for project `proj-1` names sites `site-a` and `site-b`, which are still `unreleased`
- **WHEN** an authorized caller reads `site-a`
- **THEN** `site-a` lists no services from `po-u` and its rolled-up fulfillment status is not derived from `po-u`'s items

#### Scenario: Redelivered event does not duplicate project data

- **GIVEN** the event of order `po-1` has already been processed
- **WHEN** the same event is delivered again
- **THEN** the project, its sites, order links, releases and milestones are unchanged

#### Scenario: Downstream unavailability does not affect order acceptance

- **GIVEN** the customer reference service is unavailable
- **WHEN** the state-change event of an accepted order is consumed
- **THEN** order acceptance is unaffected, the event is retried through its delivery queue, and after retries are exhausted it is dead-lettered for operator redrive

### Requirement: Customer project API follows TMF630 conventions

The component SHALL expose customer projects and their sub-resources (sites, milestones, RAID items, tasks) through TMF630-conformant REST: paging with offset/limit and X-Total-Count/X-Result-Count headers, fields= selection, filtering by customer and state, and retrieval by id. Updates use PATCH with application/merge-patch+json limited to patchable fields. Commands require an Idempotency-Key header; duplicates return the original result. Errors use the TMF Error schema.

#### Scenario: Collection retrieval carries paging headers

- **WHEN** a caller lists customer projects with `offset=0` and `limit=10`
- **THEN** the response is 200 with `X-Total-Count` and `X-Result-Count` headers matching the result set

#### Scenario: Duplicate command submission is idempotent

- **GIVEN** a project creation with `Idempotency-Key` `k-1` returned 201
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the second submission receives the same status and body as the first, and exactly one project exists

#### Scenario: Non-patchable field is rejected

- **WHEN** a `PATCH` attempts to change a project's id or its customer reference
- **THEN** the response is 400 with a TMF `Error` body carrying non-empty `code` and `reason`, and the project is unchanged

#### Scenario: Missing project returns 404

- **WHEN** a caller retrieves a project id that does not exist
- **THEN** the response is 404 with a TMF `Error` body

#### Scenario: Unauthenticated request is refused

- **WHEN** a request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no project data is disclosed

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

### Requirement: Appointments are bookable against projects and sites

The component SHALL expose appointments as TMF630-conformant resources tied to a customer project and optionally one of that project's sites. Each appointment SHALL carry participants with roles, a place, a category and a required time window whose end is after its start. Creation SHALL require an `Idempotency-Key` header, and duplicates SHALL return the original result. Invalid input SHALL be rejected with a 400 TMF `Error`.

#### Scenario: Appointment is booked against a project site

- **WHEN** an appointment is created for project `proj-1`, site `site-a`, with participants `pm-1` (role: project manager) and `eng-1` (role: field engineer), place `site-a`, category `siteSurvey` and a time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z`
- **THEN** the response is 201 with the appointment in state `initialized`, tied to `proj-1` and `site-a`, carrying the participants, place, category and time window

#### Scenario: Invalid time window is rejected

- **WHEN** an appointment is created without a time window, or with an end datetime at or before the start datetime
- **THEN** the response is 400 with a TMF `Error` body and no appointment is stored

#### Scenario: Duplicate booking is idempotent

- **GIVEN** an appointment creation with `Idempotency-Key` `k-3` returned 201
- **WHEN** the same request is submitted again with `k-3`
- **THEN** the second submission receives the same status and body as the first, and exactly one appointment exists

#### Scenario: Appointments are listed per project and site with paging

- **GIVEN** project `proj-1` has appointments on sites `site-a` and `site-b`
- **WHEN** a caller lists appointments filtered by project `proj-1` and site `site-a` with `offset=0` and `limit=10`
- **THEN** the response is 200 with only `site-a` appointments, and `X-Total-Count` and `X-Result-Count` headers matching the result set

### Requirement: Appointment lifecycle follows TMF646

Appointments SHALL follow the TMF646 lifecycle: created as `initialized`, moved to `confirmed`, then to `completed` or `failed`, and cancellable to `cancelled` from any non-final state. Rescheduling — changing the time window, place or participants — SHALL be allowed only while `initialized`. Transitions not allowed by this lifecycle SHALL be rejected with a 409 TMF `Error`.

#### Scenario: Appointment is rescheduled before confirmation

- **GIVEN** an appointment of `proj-1` in state `initialized` with time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z`
- **WHEN** the appointment is patched with a new time window `2027-02-12T09:00Z` to `2027-02-12T11:00Z`
- **THEN** the response is 200, the appointment shows the new time window, and its state remains `initialized`

#### Scenario: Rescheduling after confirmation is refused

- **GIVEN** an appointment of `proj-1` in state `confirmed`
- **WHEN** the appointment is patched with a new time window
- **THEN** the response is 409 with a TMF `Error` body carrying non-empty `code` and `reason`, and the appointment's time window is unchanged

#### Scenario: Appointment is confirmed and completed

- **GIVEN** an appointment of `proj-1` in state `initialized`
- **WHEN** the appointment is moved to `confirmed`, and later to `completed`
- **THEN** each transition returns 200 and the appointment reports the new state, with both transitions recorded with timestamps

#### Scenario: Appointment is cancelled before completion

- **GIVEN** an appointment of `proj-1` in state `confirmed`
- **WHEN** the appointment is cancelled
- **THEN** the appointment reports state `cancelled` with a cancellation timestamp, and it no longer appears as an upcoming appointment

#### Scenario: Disallowed lifecycle transition is rejected

- **GIVEN** an appointment of `proj-1` in state `initialized`
- **WHEN** the appointment is moved directly to `completed`
- **THEN** the response is 409 with a TMF `Error` body and the appointment remains `initialized`

### Requirement: Appointment lifecycle changes are announced as events

Creation and state changes of appointments SHALL each publish exactly one event: `AppointmentCreateEvent` and `AppointmentStateChangeEvent`. Each MUST use type `galaxy.project-management.<EventType>`, the appointment id as subject, a populated `correlationid` extension, and MUST be committed in the same transaction as the change.

#### Scenario: Booking publishes exactly one create event

- **WHEN** an appointment is created for project `proj-1`
- **THEN** exactly one `AppointmentCreateEvent` is published with the appointment id as subject, type `galaxy.project-management.AppointmentCreateEvent` and a populated `correlationid`

#### Scenario: Confirmation publishes a state-change event

- **WHEN** an appointment of `proj-1` moves from `initialized` to `confirmed`
- **THEN** exactly one `AppointmentStateChangeEvent` is published with the appointment id as subject and a payload reporting the new state `confirmed`

#### Scenario: Rejected change publishes nothing

- **WHEN** a patch on a `confirmed` appointment is refused with 409
- **THEN** no appointment event is published

### Requirement: Project jeopardy roll-up is reported

The component SHALL maintain a project-level jeopardy roll-up: for each project it SHALL list every milestone in jeopardy with its reason, grouped by the site the milestone is tied to. The roll-up MUST update from milestone jeopardy transitions without manual curation, and entries MUST clear when the underlying milestone jeopardy clears. The roll-up SHALL be retrievable as part of the project's jeopardy summary and MUST be included in generated status reports.

#### Scenario: Roll-up lists milestones in jeopardy with reasons

- **GIVEN** project `proj-1` has milestone `ms-2` on site `site-a` in jeopardy because order item `oi-9` is in jeopardy
- **WHEN** a caller retrieves the jeopardy summary of `proj-1`
- **THEN** the summary lists `ms-2` under `site-a` with a reason naming `oi-9`

#### Scenario: Roll-up clears on recovery

- **GIVEN** the jeopardy summary of `proj-1` lists `ms-2` in jeopardy
- **WHEN** `ms-2`'s underlying order items recover and `ms-2` leaves jeopardy
- **THEN** the jeopardy summary of `proj-1` no longer lists `ms-2`

#### Scenario: Roll-up is empty when nothing is at risk

- **GIVEN** no milestone of `proj-1` is in jeopardy
- **WHEN** a caller retrieves the jeopardy summary of `proj-1`
- **THEN** the summary reports no milestones in jeopardy

### Requirement: Documents are attached to projects, sites and orders

The component SHALL expose documents as TMF667-shaped resources (name, description, MIME type, version, authoring party, content reference) attached to a customer project and optionally to one of its sites or one of its product orders. A site or order reference MUST belong to that project, otherwise the attachment SHALL be rejected with a 400 TMF `Error`. Content MUST be retrievable as a download carrying the stored file name and MIME type.

#### Scenario: Project-level document is attached and downloaded

- **WHEN** a document named `SOW-2027` of type `sow` and MIME type `application/pdf` is attached to project `proj-1` with file content, and a caller retrieves its content
- **THEN** the response is 201 on attachment, the document is listed under `proj-1` with no site or order reference, and the content download returns the original file with its name and MIME type

#### Scenario: Site-level document is attached

- **WHEN** a document of type `permit` is attached to project `proj-1`, site `site-a`
- **THEN** the response is 201 and the document is listed when filtering by project `proj-1` and site `site-a`

#### Scenario: Site of another project is rejected

- **WHEN** a document is attached to project `proj-1` naming site `site-x`, which belongs to project `proj-2`
- **THEN** the response is 400 with a TMF `Error` body carrying non-empty `code` and `reason`, and no document is stored

#### Scenario: Order of another customer is rejected

- **WHEN** a document is attached to project `proj-1` naming an order that does not belong to `proj-1`'s project
- **THEN** the response is 400 with a TMF `Error` body and no document is stored

#### Scenario: Missing document returns 404

- **WHEN** a caller retrieves a document id that does not exist
- **THEN** the response is 404 with a TMF `Error` body

### Requirement: Documents are typed against a controlled vocabulary

Every document SHALL carry a non-empty `documentType` drawn from the known set (at least `sow`, `bom`, `msa`, `handoffForm`, `permit`) plus configured custom types. A document with a missing or unregistered type MUST be rejected with a 400 TMF `Error`. The known types SHALL be listable so callers and the portal can offer them.

#### Scenario: Document with a known type is accepted

- **WHEN** a document of type `sow` is attached to project `proj-1`
- **THEN** the response is 201 and the document reports type `sow`

#### Scenario: Unknown type is rejected

- **WHEN** a document is attached to project `proj-1` with type `invoice`
- **THEN** the response is 400 with a TMF `Error` body naming the invalid type, and no document is stored

#### Scenario: Missing type is rejected

- **WHEN** a document is attached to project `proj-1` without a `documentType`
- **THEN** the response is 400 with a TMF `Error` body and no document is stored

### Requirement: Documents are versioned per name, type and scope

Uploading a document whose name, type and attachment scope (project, site, order) match an existing document SHALL create a new version of that document with the version number incremented by one; the previous versions SHALL remain retrievable. A collection listing SHALL show the current (highest) version of each document unless a specific version is requested. Uploading the same name and type at a different scope SHALL create a separate document, not a new version.

#### Scenario: Revised document becomes version 2

- **GIVEN** document `SOW-2027` of type `sow` exists at project scope of `proj-1` as version 1
- **WHEN** a document named `SOW-2027` of type `sow` at the same scope is uploaded with new content
- **THEN** the response is 201, the document reports version 2, a listing of project `proj-1` shows it once with version 2, and version 1's content remains retrievable

#### Scenario: Same name at a different scope is a separate document

- **GIVEN** document `permit-a` of type `permit` exists at site scope of `proj-1`/`site-a`
- **WHEN** a document named `permit-a` of type `permit` is uploaded at site scope of `proj-1`/`site-b`
- **THEN** the response is 201 and two independent documents exist, each at version 1

#### Scenario: A specific version is retrieved

- **GIVEN** document `SOW-2027` has versions 1 and 2
- **WHEN** a caller requests version 1 of that document
- **THEN** the response returns version 1's metadata and content, unchanged by version 2

### Requirement: Uploads enforce file-type and size restrictions

The component SHALL reject a document whose file MIME type is not in the configured allow-list or whose size exceeds the configured maximum, with a 400 TMF `Error` naming the violated restriction, and SHALL store nothing in that case. The allow-list and maximum SHALL be platform configuration changeable without a deployment.

#### Scenario: Oversized file is rejected

- **GIVEN** the configured maximum file size is 25 MB
- **WHEN** a 30 MB file is uploaded to project `proj-1`
- **THEN** the response is 400 with a TMF `Error` body stating the size limit, and no document or content is stored

#### Scenario: Disallowed file type is rejected

- **WHEN** an executable file type is uploaded to project `proj-1`
- **THEN** the response is 400 with a TMF `Error` body stating the disallowed type, and no document or content is stored

#### Scenario: Configuration change takes effect without deployment

- **GIVEN** the allow-list initially permits `application/pdf` only
- **WHEN** operations extend the allow-list to also permit `image/png`, and an image file is then uploaded
- **THEN** the upload succeeds with 201

### Requirement: Document and note commands follow TMF630 conventions with idempotency

Document and note creation SHALL require an `Idempotency-Key` header; a duplicate submission with the same key SHALL return the original result and SHALL NOT create a second resource. Document collections SHALL support filtering by project, site, order and type, `offset`/`limit` paging with `X-Total-Count` and `X-Result-Count` headers, and `fields=` selection. Errors SHALL use the TMF `Error` schema.

#### Scenario: Duplicate document submission is idempotent

- **GIVEN** a document upload with `Idempotency-Key` `k-1` returned 201
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the second submission receives the same status and body as the first, and exactly one document version exists

#### Scenario: Documents are filtered and paged

- **GIVEN** project `proj-1` has documents on `site-a` and `site-b`
- **WHEN** a caller lists documents filtered by project `proj-1` and site `site-a` with `offset=0` and `limit=10`
- **THEN** the response is 200 with only `site-a` documents and `X-Total-Count` and `X-Result-Count` headers matching the result set

#### Scenario: Unauthenticated request is refused

- **WHEN** a document or note request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no document or note data is disclosed

### Requirement: Required document types are configuration and gate a checklist status

Operations SHALL be able to configure required document types per product specification. The component SHALL compute a required-document checklist status per project and per site: a required type is satisfied by a current-version document attached at project scope or, for a site's status, at that site's scope; otherwise it is missing. The status SHALL be retrievable, naming each type's satisfied/missing state, and SHALL NOT alter handoff-checklist behavior.

#### Scenario: Missing required type is reported

- **GIVEN** product specification `ps-1` requires types `sow` and `signedHandoffForm`, and project `proj-1` delivers `ps-1` with only a `sow` document attached at project scope
- **WHEN** a caller retrieves the required-document checklist status for `proj-1`
- **THEN** the status lists `sow` as satisfied and `signedHandoffForm` as missing

#### Scenario: Site-scope document satisfies a site's status

- **GIVEN** product specification `ps-1` requires type `permit`, and project `proj-1`'s site `site-a` has a `permit` document attached while `site-b` has none
- **WHEN** a caller retrieves the required-document checklist status for `site-a`
- **THEN** `permit` is satisfied for `site-a`, and the same retrieval for `site-b` lists `permit` as missing

#### Scenario: New version does not un-satisfy a requirement

- **GIVEN** `proj-1` satisfies required type `sow` with version 1
- **WHEN** version 2 of that document is uploaded
- **THEN** the checklist status still reports `sow` as satisfied

#### Scenario: Configuration change is reflected immediately

- **GIVEN** project `proj-1` delivers `ps-1` which had no required types configured
- **WHEN** operations configure `ps-1` to require type `msa`, and the checklist status for `proj-1` is retrieved
- **THEN** `msa` appears as a required type, listed as missing

### Requirement: Generic notes are attachable to projects, sites and orders

The component SHALL expose notes as TMF630-conformant resources: non-empty text, author from the authenticated caller, creation timestamp, and exactly one target — a project, a site of it, or an order of it. A nonexistent or out-of-project target SHALL be rejected with a 400 TMF `Error`. Notes SHALL be immutable; only the author or an unrestricted administrator can delete, others SHALL be refused with a forbidden response. Notes SHALL be listable per target, newest first.

#### Scenario: Note is added on a site and listed

- **WHEN** project manager `pm-1` adds the note "permit inspection moved to Tuesday" to project `proj-1`, site `site-a`, and lists the notes of `site-a`
- **THEN** the response is 201 with the note showing `pm-1` as author and a creation timestamp, and the listing contains the note's text

#### Scenario: Note text is required

- **WHEN** a note is created for project `proj-1` without text
- **THEN** the response is 400 with a TMF `Error` body and no note is stored

#### Scenario: Note on another project's order is rejected

- **WHEN** a note is created for project `proj-1` naming an order of project `proj-2`
- **THEN** the response is 400 with a TMF `Error` body and no note is stored

#### Scenario: Non-author cannot delete a note

- **GIVEN** a note on `proj-1` was authored by `pm-1`
- **WHEN** `pm-2`, an unrestricted administrator of a different customer's scope, requests its deletion
- **THEN** the response is 403 with a TMF `Error` body and the note still exists

#### Scenario: Duplicate note submission is idempotent

- **GIVEN** a note creation with `Idempotency-Key` `k-4` returned 201
- **WHEN** the same request is submitted again with `k-4`
- **THEN** the second submission receives the same status and body, and exactly one note exists

### Requirement: Document and note lifecycle changes are announced as events

Document creation, document new-version creation and note creation or deletion SHALL each publish exactly one event: `DocumentCreateEvent`, `DocumentVersionCreateEvent`, `NoteCreateEvent` and `NoteDeleteEvent`. Each MUST use type `galaxy.project-management.<EventType>`, the resource id as subject, a populated `correlationid` (and `orderid` when order-tied), committed in the same transaction as the change. A rejected operation SHALL publish nothing.

#### Scenario: Document upload publishes exactly one create event

- **WHEN** the first version of a document is attached to project `proj-1`
- **THEN** exactly one `DocumentCreateEvent` is published with type `galaxy.project-management.DocumentCreateEvent`, the document id as subject and a populated `correlationid`

#### Scenario: New version publishes a version event

- **WHEN** version 2 of an existing document is uploaded
- **THEN** exactly one `DocumentVersionCreateEvent` is published reporting the document id and version 2

#### Scenario: Rejected upload publishes nothing

- **WHEN** a document upload is refused with 400 for exceeding the size limit
- **THEN** no document event is published

### Requirement: Documents and notes are scoped to assigned customers

A project manager MUST only be able to read, create or delete documents and notes for projects, sites and orders of customers they are assigned to; access to any other customer's documents or notes SHALL be refused with a forbidden response in the TMF `Error` shape, and no document or note data SHALL be disclosed. Enforcement MUST go through the platform policy service and MUST fail closed.

#### Scenario: Unassigned customer's document is refused

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` retrieves a document attached to a project of customer `c-2`
- **THEN** the response is 403 with a TMF `Error` body and no document metadata or content is disclosed

#### Scenario: Unassigned customer's note is refused

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` lists the notes of a site belonging to a project of customer `c-2`
- **THEN** the response is 403 with a TMF `Error` body and no note data is disclosed

#### Scenario: Policy decision unavailable fails closed

- **GIVEN** the platform policy service is unavailable
- **WHEN** `pm-1` uploads a document to a project of an assigned customer
- **THEN** the request is refused with a forbidden response and nothing is stored

### Requirement: Site changes are recorded in an immutable audit trail

Every change to a project site — attribute changes, readiness or lifecycle state changes, and milestone date changes — SHALL produce an audit entry carrying entity type and id, action, actor (identity plus type: human, system or agent), timestamp, changed fields with old and new values, and the correlation id. Entries MUST be written in the same transaction as the change, MUST be append-only, and MUST NOT contain secret or PII values (PII is redacted).

#### Scenario: An address change is auditable

- **GIVEN** project `proj-1` with site `site-a`
- **WHEN** user `pm-1` changes the address of `site-a`
- **THEN** exactly one audit entry exists for `site-a` with action `update`, actor `pm-1` of type `human`, the changed address field with old and new values, a timestamp and the correlation id

#### Scenario: A readiness change is auditable

- **WHEN** the readiness state of `site-a` changes from `notReady` to `ready` as a result of an enrichment write submitted by system `cpq-sim`
- **THEN** an audit entry exists for `site-a` naming action `stateChange`, actor `cpq-sim` of type `system`, and the old and new readiness states

#### Scenario: Entries cannot be modified or deleted

- **WHEN** a caller issues any update or delete operation against a site audit entry
- **THEN** the request is refused with a TMF `Error` body and the entry is unchanged

### Requirement: Task and RAID changes are recorded in an immutable audit trail

Every change to a project task or RAID item — creation, owner assignment, status transition (including completion and closure), due-date change and recall — SHALL produce an audit entry with the same shape as site entries: entity type and id, action, actor with type, timestamp, changed fields with old and new values, correlation id. Entries are written with the change, are append-only, and a command replayed under the same `Idempotency-Key` MUST NOT produce a second entry.

#### Scenario: A task assignment is auditable

- **GIVEN** task `task-1` on project `proj-1` with no owner
- **WHEN** user `pm-2` assigns `task-1` to owner `pm-3`
- **THEN** exactly one audit entry exists for `task-1` with action `update`, actor `pm-2`, the owner field with old value empty and new value `pm-3`, and a timestamp

#### Scenario: A task completion is auditable

- **WHEN** `pm-3` moves `task-1` to status `completed`
- **THEN** an audit entry exists recording the status transition from its previous status to `completed` with actor `pm-3` and timestamp

#### Scenario: An idempotent replay does not duplicate the entry

- **GIVEN** the creation of `task-2` returned 201 under `Idempotency-Key` `k-9`
- **WHEN** the same creation request is submitted again with `k-9`
- **THEN** the original result is returned and exactly one `create` audit entry exists for `task-2`

### Requirement: Project-side audit history is queryable and scoped to assigned customers

The component SHALL expose read-only audit-history collections for sites, tasks and RAID items, queryable by entity, action, actor and time window, following TMF630 conventions (`offset`/`limit` with `X-Total-Count` and `X-Result-Count`, `fields=` selection, newest first). Reads MUST respect project scoping: a caller SHALL only receive entries for entities under customers assigned to them, and entries for other customers' entities MUST NOT be disclosed.

#### Scenario: A PM reads their site's history

- **GIVEN** `pm-1` is assigned to the customer owning project `proj-1` and site `site-a`
- **WHEN** `pm-1` requests the audit history of `site-a`
- **THEN** the response is 200 with the entries for `site-a`, newest first, and the paging headers matching the result set

#### Scenario: Another customer's history is not disclosed

- **GIVEN** `pm-1` is assigned only to the customer owning project `proj-1`
- **WHEN** `pm-1` requests the audit history of `site-b`, which belongs to a customer not assigned to `pm-1`
- **THEN** the response is 403 or 404 with a TMF `Error` body and no entries are disclosed

#### Scenario: An unauthenticated request is refused

- **WHEN** a request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no audit data is disclosed

#### Scenario: History of an unknown entity is not found

- **WHEN** a caller requests the audit history of task `task-999` that does not exist
- **THEN** the response is 404 with a TMF `Error` body

### Requirement: Externally scheduled appointments flow back into the single appointment view

The component SHALL ingest appointment notifications published by the integration hub and maintain one appointment record per external appointment, matched by external system id and external reference, tied to the referenced project and optionally its site, with a source attribution naming the system and reference. Externally sourced appointments SHALL appear in the same appointment list as natively booked ones, under the same scoping, without re-entry; application SHALL be idempotent.

#### Scenario: Externally booked appointment appears in the project's appointment list

- **GIVEN** an external system `ext-sched` published an appointment-create notification for project `proj-1`, site `site-a`, with participants `eng-1` (role: field engineer), place `site-a`, category `siteSurvey` and a time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z`, and its external reference is `ext-appt-1`
- **WHEN** a caller lists appointments for project `proj-1` and site `site-a`
- **THEN** the response is 200 and includes the appointment with the time window, participants, place and category from the notification, source attribution naming `ext-sched` and `ext-appt-1`, and `X-Total-Count` and `X-Result-Count` headers counting it with the other appointments

#### Scenario: Redelivered notification does not duplicate the appointment

- **GIVEN** an externally sourced appointment for `proj-1` created from a notification with external reference `ext-appt-1` from system `ext-sched`
- **WHEN** the same notification (same system id and external reference, same state) is delivered again
- **THEN** exactly one appointment for `ext-appt-1` exists for `proj-1` and its state and time window are unchanged

#### Scenario: Unassigned project manager cannot see the external appointment

- **GIVEN** project `proj-1` has an externally sourced appointment and `pm-9` is not assigned to `proj-1`'s customer
- **WHEN** `pm-9` requests the appointments of `proj-1`
- **THEN** the response is 403 with a TMF `Error` body and no appointment data is returned

### Requirement: Unresolvable flowback notifications are rejected and audited

A flowback notification whose project reference cannot be resolved to a known customer project MUST NOT create an appointment. The component SHALL reject it with a 4xx TMF-shaped error carrying non-empty `code` and `reason` and store the rejection for audit with its correlation id.

#### Scenario: Notification for an unknown project is rejected and audited

- **WHEN** a notification arrives for project reference `proj-unknown`, which does not exist
- **THEN** the notification is rejected with a 4xx TMF-shaped error carrying non-empty `code` and `reason`, the rejection is stored for audit with its correlation id, and no appointment is created

### Requirement: External appointment lifecycle changes update the single view

The component SHALL apply externally sourced reschedules (time window, place or participants) and state changes across the TMF646 states `initialized`, `confirmed`, `completed`, `failed` and `cancelled` to the existing appointment record. Applied changes SHALL be visible to subsequent reads without manual refresh. A notification carrying a state transition the record does not allow SHALL NOT change the record and SHALL be recorded as a rejected flowback with a reason.

#### Scenario: External reschedule is visible without re-entry

- **GIVEN** an externally sourced appointment of `proj-1` with time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z` in state `confirmed`
- **WHEN** a reschedule notification from the external system changes the time window to `2027-02-12T09:00Z` to `2027-02-12T11:00Z`
- **THEN** the appointment record shows the new time window and a subsequent list of `proj-1` appointments returns the new time window

#### Scenario: External completion flows back

- **GIVEN** an externally sourced appointment of `proj-1` in state `confirmed`
- **WHEN** the external system reports the appointment as completed
- **THEN** the record reports state `completed` with a completion timestamp in subsequent reads

#### Scenario: External cancellation removes it from upcoming appointments

- **GIVEN** an externally sourced appointment of `proj-1` in state `confirmed`
- **WHEN** the external system reports the appointment as cancelled
- **THEN** the record reports state `cancelled` with a cancellation timestamp and it no longer appears as an upcoming appointment in the project view

#### Scenario: Backward state transition is refused and recorded

- **GIVEN** an externally sourced appointment of `proj-1` in state `completed`
- **WHEN** a notification reports the appointment as `confirmed` again
- **THEN** the record remains `completed` and the notification is recorded as a rejected flowback with a reason

### Requirement: External lifecycle changes are announced as events

Each applied external appointment change SHALL publish exactly one event under the project-management source: an `AppointmentCreateEvent` when the appointment is first ingested and not yet announced, and one `AppointmentStateChangeEvent` per applied state change — appointment id as subject, populated `correlationid`, payload reporting the new state — committed in the same transaction as the record update. A rejected flowback SHALL NOT publish an event.

#### Scenario: External completion publishes a state-change event

- **GIVEN** an externally sourced appointment of `proj-1` in state `confirmed`
- **WHEN** the external system reports the appointment as completed and the change is applied
- **THEN** exactly one `AppointmentStateChangeEvent` is published with the appointment id as subject and a payload reporting `completed`

#### Scenario: First ingestion publishes a create event once

- **GIVEN** an external appointment for `proj-1` is ingested for the first time
- **WHEN** the create notification is applied
- **THEN** exactly one `AppointmentCreateEvent` is published for that appointment, and re-applying the same notification publishes none

#### Scenario: Rejected flowback publishes nothing

- **GIVEN** an externally sourced appointment of `proj-1` in state `completed`
- **WHEN** a notification reporting `confirmed` is recorded as a rejected flowback
- **THEN** no appointment event is published

### Requirement: Native mutations of externally sourced appointments are refused

The component SHALL refuse every native mutation of an externally sourced appointment in any state, including cancellation, which is a status patch: a 409 response carrying a TMF `Error` with `code` `409`, `reason` `StateConflict` and a `message` naming the external system id and reference. The record MUST stay unchanged and no appointment event MUST be published. Native appointments SHALL keep the delivered rules unchanged.

#### Scenario: Native PATCH of an externally sourced appointment is refused

- **GIVEN** an externally sourced appointment of `proj-1` with source attribution naming system `ext-sched` and external reference `ext-appt-1`, in state `confirmed` with time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z`, and an authorized caller assigned to the project's customer
- **WHEN** the appointment is patched with a new time window `2027-02-12T09:00Z` to `2027-02-12T11:00Z`
- **THEN** the response is 409 with a TMF `Error` body carrying `code` `409`, `reason` `StateConflict` and a `message` naming `ext-sched` and `ext-appt-1`, the appointment's time window, state and source attribution are unchanged, and no appointment event is published

#### Scenario: Native cancellation of an externally sourced appointment is refused

- **GIVEN** an externally sourced appointment of `proj-1` in state `confirmed`
- **WHEN** the appointment is patched to state `cancelled`
- **THEN** the response is 409 with a TMF `Error` body carrying `code` `409` and `reason` `StateConflict`, the appointment remains `confirmed` with no cancellation timestamp, and no appointment event is published

#### Scenario: Same native mutation on a natively sourced appointment succeeds

- **GIVEN** a natively sourced appointment of `proj-1` in state `initialized` with time window `2027-02-10T09:00Z` to `2027-02-10T11:00Z`
- **WHEN** the appointment is patched with a new time window `2027-02-12T09:00Z` to `2027-02-12T11:00Z`
- **THEN** the response is 200, the appointment shows the new time window, and its state remains `initialized`

### Requirement: Rollout groups are sub-projects with their own project manager

A customer project SHALL contain zero or more rollout groups — sub-projects with an id, name, owning project, optional own project manager and member sites. Groups are managed through TMF630 REST commands with `Idempotency-Key`, customer scoping and fail-closed policy. A group's own manager MUST be an active project manager assigned to the customer; a site is in at most one group and leaves only while `unreleased`. An unmanaged group is governed by the project's manager.

#### Scenario: A rollout group is created and listed

- **WHEN** an authorized project manager creates rollout group `North sites` in project `proj-1`
- **THEN** the response is 201 with the group's `id`, `href`, `@type`, name `North sites`, owning project `proj-1`, no own project manager and no member sites, and the group is readable by id and listed when filtering groups by `proj-1` with `X-Total-Count` and `X-Result-Count` headers

#### Scenario: A rollout group is renamed

- **GIVEN** rollout group `rg-1` of project `proj-1` is named `North sites`
- **WHEN** an authorized project manager renames `rg-1` to `Northern sites`
- **THEN** the response is 200 and `rg-1` reports the name `Northern sites`

#### Scenario: A rollout group gets its own project manager

- **GIVEN** rollout group `rg-1` of project `proj-1` (customer `c-1`) has no own manager and user `pm-2` is an active project manager assigned to `c-1`
- **WHEN** `pm-1` assigns `pm-2` as `rg-1`'s own project manager
- **THEN** the response is 200 and `rg-1` reports `pm-2` as its own project manager

#### Scenario: Assigning a manager not assigned to the customer is rejected

- **GIVEN** `pm-3` is an active project manager assigned only to customer `c-2`
- **WHEN** rollout group `rg-1` (customer `c-1`) is assigned `pm-3` as its own project manager
- **THEN** the response is 400 with a TMF `Error` body naming the reason, and `rg-1`'s own project manager is unchanged

#### Scenario: Assigning a non-project-manager is rejected

- **WHEN** rollout group `rg-1` is assigned a user who holds no project-manager role
- **THEN** the response is 400 with a TMF `Error` body naming the reason, and `rg-1` is unchanged

#### Scenario: A group with an empty name is rejected

- **WHEN** a rollout group is created in project `proj-1` with an empty or missing name
- **THEN** the response is 400 with a TMF `Error` body and no group is created

#### Scenario: An unreleased site is assigned to a group and removed again

- **GIVEN** project `proj-1` has unreleased sites `site-a` and `site-b` and rollout groups `rg-1` and `rg-2`
- **WHEN** `site-a` is assigned to `rg-1`
- **THEN** the response is 200, `rg-1` lists `site-a`, and `site-b` is in no group
- **AND WHEN** `site-a` is assigned to `rg-2`
- **THEN** the response is 400 with a TMF `Error` body naming the site
- **AND WHEN** `site-a` is removed from `rg-1` while still unreleased
- **THEN** the response is 200 and `site-a` is in no group

#### Scenario: Removing a released site from its group is refused

- **GIVEN** `site-a` is `released` in rollout group `rg-1`
- **WHEN** an attempt is made to remove `site-a` from `rg-1`
- **THEN** the response is 409 with a TMF `Error` body and `rg-1` still lists `site-a`

#### Scenario: Duplicate group creation is idempotent

- **GIVEN** a group creation with `Idempotency-Key` `k-1` returned 201 for `rg-1`
- **WHEN** the same request is submitted again with `k-1`, over either the synchronous or the asynchronous command entry
- **THEN** the original status and body are returned and exactly one group exists

#### Scenario: An unassigned customer is refused

- **GIVEN** `pm-1` is assigned only to customer `c-1`
- **WHEN** `pm-1` creates a rollout group in a project of customer `c-2`
- **THEN** the response is 403 with a TMF `Error` body and no group is created
- **AND WHEN** a request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body

#### Scenario: Policy-service outage fails closed

- **GIVEN** the platform policy service is unavailable
- **WHEN** an authorized project manager creates a rollout group
- **THEN** the request is refused with a 503 TMF `Error` body and no group is created

### Requirement: Releases are execution batches within a rollout group

A release SHALL belong to exactly one rollout group and hold one or more sites of that group; one group MAY have many releases and a site is in at most one release. A release is created `pending` and released by a command that transitions every site in it from `unreleased` to `released` atomically. Commands are TMF630 REST with `Idempotency-Key`, customer-scoped authorization and fail-closed policy; membership changes are allowed only while `pending`.

#### Scenario: One group has many releases

- **GIVEN** rollout group `rg-1` has sites `site-a`, `site-b` and `site-c`
- **WHEN** release `rel-1` is created with `site-a` and `site-b` and release `rel-2` with `site-c`
- **THEN** both respond 201 in state `pending`, and `rg-1` lists both releases with their sites

#### Scenario: Releasing a release moves its sites unreleased to released

- **GIVEN** release `rel-1` of `rg-1` in state `pending` holds unreleased sites `site-a` and `site-b`
- **WHEN** `rel-1` is released
- **THEN** the response is 200, `rel-1` reports state `released`, and both `site-a` and `site-b` report release state `released`

#### Scenario: An empty release is rejected

- **WHEN** a release is created with no sites
- **THEN** the response is 400 with a TMF `Error` body naming the reason and no release is stored

#### Scenario: A site of another group is rejected

- **GIVEN** `site-x` belongs to rollout group `rg-2`
- **WHEN** `site-x` is added to release `rel-1` of `rg-1`
- **THEN** the response is 400 with a TMF `Error` body and `rel-1` is unchanged

#### Scenario: A site already in a release is rejected

- **GIVEN** `site-a` belongs to release `rel-1`
- **WHEN** `site-a` is added to release `rel-2`
- **THEN** the response is 400 with a TMF `Error` body and neither release is changed

#### Scenario: A release holding an already-released site is refused atomically

- **GIVEN** release `rel-1` holds `site-a` (unreleased) and `site-b` (released)
- **WHEN** `rel-1` is released
- **THEN** the response is 409 with a TMF `Error` body naming `site-b` and its state, `site-a` remains `unreleased`, and `rel-1` stays `pending`

#### Scenario: Releasing an already-released release is refused

- **GIVEN** release `rel-1` is `released`
- **WHEN** a new release command (new idempotency key) targets `rel-1`
- **THEN** the response is 409 with a TMF `Error` body and no state changes

#### Scenario: Duplicate release command is idempotent

- **GIVEN** releasing `rel-1` with `Idempotency-Key` `k-2` returned 200
- **WHEN** the same command is resubmitted with `k-2` over either entry
- **THEN** the original status and body are returned and the sites transition once

#### Scenario: Membership change on a released release is refused

- **GIVEN** release `rel-1` is `released`
- **WHEN** a site is added to or removed from `rel-1`
- **THEN** the response is 409 with a TMF `Error` body and the membership is unchanged

#### Scenario: An unauthorized release command is refused

- **GIVEN** a caller not authorized to manage the project's customer
- **WHEN** the caller releases `rel-1`
- **THEN** the response is 403 with a TMF `Error` body and no state change
- **AND WHEN** a request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body

### Requirement: Site release lifecycle state and change path are exposed

Every project site SHALL carry a release lifecycle state — `unreleased` when registered from an umbrella order, `released` when released or auto-released — and MUST expose its change path: `inPlace` when unreleased; `inFlightChange` when released and not live, including a released site with no active service yet; `changeOrder` when live — released with at least one active service and every active service `completed`. Released state and membership are final; `live` is derived.

#### Scenario: An unreleased site exposes the in-place path

- **GIVEN** project `proj-1` with site `site-a` registered `unreleased` from umbrella order `po-u`
- **WHEN** an authorized caller reads `site-a`
- **THEN** `site-a` reports release state `unreleased` and change path `inPlace`

#### Scenario: A released site exposes the in-flight path

- **GIVEN** site `site-a` is `released` and its child order `po-c` is in progress
- **WHEN** `site-a` is read
- **THEN** `site-a` reports release state `released` and change path `inFlightChange`

#### Scenario: A released site with no active service exposes the in-flight path

- **GIVEN** site `site-a` is `released` and no child order or active service has been delivered to it yet
- **WHEN** `site-a` is read
- **THEN** `site-a` reports release state `released` and change path `inFlightChange`, not `changeOrder`

#### Scenario: A live site exposes the change-order path

- **GIVEN** site `site-a` is `released` and its released child order `po-c` has at least one active item, every one in state `completed`
- **WHEN** `site-a` is read
- **THEN** `site-a` reports rolled-up status `completed` and change path `changeOrder`

#### Scenario: Sites are filtered by release state, group and release

- **GIVEN** project `proj-1` has unreleased `site-a` in group `rg-1` and release `rel-1`, and released `site-b` in `rg-1`
- **WHEN** callers list sites filtered by `releaseState=released`, by rollout group `rg-1`, and by release `rel-1`
- **THEN** each listing returns only the matching sites with `X-Total-Count` and `X-Result-Count` headers matching the result set

#### Scenario: A site's release state change is audited

- **WHEN** site `site-a`'s release state changes from `unreleased` to `released`
- **THEN** exactly one audit entry exists for `site-a` with action `stateChange` recording the old and new release states and the correlation id

### Requirement: Project sites registered before the release lifecycle start released

Project sites registered before the release lifecycle existed SHALL start `released` and be held in no release, because the delivered order-launched fulfilment placed no release gate on them; their change path follows the released-site rules. Setting the initial state is a data migration, not a state change: it produces no audit entry and no event.

#### Scenario: A site registered before the release lifecycle reports released

- **GIVEN** project site `site-a` was registered by the delivered order-derived behaviour, with a linked delivered order `po-1` whose active services are in progress
- **WHEN** an authorized caller reads `site-a`
- **THEN** `site-a` reports release state `released`, is held in no release, and exposes change path `inFlightChange`

#### Scenario: Setting the initial state produces no state-change event or audit entry

- **WHEN** the release lifecycle is introduced for pre-existing project sites
- **THEN** no `ProjectSiteStateChangeEvent` is published for them and no audit entry with action `stateChange` is recorded for them

### Requirement: Rollout group, release and site release changes are announced as events

Rollout group creation, any group change (name, own manager, site membership), release creation, a pending release's membership change, release of a release and a site's release state change SHALL each publish exactly one event — `RolloutGroupCreateEvent`, `RolloutGroupStateChangeEvent`, `ReleaseCreateEvent`, `ReleaseStateChangeEvent`, `ProjectSiteStateChangeEvent` — with type `galaxy.project-management.<EventType>` and resource id as subject. Rejected and duplicate commands publish nothing.

#### Scenario: Creating a group publishes exactly one create event

- **WHEN** rollout group `rg-1` is created
- **THEN** exactly one `RolloutGroupCreateEvent` is published with type `galaxy.project-management.RolloutGroupCreateEvent`, subject `rg-1` and a populated `correlationid`

#### Scenario: Renaming a group publishes one state-change event

- **GIVEN** rollout group `rg-1` is named `North sites`
- **WHEN** an authorized project manager renames `rg-1` to `Northern sites`
- **THEN** exactly one `RolloutGroupStateChangeEvent` is published with type `galaxy.project-management.RolloutGroupStateChangeEvent`, subject `rg-1`, the new name and a populated `correlationid`

#### Scenario: Changing group membership publishes one state-change event

- **GIVEN** rollout group `rg-1` of project `proj-1` with no member sites and unreleased site `site-a`
- **WHEN** `site-a` is assigned to `rg-1`
- **THEN** exactly one `RolloutGroupStateChangeEvent` is published with subject `rg-1` reporting its membership
- **AND WHEN** `site-a` is removed from `rg-1` while still unreleased
- **THEN** exactly one further `RolloutGroupStateChangeEvent` is published with subject `rg-1`

#### Scenario: Assigning a group manager publishes one state-change event

- **WHEN** rollout group `rg-1` is assigned its own project manager `pm-2`
- **THEN** exactly one `RolloutGroupStateChangeEvent` is published with subject `rg-1` reporting the new project manager

#### Scenario: Creating a release publishes exactly one create event

- **GIVEN** rollout group `rg-1` with unreleased sites `site-a` and `site-b`
- **WHEN** release `rel-1` is created with `site-a` and `site-b`
- **THEN** exactly one `ReleaseCreateEvent` is published with type `galaxy.project-management.ReleaseCreateEvent`, subject `rel-1` and a populated `correlationid`

#### Scenario: Changing a pending release's membership publishes one state-change event

- **GIVEN** release `rel-1` of `rg-1` is `pending` holding `site-a`, and unreleased site `site-b` of `rg-1` is in no release
- **WHEN** `site-b` is added to `rel-1`
- **THEN** `rel-1` lists `site-a` and `site-b` and exactly one `ReleaseStateChangeEvent` is published with subject `rel-1` reporting the new membership
- **AND WHEN** `site-a` is removed from `rel-1` while `rel-1` is still `pending`
- **THEN** exactly one further `ReleaseStateChangeEvent` is published with subject `rel-1` reporting the membership without `site-a`

#### Scenario: A rejected membership change publishes nothing

- **GIVEN** release `rel-1` of `rg-1` is `pending` and site `site-x` belongs to rollout group `rg-2`
- **WHEN** adding `site-x` to `rel-1` is rejected with 400
- **THEN** no `ReleaseStateChangeEvent` is published and `rel-1`'s membership is unchanged

#### Scenario: Releasing a release publishes a release event and one event per site

- **GIVEN** release `rel-1` holds `site-a` and `site-b`, and a third site `site-c` is not in the release
- **WHEN** `rel-1` is released
- **THEN** exactly one `ReleaseStateChangeEvent` is published with subject `rel-1` reporting state `released`, exactly one `ProjectSiteStateChangeEvent` per site for `site-a` and `site-b` reporting state `released`, and no event is published for `site-c`

#### Scenario: A rejected release publishes nothing

- **WHEN** releasing `rel-1` is refused with 409 because `site-b` is already released
- **THEN** no `ReleaseStateChangeEvent` and no `ProjectSiteStateChangeEvent` is published

#### Scenario: A duplicate command publishes nothing further

- **GIVEN** releasing `rel-1` under `Idempotency-Key` `k-2` succeeded
- **WHEN** the same command is re-sent with `k-2`
- **THEN** the original result is returned and no further event is published

#### Scenario: A registered listener receives the site event

- **GIVEN** a listener is registered on the platform event hub for `ProjectSiteStateChangeEvent`
- **WHEN** `site-a` is released
- **THEN** the listener receives one event with subject `site-a` and state `released`

### Requirement: Site services and milestones carry the four dates

Every project site, its services and its milestones SHALL expose the four dates — `requestedDate`, `committedDate` (FOC), `forecastDate` and `actualDate` — with the effective SLA basis date and its source (`committed` or `leadTimeFallback`). Requested and committed MUST come from the order and refresh when its date-change event is consumed, forecast MUST be computed or overridden, and actual MUST be recorded at completion.

#### Scenario: An accepted order populates the four dates on the site service and milestone

- **GIVEN** order `po-1` for customer `c-1` with site `site-a`, accepted on 2027-01-15, `requestedCompletionDate` 2027-03-31, no `expectedCompletionDate`, and the platform default lead time of 14 days
- **WHEN** the order's state-change event is consumed
- **THEN** the site service for `po-1` at `site-a` and the milestone of `po-1` report `requestedDate` 2027-03-31, `committedDate` null, `forecastDate` 2027-01-29, `actualDate` null, and SLA basis date 2027-01-29 with source `leadTimeFallback`

#### Scenario: A committed date on the order updates the site service and milestone

- **GIVEN** order `po-1` and its site service with `committedDate` null and fallback basis 2027-01-29
- **WHEN** order operations sets `expectedCompletionDate` 2027-02-20 on `po-1` and the resulting `ProductOrderAttributeValueChangeEvent` is consumed
- **THEN** the site service and the milestone report `committedDate` 2027-02-20 and SLA basis date 2027-02-20 with source `committed`

#### Scenario: Completion records the actual date

- **GIVEN** the site service of `po-1` at `site-a` is in progress with no actual date
- **WHEN** its underlying work completes at 2027-02-10T00:00:00Z and the milestone is achieved
- **THEN** the site service and the milestone report `actualDate` 2027-02-10T00:00:00Z and derived status `complete`

#### Scenario: Direct entry of requested, committed or actual dates is refused

- **WHEN** a caller submits an update setting `requestedDate`, `committedDate` or `actualDate` on a site service or milestone
- **THEN** the request is refused with a TMF-shaped error, the dates are unchanged and no event is published

### Requirement: Lead time is the SLA fallback and the site lead time respects dependencies

Until a committed date is set, a site service's SLA basis SHALL be the order acceptance date plus its product's lead time; a site's is the acceptance date plus the site lead time, and a milestone's the acceptance date plus the longest path across the order's products. Every product's lead time is the configurable platform default lead time (shipped at 14 days); site lead time MUST be the longest path sum over its products' lead times along `reliesOn`/`dependsOn` dependencies.

#### Scenario: Independent products use the platform default lead time

- **GIVEN** the platform default lead time is 14 days, and order `po-1` accepted on 2027-01-15 for site `site-a` carries independent products A and B with no committed date
- **WHEN** the site's dates are computed
- **THEN** the site lead time is 14 days and the site's SLA basis date is 2027-01-29 with source `leadTimeFallback`

#### Scenario: A dependent product extends the site lead time

- **GIVEN** the same order where product B declares an order item relationship `reliesOn` to product A
- **WHEN** the site's dates are computed
- **THEN** the site lead time is 28 days and the site's SLA basis date is 2027-02-12 with source `leadTimeFallback`

#### Scenario: A committed date replaces the fallback basis for the site

- **GIVEN** site `site-a` has a lead-time fallback SLA basis date of 2027-02-12
- **WHEN** order operations sets `expectedCompletionDate` 2027-02-20 on the order
- **THEN** the site's SLA basis date is 2027-02-20 with source `committed`

#### Scenario: A lead-time configuration change applies without deployment to new orders

- **GIVEN** order `po-1` accepted on 2027-01-15 with the 14-day default lead time
- **WHEN** the platform default lead time is changed to 21 days
- **THEN** the site of `po-1` keeps the 2027-01-29 fallback date and a site of an order accepted on 2027-01-20 computes an SLA basis date of 2027-02-10, with no deployment

### Requirement: Sites, services and milestones carry a derived status

Each site service and milestone SHALL carry a derived status in this precedence: `complete` when fulfilled; `cancelled` when its order is cancelled; `rejected` when its order is rejected or failed; `jeopardyHeld` when its order is held; `overdue` when its SLA basis date has passed and is incomplete; `atRisk` when its forecast is later than its SLA basis date, or within the configured at-risk window (default 0, disabled) before it; otherwise `onTrack`. Statuses MUST be derived, never entered.

#### Scenario: A forecast past the committed date shows At-Risk

- **GIVEN** milestone `ms-1` of `proj-1` with SLA basis date 2027-02-20 and effective forecast 2027-02-25
- **WHEN** the milestone is read
- **THEN** it reports derived status `atRisk`

#### Scenario: A forecast on or before the basis is not At-Risk at the 0-day default

- **GIVEN** the at-risk window is at its 0-day default, and milestone `ms-2` has SLA basis date 2027-02-20 and effective forecast 2027-02-18
- **WHEN** the milestone is read
- **THEN** it reports derived status `onTrack`

#### Scenario: A configured at-risk window marks a forecast within it At-Risk

- **GIVEN** the at-risk window is configured to 10 days, and milestone `ms-2` has SLA basis date 2027-02-20 and effective forecast 2027-02-18
- **WHEN** the milestone is read
- **THEN** it reports derived status `atRisk`

#### Scenario: Setting the at-risk window to 0 restores the strict rule

- **GIVEN** the at-risk window is 10 days, milestone `ms-2` (basis 2027-02-20, forecast 2027-02-18) is `atRisk` and milestone `ms-1` (basis 2027-02-20, forecast 2027-02-25) is `atRisk`
- **WHEN** operations sets the at-risk window to 0 days and both milestones are read again
- **THEN** `ms-2` reports `onTrack` and `ms-1` still reports `atRisk`

#### Scenario: Past the SLA basis an incomplete milestone is Overdue, not At-Risk

- **GIVEN** milestone `ms-4` is incomplete with SLA basis date 2027-02-20 and effective forecast 2027-02-25
- **WHEN** the date is 2027-02-21
- **THEN** `ms-4` reports derived status `overdue` and its site service also reports `overdue`

#### Scenario: Completing clears Overdue

- **GIVEN** milestone `ms-4` is Overdue
- **WHEN** all its underlying work completes at 2027-02-22T00:00:00Z
- **THEN** `ms-4` reports derived status `complete` with `actualDate` 2027-02-22T00:00:00Z

#### Scenario: A held order shows Jeopardy (held)

- **GIVEN** order `po-1` of `proj-1` is on hold and its work is incomplete
- **WHEN** its site service and milestone are read
- **THEN** they report derived status `jeopardyHeld`

#### Scenario: A rejected or failed order shows Rejected

- **GIVEN** order `po-2` of `proj-1` is in state `rejected` or `failed`
- **WHEN** its site service and milestone are read
- **THEN** they report derived status `rejected`

#### Scenario: A cancelled order shows Cancelled and never derives Overdue or At-Risk

- **GIVEN** order `po-1` of `proj-1` was cancelled before fulfillment with site `site-a`, an incomplete site service and a milestone, SLA basis date 2027-02-20 and forecast 2027-02-25
- **WHEN** the date is 2027-03-01 and the site service and milestone are read
- **THEN** both report derived status `cancelled`, not `overdue` or `atRisk`, and no `SiteStateChangeEvent` or `MilestoneStateChangeEvent` has been published for the order since its cancellation

#### Scenario: Milestones can be filtered by derived status

- **GIVEN** `proj-1` has milestone `ms-1` at `atRisk` and milestone `ms-3` at `onTrack`
- **WHEN** a caller lists the milestones of `proj-1` filtered by derived status `atRisk`
- **THEN** the response returns only `ms-1` with `X-Total-Count` 1 and `X-Result-Count` 1

### Requirement: Forecasts are dependency-driven and recompute on slippage from events

A site service's effective forecast SHALL be its product's forecast — the later of the order acceptance date and the effective completion of each product it depends on (actual date when complete, else forecast), plus its resolved lead time — and a site's or milestone's forecast the latest effective completion of its services. Slippage MUST recompute downstream and dependent forecasts from events, with no manual curation; unchanged inputs change nothing.

#### Scenario: A dependent product forecasts after its prerequisite

- **GIVEN** order `po-1` accepted on 2027-01-15 for `site-a` with products A and B (platform default lead time 14 days) where B declares `reliesOn` to A
- **WHEN** the site forecast is computed
- **THEN** the site service of A forecasts 2027-01-29, the site service of B forecasts 2027-02-12, and the site and its milestone forecast 2027-02-12

#### Scenario: A late completion recomputes downstream forecasts

- **GIVEN** the same site with both services forecasting as above
- **WHEN** product A's underlying work completes at 2027-02-20T00:00:00Z and the completion event is consumed
- **THEN** the site service of A reports `actualDate` 2027-02-20T00:00:00Z, the site service of B forecasts 2027-03-06, and the site and milestone forecasts become 2027-03-06

#### Scenario: An unrelated product's forecast is unchanged by another's slippage

- **GIVEN** the same site also has independent product C
- **WHEN** product A completes at 2027-02-20T00:00:00Z
- **THEN** product C's forecast remains 2027-01-29

#### Scenario: An early completion recomputes downstream forecasts earlier

- **GIVEN** the same site with services forecasting 2027-01-29 and 2027-02-12
- **WHEN** product A's underlying work completes at 2027-01-20T00:00:00Z
- **THEN** product B's forecast recomputes to 2027-02-03 and the site and milestone forecasts become 2027-02-03

#### Scenario: Redelivered events do not change or duplicate forecasts

- **GIVEN** product A's completion events have been consumed and forecasts recomputed
- **WHEN** the same events are delivered again
- **THEN** the site, service and milestone forecasts are unchanged and no duplicate event is published

### Requirement: A project manager may override a forecast date with a reason

An assigned project manager MAY override the effective forecast date of a site service or milestone with a mandatory reason. The override MUST record actor, time and reason, take precedence over recomputation until changed or cleared, and drive the derived status; clearing MUST restore the computed forecast. Override commands MUST require `Idempotency-Key` and fail closed for unauthorized callers.

#### Scenario: A PM overrides the forecast with a reason and the status updates

- **GIVEN** project manager `pm-1` assigned to the customer of `proj-1`, and milestone `ms-1` with SLA basis 2027-02-20 and computed forecast 2027-02-25 (At-Risk)
- **WHEN** `pm-1` submits a forecast override for `ms-1` with date 2027-02-05 and reason `vendor confirmed earlier delivery`
- **THEN** the response is 200, `ms-1` reports effective forecast 2027-02-05 and derived status `onTrack`, an audit entry records `pm-1`, the date change and the reason, and exactly one `MilestoneStateChangeEvent` is published

#### Scenario: The override survives a recomputation from upstream

- **GIVEN** `ms-1` has an active override of 2027-02-05
- **WHEN** an upstream completion causes its computed forecast to recompute to 2027-03-06
- **THEN** `ms-1`'s effective forecast remains 2027-02-05 and its derived status is unchanged

#### Scenario: Clearing the override restores the computed forecast

- **GIVEN** `ms-1` has an active override of 2027-02-05 and a computed forecast of 2027-03-06
- **WHEN** `pm-1` clears the override
- **THEN** `ms-1` reports effective forecast 2027-03-06, its derived status is recalculated against that forecast, and the clear is audited

#### Scenario: An override without a reason is rejected

- **WHEN** `pm-1` submits an override for `ms-1` with no reason
- **THEN** the response is 400 with a TMF `Error` body and no override is stored

#### Scenario: A duplicate override submission is idempotent

- **GIVEN** an override of `ms-1` was accepted under `Idempotency-Key` `k-1`
- **WHEN** the same request is submitted again with `k-1`
- **THEN** the original result is returned, exactly one override exists and exactly one `MilestoneStateChangeEvent` was published

#### Scenario: An unassigned project manager is refused

- **GIVEN** project manager `pm-9` is not assigned to the customer of `proj-1`
- **WHEN** `pm-9` submits an override for `ms-1`
- **THEN** the response is 403 with a TMF `Error` body and no override is stored

#### Scenario: An unauthenticated override is refused

- **WHEN** an override request arrives without a valid access token
- **THEN** the response is 401 with a TMF `Error` body and no override is stored

### Requirement: Site and milestone date and status changes are announced as events

Site date or derived-status changes SHALL publish exactly one `SiteStateChangeEvent`, and milestone date or derived-status changes exactly one `MilestoneStateChangeEvent`. Each MUST use type `galaxy.project-management.<EventType>`, the affected resource id as subject, a populated `correlationid`, and be committed in the same transaction as the change; rejected operations and unchanged recomputations MUST publish nothing.

#### Scenario: A site date change publishes a site state-change event

- **GIVEN** site `site-a` of `proj-1` has a site service forecasting 2027-02-25
- **WHEN** an upstream completion event is consumed and the site's forecast changes to 2027-03-06
- **THEN** exactly one `SiteStateChangeEvent` is published with type `galaxy.project-management.SiteStateChangeEvent`, subject the id of `site-a`, the new forecast and a populated `correlationid`

#### Scenario: A milestone date change publishes a milestone state-change event

- **GIVEN** milestone `ms-1` of `proj-1` has effective forecast 2027-02-25
- **WHEN** its effective forecast changes to 2027-03-06
- **THEN** exactly one `MilestoneStateChangeEvent` is published with subject `ms-1`, the new forecast and a populated `correlationid`

#### Scenario: A derived-status change is announced

- **GIVEN** milestone `ms-1` is `onTrack`
- **WHEN** `ms-1` becomes `atRisk`
- **THEN** exactly one `MilestoneStateChangeEvent` is published with subject `ms-1` reporting the new derived status

#### Scenario: A rejected operation publishes nothing

- **WHEN** an override on `ms-1` is rejected with 400
- **THEN** no `SiteStateChangeEvent` and no `MilestoneStateChangeEvent` is published

#### Scenario: A redelivered event does not duplicate announcements

- **GIVEN** the order's date-change event has been consumed and its site and milestone events published
- **WHEN** the same event is delivered again
- **THEN** no further `SiteStateChangeEvent` or `MilestoneStateChangeEvent` is published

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
