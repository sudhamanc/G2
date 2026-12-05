# Roadmap: Order Walking Skeleton

Goal: Deliver the thin end-to-end slice the platform-foundations initiative promised: a CPQ simulator sends a product order (TMF622), Galaxy validates it against the product catalog, decomposes it into service orders, builds an orchestration plan, fulfills it through simulated Cosmos/OSO systems via the integration hub, and shows live status in the UI. Each change is delivered through the full factory pipeline and demoable on its own before the next starts.

Demo narrative: A viewer watches one enterprise order walk the whole chain in acts. Act 1: a catalog manager defines and activates a product specification (TMF620) and links it to a service specification. Act 2: the CPQ simulator submits a multi-site order; Galaxy accepts it idempotently, validates it against the active catalog version, and rejects a draft-state reference. Act 3: the order decomposes into service orders (TMF641), the orchestration plan is built, and plan items execute as durable executions against the simulated fulfillment systems, with callbacks and one deliberate failure recovered by saga compensation. Act 4: the customer project manager sees the order's live status in the Project Portal — plan graph, jeopardy, and completion — fed by events, not by querying executions.

Assumptions:
- The foundation (platform baseline, py-common, identity-access, event-hub) is delivered and deployed; every change here builds on `galaxy_common`, the Cognito/Cedar authorizer and the TMF688 event hub.
- Simulators stand in for CPQ, Cosmos, OSO and NRM; no real external system is wired.
- The walking skeleton is deliberately thin: one product type (e.g. "OTT Security + DIA bundle"), two fulfillment systems (Cosmos, OSO), a handful of plan-item step types (call system, wait for callback, per-site fan-out, manual task). Depth comes in later initiatives.
- Each change stays inside one factory run; the initiative is split so no change needs more than that.
- `openspec/specs/` already carries planned-baseline specs for every capability below; each change refines its capability's spec on delivery.

| # | Change id | Title | Capabilities | Depends on | Demo value | Status |
|---|-----------|-------|--------------|------------|------------|--------|
| 1 | add-product-catalog | TMF620 product catalog: specs, characteristics, versions, lifecycle | `product-catalog` | foundations | Catalog manager creates a product specification, moves it draft → test → active, publishes a state-change event on the hub, and an order referencing a draft spec is rejected | planned |
| 2 | add-service-catalog | TMF633 CFS/RFS specs, decomposition rules, fulfillment patterns | `service-catalog`, `fulfillment-patterns` | 1 | Service designer defines a service specification with a fulfillment pattern (call system, wait for callback, fan-out), links it to the product spec via a decomposition rule, and dry-runs the pattern | planned |
| 3 | add-cpq-simulator | CPQ simulator sending TMF622 product orders | `simulators` | - | The CPQ simulator submits a multi-site enterprise order with idempotency key and scripted latency/failure scenarios | planned |
| 4 | add-product-ordering | TMF622 order intake: accept, validate against catalog, revisions, cancellation | `product-ordering` | 1, 3 | An order from the CPQ simulator is accepted idempotently (duplicate returns the original), validated against the active catalog version, and a cancellation mid-flight is handled | planned |
| 5 | add-service-ordering | Decomposition into service orders (TMF641) | `service-ordering` | 2, 4 | An accepted product order decomposes into service order items using the decomposition rules, per site | planned |
| 6 | add-orchestration | Orchestration plan, plan coordinator, plan-item durable executions, jeopardy and fallout | `orchestration` | 2, 5 | The plan is built from decomposition + patterns; plan items run as durable executions with callbacks, a saga compensation on failure, and jeopardy on timers | planned |
| 7 | add-integration-hub | System registry, generic connectors, callback receivers, mappings | `integration-hub` | foundations | Register the Cosmos and OSO simulators, route plan-item calls through the hub, receive signed callbacks, and switch a registry entry from simulator to live URL with no deploy | planned |
| 8 | add-fulfillment-simulators | Cosmos and OSO fulfillment simulators with scripted scenarios | `simulators` | 7 | The simulators fulfill service orders with configurable latency, failure rate and callback delay, driving the Act-3 demo | planned |
| 9 | wire-walking-skeleton-demo | End-to-end wiring and the Act 1–4 demo | `project-portal`, `studio` | 1–8 | One command runs the full demo: CPQ order → catalog validation → decomposition → plan → simulated fulfillment → live status in the Project Portal, with the fallout queue and DLQ redrive visible in Studio | planned |

Sequencing notes:
- Change 1 first: the catalog is the anchor of the whole ordering chain; orders validate against it and decomposition links from it.
- Changes 2 and 3 are independent of each other and can follow 1 in either order; 2 before 5, 3 before 4.
- Changes 4–6 are the ordering spine and must run in order.
- Change 7 can start any time after the foundations; 8 needs 7; 9 is the integration act and needs everything.
- Each change is independently deliverable through the full factory pipeline (proposal → design → build → test → review → docs → deploy → archive) and ends archived, so `openspec/specs` grows capability by capability.