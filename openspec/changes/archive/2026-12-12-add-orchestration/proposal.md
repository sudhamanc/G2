# Proposal

## Why

Service ordering is delivered and decomposes accepted product orders into TMF641 service orders — but nothing consumes them: no order can progress past decomposition today. Orchestration is the heart of Galaxy: it turns catalog data (decomposition output + published fulfillment patterns) into a running plan, executes each unit of work as a long-lived durable execution, and keeps orders that stay open for months or years trackable. Without it the walking skeleton stops at Act 2 and the UI, simulators and demo cannot proceed.

## What Changes

- Deliver the `orchestration` component (`services/orchestration`), refining the planned-baseline `orchestration` spec:
  - **Plan builder**: for each service order created upstream, build and persist an orchestration plan — the dependency graph of plan items produced by expanding each service item's published fulfillment pattern, including per-site fan-out; each item records its service order item, pattern version, dependencies, PONR position and due date. Triggered asynchronously from the service-order creation event on the platform event hub and synchronously over REST, sharing one idempotent handler.
  - **Plan coordinator**: a plain event-driven coordinator that starts newly eligible items when others complete or fail, rolls order state up from plan-item states (TMF622/TMF641 state machines) by reporting progress upstream, and processes revisions and cancellations. No execution lives at order level, so orders can stay open longer than 12 months.
  - **Plan-item durable executions**: one long-lived durable execution per plan item — invoke the target system through the integration hub, wait for a callback with polling fallback, honour the one-year durable-limit guardrail (persist state and restart as a fresh generation), and run saga compensations in reverse order on failure before PONR.
  - **Amendments and cancellations**: on a revision, diff against the running plan (unchanged items untouched, new items added, pre-PONR items amended or cancelled in place via control callbacks, post-PONR changes realized as follow-on items or rejected with a TMF-shaped report); on cancellation, stop the plan, cancelling pre-PONR items in place and reporting post-PONR items rather than silently dropping them.
  - **Jeopardy**: raise jeopardy on items and orders when step timers or a scheduled sweeper indicate the due date is at risk; clear it on recovery; visible in the status projection.
  - **Fallout**: items that exhaust their step retries become fallout tasks for order operations with retry, skip, compensate and cancel actions; retries are layered (durable step retries → event redelivery → fallout) and never applied twice at once.
  - **Status projections**: order, plan and item status served to UIs from event-fed projections only, idempotent under event redelivery — never by querying executions.
  - **TMF701 exposure**: plans as process-flow resources and plan items as job resources, with TMF630 retrieval conventions (paging, `X-Total-Count`/`X-Result-Count`, `fields=`, filtering).
  - **Authorization**: commands (plan-building trigger, amendment, cancellation, hold/unhold, fallout actions) require orchestration command authorization; reads (plans, items, projections, fallout tasks) require a **distinct** orchestration read authorization held by the internal operations roles and deliberately not by the customer-project-manager role — orchestration exposes no customer-scoped read surface. Customer-facing status for the Project Portal is served from project-management projections row-filtered by PM assignment (change `add-vertical-slice-ui`), not from raw orchestration reads. This closes threat-model finding TM-ORCH-01 (board m-1121), following the integration-hub F-01 precedent.
- Publish orchestration events on the platform event hub in the platform convention (plan create/state change, plan-item state change, fallout, jeopardy raised/cleared, milestone reached), written through the transactional outbox.
- No code change or redeployment is needed for a new product: new products need catalog data and patterns only.

## Capabilities

### New Capabilities

(none)

### Modified Capabilities

- `orchestration`: refine the planned-baseline requirements with concrete, testable behavior (sync/async triggers, idempotency, TMF701 exposure, order-state rollup, amendment diffing, cancellation flow, event names, command and read authorization) and add the requirements listed in the spec delta.

## Impact

- **Code**: new `services/orchestration` (plan builder, plan coordinator, plan-item durable executions, jeopardy sweeper, fallout actions, amendment/cancellation diffing, status projections); consumes `packages/py-common` (TMF base models, outbox, idempotency, error model) and `packages/fulfillment-dsl` (pattern expansion) as delivered.
- **Contracts**: new `contracts/openapi/orchestration` (TMF701 process-flow and job resources, TMF630 conventions, TMF `Error` schema) and `contracts/asyncapi` channels for the orchestration events.
- **Events published** (type `galaxy.orchestration.<EventType>`, CloudEvents 1.0, `correlationid` + `orderid` extensions, outbox-committed): `OrchestrationPlanCreateEvent`, `OrchestrationPlanStateChangeEvent`, `PlanItemStateChangeEvent`, `PlanItemFalloutEvent`, `PlanJeopardyRaisedEvent`, `PlanJeopardyClearedEvent`, `PlanMilestoneReachedEvent`.
- **Events consumed**: `ServiceOrderCreateEvent` (plan building), `CancelServiceOrderCreateEvent` (cancellation), revision notifications, plus platform control events (item completion/failure, fallout actions).
- **Data**: orchestration plan, plan item, fallout task, callback correlation and projection tables in the domain database; idempotency keys for plan building and commands.
- **Upstream reporting**: fulfillment status reports to service ordering (including PONR reporting) and product-order progress reporting to product ordering, so order states follow the TMF state machines owned by those components.
- **UIs**: consumed later by the Studio order-operations cockpit and the Project Portal status screens (changes `add-vertical-slice-ui` and `wire-walking-skeleton-demo`); no UI is built here. The Portal's customer-scoped status comes from project-management projections row-filtered by PM assignment, never from raw orchestration reads.
- **Agents/MCP tools**: the orchestration agent and its MCP tools are a later change; this change delivers the APIs and events they will use.
- **Simulators**: consumed by the fulfillment simulators (change `add-fulfillment-simulators`); none built here.

## Out of scope

- Fulfillment simulators (Cosmos/OSO) — change `add-fulfillment-simulators` (#8).
- Studio and Project Portal screens — change `add-vertical-slice-ui` (#8b).
- End-to-end demo wiring — change `wire-walking-skeleton-demo` (#9).
- The orchestration ADK agent, MCP tool exposure and evals — the agents track.
- Inventory updates on activation — pattern steps call inventory through the integration hub; the `inventory-sync` component owns its own change.
- Billing activation — `billing-bridge` owns its own change.

## Assumptions

- Service ordering, fulfillment patterns, integration hub, event hub, product ordering and identity/access are delivered and deployed and are consumed as-is; this change adds no requirements to them.
- Plan building is triggered by the service-order creation event on the hub and by a synchronous REST trigger; cancellation arrives via the service-order cancellation event on the hub and a synchronous command; revisions arrive via revision notifications on the hub and a synchronous command.
- One orchestration plan corresponds to one service order, which corresponds to one product order revision; each accepted revision increments the plan generation.
- PONR state is reported by orchestration upstream to service ordering; until reported, all items are treated as before PONR.
- The one-year durable-execution limit and its rollover guardrail apply to plan-item waits; the exact margin is a design decision.
- External systems are simulated in tests and demos; the integration hub routes all plan-item calls and callbacks.
- Orchestration reads are internal (order operations and admin); the Project Portal's customer-scoped status screens consume project-management projections row-filtered by PM assignment rather than orchestration reads, so gating orchestration reads away from the customer-project-manager role does not remove any customer-facing capability.

## Demo story

Act 3 of the walking skeleton: a decomposed order becomes a persisted orchestration plan whose items execute as durable executions against the simulated fulfillment systems through the integration hub. A viewer watches callbacks resolve waits, a scripted failure recovered by saga compensation before PONR, a slow timer raising jeopardy that later clears, and a failed item land in the fallout queue where an operator's retry resumes it — with the plan graph and status served from events, ready for the Studio and Portal screens in the next change.