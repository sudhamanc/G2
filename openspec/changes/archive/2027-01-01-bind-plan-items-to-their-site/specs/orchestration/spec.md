# Spec Delta — orchestration

## ADDED Requirements

### Requirement: Every plan item records the site its work is for

Each plan item SHALL record the site its work is for: the site of its per-site
fan-out branch when the item is a member of one, otherwise the single site
named by its service order item. An item whose service order item names several
sites, or none, SHALL be stored without a site. A recorded site MUST be a site
the order names; no site MAY be inferred or invented.

#### Scenario: A plan built for single-site service order items records each item's site

- **GIVEN** product order `po-1` naming sites `site-a`, `site-b` and `site-c`,
  decomposed per site into three service order items that each name one site,
  and a published fulfillment pattern with steps `pilot-check`,
  `cosmos-activate`, `oso-activate` and `service-live` where `cosmos-activate`
  and `oso-activate` depend on `pilot-check`, `service-live` depends on
  `oso-activate`, and no step belongs to a per-site fan-out group
- **WHEN** plan building runs for `po-1`'s service order
- **THEN** the plan has 12 items — `pilot-check`, `cosmos-activate`,
  `oso-activate` and `service-live` for each of the three sites — and reading
  the plan reports `siteId` `site-a` on the four items of the `site-a` service
  order item, `site-b` on the four of `site-b` and `site-c` on the four of
  `site-c`

#### Scenario: The asynchronous build and the synchronous trigger record the same sites

- **GIVEN** service order `so-1` whose items name one site each, and its
  creation event published on the platform event hub
- **WHEN** the creation event is consumed and plan building runs
- **THEN** the plan's items record their service order items' sites, and when
  the synchronous plan-building trigger is submitted for `so-1` afterwards the
  original plan is returned with the same recorded sites and no second plan is
  created

#### Scenario: A fan-out branch site takes precedence over the service order item's sites

- **GIVEN** a service order item naming `site-a`, `site-b` and `site-c`, and a
  published pattern with a per-site fan-out step repeating a call step
  `activate` and a join step `provisioned`
- **WHEN** plan building runs for the service order
- **THEN** the `activate@site-a`, `activate@site-b` and `activate@site-c` items
  record `site-a`, `site-b` and `site-c` respectively, and the `provisioned`
  join item records no site because it belongs to no branch and its service
  order item names several sites

#### Scenario: An item whose service order item names several sites has no site

- **GIVEN** a service order item naming `site-a`, `site-b` and `site-c` and a
  published pattern with no per-site fan-out step
- **WHEN** plan building runs
- **THEN** every plan item of that service order item records no site, the
  plan is built with its items otherwise unchanged, and no site is chosen from
  the three

#### Scenario: An item whose service order item names no site has no site

- **GIVEN** a service order item naming no site and a published pattern with no
  per-site fan-out step
- **WHEN** plan building runs
- **THEN** the plan is built, every item of that service order item records no
  site, and no value is invented

### Requirement: An amendment-added item records its site by the same rule

An item added by an accepted amendment SHALL record its site by the same rule
as plan building — its fan-out branch site when it has one, otherwise the
single site of its service order item. An item that already exists MUST keep
the site recorded at its creation; an amendment MUST NOT set, clear or back-fill
it.

#### Scenario: An amendment adds items that record their site

- **GIVEN** a running plan for service order `so-1` whose items each record
  their service order item's single site (`site-a`, `site-b` or `site-c`), and
  a revision that adds a service order item `soi-9` naming `site-d` whose
  pattern has no per-site fan-out step
- **WHEN** the amendment is processed
- **THEN** the items added for `soi-9` record `site-d`, the items of the
  existing service order items keep their recorded sites, and the plan
  generation is incremented

#### Scenario: An amendment-added item for several sites stays without a site

- **GIVEN** a running plan and a revision that adds a service order item naming
  `site-d` and `site-e` whose pattern has no per-site fan-out step
- **WHEN** the amendment is processed
- **THEN** the added items record no site

#### Scenario: An amendment does not rewrite the recorded site of an existing item

- **GIVEN** running plan item `pi-1` before its point of no return, recorded
  without a site because its service order item named three sites, and a
  revision changing `pi-1`'s characteristics
- **WHEN** the amendment is processed and `pi-1` is amended in place
- **THEN** `pi-1` still records no site — the amendment updates its build
  inputs and neither sets nor clears its recorded site

#### Scenario: A duplicate revision notification leaves the added items' sites unchanged

- **GIVEN** the revision that added `soi-9`'s items has been applied
- **WHEN** the same revision notification is delivered again and the
  synchronous amendment command is submitted for the same revision
- **THEN** the plan is not diffed twice, the added items keep `site-d`, and no
  further item is added

### Requirement: Reads, events, manual tasks and outbound work requests carry the recorded site

Reading a plan item, the plan-item events that declare `siteId`
(`PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`,
`PlanItemAtRiskRaisedEvent`, `PlanItemAtRiskClearedEvent`), the manual task
created for a manual-adapter item, and the request handed to the integration
hub for a call step SHALL all carry the item's recorded site as `siteId`. An
item with no recorded site SHALL carry no `siteId` and SHALL NOT be given one.

#### Scenario: Reading a plan item reports its recorded site

- **GIVEN** plan item `pi-a1` of order `po-1` recording `site-a`
- **WHEN** a caller authorized for orchestration reads `pi-a1`
- **THEN** the response has status 200 and reports `siteId` `site-a`

#### Scenario: Plan items are filterable by site

- **GIVEN** the 12-item plan of the three-site order `po-1` whose items record
  `site-a`, `site-b` and `site-c`
- **WHEN** an authorized caller requests the plan's items filtered by `siteId`
  `site-a`
- **THEN** the response has status 200 with `X-Total-Count` 4 and
  `X-Result-Count` 4, and returns exactly the `pilot-check`, `cosmos-activate`,
  `oso-activate` and `service-live` items of `site-a`, each reporting `siteId`
  `site-a`

#### Scenario: An item without a recorded site reports no site

- **GIVEN** plan item `pi-9` stored without a site
- **WHEN** an authorized caller reads `pi-9`
- **THEN** the response has status 200 and carries no `siteId` attribute

#### Scenario: Plan-item events carry the item's site

- **GIVEN** plan item `pi-a1` of order `po-1` recording `site-a`
- **WHEN** `pi-a1` starts running, its forecast date changes and it enters and
  then leaves At-Risk
- **THEN** the `PlanItemStateChangeEvent`, the `PlanItemDateChangeEvent`, the
  `PlanItemAtRiskRaisedEvent` and the `PlanItemAtRiskClearedEvent` published for
  `pi-a1` each carry `siteId` `site-a` with subject `pi-a1` and the extensions
  `orderid` `po-1` and `correlationid` populated

#### Scenario: An item without a recorded site publishes events without a site

- **GIVEN** plan item `pi-9` of order `po-1` stored without a site
- **WHEN** `pi-9` completes
- **THEN** exactly one `PlanItemStateChangeEvent` is published with subject
  `pi-9`, state `completed` and no `siteId` attribute, with the extensions
  `orderid` `po-1` and `correlationid` populated

#### Scenario: A manual task carries its item's site

- **GIVEN** plan item `pi-7` of order `po-1001` recording `site-a`, whose call
  step invokes a capability with no matching routing rule
- **WHEN** `pi-7` runs and becomes a manual task
- **THEN** manual task `mt-7` exists in state `open` and reports `siteId`
  `site-a` with the plan-item, order and service order item references

#### Scenario: The work request sent to an external system carries the site

- **GIVEN** plan item `pi-a2` of order `po-1` recording `site-a`, whose call
  step targets the registered system operation `cosmos` `activateWork`, whose
  work request carries the item's site as `siteRef` and requires it
- **WHEN** `pi-a2` runs
- **THEN** the work request `cosmos` receives carries `siteRef` `site-a`, and
  the system accepts the work with status 201 returning a work reference whose
  `siteRef` is `site-a`

#### Scenario: An item with no site sends no site and the system refuses the work

- **GIVEN** plan item `pi-9` of order `po-1` stored without a site, whose call
  step targets the registered system operation `cosmos` `activateWork`, whose
  work request requires a non-empty `siteRef`
- **WHEN** `pi-9` runs
- **THEN** the work request `cosmos` receives carries no site, the system
  refuses it with status 400, and `pi-9` does not complete: the failure is
  recorded and `pi-9` becomes fallout

#### Scenario: A caller without orchestration read authorization learns no site

- **GIVEN** an authenticated caller holding only the customer-project-manager
  role and plan item `pi-a1` recording `site-a`
- **WHEN** the caller reads `pi-a1` and requests the plan's items filtered by
  `siteId` `site-a`
- **THEN** each response has status 403 with a TMF-shaped error body and
  returns no `siteId`, item or plan data

### Requirement: Stored plans are not rewritten and the dry-run preview does not change

Plans and plan items already stored MUST NOT be rewritten or back-filled: an
item stored without a site keeps no site through reads, duplicate build
triggers and amendments. A fulfillment-pattern dry run MUST NOT change: items
outside a per-site fan-out group preview `siteId` null even when the sample
names a site.

#### Scenario: A plan stored without sites keeps its items as they are

- **GIVEN** a plan for service order `so-1` whose items were stored without a
  site, including the items of a service order item that names `site-a`
- **WHEN** an authorized caller reads the plan and its items
- **THEN** every item still reports no site, the plan's item count is unchanged,
  and nothing is written

#### Scenario: A duplicate build does not fill in a missing site

- **GIVEN** the plan above exists for `so-1`
- **WHEN** the service-order creation event is delivered again and the
  synchronous plan-building trigger is re-submitted
- **THEN** the original plan is returned with the same items still without a
  site, no second plan is created, and no event is published

#### Scenario: The dry-run preview of a pattern with no fan-out step is unchanged

- **GIVEN** a pattern in state `test` with steps `pilot-check`,
  `cosmos-activate`, `oso-activate` and `service-live` and no per-site fan-out
  step, and a dry-run sample naming only `site-a`
- **WHEN** a service designer dry-runs the pattern
- **THEN** the response has status 200 with one preview item per step and every
  preview item reports `siteId` null

#### Scenario: The dry-run preview still expands a fan-out per site

- **GIVEN** a pattern in state `test` with a per-site fan-out step repeating a
  call step, and a dry-run sample naming `site-A`, `site-B` and `site-C`
- **WHEN** a service designer dry-runs the pattern
- **THEN** the preview contains one item of the repeated step per site, each
  reporting its own site

### Requirement: A plan read reports the attributes the plan carries and omits the optional processFlowSpecification

A plan read SHALL report the attributes the plan carries — its identity, state,
service order, product order, generation, jeopardy and its embedded items — and
SHALL omit the contract-optional `processFlowSpecification`. Consumers MUST
treat its absence as normal and MUST NOT require it.

#### Scenario: Reading a plan reports no processFlowSpecification

- **GIVEN** a plan built for service order `so-1`
- **WHEN** an authorized caller reads the plan by id
- **THEN** the response has status 200 with `id`, `href`, `@type`, `state`,
  `serviceOrderId`, `productOrderId`, `generation`, `jeopardy` and the embedded
  items, and carries no `processFlowSpecification` attribute

#### Scenario: Selecting the optional attribute returns no value

- **GIVEN** a plan built for service order `so-1`
- **WHEN** an authorized caller reads the plan selecting only the attribute
  `processFlowSpecification`
- **THEN** the response has status 200 with the plan's identity attributes and
  still no `processFlowSpecification` value

#### Scenario: A caller without orchestration read authorization is refused

- **GIVEN** an authenticated caller holding only the customer-project-manager
  role
- **WHEN** the caller reads the plan by id
- **THEN** the response has status 403 with a TMF-shaped error body and no plan
  data is returned

#### Scenario: The walking-skeleton demo's plan check needs no processFlowSpecification

- **GIVEN** the walking-skeleton demo's plan check against a three-site order
  whose plan reports state `active` and 12 items carrying `site-a`, `site-b`
  and `site-c`
- **WHEN** the check runs
- **THEN** it passes asserting the plan's state, its 12 items with their sites,
  their pattern version and their states, and it asserts nothing about
  `processFlowSpecification`
