# Proposal

## Why

Customer project managers need one place to see what is happening across a customer's enterprise rollout — which sites are being worked, which milestones are at risk, what risks and tasks are open — but today order and plan status only exists inside ordering and orchestration. This change delivers the project-management core: customer projects, sites, milestones, RAID and tasks, fed automatically by order events, so the Project Portal track (roadmap #20–23) has real APIs and live events to build on.

## What Changes

- Deliver the `project-management` component core: a custom `customerProject` resource (TMF630-style REST) that groups a customer's orders, sites, milestones, RAID items and tasks.
- Event-fed project creation: an accepted product order (TMF622) creates or joins the customer's project, registers the order's sites from the order's `place[]`, and derives a milestone from the order's requested completion date — no manual curation.
- Per-site roll-up: each site shows its services and their fulfillment status rolled up from order item states, updated live from `ProductOrderStateChangeEvent` (including cancellations).
- Milestones with due dates that roll up jeopardy: a milestone goes into jeopardy when any underlying order item is in jeopardy or projected to miss the date, and clears when the items recover or complete.
- RAID (risks, assumptions, issues, dependencies) and project tasks: create, update, close and list against a project or site, each with owner, due date and status, with timestamped transitions.
- Customer scoping: a project manager only ever sees their assigned customers' projects, enforced through the platform policy service (delivered in identity-access and party-account).
- Events: `CustomerProjectCreateEvent`, `CustomerProjectStateChangeEvent`, `MilestoneStateChangeEvent`, `RaItemStateChangeEvent` and `ProjectTaskStateChangeEvent` in the platform CloudEvents convention, so the Portal updates live without polling.
- Refine the planned-baseline `project-management` spec to the concrete behavior above; appointments (TMF646) and exportable status reports move out of this change's requirement set (see Out of scope).

## Capabilities

### New Capabilities

(none — `project-management` already exists as a planned baseline)

### Modified Capabilities

- `project-management`: refine the planned baseline to delivered core behavior — event-driven project/site/milestone creation from orders, TMF630-conformant `customerProject` API with idempotent commands, milestone jeopardy roll-up, RAID and task management, assigned-customer scoping, and named lifecycle events. The "RAID, tasks and appointments" requirement is narrowed to RAID and tasks; appointments are re-added by roadmap #7 (`add-project-reporting-and-appointments`). The status-report requirement stays as planned baseline until #7.

## Impact

- **TMF APIs:** TMF622 (consume `ProductOrderStateChangeEvent`, `CancelProductOrderStateChangeEvent`; read order context), TMF629/632/673/674 references via party-account (customer, site), TMF630 REST conventions for the custom `customerProject` resource, TMF688 hub/listener for events, TMF672/identity-access policy decisions for scoping. TMF701 (process-flow view) and TMF697 (work order) shapes are referenced for tasks; TMF646 appointments are deferred to #7.
- **Contracts:** new OpenAPI 3.1 `contracts/openapi/project-management/` (customerProject, milestone, raItem, projectTask resources) and AsyncAPI 3.0 `contracts/asyncapi/project-management.yaml` (the five event types).
- **Events:** consumes `galaxy.product-ordering.ProductOrderStateChangeEvent` and order jeopardy signals; publishes `galaxy.project-management.*` events via the transactional outbox.
- **Data:** new project-management domain tables (projects, sites, milestones, RAID items, tasks, event projections) in Aurora DSQL; consumer idempotency on event id.
- **UIs:** none in this change (Portal screens are #20–23); Studio ops may list projects read-only later.
- **Agents/MCP tools:** none yet; the project-status agent (#13) wraps these APIs later.
- **Simulators:** none new; party-account simulators already stand in for customer/site sources.

## Out of scope

- Appointments (TMF646) — roadmap #7.
- Exportable status reports and jeopardy roll-up reporting — roadmap #7.
- Project Portal screens (portfolio, Gantt, site matrix, tasks UI) — roadmap #20–23.
- Project-status agent and its MCP tools — roadmap #13.
- Owning customer, party or site data — those stay in their sources of truth (simulated); this component references them only.

## Assumptions

- A customer's projects are keyed by customer plus an order-derived program/bundle grouping; the first delivered grouping is one project per customer per active order program, and PMs can create additional projects manually. (Design may refine the grouping key.)
- Order jeopardy signals are available to project-management through the order status projection/events delivered by orchestration; if the jeopardy flag is only in the projection, project-management consumes it from there.
- Sites are identified by the site references carried on orders (TMF673/674-style references resolved via party-account); two orders naming the same site join the same project site.
- The platform policy service (identity-access) already answers "is this PM assigned to this customer" — this component enforces it, not re-implements it.

## Demo story

A viewer accepts a CPQ order for a multi-site enterprise customer and watches a customer project appear on its own: sites registered from the order, a milestone derived from the requested completion date. When the orchestration jeopardy timer flags an order item, the milestone flips to jeopardy in the project view without any manual action; when the item recovers, it clears. A PM raises a risk against a site, assigns a task, and a second PM who is not assigned to that customer gets a clean forbidden response — the scoping story in one click.
