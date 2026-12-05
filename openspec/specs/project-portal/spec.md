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
