# Proposal

## Why

The order chain and the two thin screens are delivered, but nothing in dev runs
the chain end to end: the Cosmos and OSO simulators are not registered in the
integration registry, no fulfillment pattern binds a step to them, and the
capability-routing smoke's leg 5 and `perf` were moved to this change on
2026-12-29 because they need those registrations. Until one command drives Act
1–4, the walking-skeleton showcase is unproven, and the order-operations desk
cannot yet redrive a dead-lettered message in Studio.

## What Changes

- **Add a thin Studio dead-letter view with confirmed redrive** (`apps/studio`):
  a new order-operations route that lists dead-lettered messages from the
  delivered event-hub dead-letter interface, inspects one message, and redrives
  one after a keyboard-operable confirmation carrying an idempotency key. The
  Studio reads the event-hub address from `VITE_EVENT_HUB_API_BASE_URL`, as the
  other API addresses are read; when no address is configured the view says so
  plainly and shows no empty list. It is gated to the `eventOperator` and
  `admin` roles (the roles the delivered dead-letter policy permits); the server
  decision is the enforcement. This is the only spec-level behaviour change
  (ADDED `studio` requirements).
- **Hosted forwarding is owned by `assign-projects-through-user-groups`**:
  forwarding `/tmf-api/event/*` from the hosted Studio and setting the hosted
  Studio's event-hub address were moved to consolidate row 33 (which holds the
  hosting stack files) on 2027-01-01; row 9's current text says so. This change
  adds no hosting or infrastructure files; until row 33 merges, the hosted
  Studio does not show the dead-letter screen, so the demo shows it from a
  **locally run Studio** against the dev event hub through the Vite dev proxy
  (no CORS change). This change proves the view with component tests, the e2e
  spec against a mocked or local API, and that local run; it claims no hosted
  proof (Assumption A9).
- **Add the one-command walking-skeleton demo**
  `scripts/demo-walking-skeleton.py`, run against the delivered dev stacks:
  Act 1 (product specification declared, test → active; CFS with a published
  fulfillment pattern; decomposition rule active), registration of **Cosmos and
  OSO** in the integration registry (`cosmos` / `oso`: operations, mappings,
  mirrored API-key secret, adopted callback-hmac secret, simulator callback
  URL), CPQ template alignment; Act 2 (CPQ order accepted, duplicate returns
  the original, a draft-state reference refused); Act 3 (decomposition, plan,
  durable items fulfilled through the hub and simulators with signed callbacks,
  one scripted failure compensated and retried from the fallout queue); Act 4
  (project, site and milestone projections, milestone jeopardy from the
  delivered orchestration-jeopardy producer, completion). Every step asserts its
  result and prints the deep links to the hosted Studio order and Portal status
  views and to the locally run Studio's dead-letter view. This exercises
  requirements already in the main specs (product-ordering, service-ordering,
  orchestration, integration-hub, simulators, project-management, studio,
  project-portal); no requirement text changes.
- **Run the checks moved here from `add-capability-registry`**: leg 5 (order
  routed by capability, manual task, vendor swap) and `perf` of
  `scripts/smoke_capability_routing.py`, unchanged, against dev after the
  registration; results recorded in the change's factory records and documented
  in the runbook.
- **Tests and documentation**: Studio component tests beside the new view;
  contract, integration and security tests for the demo wiring; one gated
  Playwright spec for the two apps (the dead-letter screen driven against a
  mocked or local API); `docs/demo/wire-walking-skeleton-demo.md` and
  `docs/runbooks/walking-skeleton-demo.md`, which state plainly that the hosted
  Studio shows the dead-letter view only after `assign-projects-through-user-groups`
  is released.

## Capabilities

### New Capabilities

None — both behaviours extend existing capabilities.

### Modified Capabilities

- `studio`: ADDED requirements only — a thin order-operations dead-letter view
  (list and inspect dead-lettered messages when an event-hub address is
  configured; a clear not-configured notice instead of an empty list when none
  is; eventOperator / platform-admin gate; empty, not-found, refused and failed
  states) and confirmed, idempotent redrive with the delivered outcome and
  refresh behaviour. The planned-baseline "Order-operations cockpit"
  requirement is otherwise untouched and remains the target for full-platform
  row 19 `add-studio-ops-cockpit` (the full cockpit with audit trail); its
  dead-letter clause follows this delta's `eventOperator`/`admin` gate
  (Assumption A13).

## Impact

- **Components:** `studio` (Galaxy Studio — new dead-letter view and its
  client/env wiring; the only app changed). Configured, not changed:
  `integration-hub` (registry entries and mappings for `cosmos` and `oso`
  created through the delivered management API), `simulators` (Cosmos/OSO
  callback URL and scenarios set through the delivered control APIs),
  `product-catalog`, `service-catalog`, `product-ordering`, `service-ordering`,
  `orchestration`, `project-management`, `event-hub`, `identity-access` (all
  consumed as delivered). `apps/project-portal` is not changed.
- **TMF APIs:** consumed unchanged — the TMF688 dead-letter surface
  (`GET /deadLetter`, `GET /deadLetter/{id}`, `POST /deadLetter/{id}/redrive`
  under `/tmf-api/event/v4`: the list returns `consumerId`, `messageId`,
  `approximateReceiveCount`, `approximateFirstReceiveTimestamp` and the raw
  EventBridge/CloudEvents `body`, with no `eventType` field — the view reads the
  event type from the body; the redrive's delivered responses are
  200/400/401/403/404 `NotFound`/500/503, and a message no longer in any active
  dead-letter queue is 404 `NotFound` — there is no 409 path), TMF620, TMF633,
  TMF622, TMF641, TMF701 reads and commands, and the Galaxy extensions
  (`capability`, `capabilityAdapter`, `capabilityRoute`, `capabilityResolution`,
  `manualTask`, `falloutTask`, `orderStatus`, `customerProject`, `projectSite`,
  `milestone`) exercised by the demo.
- **Contracts:** none changed. Consumed unchanged:
  `contracts/openapi/event-hub.yaml`, `integration-hub.yaml`,
  `orchestration.yaml`, `product-catalog.yaml`, `service-catalog.yaml`,
  `product-ordering.yaml`, `service-ordering.yaml`, `project-management.yaml`,
  `simulators/{cosmos,oso,cpq}.yaml`,
  `contracts/asyncapi/{orchestration,project-management,event-hub}.yaml`.
  `packages/api-clients` already contains the generated event-hub client — no
  change.
- **Events:** no event produced or changed. The demo drives delivered events
  (`ProductOrderCreateEvent` / `ProductOrderStateChangeEvent`,
  `ServiceOrderCreateEvent`, `OrchestrationPlanCreateEvent`,
  `PlanItemStateChangeEvent`, `PlanItemFalloutEvent`,
  `PlanJeopardyRaisedEvent` / `ClearedEvent`, `MilestoneStateChangeEvent`) and
  registers one demo hub listener (`component=orchestration`) for the
  dead-letter leg. `PlanJeopardy*` already reaches project-management
  (delivered by `add-four-date-model`).
- **Data tables:** none new or changed. Demo-only data writes: the CPQ
  simulator's `tpl-ott-dia-3site` template row (re-pointed to the created
  product specification), the simulator run state via control APIs, and one
  dead-lettered message seeded into a demo listener's dead-letter queue.
- **UIs:** `apps/studio` — new dead-letter route reachable from the
  order-operations area; the event-hub address comes from
  `VITE_EVENT_HUB_API_BASE_URL` (config + runtime config, the same way the other
  API addresses are supplied), and an unset/empty address renders a clear
  not-configured notice instead of an empty list. A local Vite dev proxy path
  for `/tmf-api/event` lets a locally run Studio reach the dev event hub with no
  CORS change. The hosted Studio forwarding of `/tmf-api/event/*` and the hosted
  address setting are `assign-projects-through-user-groups` (consolidate row
  33), not this change.
- **Agents / MCP tools:** none.
- **Simulators:** unchanged; registered as registry systems `cosmos` and `oso`
  with simulators' callback URLs pointed at the hub receiver
  `${IntegrationHub API}/callbacks/cosmos` and `/callbacks/oso`.
- **Deployment / infrastructure:** no new AWS resource and no hosting or
  infrastructure file in this change. The AppSync Events live channel for the
  Studio channels is **not** provisioned (out of scope; Assumptions A5–A6), and
  the hosted Studio forwarding of the event-hub interface belongs to
  consolidate row 33 (Assumption A9). `infra/lambda/order-operations-seed` is
  the only infra path in row 9's reserved writes and is expected to need no
  change.
- **Tests and docs:** Studio component tests beside the new view (including the
  not-configured notice and the empty state); `tests/contract/test_walking_skeleton_demo.py`,
  `tests/integration/test_walking_skeleton_demo.py`,
  `tests/security/test_walking_skeleton_demo.py`,
  `tests/e2e/walking-skeleton-demo.spec.ts` (dead-letter view driven against a
  mocked or local API), `docs/demo/wire-walking-skeleton-demo.md` and
  `docs/runbooks/walking-skeleton-demo.md`. The docs state plainly that the
  hosted Studio shows the dead-letter view only after
  `assign-projects-through-user-groups` is released.

### Out of scope

- **AppSync Events live channel** — deferred; no AppSync, `contracts/**` or
  `services/**` writes here. The Portal's live connection (its hosted address
  included) is delivered by `assign-projects-through-user-groups` (consolidate
  row 33); **Studio live updates** — the `/orders/{orderId}` and `/ops/fallout`
  channels, their fan-out bridge, the Cedar-gated authorizer extension and the
  CSP `connect-src` for the `wss://` origin — belong to full-platform row 19
  `add-studio-ops-cockpit`. The demo runs the delivered no-live leg: the views
  refresh at most every 30 seconds with the stale banner (Assumption A5).
- **ADV-2 carry-forwards** — carried to those rows (Assumption A6): bridge
  channel validation against the orderid segment rule and the authorizer's role
  mapping from the verified token `cognito:groups` with denial of
  percent-encoded, wildcard and malformed channel segments go to full-platform
  row 19 `add-studio-ops-cockpit` (the Studio channel bridge and authorizer
  extension); the read-only `orderId` filter on `listMilestone` (order → project
  resolution) goes to `assign-projects-through-user-groups` (consolidate row
  33, which holds `infra/lib/portal-events-stack.ts`,
  `contracts/openapi/project-management.yaml` and `services/project-management`).
- **Hosted Studio forwarding of `/tmf-api/event/*` and the hosted Studio's
  event-hub address** — moved to `assign-projects-through-user-groups`
  (consolidate row 33, which holds the hosting stack files) on 2027-01-01;
  until that merges, the hosted Studio does not show the dead-letter view and
  the demo shows it from a locally run Studio (Assumption A9).
- **Milestone-jeopardy producer/consumer reconciliation** — already delivered by
  `add-four-date-model`; nothing to wire (Assumption A7).
- **The full order-operations cockpit**: audit-trail viewer, dead-letter
  management beyond the thin view above, order search, order amendment,
  cancellation and hold controls, catalog and pattern designers, admin
  screens, galaxy-copilot chat (full-platform row 19 and the surrounding rows
  #15–23).
- **Project Portal changes** — the Portal screens and its live connection are
  not changed here.
- **Architecture-brief refresh and CHANGELOG** — the brief refresh stays with
  full-platform row 24 `refresh-architecture-brief`; release notes are supplied
  in the handoff for that owner. `docs/architecture/**` and `CHANGELOG.md` are
  not written here; `CHANGELOG.md` is held by another running change
  (Assumption A8).
- **Changes to `scripts/smoke_capability_routing.py`** (it runs unchanged),
  `services/**`, `contracts/**`, `packages/**`, `infra/**` (the only infra path
  in the reserved writes is `infra/lambda/order-operations-seed` and it is
  expected to need no change), `docs/architecture/**`, `CHANGELOG.md`.
- **Delivered open advisories** SEC-1 (order-id route param re-validation) and
  SEC-2 (list invalidation collateral) on the delivered Studio screens are not
  addressed here.

### Assumptions

- **A1 — Demo is configuration, not code.** The one command drives the delivered
  dev stacks through delivered APIs only; this change adds configuration
  (registry entries, mappings, catalog/pattern data, simulator callback URLs),
  the demo script and the Studio dead-letter view with its local dev wiring (a
  Vite dev proxy path for the dev event hub). No service, simulator, contract,
  data-model, hosting or orchestrator change.
- **A2 — Chain preconditions verified in the repository.** Product-ordering
  validates orders against the published catalog version (ADR-0009), rejects a
  draft or unknown reference with a TMF error, and returns the original result
  for a duplicate submission (`Idempotency-Key` / `externalId`). Decomposition
  runs asynchronously from `ProductOrderCreateEvent` (service-ordering,
  `component=product-ordering`) with a sync `POST /decomposition` twin; plan
  building runs asynchronously from `ServiceOrderCreateEvent` (orchestration,
  `component=service-ordering`) with a sync `POST /planBuildingTrigger` twin.
  A product specification must declare an archetype and its modifiers
  (`add-archetype-registry`), and the create payload rejects a client-supplied
  `id`; the demo creates the specification through the API and re-points the
  CPQ `tpl-ott-dia-3site` template row to it (data; the pattern
  `docs/demo/add-project-management-core.md` uses).
- **A3 — Cosmos and OSO registration.** Registry ids `cosmos` / `oso` (the
  assumption the simulator stacks carry; the smoke's defaults). Stack outputs
  supply the simulator and hub endpoints. The simulator stacks already create
  `galaxy/dev/<sys>-simulator/api-key` and the hub-managed
  `galaxy/dev/integration-hub/registry/<sys>/callback-hmac`; the script mirrors
  the API key into `galaxy/dev/integration-hub/registry/<sys>/api-key` and the
  entry adopts the existing callback-hmac secret (no duplicate secret; the
  hub's `GetSecretValue` grant is prefix-scoped to the registry namespace).
  Operations follow the simulator handover in `docs/runbooks/deploy-dev.md`
  §3r: `activateWork` (POST `/v1/workOrders` for Cosmos, POST
  `/v1/provisioningJobs` for OSO; completion `callback`; `externalRefPath`
  `$.workOrderId` / `$.provisioningJobId`), `getWorkStatus`, `cancelWork`,
  `listWork`. JSONata mappings are authored from the published simulator
  contracts (request, response and a status mapping for the poll fallback) and
  created active; the delivered save-time validation runs (no direct DSQL
  registry writes). Callback URLs are set via the delivered control API
  (`PUT /_sim/<sys>/config`) to `${IntegrationHub API}/callbacks/<sys>`.
  Scenarios are reset/restored to the seeded defaults (`happy-path`, CPQ
  `happy`) after the run.
- **A4 — Leg 5 and `perf` preconditions.** The smoke resolves a registered
  system's operation (preferring `activateService`, else the first operation
  whose completion is `sync`, `callback` or `poll`) and counts simulator
  `workRecords`; the registered entries satisfy that selection, so leg 5 and
  `perf` run with the script unchanged. They are operator-gated, run against
  dev after the registration, create run-suffixed resources by design (no
  delete routes) and remove their throwaway Cognito users unless
  `--keep-users`; measured p50/p95/p99 are recorded in the change's factory
  records and summarised in the runbook.
- **A5 — AppSync live channel deferred to named rows.** The delivered
  `Galaxy-dev-PortalEvents` stack (`add-pm-assignment-and-checklists`)
  provisions the AppSync Events API `galaxy-dev-portal-events` with the
  `projects` and `users` namespaces, the project-management bridge queue
  (`sqs:portal-events`, `component=project-management`, publish-side API key in
  Secrets Manager only) and the Cognito-JWT Lambda authorizer for
  `/users/{userId}/*` and `/projects/{projectId}`. It does **not** provide the
  Studio channels (`/orders/{orderId}`, `/ops/fallout`), the
  orchestration/product-ordering fan-out, the Cedar `viewOrchestrationData`
  authorizer extension or the CSP `connect-src`, and the hosted apps do not
  receive `VITE_APPSYNC_EVENTS_URL`. **Decision: no AppSync, `contracts/**` or
  `services/**` writes in this change.** The Portal's live connection (its
  hosted address included) is delivered by
  `assign-projects-through-user-groups` (consolidate row 33); **Studio live
  updates** — the Studio channels, their fan-out bridge, the authorizer
  extension and the CSP `connect-src` — belong to full-platform row 19
  `add-studio-ops-cockpit`, implementing ADR-0047 unchanged. The demo uses the
  delivered no-live leg: no socket, stale banner from first load
  (`data-reason="not-configured"`), projection re-read **at most every 30
  seconds**; enabling live later is provisioning plus setting
  `VITE_APPSYNC_EVENTS_URL` and rebuilding, with no frontend change.
- **A6 — ADV-2 carry-forwards carried to named rows.** Bridge channel validation
  against the orderid segment rule and the authorizer's role mapping from the
  verified token `cognito:groups` with denial of percent-encoded, wildcard and
  malformed channel segments go to full-platform row 19
  `add-studio-ops-cockpit` (the Studio channel bridge and authorizer
  extension). The read-only `orderId` filter on `listMilestone` (order → project
  resolution; a project-management contract and read-path addition) goes to
  `assign-projects-through-user-groups` (consolidate row 33, which holds
  `infra/lib/portal-events-stack.ts`, `contracts/openapi/project-management.yaml`
  and `services/project-management`). None of them is delivered here; the
  delivered PortalEvents authorizer is not modified.
- **A7 — Milestone jeopardy is delivered.** `add-four-date-model` (archived
  2026-12-28) already wired project-management's orchestration consumer:
  `galaxy-eventhub-project-management-orch` (`component=orchestration`)
  delivers `PlanJeopardyRaisedEvent` / `PlanJeopardyClearedEvent`,
  `PlanItemAtRiskRaisedEvent` / `ClearedEvent` and `PlanItemFalloutEvent`, whose
  `planItem` body carries `productOrderItemId`, `jeopardy` and `reason`; the
  consumer sets/clears item jeopardy, recomputes milestone jeopardy (reason
  naming the order item) and publishes `MilestoneStateChangeEvent`. Nothing is
  left to reconcile; the demo drives the real producer with a short
  `jeopardyAfter` on a waiting step, and the seeded forward-seam signal of
  `docs/demo/add-project-management-core.md` step 4 is not needed.
- **A8 — Architecture brief and CHANGELOG stay with their owners.** The brief
  refresh stays with full-platform row 24 `refresh-architecture-brief` (writes
  `docs/architecture`, `docs/adr`, `CHANGELOG.md`; depends on
  order-walking-skeleton 2–9); board decision m-0099's change-9 task is
  superseded by that row. Release notes are supplied in the handoff for that
  owner. This change does not write `docs/architecture/**` or `CHANGELOG.md`;
  `CHANGELOG.md` is held by another running change.
- **A9 — Hosting is row 33's; proof here is local and mocked.** The hosted
  Studio forwarding of `/tmf-api/event/*` and the hosted Studio's event-hub
  address setting moved to `assign-projects-through-user-groups` (consolidate
  row 33, which holds the hosting stack files) on 2027-01-01; the updated
  roadmap row 9 says so. This change writes no `infra/lib/**`, `infra/bin/**` or
  `infra/test/**` file. Until row 33 merges, the hosted Studio does not show the
  dead-letter view; the demo guide and runbook state that plainly, and the
  demo shows the view from a **locally run Studio**. This change proves the
  view with component tests, the e2e spec against a mocked or local API, and a
  locally run Studio against the dev event hub through the Vite dev proxy — the
  Studio reads the address from `VITE_EVENT_HUB_API_BASE_URL` the same way the
  other API addresses are read (build env through `appEnv()`/`readStudioEnv`,
  overridable by runtime config), and the dev proxy forwards `/tmf-api/event`
  same-origin so no CORS change is needed (ADR-0048: no API sends CORS headers).
  The delivered Studio pattern for an unconfigured optional endpoint is the
  live-events stale banner (`appsyncEventsUrl` is `VITE_APPSYNC_EVENTS_URL ||
  null`; `data-reason="not-configured"` with a clear message and no request);
  the dead-letter view follows that treatment: an unset/empty event-hub address
  renders a clear not-configured notice instead of data, never an empty list.
  No hosted proof is claimed.
- **A10 — Role model.** The delivered dead-letter Cedar actions
  (`listDeadLetter`, `retrieveDeadLetter`, `redriveDeadLetter`) are granted to
  the `eventOperator` role, with `admin` riding `adminFullAccess`;
  `orderOperations` is not granted them. The dead-letter view is gated to
  `eventOperator` and `admin`; the API decision is the enforcement and fails
  closed. The demo's dead-letter leg signs in as `galaxy-admin` (or an
  `eventOperator` user); no Cedar change is needed.
- **A11 — Row 9 deliverables.** The reserved writes are `apps/studio`,
  `scripts/demo-walking-skeleton.py`, `infra/lambda/order-operations-seed`,
  `tests/contract/test_walking_skeleton_demo.py`,
  `tests/integration/test_walking_skeleton_demo.py`,
  `tests/security/test_walking_skeleton_demo.py`,
  `docs/demo/wire-walking-skeleton-demo.md`,
  `docs/runbooks/walking-skeleton-demo.md` and
  `tests/e2e/walking-skeleton-demo.spec.ts` — no hosting or `infra/lib` file.
  The identity rows the demo needs (`orderOperations` role row, `ops-1` in the
  `orderOperations` group, `galaxy-admin`, `galaxy-pm` assigned to
  `customer-a`, `eventOperator` group and role) are already seeded at deploy,
  so `infra/lambda/order-operations-seed` needs no change unless design finds a
  missing deploy-time row.
- **A12 — Secrets, URLs and the dead-letter seed.** The demo script reads
  passwords, keys and stack outputs at run time and never prints them; its URL
  guard accepts only `https://*.execute-api.us-east-2.amazonaws.com` (local
  self-check override only); no secret value appears in docs, tests, logs or
  command output. For a deterministic dead-letter step it places one
  well-formed EventBridge/CloudEvents message into the dead-letter queue of a
  demo hub listener (`sqs:walking-skeleton-demo`, `component=orchestration`)
  instead of waiting for five real consumer failures; the redrive uses the
  delivered audited, idempotent command and the message leaves the dead-letter
  list. If design prefers the delivered poison-consumer path, the observable
  steps are unchanged.
- **A13 — Dead-letter role clause qualification for archive.** The
  planned-baseline `studio` requirement "Order-operations cockpit"
  (`openspec/specs/studio/spec.md`:59–61) promises order-operations staff "a
  dead-letter view with redrive". The delivered event-hub Cedar policy grants
  `listDeadLetter`, `retrieveDeadLetter` and `redriveDeadLetter` to the
  `eventOperator` role only, with `admin` riding `adminFullAccess`;
  `orderOperations` is not granted them (the seed puts `ops-1` in
  `orderOperations`). The delta's role requirement therefore states explicitly
  that the dead-letter view follows the `eventOperator`/`admin` gate and
  qualifies the cockpit's dead-letter clause; the cockpit requirement is
  otherwise untouched and full-platform row 19 `add-studio-ops-cockpit` owns
  any rewrite of it. The archive note should record the qualification.

### Demo story

A viewer runs one command against dev and follows one Acme three-site order
through Acts 1–4: a product specification is declared and activated, the CPQ
order is accepted (a duplicate returns the original; a draft reference is
refused), decomposed, planned and fulfilled through the Cosmos and OSO
simulators with signed callbacks — one scripted failure compensated and retried
from the Studio fallout queue, a milestone turning in jeopardy from the real
orchestration producer and clearing, and the order completing. In Galaxy Studio
the plan graph and fallout queue show the same status projections the command
asserts, and the new dead-letter view — shown from a **locally run Studio**,
because the hosted Studio reaches the event hub only after
`assign-projects-through-user-groups` is released — lists one dead-lettered
message the operator redrives after a confirmation; run with no event-hub
address configured, the view says plainly that it is not configured instead of
showing an empty list. In the Project Portal the assigned project manager sees
the sites, services and milestone advance and the milestone's jeopardy — with
no live socket, the stale banner and a re-read at most every 30 seconds. The
command prints the deep links to the hosted Studio order and Portal status views
and to the locally run dead-letter view, and exits 0 only when every assertion
held.

## Traceability to the requirements baseline

| Baseline requirement | Covered by |
|---|---|
| OM-ORD-01, OM-ORD-02, OM-ORD-03, OM-ORD-06 — idempotent intake, catalog validation, TMF622 states, state-change events | Demo Act 2 assertions; integration and e2e tests |
| OM-DEC-01, OM-DEC-05 — decomposition per site, TMF641 states and events | Demo Act 3; integration test |
| OM-PAT-01, OM-PAT-02, OM-ORC-04, OM-ORC-05 — pattern steps with PONR/timers, jeopardy and fallout, projections only | Demo Act 3 and Act 4; Studio screens; e2e test |
| OM-FAL-01 — retries, compensation, manual-task insertion, resume-after-fix | Demo Act 3 fallout compensation and retry; Studio `Fallout queue applies confirmed retry, skip and compensate actions` |
| OM-FUL-09 — asynchronous calls acknowledged by callback or polled result | Demo Act 3 signed callbacks through the hub; simulators unaffected |
| OM-HUB-08 — simulators mimic vendors with configurable latency/failure/callback delay | Demo Act 3 scripted scenario switch; simulators unaffected |
| OM-CAT-02, OM-CAT-14, OM-CAT-30, OM-CAT-31, OM-CAT-32 — archetype declaration, publish gate, TMF620 lifecycle, linked patterns and rules | Demo Act 1; dry-run gate before publish |
| OM-PM-96, OM-PM-97 — order-derived projects, milestone dates, milestone jeopardy roll-up and events | Demo Act 4, driven by the delivered orchestration jeopardy producer; Portal screens |
| OM-PM-81 — notification categories (jeopardy, at risk, overdue, task due, PO sent, milestone reached) | Delivered by `add-notification-service` (notifications spec: seeded rules cover the six OM-PM-81 categories); the demo asserts only the `MilestoneStateChangeEvent` the Portal reads — no notification work in this change |
| OM-EVT-01, OM-EVT-02 — per-consumer queues with dead-letter, envelope convention, dedupe | Demo dead-letter leg; Studio dead-letter view, not-configured notice and redrive requirements |
| OM-SEC-02 — policy engine fails closed, PM sees assigned customers only | Studio dead-letter view access requirements; Portal view unchanged; e2e refusal legs |
| OM-INT-05 — CPQ, internal channels and API-direct intake via TMF622 | Demo Act 2 through the CPQ simulator |
| OM-NFR-33 — entity changes published as events | Demo Act 3/4 assertions on the delivered events |
