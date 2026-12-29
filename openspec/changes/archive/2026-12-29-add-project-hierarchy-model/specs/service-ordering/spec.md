# Spec Delta

## MODIFIED Requirements

### Requirement: Product orders are decomposed into service orders

On acceptance of a product order that is not an umbrella order or a revision of one, the component SHALL produce TMF641 ServiceOrders by evaluating, for each product order item, the single `active` decomposition rule version of the cited product specification version. Per-site targets MUST expand to one result per site; per-item targets MUST produce exactly one. Each service order item MUST record the source product order item id, the rule version used, its mapped characteristics and its site.

#### Scenario: Decomposition produces traceable service orders

- **GIVEN** an accepted product order with one item citing product specification `ps-1` version 2 whose active decomposition rule maps to one CFS and one RFS specification
- **WHEN** decomposition runs
- **THEN** a ServiceOrder exists whose items reference those service specifications, and each item records the source product order item id and the rule version used

#### Scenario: Multi-site order decomposes per site

- **GIVEN** an active rule for `ps-1` with CFS target `ss-cfs-1` declared per site and RFS target `ss-rfs-1` declared per item
- **WHEN** it is evaluated for a product order item with sites `site-A`, `site-B`, `site-C`
- **THEN** the resulting service order contains three `ss-cfs-1` items, one bound to each site, and one `ss-rfs-1` item, and no site's work is merged into another's

#### Scenario: Mapped characteristics are carried onto the service order items

- **GIVEN** a rule for `ps-1` whose mapping sends product characteristic `bandwidthMbps` to service characteristic `bandwidthMbps` of `ss-cfs-1`
- **WHEN** it is evaluated for an order item with `bandwidthMbps` 500
- **THEN** the resulting `ss-cfs-1` service order item carries characteristic `bandwidthMbps` with value 500

#### Scenario: Same order data decomposes identically

- **GIVEN** two product orders whose items cite the same product specification version with identical characteristics and sites, and one active rule version for that specification version
- **WHEN** both are decomposed
- **THEN** both produce the same ordered list of service order items referencing the same service specifications and the same rule version number

#### Scenario: A child order decomposes as delivered

- **GIVEN** child order `po-c` referencing umbrella order `po-u` has been accepted
- **WHEN** the acceptance event of `po-c` is consumed
- **THEN** service orders are created for `po-c` and a `ServiceOrderCreateEvent` is published for each

## ADDED Requirements

### Requirement: Umbrella orders and their revisions are excluded from decomposition

An umbrella order, and a revision of an umbrella order, MUST NOT be decomposed: on either the acceptance event or the synchronous trigger no service order is created, no decomposition run or failure report is recorded, no decomposition event is published, and because no service order exists no orchestration plan is built for it.

#### Scenario: An umbrella order produces no service orders

- **GIVEN** an accepted umbrella order `po-u` (agreement path, carrying no parent-order or project reference)
- **WHEN** its acceptance event is consumed
- **THEN** no service order is created for `po-u`, no decomposition failure report is retrievable for `po-u`, and no decomposition or failure event is published for `po-u`

#### Scenario: A revision of an umbrella order produces no service orders

- **GIVEN** accepted umbrella order `po-u` and a revision `po-u-rev` supplementing it
- **WHEN** the acceptance event of the revision is consumed
- **THEN** no service order is created or updated for `po-u-rev` or `po-u`, no decomposition failure report is retrievable for `po-u-rev`, and no decomposition or failure event is published for `po-u-rev`

#### Scenario: A synchronous decomposition trigger for an umbrella order is refused

- **WHEN** the synchronous decomposition command is submitted for umbrella order `po-u`
- **THEN** the response is 409 with a TMF-shaped error body naming the reason, no service order exists for `po-u`, and no decomposition run is recorded for `po-u`
