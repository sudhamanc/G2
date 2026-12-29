# Proposal

## Why

The order chain is built in the backend — a CPQ product order (TMF622) is accepted, decomposed into service orders (TMF641), planned and fulfilled through simulated Cosmos and OSO systems — but nobody can watch it: neither Galaxy Studio nor the Project Portal has an order or status screen, so the walking skeleton's "visible end to end" promise is unmet (roadmap `order-walking-skeleton` row 8b; OM-ORC-05). This change delivers the first minimal screens in both apps, fed by events, so one order can be shown walking the chain before any breadth work starts.

## What Changes

- Add a **minimal Galaxy Studio order-operations screen**: pick an order from the plan projection list or open it by order identifier and see its rolled-up status with a **live plan graph** (plan items, dependencies, states, point-of-no-return markers, jeopardy, plan generation), plus a **fallout queue** where an order-operations user can retry, skip or compensate a failed plan item after a confirmation.
- Add a **minimal Project Portal order-and-site status view**: for a project of an assigned customer, each site with its rolled-up fulfillment status and the services (order items) delivered at the site, and the project's milestones with due date, state and jeopardy reason — shown live. The milestone's jeopardy is display-only over the project-management milestone projection; see Assumptions for the delivered signal seam.
- **Fed by events, never by querying executions**: both screens render status only from the platform's event-fed status projections (orchestration plan, plan-item, order-status and fallout projections; project-management project, site and milestone projections) and update in place when state-change, fallout, jeopardy and milestone events are delivered — no manual page reload. Redelivered events do not duplicate or regress what is shown; without a live connection the views keep the last status, show a stale banner and re-read the projections at most every 30 seconds.
- Both screens show every status as a label with an icon in addition to colour, and provide loading, empty or not-found, error (retry with correlation id) and access-refused states. Studio's screen and fallout actions are available only to the order-operations role (or platform admin); the portal view stays scoped to the project manager's assigned customers.
- Everything the screens read already exists — TMF701 plan and job resources plus the Galaxy `falloutTask` and `orderStatus` extensions, project-management `customerProject`/`projectSite`/`milestone` resources, generated TypeScript clients and the platform's event types. No API, event, contract, data-model, simulator, agent or infrastructure change. The planned-baseline Studio cockpit and Project Portal requirements are left untouched; this change adds the thin slice in front of them.

## Capabilities

### New Capabilities

None — both behaviors extend existing capabilities.

### Modified Capabilities

- `studio`: ADDED requirements only — minimal order-operations screen (plan graph and order status from status projections; explicit failure and refusal states; live updates; fallout queue with confirmed retry, skip and compensate; role-gated access). The planned-baseline "Order-operations cockpit" requirement is untouched and remains the target for the full cockpit (roadmap #19).
- `project-portal`: ADDED requirements only — project order-and-site status view (sites, services and milestones from the project's scoped status projections; empty, failure and unassigned-customer states; live updates without a reload). The planned-baseline requirements ("Project timeline and site status", "Live updates without refresh", "Scoped login and access") are untouched and remain the target for the full portal (roadmap #20–23).

## Impact

- **Components touched:** `studio` (Galaxy Studio app) and `project-portal` (Project Portal app) — UI only. Read-only consumers of `orchestration` (TMF701 `processFlow` and `job`, Galaxy extensions `falloutTask`, `orderStatus` and `actOnFalloutTask`), `project-management` (custom `customerProject`, `projectSite`, `milestone`), `product-ordering` (TMF622 order states, through the project-management projection), `event-hub` (TMF688 events) and `identity-access` (Cognito roles and policy decisions, fail closed).
- **TMF APIs:** read-only use of **TMF701** (Process Flow — plan graph and plan items), **TMF622** order state as projected into the project sites, **TMF688** event delivery and **TMF672**-shaped roles for access. No TMF resource, field, operation or error code changes.
- **Contracts:** no changes. Consumed unchanged: `contracts/openapi/orchestration.yaml` (`listProcessFlow`, `retrieveProcessFlow`, `listJob`, `listFalloutTask`, `retrieveFalloutTask`, `actOnFalloutTask`, `listAuditRecord`, `retrieveOrderStatus`), `contracts/openapi/project-management.yaml` (`listCustomerProject`, `getCustomerProject`, `listProjectSite`, `getProjectSite`, `listMilestone`), `contracts/asyncapi/orchestration.yaml`, `contracts/asyncapi/project-management.yaml`, `contracts/asyncapi/product-ordering.yaml`, `contracts/openapi/identity-access.yaml`. Generated clients for orchestration and project-management already exist in `packages/api-clients`.
- **Events consumed (live):** `galaxy.orchestration.OrchestrationPlanCreateEvent`, `OrchestrationPlanStateChangeEvent`, `PlanItemStateChangeEvent`, `PlanItemFalloutEvent`, `PlanJeopardyRaisedEvent`, `PlanJeopardyClearedEvent`, `PlanMilestoneReachedEvent`; `galaxy.product-ordering.ProductOrderStateChangeEvent`, `CancelProductOrderStateChangeEvent`; `galaxy.project-management.CustomerProjectCreateEvent`, `CustomerProjectStateChangeEvent`, `MilestoneStateChangeEvent`. No events are produced.
- **Data tables:** none new or changed — the screens read existing status projections only.
- **UIs:** `apps/studio` — new order-operations screen with its own live-update wiring (the app has no live events today); `apps/project-portal` — new project status view or area on the existing live channel; `packages/ui-kit` — reuse `StatusBadge`, `ConfirmAction`, `DataTable`, `EmptyState`, `ErrorState` and `Skeleton`, adding only what the screens require.
- **Agents/MCP tools:** none (no copilot or chat panel in this slice).
- **Simulators:** none — the demo uses the delivered CPQ, Cosmos and OSO simulators unchanged.
- **Deployment/infrastructure:** no new AWS resources in this change. Live delivery reuses the platform's config-optional live-update mechanism already wired in the Portal; where no live endpoint is configured the views fall back to the 30-second projection refresh with the stale banner.

### Out of scope

- Studio: dead-letter viewer and redrive, audit-trail viewer, order amendment, cancellation or hold controls, order search and filtering beyond opening an order from the plan list or by identifier, catalog, pattern and integration designers, admin screens, the galaxy-copilot chat (roadmap #15–19).
- Project Portal: portfolio health view, Gantt/timeline, the full site-by-service matrix build-out and per-site live timeline, RAID, tasks and appointments, documents and notes, status report generation and export, project-status agent chat (roadmap #20–23).
- Notification bell/list screens; new status projections or read APIs; event fan-out, bridge backend or live-channel infrastructure; any change to contracts, simulators, agents or data models; the fallout cancel action.
- Wiring the orchestration jeopardy events to the project-management milestone projection (the producer/consumer reconciliation): the Portal displays what the project projection holds; the reconciliation is scheduled in `wire-walking-skeleton-demo` (roadmap row 9) or a dedicated backend change and is not part of this frontend-only change.

### Assumptions

- Both capability specs are planned baselines: the delta is strictly additive (ADDED requirements only) and the full cockpit and portal requirements stay with their owning roadmap changes.
- The status projections and their read APIs are already delivered and contract-published (orchestration TMF701 plus `falloutTask` and `orderStatus`; project-management `customerProject`, `projectSite` and `milestone`), and the generated TypeScript clients exist; no codegen or backend change is needed to read them.
- **Milestone-jeopardy signal seam (display-only in the Portal).** The Portal shows the milestone's jeopardy from the project-management milestone projection and reacts to its `MilestoneStateChangeEvent`; it does not consume orchestration events. Orchestration already publishes `PlanJeopardyRaisedEvent`/`PlanJeopardyClearedEvent` carrying a `planItem` body, but that event is not yet wired to the project-management projection (its consumer expects the pinned `{orderId, orderItemId, jeopardy, reason, at}` signal and subscribes only to product-ordering and integration-hub events). The milestone-jeopardy leg of the demo therefore seeds that forward-seam signal directly against the deployed consumer — the same pattern as `docs/demo/add-project-management-core.md` step 4 — which flips the milestone and emits the `MilestoneStateChangeEvent` the Portal shows live. Reconciling the orchestration producer with the project-management consumer is scheduled in `wire-walking-skeleton-demo` (roadmap row 9) or a dedicated backend change, not in this frontend-only change.
- Live updates follow the platform's config-optional live-update pattern already used by the Project Portal: an authenticated per-session subscription where an endpoint is configured, a live indicator while connected, and a stale banner whenever the connection is lost or was never configured (it shows from the first load when no live endpoint is configured). A projection refresh never faster than every 30 seconds is the guaranteed convergence path. Studio subscribes per open order and for the fallout queue, following the `galaxy-ui` channel conventions (`/orders/{orderId}`, `/ops/fallout`).
- "Within a few seconds" is the unvalidated target of OM-NFR-14 (proposed p95 ≤ 30 s for event propagation to the PM read model), measured from delivery of the event to the live channel; the guaranteed convergence bound for every screen is the 30-second projection refresh.
- The order-operations role is the delivered `orderOperations` role, with the platform `admin` role allowed; the Portal view is used by the customer project manager role and needs no orchestration-operation access (project managers are refused orchestration reads by policy).
- The minimal Portal view is reachable from the project detail page; route names and component layout are design decisions, not fixed by these requirements.
- If design or build finds a projection read missing for the screens (for example a combined status read), that gap is raised as a new change rather than widening this one.

### Demo story

A viewer watches one CPQ order walk the chain: in Galaxy Studio's order-operations screen its plan graph appears and plan items move pending → running → waiting → completed live, while one item's call falls out and the operator confirms a retry that puts it back to running. In the Project Portal the assigned project manager opens the customer's project and sees the sites, services and milestone move from pending to in progress to completed; the milestone's jeopardy appears and then clears from the seeded forward-seam signal (the same seeding the delivered project-management demo uses, pending the orchestration-to-project-management reconciliation scheduled in wire-walking-skeleton-demo) — all without a page reload and served only from event-fed projections.

## Traceability to the requirements baseline

| Baseline requirement | Covered by |
|---|---|
| OM-ORC-05 — status for UIs comes from event-fed projections, never from querying executions | Studio R1 and R3, Portal P1 and P3 ("projections only" scenarios) |
| OM-ORC-04 — jeopardy is visible; failed items become fallout with human actions (retry, skip, compensate) | Studio R1, R3 (jeopardy live), R4 (fallout queue) |
| OM-FAL-01 — automated retries, compensation, resume-after-fix | Studio R4 (retry, skip, compensate; confirmation; idempotency) |
| OM-ORD-03, OM-ORD-06 — TMF622 order state machine and state-change events | Portal P1 and P3 (order-derived service status; live state changes) |
| OM-PM-96, OM-PM-97 — projects aggregate orders per site; milestones carry dates and roll up jeopardy; state changes are events | Portal P1 and P3 (milestone jeopardy shown from the project projection; the demo leg uses the seeded forward-seam signal per Assumptions, reconciliation scheduled in wire-walking-skeleton-demo) |
| OM-PM-98, OM-SEC-02 — a PM sees only assigned customers; the policy engine fails closed | Portal P2 (unassigned project access refused); Studio R2 (refusals) |
| OM-EVT-01, OM-EVT-02 — idempotent consumers on event id; envelope and correlation survive | Studio R3 and Portal P3 (redelivered event leaves the display unchanged); error states show the correlation id |
| OM-NFR-14 (proposed) — event propagation to the PM read model | Studio R3 and Portal P3 ("within a few seconds"; 30-second fallback) |
| OM-NFR-61 and the galaxy-ui accessibility standard — status not by colour alone, keyboard operable | Studio R1 and R4, Portal P1 |
