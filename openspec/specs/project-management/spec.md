# project-management Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of the project-management component: customer projects grouping orders across sites, with milestones, RAID (risks, assumptions, issues, dependencies), tasks, appointments and exportable status reports (TMF701, TMF697, TMF646 plus the custom `customerProject` resource). It aggregates order, jeopardy and inventory signals into the customer-project-manager's view of the world, and enforces that a project manager only ever sees their assigned customers.

## Requirements

### Requirement: Customer projects aggregate orders per site

A customer project SHALL group orders and their order items by site, and the project view MUST show, per site, the services being delivered and their current fulfillment status rolled up from the orders.

#### Scenario: Project shows per-site status

- **GIVEN** customer project `proj-1` has orders covering sites `site-a` and `site-b`
- **WHEN** a project manager views project `proj-1`
- **THEN** the view lists both sites with their services and each service's rolled-up fulfillment status derived from the underlying order items

#### Scenario: A new order joins the project

- **GIVEN** a new order for an existing site of `proj-1` is accepted
- **WHEN** the project view is refreshed
- **THEN** the new order's items appear under their site with their current status, without manual curation

### Requirement: Milestones carry dates and roll up jeopardy

The component SHALL support milestones with due dates per project, and a milestone at risk SHALL be marked as in jeopardy when any of its underlying order items is in jeopardy or projected to miss the milestone date.

#### Scenario: Jeopardy propagates to the milestone

- **GIVEN** milestone `ms-2` of `proj-1` is due in 10 days and depends on order item `oi-9`
- **WHEN** `oi-9` is flagged in jeopardy by orchestration
- **THEN** milestone `ms-2` is shown as in jeopardy with the reason naming `oi-9`

### Requirement: RAID, tasks and appointments are manageable

Project managers and order operations SHALL be able to create, update, close and list risks, assumptions, issues, dependencies, tasks and appointments against a project or site, each with an owner, a due date where applicable and a status.

#### Scenario: Risk is raised and closed

- **WHEN** a risk is created on `proj-1` with owner `pm-1` and status `open`, then updated to status `closed`
- **THEN** the risk appears in the project's RAID list as open, then as closed, with both transitions recorded with timestamps

### Requirement: Status reports are generated from live data

The component SHALL generate a status report for a project on demand, covering project health, per-site progress, milestones, jeopardy and open RAID items, and the report SHALL be exportable in a downloadable document format.

#### Scenario: Report reflects current state

- **GIVEN** `proj-1` has one site complete, one in progress and one milestone in jeopardy
- **WHEN** a status report is generated for `proj-1`
- **THEN** the report shows the completed site as complete, the in-progress site with its current status, and the milestone flagged as in jeopardy, and a document download is offered

### Requirement: Project data is scoped to assigned customers

A project manager MUST only be able to read or modify projects, sites, milestones, RAID, tasks and reports for customers they are assigned to; access to any other customer's project SHALL be refused.

#### Scenario: Unassigned customer is refused

- **GIVEN** project manager `pm-1` is assigned to customer `c-1` only
- **WHEN** `pm-1` requests project `proj-9`, which belongs to customer `c-2`
- **THEN** the request is refused with a forbidden response in the platform error shape, and no project data is disclosed

### Requirement: Project state changes are announced as events

Creations, status changes and jeopardy transitions on projects, milestones and RAID items SHALL be announced as events in the platform event convention, so the project portal updates live without polling.

#### Scenario: Milestone jeopardy event reaches the portal

- **WHEN** milestone `ms-2` transitions to in jeopardy
- **THEN** an event naming the project-management component and a milestone state change is published with the milestone id as subject, and a connected project portal view updates without a page reload
