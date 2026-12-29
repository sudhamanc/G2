# Spec Delta

## MODIFIED Requirements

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

## ADDED Requirements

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
