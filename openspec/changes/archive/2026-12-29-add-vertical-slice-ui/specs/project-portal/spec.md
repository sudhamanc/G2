# Spec Delta

## ADDED Requirements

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
