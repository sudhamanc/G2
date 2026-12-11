# project-management Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the project-management component: customer projects grouping orders across sites, with milestones, RAID (risks, assumptions, issues, dependencies), tasks, appointments and exportable status reports (TMF701, TMF697, TMF646 plus the custom `customerProject` resource). It aggregates order, jeopardy and inventory signals into the customer-project-manager's view of the world, and enforces that a project manager only ever sees their assigned customers.

## Requirements

### Requirement: Customer projects aggregate orders per site

A customer project SHALL group orders and their order items by site, and the project view MUST show, per site, the services being delivered and their current fulfillment status rolled up from the underlying order item states. The roll-up MUST update from order state change events without manual curation. Items of cancelled orders SHALL be shown as cancelled and MUST stop contributing to the active roll-up.

#### Scenario: Project shows per-site status

- **GIVEN** customer project `proj-1` has orders covering sites `site-a` and `site-b`
- **WHEN** a project manager views project `proj-1`
- **THEN** the view lists both sites with their services and each service's rolled-up fulfillment status derived from the underlying order items

#### Scenario: A new order joins the project

- **GIVEN** a new order for an existing site of `proj-1` is accepted
- **WHEN** the project view is refreshed
- **THEN** the new order's items appear under their site with their current status, without manual curation

#### Scenario: Cancellation is reflected in the roll-up

- **GIVEN** site `site-a` has an order item from order `po-2` in progress
- **WHEN** `po-2` is cancelled and the cancellation event is consumed
- **THEN** the site view shows `po-2`'s items as cancelled and the rolled-up site status no longer counts them as in progress

### Requirement: Milestones carry dates and roll up jeopardy

The component SHALL support milestones with due dates per project. A milestone SHALL be in jeopardy when any of its underlying order items is in jeopardy or projected to miss the milestone date, and jeopardy MUST clear when the underlying items recover or complete. When all underlying order items reach a final successful state, the milestone SHALL be marked achieved.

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

A project manager MUST only be able to read or modify projects, sites, milestones, RAID items, tasks, appointments and reports for customers they are assigned to; access to any other customer's project SHALL be refused with a forbidden response in the TMF `Error` shape, and no project data SHALL be disclosed. Enforcement MUST go through the platform policy service and MUST fail closed.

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

When a product order is accepted, the component SHALL ensure a customer project exists for the order's customer, register the order's sites from the order's place references, link the order to the project, and derive one milestone per order from the order's requested completion date. Feeding MUST NOT block or fail order acceptance and MUST be idempotent under event redelivery.

#### Scenario: Accepted order creates project with sites and milestone

- **GIVEN** customer `c-1` has no project
- **WHEN** the state-change event of accepted order `po-1` (customer `c-1`, places `site-a` and `site-b`, requested completion date `2027-03-31`) is consumed
- **THEN** a customer project exists for `c-1` with both sites registered, `po-1` linked to it, and one milestone with due date `2027-03-31`

#### Scenario: Second order joins the existing project and site

- **GIVEN** the project of `c-1` already has site `site-a`
- **WHEN** an accepted order for `c-1` naming `site-a` is consumed
- **THEN** no duplicate project or site is created, and the order is linked to the existing site `site-a`

#### Scenario: Redelivered event does not duplicate project data

- **GIVEN** the event of order `po-1` has already been processed
- **WHEN** the same event is delivered again
- **THEN** the project, its sites, order links and milestones are unchanged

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

Project managers and order operations SHALL be able to create, update, close and list risks, assumptions, issues, dependencies and tasks against a project or site, each with an owner, a due date where applicable and a status. Every status transition MUST be recorded with a timestamp, and commands MUST be idempotent under `Idempotency-Key`.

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
