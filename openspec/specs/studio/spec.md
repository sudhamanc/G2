# studio Specification

> Status: planned baseline — not yet delivered. Created ahead of the change that will implement it; refine on delivery.

## Purpose

Defines the observable behavior of Galaxy Studio, the internal user interface: the product and service catalog designers with a visual fulfillment-pattern designer (graph editing, dry-run, promotion), the integration registry and onboarding wizard, the order-operations cockpit (live plan graph, fallout queue, dead-letter redrive, audit), and the administration of users, roles, assignments and model profiles. Access is role-based: catalog managers, service designers, integration engineers, order operations and platform admins each see the areas their role grants.

## Requirements

### Requirement: Product and service catalog design with lifecycle

Authorized users SHALL be able to create and edit product specifications and their characteristics, service specifications, decomposition rules, and move product specifications through the lifecycle draft → test → active → retired; only an active version SHALL be usable for order validation, and every change SHALL be versioned.

#### Scenario: Publishing makes a version usable

- **GIVEN** product specification `ps-1` has a version in `test`
- **WHEN** an authorized user promotes it to `active`
- **THEN** orders referencing that version validate successfully, and the previously active version (if any) is no longer the default for new orders

#### Scenario: Editing an active version is refused

- **GIVEN** product specification `ps-1` has an `active` version
- **WHEN** a user attempts to edit that version's characteristics in place
- **THEN** the edit is refused with a message that active versions are immutable and a new draft version must be created

### Requirement: Visual fulfillment-pattern designer with dry-run and promotion

Service designers SHALL be able to design a fulfillment pattern as a graph of steps (call system, wait for event, per-site fan-out, manual task, approval, timer, compensation) with retry, timeout and point-of-no-return settings per step; the designer SHALL offer a dry-run that simulates an order through the pattern showing the resulting plan, and a promotion action that makes a pattern version usable.

#### Scenario: Dry-run shows the plan before promotion

- **GIVEN** service designer draws a pattern with two call-system steps and one wait-for-event step
- **WHEN** they run a dry-run with a sample order
- **THEN** the designer displays the generated plan graph with the three steps and their dependencies, and nothing is published until promotion is confirmed

#### Scenario: Unpromoted pattern cannot be used

- **GIVEN** a pattern version exists only in draft
- **WHEN** an order is decomposed against its service specification
- **THEN** the draft pattern is not used and the order reports that no usable pattern version exists

### Requirement: Integration registry and onboarding wizard

Integration engineers SHALL be able to register an external system (endpoint, auth type, secret reference, timeouts, retry policy, rate limit, health check), upload its OpenAPI description, have an agent propose field mappings, test a call against the registered system, and bind a mapping to a fulfillment-pattern step. Switching a registered system's endpoint from a simulator to a live URL SHALL take effect without a deployment.

#### Scenario: Simulator-to-live switch without deploy

- **GIVEN** system `oso` is registered pointing at its simulator endpoint
- **WHEN** an integration engineer changes its endpoint to the live URL and saves
- **THEN** subsequent calls for `oso` go to the live URL, with no deployment step, and a test call confirms connectivity

#### Scenario: Test call reports failures clearly

- **GIVEN** a registered system's endpoint is unreachable
- **WHEN** the engineer runs a test call
- **THEN** the wizard shows the failure (timeout, auth error or rejection) with the system's error detail, and the mapping is not marked verified

### Requirement: Order-operations cockpit

Order operations staff SHALL see a cockpit with: a live plan graph per order (plan items, dependencies, states, PONR markers), a fallout queue where they can retry, skip or compensate failed items, a dead-letter view with redrive, and an audit trail of order and plan changes.

#### Scenario: Fallout item is retried from the cockpit

- **GIVEN** plan item `pi-4` of order `po-1` is in fallout after a failed system call
- **WHEN** an operator selects retry in the fallout queue
- **THEN** the item re-runs, the plan graph updates its state live, and the action is recorded in the audit trail with operator and timestamp

### Requirement: Administration of users, roles, assignments and models

Platform admins SHALL be able to manage users and roles, assign project managers to customers, and view and manage model profiles (name, provider, model, secret reference, fallback) — with credential values never displayed after being stored.

#### Scenario: Assignment takes effect in the portal

- **WHEN** an admin assigns project manager `pm-2` to customer `c-3`
- **THEN** `pm-2`'s portal session shows `c-3`'s projects after next load, without any other change

### Requirement: Role-based access across Studio

Each Studio area SHALL be visible and usable only by the roles it is granted to; a user without a role for an area SHALL be refused, and the refusal SHALL be recorded.

#### Scenario: Catalog manager cannot open the integration registry

- **GIVEN** user `u-1` holds only the catalog-manager role
- **WHEN** `u-1` navigates to the integration registry
- **THEN** access is refused with an access-denied message, and no registry data is disclosed
