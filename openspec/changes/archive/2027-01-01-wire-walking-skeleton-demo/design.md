# Design — wire-walking-skeleton-demo

## Context

See `proposal.md` › Why for motivation. The facts this design must respect:

- **Delivered chain, unwired edge.** The order chain (product-catalog, service-catalog,
  product-ordering, service-ordering, orchestration, integration-hub, project-management,
  event-hub, identity-access) and the two thin screens (`apps/studio`,
  `apps/project-portal`) are delivered and deployed in `us-east-2`. Cosmos and OSO
  simulators exist (`Galaxy-dev-CosmosSimulator`, `Galaxy-dev-OsoSimulator`) but are
  **not registered** in the integration-hub registry (no `cosmos` / `oso`
  `integrationSystem` entries, no JSONata mappings, no callback URLs), no published
  fulfillment pattern binds steps to them, and the CPQ `tpl-ott-dia-3site` template row
  still carries an unresolvable customer/spec (docs/demo/add-project-management-core.md).
  `scripts/smoke_capability_routing.py` leg 5 and `perf` were moved to this change
  (2026-12-29) because they need the registrations; they run **unchanged**.
- **Delivered dead-letter surface, no Studio view.** `event-hub` exposes TMF688
  `GET /deadLetter`, `GET /deadLetter/{id}`, `POST /deadLetter/{id}/redrive` under
  `/tmf-api/event/v4` (contract `contracts/openapi/event-hub.yaml`; generated client
  `packages/api-clients/src/generated/event-hub.ts`). The dead-letter view is a **live
  read** of the active registrations' SQS DLQs (no index in DSQL, `dead_letters.py`
  docstring), list/inspect use receive-without-delete with visibility 0, redrive is
  idempotent via the gateway and audited in `event_redrive_audit`. Cedar grants
  `listDeadLetter` / `retrieveDeadLetter` / `redriveDeadLetter` to `eventOperator`
  only; `admin` rides `adminFullAccess`; `orderOperations` is **not** granted them
  (`infra/lib/event-hub-stack.ts` OPERATOR_ACTIONS, Cedar policies; A10, A13).
- **Hosting and CORS.** No API sends CORS headers; the apps are hosted same-origin on
  CloudFront with API path forwarding (ADR-0048, `infra/lib/web-hosting-stack.ts`). The
  hosted Studio runtime config sets only Cognito, product-ordering `/` and
  identity-access `/` — it has **no** event-hub forwarding or address. Forwarding
  `/tmf-api/event/*` and setting the hosted Studio's event-hub address were moved to
  `assign-projects-through-user-groups` (consolidate row 33) on 2027-01-01 (A9). Until
  row 33 merges, the hosted Studio therefore shows the **not-configured notice**.
- **No live channel.** AppSync Events for Studio channels is not provisioned and is not
  provisioned here (A5, ADR-0047): the demo runs the delivered no-live leg — stale
  banner `data-reason="not-configured"` from first load, projection re-read at most
  every 30 s (`FALLBACK_POLL_MS = 30_000` in `packages/ui-kit/src/live/cache.ts`).
  ADV-2 carry-forwards go to full-platform row 19 `add-studio-ops-cockpit` and row 33
  (A6).
- **Write scope (roadmap row 9, A11).** `apps/studio`, `scripts/demo-walking-skeleton.py`,
  `infra/lambda/order-operations-seed`, `tests/contract/test_walking_skeleton_demo.py`,
  `tests/integration/test_walking_skeleton_demo.py`,
  `tests/security/test_walking_skeleton_demo.py`, `docs/demo/wire-walking-skeleton-demo.md`,
  `docs/runbooks/walking-skeleton-demo.md`, `tests/e2e/walking-skeleton-demo.spec.ts`.
  No writes to `services/**`, `contracts/**`, `packages/**`, `infra/lib/**`,
  `infra/bin/**`, `docs/architecture/**`, `docs/adr/**`, `CHANGELOG.md`.
- **Delivered behaviour that constrains the demo story (verified in delivered code;
  m-5293 C-1..C-6).**
  - *A signed failure callback never fails a plan item.* The hub stores a callback result
    as **data only** (`receiver.py:286-294`; `delivery.py:150` yields `error: null`), and
    orchestration completes an item when `payload.error is None`
    (`item_execution.py:775-778`). Only the hub's `/poll` can report a terminal failure
    (`poll.py:169-185`, vendor state `failed` → `failed`); a failed work therefore reaches
    fallout only through the wait timeout → `raise-jeopardy` → polling fallback
    (`item_execution.py:736-739, 2415-2498`) with the authored status mapping mapping the
    vendor `failed` to `failed`. Callback delivery for the failing simulator is suppressed
    (`callbackUrl: null`) during the leg so the failure callback cannot resolve the wait as
    a completion.
  - *Every pattern step expands into an executable plan item* (`expand.py:156-162,
    195-218`; `plan_builder.py:664-709, 742-783`; no step-kind or role column in
    `migrations/0002_orchestration_plan_item.sql`), the coordinator starts every ready
    pending item (`domain.py:298-324`, `coordinator.py:734-775`), and the durable execution
    treats **every** item as a `callSystem` call reading `system`/`operation`/
    `completionMode` from the step (`item_execution.py:480-483`; default completion
    `callback`); the hub rejects an empty `systemId` (`invoke.py:84-90`) and that failure is
    retryable → fallout. A `fanOut` join item, `waitForEvent`, `manualTask`, `approval`,
    `timer` or `compensation` step therefore cannot complete a plan. **The published
    pattern declares only `callSystem` steps**; per-site fan-out is the decomposition's
    `multiplicity: perSite` (one service-order item per site); the milestone is a named
    `callSystem` step flagged `ponr`; no compensation step is declared.
  - *Compensation, retry and roll-up.* Orchestration runs the pre-PONR saga only on a
    `compensate` / `cancel` control command (`_act_on_control` → `_run_compensation`); a
    failed item goes straight to fallout and waits for the operator (`_handle_failure` →
    `_handle_fallout` → `_wait_for_operator`). The saga invoke payload is
    `{serviceOrderItemId, siteId, serviceCharacteristic}` (`item_execution.py:421-425,
    2575`) and the hub request mapping evaluates `request.payload` only (`invoke.py:297`),
    so a compensation step calling `cancelWork` can never name the failed work (the vendor
    requires `workOrderId`; the answer is `400`/`404`, never `409`), and the compensation
    step itself becomes a plan item that stays `pending` after compensation. With **no
    compensation step declared**, `compensate` runs the saga with an empty compensation list
    and `compensate-finalize` sets the item **`cancelled`** (`item_execution.py:2529-2564`;
    `compensated` only when at least one compensation ran) — terminal (`domain.py`
    `ITEM_TERMINAL_STATES`). `retry` resumes the item from its failed step with attempt+1,
    re-invokes it with the new idempotency key `<planItemId>-a<new_attempt>-r<reentry>` and
    never runs compensations (`_run_retry`). A plan rolls up **`partial`** when every item
    is terminal, at least one is `completed` and none is `failed`
    (`domain.compute_plan_rollup`). **One item cannot be both compensated and retried, and
    a compensated/cancelled item cannot end a completed order.** This design reconciles the
    proposal's Act 3 wording with a **retry leg** on the main order (order completes) and a
    separate **compensation probe** whose single failed leaf item receives `compensate`,
    ends `cancelled` and rolls the probe plan up `partial` (see D9; confirmed by
    `product-analyst` in m-5292; mechanics corrected against the code in m-5293 C-1..C-6).
  - *Scenario determinism and timing.* `rejection-after-accept` fails **every** accepted
    work (`fulfillment-core plan.py:150-160`); `partial-failure` with seed `demo-seed-1`
    fails **exactly `site-c`** (`scenario.py:97-105`: site-a 0.9856 and site-b 0.8288
    completed, site-c 0.0371 failed). Failure timing is last intermediate + 2 s (cosmos
    failed ≈ 9 s, OSO ≈ 10 s); happy-path callbacks land ≈ 11–13 s after accept (cosmos
    work 10 s, OSO 11 s, plus `callbackDelayMs` 500 and the dispatcher), and the wait timer
    starts when the callback is created just before the invoke — so `jeopardyAfter` must sit
    above the happy-path arrival and below the injected late-callback due time (`PT18S`,
    D10; the fallback poll interval is the step's `pollInterval` or 60 s when undeclared).
- **Seed identities already exist** (A11): `orderOperations` group + role row, `ops-1`
  in it, `galaxy-admin` (`adminFullAccess`), `galaxy-pm` assigned to `customer-a`,
  `eventOperator` Cognito group + role row (`infra/lib/event-hub-stack.ts`,
  `infra/lambda/seed`). `infra/lambda/order-operations-seed` needs no change.
- **Simulator controls (delivered).** `PUT /_sim/<sys>/config` merges (never resets
  other keys), `POST /_sim/<sys>/reset` clears run state and restores the seeded
  defaults except `callbackUrl`; defaults: scenario `happy-path`, seed `demo-seed-1`,
  `latencyMs` 0, `failureRate` 0, `callbackDelayMs` 500, `timeoutHoldMs` 20000,
  `callbackUrl` null (fail-safe). Scenarios: `happy-path`, `partial-failure`,
  `timeout`, `late-callback`, `rejection-after-accept`, `fail-first-succeeds-on-retry`.
  Cosmos paths `/v1/workOrders`, `/v1/workOrders/{id}`, `/v1/workOrderCancellations`;
  OSO `/v1/provisioningJobs`, `/v1/provisioningJobs/{id}`,
  `/v1/provisioningJobCancellations`; progressions complete in ~9–13 s. CPQ templates are
  **read-only** in the control API (`contracts/openapi/simulators/cpq.yaml`); the
  delivered template re-point is a direct DynamoDB update on the simulator state table
  (`StateTableName`, docs/demo/add-project-management-core.md Setup, board m-0281).

## Goals / Non-Goals

**Goals**

- One command (`scripts/demo-walking-skeleton.py`) drives Acts 1–4 against the delivered
  dev stacks through delivered management APIs only, asserts every step, prints deep
  links, and exits 0 only when every assertion held.
- Cosmos and OSO registered as registry systems `cosmos` / `oso` with operations,
  active JSONata mappings, mirrored API-key secret and the adopted callback-hmac secret;
  simulator callback URLs pointed at `${IntegrationHub}/callbacks/<sys>`; CPQ
  `tpl-ott-dia-3site` template row aligned to the created active product spec and
  `customer-a`.
- A thin Studio dead-letter view (list, inspect, confirmed idempotent redrive, role gate,
  not-configured notice, error/refusal/not-found states) meeting every one of the 17
  scenarios of the `studio` delta, proven by component tests, a mocked/local e2e, and a
  locally run Studio against the dev event hub through a Vite dev proxy.
- Leg 5 and `perf` of `scripts/smoke_capability_routing.py` run against dev after the
  registration and recorded; results summarised in the runbook.
- Measurable budgets, trust boundaries, failure recovery and scenario traceability
  stated so the technical designer, security reviewer and test engineer can work from
  this section.

**Non-Goals**

- No service, simulator, contract, package, hosting or infrastructure change; no new AWS
  resource, IAM, secret, table or bucket; no AppSync Events provisioning.
- The hosted Studio's event-hub forwarding/address (row 33), the full order-operations
  cockpit and Studio live channels (row 19), the Portal live connection (row 33), the
  architecture brief refresh (row 24), `CHANGELOG.md` (another running change) and the
  delivered advisories SEC-1/SEC-2 — all out of scope and carried as recorded in
  proposal.md › Out of scope.
- No change to the delivered `scripts/smoke_capability_routing.py`, no new API contract
  or event, no `apps/project-portal` change, no agent/MCP tool change.

## Decisions

No new ADR is required: every decision implements existing decisions and constraints
(ADR-0047 live-channel deferral, ADR-0048 same-origin hosting with no CORS, ADR-0009
catalog-version validation, ADR-0020 layered retries, ADR-0016/0017 unaffected) and
stays inside AGENTS.md §2, §5 and §7. `docs/adr/**` is **not** in row 9's writes, so no
ADR file is written; if any later step needs an ADR it must be raised to the director.

- **D1 — Wiring is configuration through delivered management APIs.** Cosmos/OSO
  registry entries, JSONata mappings and simulator callback URLs are created/updated
  through the integration-hub management API (`/tmf-api/integrationHubManagement/v5`
  `integrationSystem`, `mapping`, save-time validation, immutable versions) and the
  simulator control API (`PUT /_sim/<sys>/config`); catalog, pattern and rule artifacts
  through product-catalog and service-catalog APIs; one hub listener through TMF688
  `POST /hub`. **No direct DSQL write.** *Rejected:* seeding DSQL rows directly (bypasses
  SSRF guard, secret-namespace check and `hub_system_version` audit); a new seeding
  Lambda (infra write, out of scope).
- **D2 — The one data-only write is the CPQ template row in the simulator state table.**
  The CPQ control API is read-only for templates (board m-0281), so the script re-points
  `TEMPLATE#tpl-ott-dia-3site` (`productSpecification.id` → the created active spec;
  `relatedParty[0].partyOrPartyRole.id` → `customer-a`) with an operator-credential
  DynamoDB update (table from `Galaxy-dev-CpqSimulator.StateTableName`), restoring it in
  `finally`. *Rejected:* adding a CPQ template write route (`contracts/**`/`simulators/**`
  out of scope).
- **D3 — The Studio dead-letter view reads the event hub through the generated client
  at `VITE_EVENT_HUB_API_BASE_URL`.** `readStudioEnv` gains
  `eventHubApiBaseUrl = env.VITE_EVENT_HUB_API_BASE_URL ?? ''`; **empty string means not
  configured** (the view must distinguish "unset" from "same-origin"), while `/` means
  same-origin (the delivered pattern in `runtimeConfig.test.ts` for identity-access).
  `createGalaxyStudioClients` gains an `eventHub` client (`createEventHubClient`,
  base `${eventHubApiBaseUrl}/tmf-api/event/v4`), wrapped by the existing auth-fetch
  (in-memory Bearer token, `X-Correlation-Id`, TMF error parsing). Runtime config
  `window.__GALAXY_CONFIG__` overrides the build env, so row 33 can set the hosted
  address with no frontend change. *Rejected:* hand-written fetch or a ui-kit hook
  (contract-first, AGENTS §8.1/8.5); cross-origin calls to the event hub (no CORS,
  ADR-0048).
- **D4 — Local proof path: a dev-only Vite proxy for `/tmf-api/event`.** With
  `VITE_EVENT_HUB_API_BASE_URL=/` the app calls `/tmf-api/event/v4/deadLetter…`
  same-origin; `apps/studio/vite.config.ts` adds `server.proxy['/tmf-api/event']`
  forwarding to the dev event hub origin supplied at dev-server start by a **non-`VITE_`**
  env var (recommendation: `GALAXY_EVENT_HUB_PROXY_TARGET`), guarded to
  `https://*.execute-api.us-east-2.amazonaws.com`, `changeOrigin: true`, headers passed
  through, dev server on loopback only. Not part of the build. The hosted Studio shows
  the not-configured notice until row 33. *Rejected:* adding CORS anywhere (ADR-0048);
  a temporary hosting-stack change (row 33 owns it, out of writes); waiting for row 33.
- **D5 — Role gate is a fail-closed `RoleGate`, the API's Cedar decision is the
  enforcement.** Add `eventOperator` to `apps/studio/src/lib/roles.ts` and
  `EVENT_OPERATOR_ROLES = [eventOperator, admin]`; the route is wrapped in
  `<RoleGate roles={EVENT_OPERATOR_ROLES}>` so a user without either role sees
  `AccessRefused` naming the roles and **issues no dead-letter read**. *Rejected:* an
  authority probe endpoint (would issue a request, contradicting the "no dead-letter
  read" scenarios); relying on the API 403 alone (the spec requires no request).
- **D6 — View identity, states and data-testids.** New route `/operations/dead-letter`
  (nav entry in `RootLayout`), `features/order-operations/DeadLetterScreen.tsx` (view)
  and hooks in `order-operations/queries.ts` or a sibling module. State precedence:
  role gate (no read) → **not configured** notice (no read, no empty list) →
  loading → 403 `AccessRefused` (reason + correlation id, no data) → error `ErrorState`
  (correlation id + retry) → empty state → list; detail: not-found state naming the id
  (404), body rendered as a **text node** (no `dangerouslySetInnerHTML`), event type
  read from `body.detail.type`, explicit unknown placeholder when the body is not a
  parseable envelope. List/detail re-read at `FALLBACK_POLL_MS` (30 s) and no faster.
  *Rejected:* showing an empty list when unconfigured (spec forbids); deriving the event
  type from a fabricated field or the row id.
- **D7 — Redrive uses `ConfirmAction` with one `Idempotency-Key` per confirmation,
  no body, no optimistic removal.** Mirrors `FalloutQueue.tsx` (key generated once per
  dialog instance, re-used on resubmission, regenerated after settle) and calls
  `POST /deadLetter/{id}/redrive` with the `Idempotency-Key` header and no payload. On
  success: report the returned result and refresh the list; on any refusal (403, 404
  `NotFound` including "already redriven elsewhere", 5xx): refusal banner with reason,
  message and correlation id (not the detail not-found state) and refresh; network
  failure: error without correlation id and refresh. *Rejected:* removing the row
  optimistically (would contradict "refresh the list" and the 404-refresh scenario);
  regenerating the key per attempt (would redrive twice).
- **D8 — Determination of the dead-letter leg by direct DLQ seed.** Register the demo
  hub listener `sqs:walking-skeleton-demo` (`component=orchestration`) and place **one**
  well-formed EventBridge/CloudEvents message (an `orchestration` event, e.g.
  `galaxy.orchestration.PlanItemFalloutEvent`) into its DLQ
  `galaxy-eventhub-walking-skeleton-demo-dlq` with operator SQS access; then list,
  inspect, redrive (with `Idempotency-Key`), assert the message leaves the list and that
  a re-submission with the same key returns the original 200. The listener has no
  consumer ESM, so a redriven message returns to `galaxy-eventhub-walking-skeleton-demo`
  and expires by retention (4 days). *Rejected:* the delivered poison-consumer path
  (`scripts/demo-event-hub.py` step 4) — deterministic but ~5–6 minutes of 5×60 s
  visibility, violating the run-duration budget.
- **D9 — Act 3 failure legs: poll-driven fallout and retry on the main order; a
  cancelled-item compensation probe.** The delivered mechanics (Context; m-5293
  C-1..C-6): a signed failure callback is data only, so fallout comes from the wait
  timeout → raise-jeopardy → poll fallback; every pattern step expands into an
  executable plan item, so the pattern is `callSystem`-only; the saga payload carries no
  external ref, so `cancelWork` can never name the failed work; `compensate` with no
  compensation step ends the item `cancelled`; and `rejection-after-accept` fails every
  accept. Resolution:
  - **(a) Retry leg on the main three-site order.** Cosmos is set to `partial-failure`
    with `callbackUrl: null` (callbacks suppressed) and seed `demo-seed-1`: `site-a` and
    `site-b` complete, **`site-c`'s `cosmos-activate` work fails in flight** (≈ 9 s).
    Because the failure callback is suppressed and a callback result never fails an item,
    the item's wait times out at `jeopardyAfter` `PT18S` → `raise-jeopardy` → poll every
    `PT5S` through the hub `/poll` and the authored status mapping (vendor `failed` →
    `failed`) → `_handle_fallout` (one transaction: item `fallout`, one open fallout task
    with `failureReason` `polling reported failure` and `attempts` 1, `PlanItemFalloutEvent`)
    → `wait-for-operator`. The script then sets cosmos back to `happy-path` with
    `callbackDelayMs` 500 and `callbackUrl` at the hub receiver and posts
    `POST /falloutTask/{id}/actions {action: "retry"}` (with `Idempotency-Key`) — the same
    command Studio issues: the control callback re-runs the failed step with attempt 2 and
    the new idempotency key `<itemId>-a2-r1`; the new work completes by signed callback →
    item completes, all 12 items complete, order completes (Act 4).
  - **(b) Compensation probe (no compensation step declared).** A single-site probe order
    is created through the delivered TMF622 `POST /productOrder` (API-direct intake, one
    item, one site, active spec) with cosmos `rejection-after-accept` and `callbackUrl`
    still `null`; OSO stays `happy-path`. The probe plan has 4 items on `site-probe`;
    `oso-activate` and the named `service-live` step (which depends on `oso-activate`)
    complete, while the failed `cosmos-activate` — a **leaf** with no dependents — times
    out at `PT18S` → raise-jeopardy → poll reports the vendor `failed` → fallout. The
    script posts `POST /falloutTask/{id}/actions {action: "compensate"}` → control
    callback → `_run_compensation` with an **empty compensation list**
    (`ran = False`) → `compensate-finalize` sets the item to **`cancelled`** (terminal;
    `compensated` only when a compensation ran) → the probe plan is all-terminal (3
    completed, 1 cancelled) and rolls up **`partial`** as specified; the probe product
    order stays `inProgress` (no upstream signal for a terminal set with a cancelled item)
    and is documented as an open probe order. No `cancelWork` is invoked by the probe.
    *Rejected:* compensating the main order's item (the order closes `partial` and
    contradicts Act 4 completion); a probe-only pattern version declaring a `cancelWork`
    compensation step (the saga invoke payload carries no external ref, so the vendor
    answers `400`/`404`, never the claimed `409`; the compensation step also expands into
    an executable plan item that stays `pending` after compensation, so the probe plan
    stays `active`, and a shared pattern would schedule compensation items on the main
    order too); a second simulator failure on the main plan (same roll-up problem);
    pausing for a human click (breaks the one-command contract).
  Confirmed by `product-analyst` (m-5292) as the authoritative Act 3 flow; this revision
  aligns the mechanics with the delivered code (m-5293). No spec delta is affected.
- **D10 — Jeopardy leg uses the delivered orchestration producer with a `PT18S` timer.**
  The published pattern's `cosmos-activate` and `oso-activate` steps carry
  `jeopardyAfter: PT18S`, `pollInterval: PT5S` and `timeout: PT30M` (the wait timeout is
  `jeopardyAfter` when declared; the fallback poll interval is the step's `pollInterval`
  or 60 s when undeclared; the wait timer starts when the callback is created just before
  the invoke). `PT12S` is rejected because happy-path callbacks land ≈ 11–13 s after
  accept and the timer would fire on healthy items. On the main order, OSO is set to
  `late-callback` with `callbackDelayMs: 25000`: a healthy OSO work completes at ≈ 11 s
  but its callback is due ≈ 36–38 s — after the 18 s timer; the durable wait times out at
  the timer, raises `PlanJeopardyRaisedEvent` and falls back to polling via the authored
  `getWorkStatus`/status mapping, which confirms the completed work at ≈ 23 s (clearing
  jeopardy and emitting `PlanJeopardyClearedEvent`), and the late callback arrives at an
  already-completed correlation row (duplicate → 200 no-op). Cosmos' failing `site-c`
  item uses the same timer → poll path for its fallout (D9(a)). Project-management's
  delivered `component=orchestration` consumer (`galaxy-eventhub-project-management-orch`)
  sets the item and recomputes milestone jeopardy, publishing `MilestoneStateChangeEvent`
  (A7). *Rejected:* `PT12S` (fires on healthy happy-path items); the seeded forward-seam
  signal of `docs/demo/add-project-management-core.md` step 4 (A7 says it is not needed;
  the real producer is driven instead).
- **D11 — One command, no interactive pause by default; an optional `--hold-dead-letter`
  shows the confirmation in the local Studio.** Default run: every leg including the
  API redrive is automatic and asserted, exit 0 only if all held. `--hold-dead-letter`
  stops after seeding and asserting the listing, prints the local Studio link, waits
  (bounded) for the operator to confirm redrive in the Studio UI, then asserts via the
  API that the message left the list. *Rejected:* always pausing (breaks unattended
  runs and tests).
- **D12 — Exit codes and restoration.** Exit `0` all assertions held; `1` an assertion
  failed; `2` configuration/prerequisite error (missing outputs, sign-in failure, URL
  guard refusal, overall timeout). `finally` always resets the simulators and restores
  the CPQ template row; a failed restore makes the exit non-zero with a clear message.
  *Rejected:* leaving the environment switched to a scripted scenario (e.g.
  `partial-failure`, `late-callback`, `rejection-after-accept`) or a `callbackUrl: null`
  or the template pointed at the draft spec.
- **D13 — Run-suffixed catalog artifacts, idempotent re-run, no delete.** Catalog,
  pattern and rule artifacts carry a run suffix (like the capability-routing smoke);
  registry entries, mappings, simulator config and the hub listener are ensured
  idempotently (409 `AlreadyRegistered` reuses the existing active registration;
  matching mappings skip; drift creates a new mapping version and activates it). Cleanup
  is operator-run and documented, as there are no DELETE routes for patterns/rules.
  *Rejected:* deleting/recreating per run (no routes; risks breaking other demo data).
- **D14 — Tests use local doubles; the live dev run is operator-recorded.** Studio
  component tests (fake clients, existing `renderStudioProviders`/`fakeStudioClients`
  helpers); the local integration test drives the script through injectable HTTP/AWS
  seams against an in-process fake management API **and** the delivered event-hub WSGI
  harness (`tests/contract/event_hub_wsgi.py`) for list/inspect/redrive; the e2e spec is
  gated and drives the view against a mocked/local API; leg 5 and `perf` are an
  operator-gated run (automatic deployment is off) recorded in the change's factory
  records. *Rejected:* claiming hosted proof (A9 forbids); live network in unit tests.
- **D15 — Measurable budgets and inheritance.** Run-duration, request-count, jeopardy
  timing, view request-count and poll-interval budgets as tabled under NFRs below; the
  smoke's perf budgets and leg 5 assertions are inherited unchanged.

## Risks / Trade-offs

- **[The compensation probe leaves a `partial` probe plan and an open `inProgress` probe
  order on the board]** → the script prints the probe order id and the demo guide explains
  the probe; the one-site probe's failed `cosmos-activate` leaf ends `cancelled` (empty
  saga) and the 4-item probe plan rolls up `partial` (3 completed, 1 cancelled)
  deterministically; the probe order stays `inProgress` (documented open probe order);
  re-running the script leaves another run-suffixed probe (documented cleanup).
- **[A signed failure callback never fails an item — relying on it would leave the failed
  work waiting]** → the failure and probe legs suppress callbacks on the failing simulator
  (`callbackUrl: null`) and rely on the delivered wait timeout → raise-jeopardy → `/poll`
  path with the authored status mapping (vendor `failed` → `failed`); the script asserts
  the fallout task's `failureReason` `polling reported failure`, and a config drift fails
  the leg (exit `1`).
- **[A non-`callSystem` pattern step (`fanOut`, `waitForEvent`, `manualTask`, `approval`,
  `timer`, `compensation`) would expand into an executable plan item and fall out]** → the
  published pattern declares only `callSystem` steps; per-site fan-out is the
  decomposition's `multiplicity: perSite`; the milestone is a named `callSystem` step with
  `ponr: true`; no compensation step is declared; the dry run asserts 4 items per site
  and the integration test asserts every step is `callSystem`.
- **[The draft-refusal leg re-points the shared CPQ template row, which could point at a
  draft spec if the script is killed mid-leg]** → the script restores the template in
  `finally`; the runbook carries the exact DynamoDB restore command; re-running the
  script restores it too.
- **[A non-`happy-path` scenario or a `callbackUrl: null` left behind breaks later
  demos]** → the legs set `callbackUrl: null` on cosmos during the failure/probe runs and
  `late-callback` on OSO; `finally` calls `POST /_sim/<sys>/reset` (restores defaults but
  preserves `callbackUrl`) and then re-sets `callbackUrl` to the hub receiver on both
  simulators; the runbook documents the manual reset and the config restore.
- **[Jeopardy timing flakiness (timer vs simulator progression)]** → `jeopardyAfter`
  `PT18S` sits above the happy-path callback arrival (≈ 11–13 s) and below the injected
  `late-callback` due time (25 000 ms → ≈ 36–38 s); `pollInterval` `PT5S`; the script
  polls for the raise (≤ 20 s) and the clear (≤ 60 s) with bounded timeouts, and a
  timeout fails the run with the last observed projection, never a false exit 0.
- **[Registration drift (entry exists with older operations/mappings)]** → the script
  compares live entry/mapping state and PATCHes (new immutable version) or creates a new
  mapping version and activates it; idempotent on re-run.
- **[Smoke leg 5/perf needs `cosmos`/`oso` as registry ids and their simulator control
  bases]** → ids must be exactly `cosmos` / `oso` (A3; the smoke maps `sim_control_bases`
  by those keys); the entries expose `activateWork` with `completion: callback` so
  `resolve_system` selects it.
- **[The DLQ seed and redrive leave a copy in the listener's source queue]** → the
  listener has no consumer; the copy expires by 4-day retention; the dead-letter list is
  empty after redrive; documented.
- **[Hosted Studio shows the notice, not data, until row 33 merges]** → intended and
  stated in the demo guide and runbook (A9, SV-5); the demo uses a locally run Studio
  through the Vite dev proxy.
- **[Dead-letter body rendered unsafely]** → body is rendered as text (no
  `dangerouslySetInnerHTML`), event type parsed defensively with an unknown placeholder;
  a security test asserts the absence of markup injection.
- **[Role-gate depends on token claims that may lag]** → the UI gate is a convenience;
  the API's Cedar decision fails closed (403 → AccessRefused) and is tested.
- **[A run-suffixed catalog artifact references a retired/old pattern version]** →
  artifacts are created fresh each run (new product spec → new CFS → new pattern →
  new rule) so no stale reference exists; the runner reuses the latest active rule only
  when the run suffix matches.

## Migration Plan

1. **No data migration, no schema change, no infrastructure change.** The change
   deploys as a rebuilt Studio bundle through the existing `release.mjs apply --target=dev`
   path (pre-approved); the hosted Studio then renders the dead-letter route with the
   **not-configured notice** until row 33 sets its runtime-config address and forwarding.
2. **Configuration step (operator):** after the deploy, run
   `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py` (with boto3 in the
   uv environment). The script performs the idempotent registration, simulator callback
   wiring, CPQ template alignment, catalog/pattern/rule creation (the `callSystem`-only
   pattern of D9/D10) and Acts 1–4, and restores simulator scenarios, callback URLs and
   the template in `finally`. Re-running is safe.
3. **Local Studio for the dead-letter view:** start Studio with
   `VITE_EVENT_HUB_API_BASE_URL=/` and the dev proxy target env var set to the dev event
   hub origin (`npm run dev -w apps/studio`; port 5174), then open
   `http://localhost:5174/operations/dead-letter` as `galaxy-admin` (or an
   `eventOperator` user).
4. **Leg 5 and `perf`:** after registration, run
   `AWS_PROFILE=aws-toolkit python3 scripts/smoke_capability_routing.py --legs 5,perf`
   (unchanged); record p50/p95/p99 and pass/fail in the change's factory records and
   summarise in `docs/runbooks/walking-skeleton-demo.md`.
5. **Rollback:** revert the Studio change and redeploy the previous bundle; the
   configuration is data (registry entries, mappings, catalog/pattern/rule rows in
   DSQL; the CPQ template row; simulator config). Simulator state is cleared by
   `POST /_sim/<sys>/reset`; the hub listener can be unregistered with
   `DELETE /hub/{id}`; created catalog artifacts have no DELETE route and remain as
   identifiable run-suffixed demo data (documented cleanup / teardown of the dev stacks
   follows `docs/runbooks/deploy-dev.md` §5).

## Open Questions

- Whether `assign-projects-through-user-groups` (row 33) lands before a given demo date
  — does not change this design; the hosted Studio notice is documented either way.
- Pattern step ids, labels, `jeopardyAfter`/poll/retry values and simulator scenario
  choices are fixed by the Detailed design (pattern `pilot-check`, `cosmos-activate`,
  `oso-activate`, `service-live`; `PT18S`, `PT5S`, `PT30M`; `partial-failure` with seed
  `demo-seed-1` for the main order; `rejection-after-accept` for the probe;
  `late-callback` 25 000 ms on OSO) and were verified against the delivered code
  (m-5293 C-1..C-6); they hold while the budgets in NFRs hold.
- The Act 3 compensation/retry reconciliation (D9) was confirmed by `product-analyst`
  (m-5292) as the authoritative Act 3 flow; this revision aligns its mechanics with the
  delivered code (Context; D9(b): the probe item ends `cancelled` via the empty saga, not
  `compensated` via `cancelWork`; D9(a) and Flow 3: fallout comes from the wait timeout →
  poll fallback, not from a failure callback). No spec delta is affected.

## High-level design

### Component view

Green = new code or config created by this change; yellow = changed code; blue =
existing component configured (data/registry) by this change; grey = existing and
unchanged (consumed).

```mermaid
flowchart LR
  subgraph local["Operator workstation (local)"]
    demo["scripts/demo-walking-skeleton.py (NEW)"]
    studio_local["Locally run Studio :5174 (CHANGED: dead-letter route, event-hub client, env)"]
    proxy["Vite dev proxy /tmf-api/event (NEW, dev server only)"]
  end
  subgraph hosted["Hosted apps (EXISTING, unchanged)"]
    studio_hosted["Hosted Galaxy Studio (EXISTING; dead-letter not-configured notice until row 33)"]
    portal["Hosted Project Portal (EXISTING)"]
  end
  subgraph comps["Component APIs, us-east-2 (EXISTING; consumed and configured)"]
    pc["product-catalog (CONFIGURED: product specs)"]
    sc["service-catalog (CONFIGURED: CFS, pattern, rule)"]
    po["product-ordering"]
    so["service-ordering"]
    orch["orchestration"]
    ih["integration-hub (CONFIGURED: cosmos and oso entries, mappings)"]
    pm["project-management"]
    eh["event-hub (TMF688 hub and deadLetter)"]
    id["identity-access, Cognito, Cedar"]
  end
  subgraph sims["Simulators (EXISTING; configured via delivered control APIs)"]
    cpq["CPQ simulator (CONFIGURED: template row, scenario)"]
    cosmos["Cosmos simulator (CONFIGURED: registry id cosmos, callbackUrl)"]
    oso["OSO simulator (CONFIGURED: registry id oso, callbackUrl)"]
  end
  subgraph data["Existing data and messaging (EXISTING)"]
    bus["EventBridge bus galaxy-events"]
    queues[("SQS delivery queues and DLQs")]
    dsql[("Aurora DSQL")]
    ddb[("DynamoDB: callback correlation, idempotency, simulator state")]
    sm[("Secrets Manager")]
  end
  demo --> pc
  demo --> sc
  demo --> po
  demo --> so
  demo --> orch
  demo --> ih
  demo --> pm
  demo --> eh
  demo --> id
  demo --> cpq
  demo --> cosmos
  demo --> oso
  demo --> ddb
  demo --> sm
  demo --> queues
  studio_local --> proxy
  proxy --> eh
  studio_local --> orch
  studio_local --> pc
  studio_local --> sc
  studio_local --> id
  studio_hosted --> orch
  portal --> pm
  cpq --> po
  po --> bus
  so --> bus
  orch --> bus
  pm --> bus
  eh --> bus
  bus --> queues
  queues --> so
  queues --> orch
  queues --> pm
  orch --> ih
  ih --> cosmos
  ih --> oso
  cosmos --> ih
  oso --> ih
  orch --> dsql
  ih --> dsql
  po --> dsql
  so --> dsql
  pm --> dsql
  eh --> dsql
  orch --> ddb
  ih --> ddb
  ih --> sm
  eh --> ddb
  classDef new fill:#d2f5d6,stroke:#2e7d32
  classDef changed fill:#fff4cc,stroke:#b26a00
  classDef configured fill:#e3f2fd,stroke:#1565c0
  classDef existing fill:#f3f3f3,stroke:#666
  class demo,proxy new
  class studio_local changed
  class pc,sc,ih,cpq,cosmos,oso configured
  class studio_hosted,portal,po,so,orch,pm,eh,id,bus,queues,dsql,ddb,sm existing
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability (spec folder) | Change type |
|---|---|---|---|---|
| `apps/studio` | Dead-letter view (list/inspect/confirmed redrive), event-hub client, `VITE_EVENT_HUB_API_BASE_URL`, `eventOperator` role vocabulary and `RoleGate`, dev proxy for `/tmf-api/event`, component tests | consumes TMF688 `deadLetter` under `/tmf-api/event/v4` | `studio` | **changed** (only app changed) |
| `scripts/demo-walking-skeleton.py` | One-command Act 1–4 orchestration of the delivered APIs, assertions, deep links, restoration, exit codes | calls TMF620/633/622/641/701/TMF688 + integration-hub management + simulator control APIs | not a component (demo harness) | **new** |
| `integration-hub` | Registry systems `cosmos` / `oso` (operations, mappings, api-key secret ref, adopted callback-hmac secret), active JSONata mappings, callback receiver `/callbacks/{systemId}` | `integrationSystem`, `mapping` (management API `/tmf-api/integrationHubManagement/v5`); southbound TMF652/TMF640 where supported | `integration-hub` | configured via API |
| `simulators` (cosmos, oso, cpq) | Targets of `activateWork` (callback, external refs), `getWorkStatus`, `cancelWork`, `listWork`; callback results are data only (a failure callback never fails an item; `/poll` reports a failed work); callback URL and scenario switches; CPQ template row; signed callbacks | vendor-like `/v1/workOrders`, `/v1/provisioningJobs`, `/v1/workOrderCancellations`, `/v1/provisioningJobCancellations`; control `/_sim/<sys>/*` | `simulators` | configured via API + template row (data) |
| `product-catalog` | Product specification declared (archetype + modifiers), `draft → test → active`; one throwaway draft spec for the refusal leg | TMF620 `productSpecification` | `product-catalog` | consumed |
| `service-catalog` | CFS spec, published `callSystem`-only fulfillment pattern (dry-run gate, steps `pilot-check`, `cosmos-activate`, `oso-activate`, `service-live`; `PT18S`/`PT5S`/`PT30M`), active decomposition rule with `multiplicity: perSite` (per-site fan-out), pattern attach | TMF633 `serviceSpecification`, `decompositionRule`, `fulfillmentPattern` (custom resource) | `service-catalog`, `fulfillment-patterns` | consumed / configured |
| `product-ordering` | Accepts the CPQ order idempotently (`externalId`/`Idempotency-Key`), validates against the active catalog version, refuses a draft reference, rolls up state | TMF622 `productOrder` | `product-ordering` | consumed |
| `service-ordering` | Decomposition per site from `ProductOrderCreateEvent`; `ServiceOrder` TMF641 states/events | TMF641 `serviceOrder`, `POST /decomposition`, `GET /decomposition/{productOrderId}` | `service-ordering` | consumed |
| `orchestration` | Builds the plan from the pattern; plan coordinator; one durable execution per plan item; callbacks with polling fallback; jeopardy timer; fallout task; retry/compensate control callbacks; projections | TMF701 `processFlow`, `job`, `orderStatus`, `falloutTask` (`/tmf-api/processFlowManagement/v4`), `POST /planBuildingTrigger` | `orchestration` | consumed |
| `project-management` | Customer project, sites, milestones from order events; milestone jeopardy via the delivered orchestration consumer | TMF701/TMF697/TMF646 shapes + `customerProject`, `projectSite`, `milestone` | `project-management` | consumed |
| `event-hub` | TMF688 hub registration (`sqs:walking-skeleton-demo`), delivery queues/DLQ, live dead-letter list/inspect, idempotent audited redrive | TMF688 `hub`, `deadLetter`, `redriveDeadLetter`, `/tmf-api/event/v4` | `event-hub` | consumed |
| `identity-access` | Cognito sign-in (admin, PM), `eventOperator` group/role, Cedar actions `listDeadLetter`/`retrieveDeadLetter`/`redriveDeadLetter` | TMF672 roles; Verified Permissions Cedar | `identity-access` | consumed |
| `apps/project-portal` | Shows the project, sites, milestone, jeopardy and completion from the delivered projections (no-live leg) | reads `project-management` API | `project-portal` | unchanged (consumed) |
| Hosted Studio | Serves the rebuilt Studio; dead-letter route renders the **not-configured notice** (no event-hub address in its runtime config) | — | `studio` | unchanged hosting (row 33 owns forwarding) |

### Key flows

#### Flow 1 — One command: preflight, registration and Act 1–2 (sync path)

```mermaid
sequenceDiagram
    autonumber
    participant O as Operator
    participant D as Demo script (NEW)
    participant AWS as Stack outputs, Secrets Manager, SQS
    participant IH as Integration hub
    participant EH as Event hub
    participant SIM as Cosmos and OSO simulators
    participant CAT as Product and service catalog
    participant CPQ as CPQ simulator
    participant PO as Product ordering
    O->>D: AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py
    D->>AWS: read stack outputs (URL guarded) and admin/PM passwords (in memory)
    D->>D: Cognito sign-in as galaxy-admin (and galaxy-pm for Act 4 reads)
    D->>AWS: mirror galaxy/dev/&lt;sys&gt;-simulator/api-key into galaxy/dev/integration-hub/registry/&lt;sys&gt;/api-key
    D->>IH: GET integrationSystem/cosmos and /oso, then ensure entries and mappings (GET, POST, PATCH merge-patch)
    IH-->>D: 200/201 entries with operations and active mappings (save-time validation ran)
    D->>SIM: PUT /_sim/&lt;sys&gt;/config {callbackUrl: IntegrationHub/callbacks/&lt;sys&gt;}, POST reset
    SIM-->>D: 200 config (callbackUrl preserved by reset later)
    D->>AWS: DynamoDB update tpl-ott-dia-3site template row (spec id, customer-a)
    D->>CAT: Act 1 create product spec, PATCH test then active; create CFS, attach pattern; create pattern, dryRun, PATCH test then published; create rule active
    CAT-->>D: 201/200 each resource (dry-run gate satisfied before publication)
    D->>EH: POST /tmf-api/event/v4/hub callback sqs:walking-skeleton-demo query component=orchestration
    EH-->>D: 201 (or 409 AlreadyRegistered reused via GET /hub?state=active)
    D->>CPQ: PUT scenario happy, POST /_sim/cpq/submissions {channel: sync}
    CPQ->>PO: TMF622 POST /productOrder (validated against the active spec)
    PO-->>CPQ: 201 acknowledged (order id)
    CPQ-->>D: submission completed with orderId
    D->>PO: duplicate submission (same externalId) returns the original order
    D->>AWS: re-point template to draft spec; submit; PO refuses 400 InvalidInput naming draft state; restore template
    D->>D: assert Act 1 and Act 2 results, print the order id and deep links
```

#### Flow 2 — Act 3–4 asynchronous path: decomposition, plan, durable items and projections

The published pattern is **`callSystem`-only** (Context; m-5293 C-2): every pattern step
expands into an executable plan item, and the durable execution treats every item as a
`callSystem` call. Per-site fan-out is the decomposition's `multiplicity: perSite` — one
service-order item per site — not a `fanOut` step. Per site the plan has four items:
`pilot-check` (cosmos `listWork`, sync), `cosmos-activate` (cosmos `activateWork`,
callback), `oso-activate` (oso `activateWork`, callback), and the named milestone step
`service-live` (sync, `ponr: true`, depends on `oso-activate` only, making
`cosmos-activate` a leaf). The three-site main order therefore has 12 plan items. The
happy-path callbacks are shown here; the demo's scripted scenarios are in Flow 3.

```mermaid
sequenceDiagram
    autonumber
    participant D as Demo script
    participant PO as Product ordering
    participant B as Event bus and SQS queues
    participant SO as Service ordering
    participant OC as Orchestration coordinator
    participant X as Plan-item durable execution
    participant IH as Integration hub
    participant SIM as Cosmos and OSO simulator
    participant PM as Project management
    participant UI as Studio and Portal projection reads
    PO->>B: ProductOrderCreateEvent (outbox)
    B->>SO: delivery queue component=product-ordering
    SO->>SO: decompose per site, multiplicity perSite -> 3 service order items (site-a, site-b, site-c)
    SO->>B: ServiceOrderCreateEvent
    B->>OC: delivery queue component=service-ordering
    OC->>OC: build plan from the callSystem-only pattern: 4 items per site, 12 items for 3 sites
    OC->>B: OrchestrationPlanCreateEvent and PlanItemStateChangeEvent (outbox)
    OC->>X: async invoke the 3 ready pilot-check items, name planItemId-g-generation-a-attempt
    X->>X: load-context (mapped payload serviceOrderItemId, siteId, serviceCharacteristic)
    X->>IH: invoke listWork (sync, mapped body, idempotency key planItemId-a-attempt)
    IH->>SIM: GET /v1/workOrders?siteRef=... with X-Api-Key
    SIM-->>IH: 200 collection
    IH-->>X: 200 -> complete-item
    OC->>X: start cosmos-activate and oso-activate per site (pilot-check completed)
    X->>IH: invoke activateWork (callback, mapped vendor body, idempotency key planItemId-a-attempt)
    IH->>SIM: POST /v1/workOrders or /v1/provisioningJobs with X-Api-Key
    SIM-->>IH: 201 external ref (workOrderId / provisioningJobId)
    IH-->>X: accepted with external ref
    X->>IH: wait_for_callback (timeout = jeopardyAfter PT18S, callback correlation stored)
    SIM->>SIM: status progression about 9 to 13 seconds
    SIM->>IH: signed callback HMAC-SHA256 POST /callbacks/systemId
    IH->>X: resolves the durable wait exactly once
    X->>X: complete-item (clears a raised jeopardy flag)
    X->>OC: PlanItemCompleted (outbox)
    OC->>B: PlanItemStateChangeEvent; service-live starts when oso-activate completes
    X->>IH: invoke service-live listWork (sync) -> complete-item (named milestone step, ponr)
    OC->>B: order rollup events including ProductOrderStateChangeEvent
    B->>PM: component=orchestration events including milestone events
    PM->>B: MilestoneStateChangeEvent
    D->>UI: poll projections orderStatus, processFlow, job, falloutTask, milestone
    UI-->>D: projection rows (never execution history)
    D->>D: assert 12 jobs, item states, order completed, milestone achieved, exit 0
```

#### Flow 3 — Failure path: jeopardy, poll-driven fallout retry and the compensation probe

A signed failure callback is stored as data only and never fails an item (Context;
C-1); every failure in this flow reaches fallout through the wait timeout →
`raise-jeopardy` → the `/poll` fallback, with callbacks suppressed on the failing
simulator (`callbackUrl: null`). The probe's failing `cosmos-activate` is a leaf and no
compensation step is declared, so `compensate` runs an empty saga and the item ends
`cancelled` (C-3/C-4); the probe's one failing site uses `rejection-after-accept`, which
fails every accepted work, while the main order's single failing site (`site-c`) comes
from `partial-failure` with seed `demo-seed-1` (C-5).

```mermaid
sequenceDiagram
    autonumber
    participant D as Demo script
    participant SIM as Cosmos or OSO simulator
    participant X as Plan-item durable execution
    participant OC as Orchestration coordinator
    participant B as Event bus and SQS queues
    participant PM as Project management
    participant UI as Projections read by script and Studio
    Note over D,SIM: Jeopardy leg on the main order (OSO late-callback; PT18S wait timer, PT5S poll)
    D->>SIM: PUT /_sim/oso/config {scenario: late-callback, callbackDelayMs: 25000}
    X->>X: wait_for_callback times out at jeopardyAfter PT18S -> raise-jeopardy (outbox)
    X->>B: PlanJeopardyRaisedEvent
    B->>PM: component=orchestration consumer sets item jeopardy, recomputes milestone jeopardy
    PM->>B: MilestoneStateChangeEvent (jeopardy true, reason names the order item)
    X->>SIM: poll fallback every PT5S through hub /poll and the authored status mapping
    SIM-->>X: work completed at about 11 s; poll confirms completed at about 23 s
    X->>OC: PlanItemCompleted, complete-item clears the jeopardy flag
    OC->>B: PlanJeopardyClearedEvent
    B->>PM: consumer clears the milestone jeopardy
    PM->>B: MilestoneStateChangeEvent (jeopardy cleared)
    SIM->>X: late callback arrives at about 36 to 38 s -> completed correlation row -> 200 no-op
    D->>UI: assert item waiting + jeopardy true within 20 s, then cleared; milestone true then false
    Note over D,SIM: Fallout retry leg on the main three-site order (cosmos partial-failure, callbacks suppressed)
    D->>SIM: PUT /_sim/cosmos/config {scenario: partial-failure, callbackUrl: null, callbackDelayMs: 500}
    SIM-->>X: site-a and site-b work completes; site-c work fails in flight at about 9 s (callback suppressed)
    X->>X: wait times out at PT18S -> raise-jeopardy -> poll every PT5S via hub /poll
    SIM-->>X: status mapping maps vendor failed -> failed -> _handle_fallout
    X->>B: one transaction: item fallout, one open fallout task, PlanItemFalloutEvent
    X->>X: wait-for-operator callback (failureReason polling reported failure, attempts 1)
    D->>OC: GET /falloutTask?state=open&orderId -> exactly one task (site-c cosmos-activate)
    D->>UI: PM milestone reads jeopardy true while the item is in fallout
    D->>SIM: PUT /_sim/cosmos/config {scenario: happy-path, callbackDelayMs: 500, callbackUrl: hub/callbacks/cosmos}
    D->>OC: POST /falloutTask/{id}/actions {action: retry} with Idempotency-Key
    OC->>X: retry control callback
    X->>X: retry-item attempt 2, re-invoke the failed step with idempotency key itemId-a2-r1
    SIM-->>X: new work accepted and completes by signed callback
    X->>OC: PlanItemCompleted; all 12 items completed, plan and order completed
    D->>UI: assert site-c item completed at attempt 2, plan completed, order completed
    Note over D,SIM: Compensation probe (single-site API-direct TMF622 order, rejection-after-accept)
    D->>SIM: PUT /_sim/cosmos/config {scenario: rejection-after-accept, callbackUrl: null}
    D->>OC: probe order decomposes and builds a 4-item plan on site-probe
    SIM-->>X: probe oso-activate and service-live complete; probe cosmos-activate work fails in flight
    X->>X: wait times out at PT18S -> raise-jeopardy -> poll PT5S reports failed -> fallout
    X->>B: PlanItemFalloutEvent (probe), one open fallout task, waits for operator
    D->>OC: POST /falloutTask/{probeTask}/actions {action: compensate} with Idempotency-Key
    OC->>X: compensate control callback
    X->>X: _run_compensation with an empty compensation list -> compensate-finalize sets cancelled
    X->>B: PlanItemStateChangeEvent (cancelled); 3 completed and 1 cancelled -> probe plan partial
    D->>UI: assert probe item cancelled, probe plan partial, probe order inProgress
    D->>SIM: finally reset simulators and re-set callbackUrl to the hub receiver
```

#### Flow 4 — Studio dead-letter view: list, inspect, confirmed redrive and failures

```mermaid
sequenceDiagram
    autonumber
    participant U as Event operator or admin (browser)
    participant S as Locally run Studio (CHANGED)
    participant P as Vite dev proxy /tmf-api/event
    participant EH as Event hub TMF688 deadLetter
    U->>S: open /operations/dead-letter as eventOperator or admin
    alt role not held
        S-->>U: AccessRefused naming eventOperator and admin, zero requests
    else no address configured (VITE_EVENT_HUB_API_BASE_URL empty)
        S-->>U: not-configured notice, no request, no empty list
    else configured
        S->>P: GET /tmf-api/event/v4/deadLetter (Bearer token, X-Correlation-Id)
        P->>EH: forward same request (dev only, HTTPS execute-api target)
        alt 200 with messages
            EH-->>S: DeadLetterMessage list (consumerId, messageId, receive count, body)
            S-->>U: list rows with event type from body.detail.type (unknown placeholder if unparseable)
            U->>S: open detail
            S->>EH: GET /deadLetter/{id}
            EH-->>S: 200 body rendered as text, or 404 leads to not-found naming the id
            U->>S: open redrive confirmation (keyboard operable)
            alt confirmed
                S->>EH: POST /deadLetter/{id}/redrive, Idempotency-Key only, no body
                alt 200
                    EH-->>S: RedriveResult (messageId, consumerId, eventId, redrivenAt)
                    S->>EH: refresh list, message leaves it
                else 404 NotFound (already redriven) or 403 or 5xx
                    EH-->>S: TMF Error with reason, message, correlation id
                    S-->>U: refusal banner (reason, message, correlation id) and list refresh
                else network failure
                    S-->>U: error without correlation id and list refresh
                end
            else dismissed
                S-->>U: no request, message stays listed
            end
        else 403 refusal
            EH-->>S: 403 TMF Error
            S-->>U: access refused with reason and correlation id, no data
        else 503 or network failure
            EH-->>S: failure (correlation id if present)
            S-->>U: error state with retry action that re-reads the list
        end
    end
```

### Events and interfaces

No event, envelope, contract or channel is added or changed. The demo exercises the
delivered events and registers one demo listener.

| CloudEvents `type` | Producer | Consumers (delivered registration) | Purpose in this change |
|---|---|---|---|
| `galaxy.product-ordering.ProductOrderCreateEvent` | product-ordering | service-ordering (`component=product-ordering`), project-management | triggers per-site decomposition and project/site/milestone creation (Act 2–4) |
| `galaxy.product-ordering.ProductOrderStateChangeEvent` | product-ordering | project-management, status projections | order state roll-up asserted in Act 2/Act 4; also the event type of the studio spec's `dl-1` fixture |
| `galaxy.service-ordering.ServiceOrderCreateEvent` | service-ordering | orchestration (`component=service-ordering`) | triggers plan building (Act 3) |
| `galaxy.service-ordering.ServiceOrderStateChangeEvent` | service-ordering | project-management; upstream roll-up | TMF641 state roll-up asserted in Act 3 |
| `galaxy.orchestration.OrchestrationPlanCreateEvent` | orchestration | coordinator, Studio plan projection | plan exists in projections |
| `galaxy.orchestration.PlanItemStateChangeEvent` | orchestration | coordinator (advance), Studio projection, project-management | plan graph item states; coordinate waiting/running/completed/compensated |
| `galaxy.orchestration.PlanItemFalloutEvent` | orchestration | Studio fallout projection, project-management, coordinator roll-up | fallout task; also the chosen body type of the seeded dead-letter message |
| `galaxy.orchestration.PlanJeopardyRaisedEvent`, `PlanJeopardyClearedEvent` | orchestration | project-management (`component=orchestration`) | item and milestone jeopardy raise/clear (Act 4; A7) |
| `galaxy.orchestration.PlanMilestoneReachedEvent` | orchestration | project-management, Studio projection | milestone achievement (Act 4) |
| `galaxy.project-management.MilestoneStateChangeEvent` | project-management | Portal projection | milestone state/jeopardy shown in the Portal (Act 4) |

**Demo listener:** `POST /hub` with `callback: sqs:walking-skeleton-demo`,
`query: component=orchestration` (Idempotency-Key required; one active registration per
consumer; a 409 reuses the existing active one). The hub provisions
`galaxy-eventhub-walking-skeleton-demo` (4-day retention) and
`galaxy-eventhub-walking-skeleton-demo-dlq` (14-day retention); the listener has no
consumer ESM. **One** EventBridge/CloudEvents body (an `orchestration` event, e.g.
`galaxy.orchestration.PlanItemFalloutEvent`) is placed directly into that DLQ via
operator SQS `SendMessage` (D8), listed and inspected through TMF688, then redriven
(`POST /deadLetter/{id}/redrive` with `Idempotency-Key`, no body) and observed to leave
the list; a re-submission with the same key returns the original 200.

**Interfaces (consumed, unchanged):** TMF620 `productSpecification`; TMF633
`serviceSpecification`, `fulfillmentPattern` (+ `dryRun`, lifecycle PATCH),
`decompositionRule`; TMF622 `productOrder`; TMF641 `serviceOrder`,
`POST /decomposition`, `GET /decomposition/{productOrderId}`; TMF701 `processFlow`,
`processFlow/{id}`, `job`, `orderStatus/{orderId}`, `falloutTask`,
`falloutTask/{id}/actions`, `POST /planBuildingTrigger`; TMF688 `hub`, `deadLetter`,
`redriveDeadLetter`; project-management `customerProject`, `projectSite`, `milestone`;
integration-hub management `integrationSystem`, `mapping` (+ `/versions`, `/activate`),
`POST /callbacks/{systemId}`; simulator control `/_sim/<sys>/config`, `/_sim/<sys>/reset`,
`/_sim/cpq/scenario`, `/_sim/cpq/submissions`, and the vendor paths listed above.

### Data ownership

| Data | Owner | Store | Read/updated in this change |
|---|---|---|---|
| Event subscriptions, redrive audit (`event_redrive_audit`) | event-hub | DSQL (`event_subscription`, `event_redrive_audit`) | hub registration via `POST /hub`; redrive via `POST /deadLetter/{id}/redrive` |
| Dead-letter queue contents | SQS (per active registration's DLQ), owned by event-hub delivery | SQS DLQ | **live read, not an index/projection** (hub design): `GET /deadLetter`, `GET /deadLetter/{id}`; redrive returns the message to the source queue |
| Delivery queues and rules | event-hub provisioning | SQS + EventBridge | created on registration (ensure-idempotent) |
| Integration registry entries/versions, JSONata mappings, operations | integration-hub | DSQL + secret ARNs | management API (configured by the script) |
| Product specifications/versions; service specs, patterns, decomposition rules | product-catalog, service-catalog | DSQL | APIs (Act 1) |
| Product orders; service orders and decomposition runs | product-ordering, service-ordering | DSQL | APIs (Act 2–3) |
| Plan, plan items, fallout tasks, status projections (`processFlow`, `job`, `orderStatus`, `falloutTask`) | orchestration | DSQL projections fed by events | projection reads by Studio and the script |
| Customer project, project sites, milestones | project-management | DSQL projections fed by events | projection reads by Portal and the script |
| Simulator run state, work records, scenario config, CPQ template row | simulators | DynamoDB state tables | control APIs (`/_sim/<sys>/*`), template row via operator DynamoDB update |
| Callback correlation, idempotency records | shared DynamoDB | delivered | internal to orchestration/integration-hub |
| Studio dead-letter view data | none — **no Studio-owned data** | React Query cache only | every value comes from the event-hub interface; refresh is a re-read |

**Derived views (read models):** Studio orders/plan graph/fallout queue
(orchestration projections), Portal project status (project-management projections),
and the dead-letter list (live read of the hub's DLQs; never cached server-side, never
stored in Studio).

### Integration

| System | Transport | Authentication | Simulator / test double behaviour |
|---|---|---|---|
| Demo script → component APIs (catalog, ordering, orchestration, project-management, event-hub, integration-hub) | HTTPS REST sync, `/tmf-api/...` base paths | Cognito access JWT (Bearer): `galaxy-admin` for setup and management calls, `galaxy-pm` for the scoped Act 4 read; URL guard only `https://*.execute-api.us-east-2.amazonaws.com` (local self-check override only) | Local integration test: in-process fake management API + the delivered event-hub WSGI harness (`tests/contract/event_hub_wsgi.py`) for list/inspect/redrive |
| Demo script → AWS (stack outputs, Secrets Manager, DynamoDB simulator state, SQS DLQ seed) | AWS SDK (boto3, lazy import) with the operator `aws-toolkit` profile | IAM profile of the operator; read-only secret access; DynamoDB item update; SQS SendMessage | moto/fake objects in tests; no credentials in tests |
| CPQ simulator → product-ordering | REST sync to the configured `targetUrl` (template-driven TMF622) | M2M/route per delivered product-ordering intake | CPQ control API (`scenario`, `submissions`), template row read-only (direct DynamoDB update) |
| Orchestration → integration-hub → Cosmos/OSO | REST sync invoke with JSONata request/response mappings; completion `callback` with `status` poll fallback (`/poll` runs at the step's `pollInterval`, 60 s when undeclared) | Registry entry `auth.type: api-key`, header `X-Api-Key`, secret ARN `galaxy/dev/integration-hub/registry/<sys>/api-key` | Simulator scenarios: `happy-path` (default and the retry leg); `partial-failure` with seed `demo-seed-1` on cosmos (site-a/site-b complete, **site-c fails**) with `callbackUrl: null` (callbacks suppressed, so the failure is observed only by polling); `late-callback` with `callbackDelayMs` 25 000 on OSO (work completes ≈ 11 s, callback due ≈ 36–38 s → `PT18S` timer raises jeopardy, `PT5S` poll confirms ≈ 23 s, late callback is a duplicate no-op); `rejection-after-accept` on cosmos with `callbackUrl: null` (the probe's single work fails); `reset` restores seeded defaults except `callbackUrl` (the script re-sets it to the hub receiver in `finally`) |
| Simulator → integration-hub callback receiver | HTTP POST `${IntegrationHub}/callbacks/<sys>` | HMAC-SHA256 with `galaxy/dev/integration-hub/registry/<sys>/callback-hmac` (adopted, not duplicated) | A callback result is stored as data only and never fails a plan item (only `/poll` reports a terminal failure); callback URL set via `PUT /_sim/<sys>/config` |
| Event hub ↔ consumers | EventBridge custom bus + SQS queues/DLQ (component rules) | Hub M2M publish; per-queue policies delivered | Seed one message into the demo listener's DLQ via SQS (operator credentials) |
| Locally run Studio → event hub | Browser → Vite dev server proxy `/tmf-api/event` (same-origin) → HTTPS execute-api | Caller's Cognito Bearer JWT forwarded unchanged; no CORS (dev proxy); proxy target guarded | Component tests with fake clients; e2e with Playwright route interception or a local stub API |
| Hosted Studio → event hub | **not present** until row 33 (CloudFront forwards `/tmf-api/event/*`, runtime config sets the address) | — | Runtime config currently omits it → not-configured notice |
| Integration-hub management API | HTTPS REST management calls | Cognito JWT (`galaxy-admin`); save-time validation (SSRF guard, secret-namespace check) | Fake management API asserting the save-time validation calls were reached |

**Test doubles needed:** (1) Studio fake clients for the event-hub paths (extend the
existing `fakeStudioClients` pattern with `GET /deadLetter`, `GET /deadLetter/{id}`,
`POST /deadLetter/{id}/redrive`); (2) an in-process fake management API for the script
(importable HTTP seam); (3) the delivered event-hub WSGI harness for the real
list/inspect/redrive handler with a fake SQS; (4) Playwright route interception for the
gated e2e; (5) the optional local Studio against the dev event hub through the Vite dev
proxy for the operator walkthrough.

### Agents and MCP

None. No MCP tool, AgentCore Gateway route, ADK agent, model profile, eval or tracing
change. The demo script calls the delivered REST APIs directly; the Studio view calls the
event-hub API through the generated `@galaxy/api-clients` event-hub client.

### Security

The security reviewer builds the threat model from this section.

**Trust boundaries**

| Boundary | Path | Authentication | Controls in this change |
|---|---|---|---|
| TB-1 Local browser → Vite dev proxy → dev event hub | `http://localhost:5174/tmf-api/event/*` → Vite dev server → `https://*.execute-api.us-east-2.amazonaws.com` | Caller's Cognito access JWT in `Authorization` (forwarded by the proxy) | Dev server only (not in the build), loopback host, proxy target guarded to https execute-api, no CORS, no caching; no secret in the bundle |
| TB-2 Hosted browser → CloudFront → event hub (row 33) | same-origin `/tmf-api/event/*` | Cognito JWT authorizer + Cedar fail-closed | **Not present in this change**: no address in runtime config → not-configured notice; forwarding belongs to row 33 |
| TB-3 Operator workstation (script) → management APIs and AWS | HTTPS execute-api + AWS SDK | Operator `aws-toolkit` profile (IAM) and Cognito JWT (`galaxy-admin`, `galaxy-pm`) | URL guard (`https://*.execute-api.us-east-2.amazonaws.com`, local override only via explicit flag); secrets read at runtime, in memory only, never printed; output carries ids and links only; exit codes never claim success on a failed step |
| TB-4 Integration hub ↔ simulators (exercised, delivered) | Hub invoke outbound; simulator callback inbound `POST /callbacks/<sys>` | `X-Api-Key` from registry-namespace secret; HMAC-SHA256 callback signature | Delivered paths unchanged; the script mirrors the api-key into the registry namespace and adopts the existing callback-hmac secret (no duplicate secret) |
| TB-5 Dead-letter message body → Studio view | API response body rendered in the browser | Only an authorized operator (Cedar `eventOperator` or `admin`) reaches the view | Body is untrusted text: rendered as a text node (no `dangerouslySetInnerHTML`), event type parsed defensively with an unknown placeholder, no markup interpretation, no URL built from the body |

**Authentication and authorization**

- Every request carries a Cognito access JWT (users) or the operator credentials for
  AWS; no anonymous endpoints are called.
- Cedar on the event-hub: `listDeadLetter`, `retrieveDeadLetter`,
  `redriveDeadLetter` are granted to `eventOperator`; `admin` rides `adminFullAccess`;
  `orderOperations` is **not** granted them. The Studio gate (`RoleGate` over
  `eventOperator` and `admin`) is a convenience and **fails closed with no read** when
  the role is missing; the API decision is the enforcement. This qualifies the
  planned-baseline studio cockpit dead-letter clause (A13).
- Management writes (registry, mappings, catalog, pattern, rule, hub listener) are
  authorized by the API's Cedar policy against the `galaxy-admin` token; the script
  performs them as `galaxy-admin`. The Act 4 project/site/milestone read uses
  `galaxy-pm` (assigned to `customer-a`) to prove the delivered scoped read.
- Redrive requires the `Idempotency-Key` header and no payload; the handler checks Cedar
  `redriveDeadLetter`, writes `event_redrive_audit` and fails closed on policy outage
  (503).

**Secrets (existing only; none created)**

- `galaxy/dev/<sys>-simulator/api-key` → read and mirrored by the script into
  `galaxy/dev/integration-hub/registry/<sys>/api-key` (the hub's `GetSecretValue` grant is
  prefix-scoped to the registry namespace); the value never appears in output, docs,
  tests or logs.
- `galaxy/dev/integration-hub/registry/<sys>/callback-hmac` → adopted by the registry
  entry (no duplicate).
- `galaxy/dev/identity/admin-user-password`, `galaxy/dev/identity/pm-user-password` →
  read at runtime for Cognito sign-in, in memory only.
- No secret in the Studio bundle: only the non-secret `VITE_EVENT_HUB_API_BASE_URL`; the
  `VITE_*KEY*` check of `orderOperationsSecurity.test.tsx` extends to the new view and
  the new env var.
- The Vite proxy target env var is non-`VITE_` and never bundled.

**Data classification**

| Data | Class | Handling in this change |
|---|---|---|
| Dead-letter body (EventBridge/CloudEvents event: ids, states, redacted reasons; hub secret guard rejects secret-shaped values) | Internal / confidential, operator-readable | Shown only to `eventOperator`/`admin`; rendered as text; no log of the body; no persistence |
| Product specs, service specs, patterns, rules | Internal | Created/read through APIs; printed as ids and names |
| Product/service orders, plan, fallout tasks, projections | Confidential customer project data | Read through projections; printed as ids and states |
| Customer project/site/milestone | Confidential customer project data | Read with the assigned PM token; printed as ids and states |
| Tokens, passwords, api keys, stack output values | Secret | In memory only; never printed, logged, committed or put in tests/docs; stack output URLs are endpoints only |

**Security controls to verify (for reviewers/tests):** URL guard rejects http,
non-`us-east-2` execute-api hosts, private/link-local/metadata addresses, credentials in
URLs; script never prints secrets (redaction test with sentinel values); no
`dangerouslySetInnerHTML`, no `localStorage`, no hand-written fetch in the new view;
`X-Correlation-Id` on every Studio request; `Idempotency-Key` present and body empty on
redrive; zero requests when not configured or role refused; Vite proxy config is dev-only
and target-guarded; hosted Studio shows the notice until row 33; docs carry no secret
values.

### Failure recovery

| Failure | Behaviour | Recovery |
|---|---|---|
| Any act assertion fails (HTTP status, projection value, timing) | the script prints the act/step, the failed expectation and the observed value (ids and states only, no secrets) and exits `1`; no later act runs | fix the cause and re-run — the run is idempotent (D13); the `finally` block has already restored simulators and the CPQ template |
| Configuration/prerequisite failure (missing stack output, URL guard refusal, sign-in failure, overall timeout) | exits `2` with the specific cause; nothing is claimed as passed | satisfy the prerequisite (deploy, `aws login --profile aws-toolkit`, outputs refresh) and re-run |
| A mid-run kill leaves the CPQ template pointed at the draft spec | the `finally` restore does not run on SIGKILL; orders referencing the draft spec are refused until restored | re-run the script (it re-points the template) or apply the runbook's DynamoDB restore command |
| A mid-run kill leaves a simulator scenario non-`happy-path` or cosmos `callbackUrl: null` | subsequent work accepts pick up the scenario, and cosmos callbacks stay suppressed until re-pointed (work still completes through polling, but the callback path is silent) | runbook commands: `POST /_sim/<sys>/reset` (restores seeded defaults, preserves `callbackUrl`), then `PUT /_sim/<sys>/config {"callbackUrl": "<hub>/callbacks/<sys>"}`; re-running the script resets and re-sets `callbackUrl` in `finally` |
| A failed work never reaches fallout because callbacks were not suppressed | the failure callback resolves the wait as a completion (a callback result is data only), so no fallout task appears and the act assertion fails (exit `1`) | the script always sets `callbackUrl: null` on the failing simulator for the leg and asserts the fallout task's `failureReason` `polling reported failure`; re-run after correcting the simulator config |
| A restore step in `finally` fails | the script prints the failing restore and its runbook command and exits non-zero even if every act assertion held | apply the printed runbook command |
| Jeopardy timer or callback/poll wait does not settle within the stage timeout | bounded wait expires; the script prints the last observed projection state and exits `1`; no false exit `0` | re-run (simulators are reset and the pattern is versioned); check the simulator control config and callback URL |
| Fallout retry does not resume the item | bounded wait expires with the item still `fallout`; the script prints the fallout task id and reason and exits `1` | retry the action with a new `Idempotency-Key` from the runbook/Studio, or re-run the script |
| Dead-letter message already redriven in `--hold-dead-letter` mode, or listing redrive 404 | the script asserts the message left the list; a 404 from the page's redrive is the view's refusal banner plus refresh (S12); the script does not fail on "already gone" unless the message never appeared | re-run the dead-letter leg (seed again) or redrive the leftover from the runbook |
| View listing/detail failure (503, network) | error state with correlation id (when the server sent one) and a retry action that re-reads; no data shown | retry in the view; if persistent, the event-hub API health is the operator's check |
| View redrive refusal (403, 404 NotFound, 5xx, network) | refusal banner with reason, message and correlation id (network: message without correlation id); the list is refreshed so a message that is no longer dead-lettered disappears | re-check the role (`eventOperator`/`admin`), or the message may have been redriven by another operator |
| Hosted Studio shows the not-configured notice | expected until row 33 merges (A9); no request is issued | use the locally run Studio through the Vite dev proxy for the demo; hosted proof is not claimed |
| Leg 5 / `perf` fails a budget or assertion | the smoke exits non-zero and its report names the failed check; nothing is marked passed | record the failure in factory records, route the cause to its owner (registration data or the component) and re-run after the fix |

### NFRs

| Budget | Target | Where asserted |
|---|---|---|
| One demo run wall clock | target ≤ 5 min typical; hard cap 8 min (`--timeout` default 480 s, per-stage waits bounded, e.g. 120 s) | script internal timer; integration test asserts the timeout config; operator record |
| Jeopardy leg timing | raised ≤ 20 s after the waiting step starts (`jeopardyAfter` `PT18S`); cleared ≤ 60 s after completion (`pollInterval` `PT5S`, poll confirms ≈ 23 s) | script polling deadlines; fails with the last observed projection on timeout |
| Fallout leg timing | fallout task readable ≤ 60 s after the order accepts / the failing step starts (wait timeout 18 s + poll 5 s + projection latency); retry completes the item ≤ 90 s after the action; probe plan `partial` ≤ 30 s after the compensate action | script polling deadlines |
| Demo request budget | first run ≤ 30 management calls for registration/listener/simulator config; whole first run ≤ 160 HTTP requests; re-run ≤ 90 requests (idempotent skips) | integration test counts requests against the fake |
| Dead-letter view requests | exactly 1 list request per load/retry/refresh; 0 redrive requests when dismissed; 0 requests when unconfigured or role refused; poll interval ≥ 30 000 ms (`FALLBACK_POLL_MS`) | Studio component tests (fake call log, fake timers) |
| Redrive command | 1 request per confirmation, `Idempotency-Key` header and no body; a duplicate confirmation sends the same key and causes no second effect | component test + event-hub WSGI harness test |
| Registration resources | 2 registry entries (`cosmos`, `oso`), 12 mappings (6 per system: activate request/response/status, getwork response, cancel request, listwork request), 1 hub listener, 1 DLQ seed message (removed by redrive) | integration test + demo assertions |
| Run artifacts and cleanup | run-suffixed catalog artifacts (≤ 6 per run: active + draft spec, CFS, pattern, rule, probe order) listed in the script output; cleanup by operator per runbook; simulator state cleared by reset; source-queue copy expires at 4-day retention | runbook, demo guide |
| Availability | no new runtime component; a failed step yields a non-zero exit and a clear message, never a false success; no retry loops beyond scripted bounded polling | script + tests |
| **Idle cost** | **0**: no new AWS resource, no hourly charge, nothing provisioned; the change adds no always-on component. Existing fixed charge (WAF web ACL ≈ 8 USD/month, ADR-0048) is pre-owned and unchanged; demo runs pay only per-request/per-storage use of existing services | design constraint; no infra diff in the change |
| Inherited perf budgets (smoke `perf`, unchanged) | resolution p95 ≤ 250 ms / p99 ≤ 500 ms; capability/adapter/route CRUD p95 ≤ 500 ms / p99 ≤ 1000 ms; manual-task read p95 ≤ 300 ms; completion p95 ≤ 700 ms / p99 ≤ 1500 ms; plan build p95 overhead ≤ 500 ms for 10 contexts; 1 resolution per distinct (capability, context), 0 on duplicate trigger | operator run of `scripts/smoke_capability_routing.py --legs 5,perf`; recorded in factory records and runbook |
| Inherited leg 5 assertions (unchanged) | route by context resolves to adapter A; unmatched capability creates exactly 1 manual task with 0 outbound calls (simulator `workRecords` delta 0); retry/new rule/vendor swap behaviour | same operator run |

### AWS fit (AGENTS.md §7)

- **Region `us-east-2` only**: every endpoint the script and Studio call is
  `*.execute-api.us-east-2.amazonaws.com`; no resource in any other Region (the existing
  CloudFront/WAF in `us-east-1` is untouched).
- **No new AWS resource at all** (PROPOSAL › Impact, A1, A9, A11): no CDK change, no
  IAM change, no cdk-nag impact, no new secret, table, bucket, queue, function or
  AppSync API. The demo listener's queue, DLQ and rule are created by the delivered hub
  registration; the simulator state tables and secrets already exist.
- **No VPC, NAT, VPN, Direct Connect, Transit Gateway, IAM Identity Center**; **no
  banned services** (no MSK, Kinesis, MQ, ElastiCache, Neptune, MemoryDB). Services
  exercised: API Gateway HTTP APIs, Lambda (delivered), EventBridge, SQS, DynamoDB,
  Aurora DSQL, Secrets Manager, Cognito, Verified Permissions, S3 + CloudFront (existing
  hosting), Vite dev server (local only).
- **Free-plan safe**: no service on the Free-plan exclusion list is added.
- **No cross-Region feature**; **no always-on/hourly charge** (idle cost 0).
- **Dependencies**: no new npm or Python dependency; `apps/studio` uses its existing
  `@galaxy/api-clients` generated event-hub client, `@tanstack/react-query`,
  `@tanstack/react-router` and `@galaxy/ui-kit`; the script uses the stdlib plus lazy
  `boto3` like the sibling demo scripts. Dependency audits (`npm audit`, `pip-audit`) run
  as delivered.

### Test criteria

**1. Studio spec delta — every one of the 17 scenarios mapped**

Component tests live beside the view
(`apps/studio/src/test/deadLetterScreen.test.tsx`,
`apps/studio/src/test/deadLetterQueries.test.tsx`; extended `runtimeConfig.test.ts`,
`studioShell.test.tsx`, `orderOperationsSecurity.test.tsx`) using the existing
`renderStudioProviders` / `fakeStudioClients` helpers (fake event-hub client records
calls and headers). `tests/e2e/walking-skeleton-demo.spec.ts` is gated and drives the
view against a mocked or local API (Playwright route interception or a local stub).

| ID | Spec scenario (studio delta) | Component test | E2E | Notes |
|---|---|---|---|---|
| S1 | Dead-letter list shows the messages of active consumers (`dl-1`, `dl-2`, no other) | `deadLetterScreen.test.tsx` | yes | event types read from `body.detail.type`; fields from the interface |
| S2 | A message whose body is not a parseable envelope shows no event type | `deadLetterScreen.test.tsx` | yes | explicit unknown placeholder; no fabricated type; request succeeds |
| S3 | An empty dead-letter queue shows the empty state | `deadLetterScreen.test.tsx` | yes | no message row |
| S4 | Inspecting a message shows its body exactly as returned | `deadLetterScreen.test.tsx` | yes | rendered as text node, no markup interpretation |
| S5 | A listing failure renders a retryable error with its correlation id (`corr-9`) | `deadLetterScreen.test.tsx` / `deadLetterQueries.test.tsx` | yes | retry re-reads the list (fake call count 2) |
| S6 | A platform refusal renders as access refused (`403`, `Forbidden`, `corr-3`, no data) | `deadLetterScreen.test.tsx` | yes | refusal precedence over error |
| S7 | An unknown dead-letter id renders a not-found state naming the id | `deadLetterScreen.test.tsx` | yes | detail 404, no body |
| S8 | A user without either role is refused with no reads | `deadLetterScreen.test.tsx`, `orderOperationsSecurity.test.tsx` | optional (non-role creds) | `RoleGate` roles `eventOperator`, `admin`; zero requests asserted |
| S9 | An `orderOperations` user without the `eventOperator` role is refused | `deadLetterScreen.test.tsx` | optional | zero reads |
| S10 | Confirmed redrive submits once with an idempotency key and removes the message | `deadLetterScreen.test.tsx` | yes | exactly one request, `Idempotency-Key` header, no payload; result reported; list refreshed |
| S11 | Dismissing the confirmation sends no redrive | `deadLetterScreen.test.tsx` | yes | message stays listed |
| S12 | A message already redriven elsewhere is reported as not found and refreshes | `deadLetterScreen.test.tsx` | yes | 404 `NotFound` in the refusal banner (not the detail not-found state) + refresh |
| S13 | A forbidden redrive leaves the message listed | `deadLetterScreen.test.tsx` | yes | `Forbidden` + `corr-5`; message remains |
| S14 | A duplicate confirmation redrives once | `deadLetterScreen.test.tsx`; event-hub WSGI harness in `tests/integration/test_walking_skeleton_demo.py` | — | view reuses the same key on resubmission; the delivered handler returns the original 200 |
| S15 | A network failure shows an error without a correlation id and refreshes | `deadLetterScreen.test.tsx` | yes | error message without correlation id; list refreshed |
| S16 | No event-hub address shows a clear notice and no empty list | `deadLetterScreen.test.tsx`, `deadLetterQueries.test.tsx`, `runtimeConfig.test.ts` | yes (local Studio without the address) | no request; no empty-list state; no message row |
| S17 | Configuring the address replaces the notice with the list | `deadLetterScreen.test.tsx` | yes | with the address configured the list or empty state renders, no notice |

**2. Demo wiring, leg 5 and perf — test mapping**

| Demo / check | Test or evidence | Level |
|---|---|---|
| Act 1: product spec declared and moved `draft → test → active`; CFS created with a published pattern; pattern dry-run before publish; decomposition rule active | `tests/integration/test_walking_skeleton_demo.py` (fake management API, asserts call order and payloads); demo script assertion; `tests/contract/test_walking_skeleton_demo.py` (payloads against contracts) | integration + contract + demo |
| Cosmos/OSO registration: entries with operations/mappings active, mirrored api-key secret, adopted callback-hmac secret, callback URL set | integration test (fake hub + moto secrets); contract test (entry/mapping payloads against `integration-hub.yaml`); demo idempotent re-run | integration + contract + demo |
| CPQ template alignment and the draft-reference refusal | integration test (template row update + restore in `finally`; revoked `400 InvalidInput`); contract test (submission/response shape); demo assertion | integration + contract + demo |
| Act 2: order accepted; duplicate returns the original; draft reference refused | integration test (fake product-ordering); contract test; demo assertion | integration + contract + demo |
| Act 3: decomposition per site (multiplicity `perSite`), plan of 4 `callSystem`-only items per site (12 items for the three-site order), items fulfilled through hub and simulators with signed callbacks and the `/poll` fallback | integration test (fake orchestration/hub/simulators, signed callback fixture, assertions that every pattern step is `callSystem` and the dry run shows 4 items); contract test (event envelope fixtures against `contracts/asyncapi/*.yaml`); demo assertion | integration + contract + demo |
| Act 3: fallout from the wait timeout → jeopardy → `/poll` fallback (site-c, `partial-failure`, `callbackUrl: null`), retry from the fallout queue completes the order; compensation probe's failed leaf receives `compensate`, ends `cancelled` and the probe plan rolls up `partial` (probe order `inProgress`) | integration test drives both legs over the fake; contract test (`POST /falloutTask/{id}/actions`, `/falloutTask` shapes); demo assertion | integration + contract + demo |
| Act 4: project, sites, milestone projections; milestone jeopardy raised by the delivered orchestration producer and cleared; completion | integration test (fake project-management + event-fed projections); contract test (milestone/project fields); demo assertion using the PM token | integration + contract + demo |
| Dead-letter leg: listener registered; seed one message; listed, inspected, redriven, leaves the list; duplicate key returns the original | `tests/integration/test_walking_skeleton_demo.py` against the delivered event-hub WSGI harness; demo assertion | integration + demo |
| URL guard, no secret in output, no markup injection, role gate fail-closed, zero-request unconfigured, proxy dev-only and target-guarded, no secret in docs/tests | `tests/security/test_walking_skeleton_demo.py` + Studio security tests | security |
| Studio dead-letter view flow (list, detail, confirm, dismiss, 404 refresh, 403, notice) | `tests/e2e/walking-skeleton-demo.spec.ts` (gated, mocked/local API) | e2e |
| Portal no-live leg (stale banner `not-configured`, ≤ 30 s re-read, milestone jeopardy visible) | `tests/e2e/walking-skeleton-demo.spec.ts` (gated) | e2e |
| Leg 5 (route by capability, manual task, vendor swap) | operator run `scripts/smoke_capability_routing.py --legs 5,perf` after registration; results recorded in factory records + runbook | operator-gated |
| `perf` (budgets above) | same operator run; p50/p95/p99 recorded in factory records + runbook | operator-gated |

**3. Acceptance criteria (AGENTS.md §8.7)**

- `npm --prefix apps/studio run test`, `npm --prefix apps/studio run typecheck`,
  `npm --prefix apps/studio run lint` pass (new view ≥ 80% line coverage on changed files).
- `uv run pytest tests/integration/test_walking_skeleton_demo.py
  tests/contract/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q`
  pass locally without cloud access; the e2e spec skips cleanly without its gate and is
  green against the mocked/local API.
- `npx openspec validate wire-walking-skeleton-demo --strict` passes.
- Operator on dev: `scripts/demo-walking-skeleton.py` exits 0 with every assertion held;
  leg 5 and `perf` pass within the inherited budgets; results and cleanup lines recorded
  in `factory/` records and `docs/runbooks/walking-skeleton-demo.md`.
- Docs state plainly that the hosted Studio shows the dead-letter view (data) only after
  `assign-projects-through-user-groups` is released, and that Studio live channels and
  ADV-2 carry-forwards are carried to row 19 `add-studio-ops-cockpit` and row 33.

**4. Traceability of carry-forwards (recorded, not delivered here)**

- Hosted Studio `/tmf-api/event/*` forwarding + hosted `VITE_EVENT_HUB_API_BASE_URL` and
  the Portal live connection → `assign-projects-through-user-groups` (consolidate row 33).
- Studio live channels `/orders/{orderId}`, `/ops/fallout`, bridge, authorizer extension,
  CSP `connect-src`; ADV-2 bridge channel validation and authorizer role mapping → full-platform
  row 19 `add-studio-ops-cockpit`.
- ADV-2 `orderId` filter on `listMilestone` → row 33.
- Architecture brief refresh → full-platform row 24 `refresh-architecture-brief`;
  `CHANGELOG.md` → another running change (A8).

### For detailed design

The technical designer must answer, against the contracts:

1. **Studio route and module layout** — exact file names under
   `features/order-operations/` and `test/`, the route id and nav label, the
   `data-testid` table (list, row, detail, confirm, banners, notice, empty, error,
   not-found) consistent with the delivered screens' conventions, and the `RoleGate`
   placement (nav visibility vs route gate).
2. **Env wiring** — `StudioEnv.eventHubApiBaseUrl` semantics (empty = not configured,
   `/` = same-origin), `createGalaxyStudioClients` option and `EVENT_HUB_TMF_BASE`,
   runtime-config override test, and the exact non-`VITE_` env var name and guard for the
   Vite dev proxy target (`server.proxy['/tmf-api/event']`).
3. **Event-type parsing and body rendering** — the exact path read from the returned body
   (`body.detail.type`), the unknown placeholder text and its `data-testid`, and the
   serialization used to show the body "exactly as returned" as a text node.
4. **Queries** — polling with `FALLBACK_POLL_MS`, `enabled` only when configured and
   role-permitted, query keys, error mapping (404 detail vs 404 redrive vs 403 vs 503 vs
   network), and list refresh after a settled redrive.
5. **Demo script structure** — CLI flags (`--outputs`, `--timeout`, `--allow-url`,
   `--hold-dead-letter`, `--dry-run`), stage/act functions, injectable HTTP/AWS seams
   for the integration test, exit-code contract, and the exact assertions per act.
6. **Registry entries and mappings** — the `cosmos` / `oso` `integrationSystem` bodies
   (operations: `activateWork` callback with `externalRefPath` `$.workOrderId` /
   `$.provisioningJobId` and a `status` poll fallback with `responseMapping`,
   `getWorkStatus`, `cancelWork`, `listWork`; the `cancelWork` operation is declared with
   its request mapping but is not invoked by the recommended probe — its mapped body
   cannot name the failed work, Context; `listWork` carries the `siteRef` query from
   `siteId`), the 12 active mappings (6 per system: activate request/response/status,
   getwork response, cancel request, listwork request), the kebab-case mapping ids and
   root-form JSONata expressions derived from
   `contracts/openapi/simulators/{cosmos,oso}.yaml` (the status mapping maps vendor
   `failed` → `failed`, `completed` → `completed`, else `pending`), idempotent
   ensure/version/activate logic, and the api-key mirror / callback-hmac adoption steps.
7. **Fulfillment pattern and rule documents** — the CFS spec and the **`callSystem`-only**
   pattern (every pattern step becomes an executable plan item): `pilot-check` (cosmos
   `listWork`, sync, retry maxAttempts 1 / `PT1S`), `cosmos-activate` and `oso-activate`
   (`activateWork`, completion `callback`, `pollInterval` `PT5S`, retryPolicy maxAttempts 2
   / `PT5S` / 2.0 / `PT10S`, `timeout` `PT30M`, `jeopardyAfter` `PT18S`, dependsOn
   `pilot-check`), `service-live` (named `Service live`, sync cosmos `listWork`, dependsOn
   `oso-activate` only — making `cosmos-activate` a leaf — `ponr: true`); **no `fanOut`,
   `waitForEvent`, `manualTask`, `approval`, `timer` or `compensation` step**; the dry-run
   sample (4 items, no `siteId` on any, PONR only on `service-live`, completion modes as
   declared); and the decomposition rule (`multiplicity: perSite` → one CFS service-order
   item per site, the per-site fan-out; `between` condition on `bandwidthMbps`;
   characteristic mappings) that produces the Acme three-site plan of 12 items.
8. **Simulator scenario plan** — exact sequence of `PUT /_sim/<sys>/config` and `reset`
   calls per leg: cosmos `partial-failure` + `callbackUrl: null` + `callbackDelayMs` 500
   for the main order (site-a/site-b complete, site-c fails; callbacks suppressed so the
   fallout comes from the wait timeout → poll fallback), OSO `late-callback` +
   `callbackDelayMs` 25 000 for the jeopardy leg, cosmos `happy-path` +
   `callbackDelayMs` 500 + `callbackUrl` at the hub receiver for the retry leg, cosmos
   `rejection-after-accept` (`callbackUrl: null`) and OSO `happy-path` for the probe;
   callback URL format `${IntegrationHub.ApiUrl}/callbacks/<sys>`; the `finally` reset
   (seeded defaults restored, `callbackUrl` preserved) followed by re-setting `callbackUrl`
   on cosmos and OSO to the hub receiver.
9. **Dead-letter leg mechanics** — listener ensure (409 reuse), DLQ seed message shape
   (EventBridge event with CloudEvents `detail`, event type, `correlationid`, `orderid`
   extensions), SQS SendMessage call, list/inspect/redrive assertions, duplicate-key
   assertion, and `--hold-dead-letter` flow.
10. **CPQ template alignment** — the exact DynamoDB key/update expression and restore
    step, how the draft refusal spec is created and left, and the removal of any need to
    change `infra/lambda/order-operations-seed` (confirm none is needed).
11. **Projections and deep links** — which orchestration and project-management reads
    each act asserts, polling intervals/timeouts, the deep-link URL formats
    (`StudioUrl/operations/orders/<orderId>`, `PortalUrl/projects/<projectId>/status`,
    `http://localhost:5174/operations/dead-letter`), and what the script prints (ids and
    links only).
12. **Failure and restore handling** — exact message text and exit codes, restore attempt
    list in `finally` (reset each simulator, re-set `callbackUrl` on cosmos and OSO to the
    hub receiver, restore the CPQ template row), what is printed on a restore failure,
    and the runbook's recovery commands (template restore, simulator reset, callback URL
    restore, listener unregister, DLQ redrive).
13. **Test doubles** — the fake management API surface, the event-hub WSGI harness wiring
    for the dead-letter leg, Playwright route-interception fixtures, and the request-count
    / timing assertions.
14. **Docs content** — the demo guide walkthrough (Acts 1–4 + Studio/Portal links + the
    local Studio dead-letter moment, hosted-notice statement) and the runbook (preconditions,
    commands, budgets, leg 5/perf recording, cleanup, recovery, carry-forward list).

## Detailed design

**Scope.** No contract, service, simulator, package, infra or hosting change; the only code is
in `apps/studio` (dead-letter view, event-hub client, env, dev proxy), the new demo script,
tests and docs. Everything else is configuration through delivered APIs. Contracts are
untouched (linted below); no codegen is run.

**How this LLD was verified.** Every claim below was read in the delivered repository
(file:line cited) and every operation/field against the contracts. Six verified delivered
behaviours (C-1..C-6) made parts of the HLD's Act 3 wording unrealisable as written; the
LLD resolves them with the mechanics in this section, and the HLD was amended to match in
design loop cycle 2 (challenge m-5293 C-1..C-6, reply m-5296; issues I-1..I-4 closed by
`solution-architect`). The re-verification in cycle 2 confirmed the amended HLD (Context,
D9, D10, Flow 2, Flow 3, Integration, Failure recovery, NFRs, Test criteria, Q6-Q8/Q12)
matches the mechanics below and the delivered code. Nothing here contradicts the specs: the
observable outcomes (fallout, operator retry/compensate, terminal states, plan roll-up,
Studio scenarios S1–S17) are delivered as specified.

### Verified delivered-platform constraints and HLD amendments

| ID | Verified delivered behaviour (evidence) | Consequence for this LLD | HLD text amended in loop cycle 2 |
|---|---|---|---|
| **C-1** | A vendor callback carrying a failed work is stored by the hub as **data only**: `receiver.receive_callback` calls `store.complete(result={"data": result_data})` (`services/integration-hub/src/integration_hub/receiver.py:286-294`); the durable completion payload carries `"error": result.get("error")` from that stored row (`delivery.py:150`), so `error` is always `null` for a callback; orchestration completes the item when `payload.error is None` (`services/orchestration/src/orchestration/item_execution.py:775-778`). Only `POST /poll` can report a terminal failure (`poll.py:169-185`, state `failed` → `ConnectorResult(status="failed")`). | A signed failure callback **never** fails a plan item. The fallout trigger for the failure legs is the **polling fallback after the callback-wait timeout**: `CallbackTimeoutError` → `raise-jeopardy` → `_run_polling` (`item_execution.py:736-739, 2415-2498`) → hub `/poll` → status mapping maps the vendor `failed` → `_handle_fallout`. Callback delivery for the failing simulator is suppressed (`callbackUrl: null`) so the failure callback cannot resolve the wait as a completion. | Flow 3 "signed failure callback → straight fallout"; Context bullet; D9(a) | 
| **C-2** | `fanOut`, `waitForEvent`, `manualTask`, `approval`, `timer` and `compensation` pattern steps all expand into **plan items** (`packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/expand.py:156-162, 195-218`) and `plan_builder` inserts every preview item (`plan_builder.py:664-709, 742-783`); plan items carry no step kind or role column (`services/orchestration/migrations/0002_orchestration_plan_item.sql`); the coordinator starts every pending item whose `depends_on` are `completed`/`skipped` (`domain.py:298-324`; `coordinator.py:734-775`); the durable execution treats **every** item as a call step reading `system`/`operation`/`completionMode` from the step and defaulting `completionMode` to `callback` (`item_execution.py:480-483`); the hub rejects an empty `systemId` (`integration_hub/invoke.py:84-90`) and the client turns a non-200 into a retryable `failed` (`hub_client.py:228-257`). | A `fanOut` step's join item falls out (invoke with empty system → retryable failure → retries exhausted → fallout) and a `compensation` step becomes an executable item on the shared pattern (started when its target completes → waits for a callback that never comes → timeout → poll with no external ref → fallout). **The published pattern uses only `callSystem` steps**; per-site fan-out is delivered by the decomposition's `multiplicity: perSite` (three service-order items, one per site); the milestone is a `callSystem` step with a `name`; the PONR flag is on that milestone step. No compensation step is declared (see C-4/C-6). | "For detailed design" Q7 "per-site `fanOut`"; Flow 2 | 
| **C-3** | The saga's compensation list comes from `kind: compensation` pattern steps that `compensates` the item's own step, else an inline `step.compensate` (`item_execution.py:558-591`); the DSL models are closed (`models.py:63, 76-89, 147-152`) so an inline `compensate` **cannot** be authored; a `compensation` step must be a descendant of its target (`validate.py:734-777`). The saga invokes the hub with `payload=dict(ctx["payload"])` (`item_execution.py:2575`), which is `{serviceOrderItemId, siteId, serviceCharacteristic}` (`item_execution.py:421-425`); a hub request mapping evaluates `request.payload` only (`integration_hub/invoke.py:297`). The vendor cancellation requires `workOrderId` (`contracts/openapi/simulators/cosmos.yaml` `WorkOrderCancellationRequest`, `cancelSimWorkOrder`), so an unknown/absent ref is a vendor `400`/`404`, never `409`. | With a declared compensation step, `_run_compensation` calls the hub `cancelWork` operation with a mapped body that cannot name the failed work (the payload has no external ref) — the vendor answers `400` (missing `workOrderId`) or `404` (unknown work ref), the saga records the failed compensation step and still finalises `compensated`. The "already-failed work is settled → vendor 409" claim is not reachable. | D9(b) "the already-failed work is settled so the vendor returns 409" | 
| **C-4** | A compensation step's plan item depends on its target (`expand.py:166-187`; DSL requires the target to be an ancestor); grading of the item set requires **every** item terminal (`domain.py:364-397`), and a `compensated`/`cancelled` dependency is never in `DEPENDENCY_SATISFIED_STATES` (`domain.py:142`), so dependent items (a join, a milestone) stay `pending`. With the shared callSystem-only pattern and `cosmos-activate` as a **leaf** (no dependents), the probe's `service-live` item depends on `oso-activate` and completes; after the probe's single failed `cosmos-activate` ends terminal, the item set is all terminal (3 completed, 1 cancelled) → `partial`. | **Probe (adopted in HLD D9(b)):** no compensation step; `POST /falloutTask/{id}/actions {action: "compensate"}` runs the saga with an empty compensation list (`_run_compensation` `ran=False`) → `compensate-finalize` sets the item **`cancelled`** (terminal; `item_execution.py:2529-2564`); the 1-site probe plan (4 items) then rolls up **`partial`**; the probe product order stays `inProgress` (no upstream signal for a terminal set with a cancelled item — `domain.py:451-520`). *Alternative (not recommended):* a probe-only pattern version adding `cancelWork` (compensation step) would call the hub (vendor 400/404, C-3) and leave the compensation plan item `pending` → the probe plan stays `active`, not `partial`, and the main order's shared pattern would also schedule compensation items (C-2). | D9(b) "item `compensated`, probe plan rolls up `partial`" |
| **C-5** | Scenario determinism: `partial-failure` with seed `demo-seed-1` and threshold 0.5 fails **exactly site-c** (site-a 0.9856, site-b 0.8288 → completed; site-c 0.0371 → failed; `packages/fulfillment-core/src/fulfillment_core/scenario.py:97-105`); `rejection-after-accept` fails **every** accepted work (`plan.py:150-160`). Failure timing: last intermediate + 2000 ms (`plan.py:76-91`) — cosmos `in-progress` at 7 s → `failed` at ≈ 9 s; OSO `in-progress` at 8 s → ≈ 10 s; happy completion at 10 s (cosmos) and 11 s (OSO) plus `callbackDelayMs` (`simulators/{cosmos,oso}/src/*/profile.py`). | The main order's single failing site (site-c, cosmos) uses **`partial-failure`** (not `rejection-after-accept`); the probe (one site) uses **`rejection-after-accept`** (its single work fails). The HLD Flow 3/D9(a) scenario name is amended. | D9(a) "scripted with `rejection-after-accept`" |
| **C-6** | Jeopardy timing: the callback wait is `jeopardyAfter` when declared, else `timeout` (`item_execution.py:489-491`); the fallback poll interval is the step's `pollInterval` or 60 s (`item_execution.py:492`); the wait timer starts when the callback is created just before the invoke; happy-path callbacks land ≈ 11–13 s after accept (work completion + `callbackDelayMs` 500 + dispatcher). | `jeopardyAfter` is **`PT18S`** (a `PT12S` timer would fire on healthy happy-path items and force polling on the happy path), `pollInterval` `PT5S`, `timeout` `PT30M`. The NFR budget "jeopardy raised ≤ 20 s after the waiting step starts" holds (≈ 18 s); "cleared ≤ 60 s after completion" holds (poll at ≈ 23 s; work completed ≈ 10–11 s). | D10 "`jeopardyAfter` (e.g. `PT12S`)" |

### Contracts

**No contract changes.** No OpenAPI/AsyncAPI file is edited, no version is bumped, no
operation/field/status/header is added, and `packages/api-clients` is not regenerated
(`createEventHubClient` and `generated/event-hub.ts` already exist).

Existence and conformance checks (run for this LLD):

- `npx --yes @redocly/cli lint contracts/openapi/event-hub.yaml contracts/openapi/integration-hub.yaml contracts/openapi/orchestration.yaml contracts/openapi/product-catalog.yaml contracts/openapi/service-catalog.yaml contracts/openapi/product-ordering.yaml contracts/openapi/service-ordering.yaml contracts/openapi/project-management.yaml contracts/openapi/simulators/cosmos.yaml contracts/openapi/simulators/oso.yaml contracts/openapi/simulators/cpq.yaml` → all valid, 0 errors, 2 pre-existing warnings (project-management).

Consumed unchanged (operations and fields relied on; every one verified present):

| Contract (version) | Operations used | Fields relied on |
|---|---|---|
| `contracts/openapi/event-hub.yaml` (1.0.0, base `/tmf-api/event/v4`) | `registerListener` (`POST /hub`), `listHub` (`GET /hub?state=active`), `unregisterListener` (`DELETE /hub/{id}`), `listDeadLetter` (`GET /deadLetter`), `retrieveDeadLetter` (`GET /deadLetter/{id}`), `redriveDeadLetter` (`POST /deadLetter/{id}/redrive`) | `Hub{id, callback, query, consumerId, state}`, `HubCreate{callback, query}`, `DeadLetterMessage{id, consumerId, messageId, approximateReceiveCount, approximateFirstReceiveTimestamp, body}`, `RedriveResult{messageId, consumerId, eventId, redrivenAt}`, `Error{code, reason, message}`, `X-Correlation-Id`, `X-Total-Count`/`X-Result-Count`, `Idempotency-Key` (redrive); 409 `AlreadyRegistered`; 404 `DeadLetterNotFound` (`reason: NotFound`, message `Dead-lettered message not found`); 400/401/403/500/503 |
| `contracts/openapi/integration-hub.yaml` (base `/tmf-api/integrationHubManagement/v5`; seam `/invoke`, `/poll`, `/callbacks/{systemId}`) | `createIntegrationSystem`, `getIntegrationSystem`, `patchIntegrationSystem`, `listIntegrationSystem`, `createMapping`, `getMapping`, `createMappingVersion`, `activateMapping`, `listMapping`; seam `invoke`, `poll`, `receiveCallback` | `IntegrationSystemCreate` (required `id, name, kind, mode, baseUrl, auth, callback, timeouts, retry, rateLimit, operations, health`), `IntegrationSystemPatch` (closed allow-list; arrays replaced wholesale), `IntegrationSystemOperation{name, transport, method, path, queryParams, completion, requestMapping, responseMapping, externalRefPath, status}`, `PollStatusConfig{path, responseMapping}`, `SystemAuth{type, headerName, secretArn}`, `SystemCallback{mode, verification, secretArn}`, `RetryPolicy{maxAttempts, initialInterval, backoffCoefficient, maxInterval}`, `RateLimit{requestsPerSecond, burst}`, `HealthConfig{path, intervalMinutes}`, `MappingCreate{id, systemId, direction, expression, status}`, `MappingVersionCreate{expression}`, `MappingActivate{version}`, `Mapping{id, version, status, expression, activatedAt}`, `Error`; 409 `StateConflict`, 400 `InvalidMappingExpression`/`UnknownReference`/`InvalidInput` |
| `contracts/openapi/orchestration.yaml` (base `/tmf-api/processFlowManagement/v4`) | `listProcessFlow` (`GET /processFlow?orderId=&limit=`), `retrieveProcessFlow` (`GET /processFlow/{id}`), `listJob` (`GET /job?planId=&limit=`), `retrieveOrderStatus` (`GET /orderStatus/{orderId}`), `listFalloutTask` (`GET /falloutTask?orderId=&state=&limit=`), `retrieveFalloutTask` (`GET /falloutTask/{id}`), `actOnFalloutTask` (`POST /falloutTask/{id}/actions`) | `ProcessFlow{id, productOrderId, serviceOrderId, state, generation, jeopardy, processFlowSpecification, job[]}`, `Job{id, processFlowId, stepId, stepName, siteId, state, dependsOn[], ponr, pastPONR, jeopardy, patternId, patternVersion, attempt}`, `OrderStatus{productOrderId, planId, state, jeopardy, itemsTotal, itemsCompleted, itemsRunning, itemsPending, itemsFailed}`, `FalloutTask{id, state, planId, itemId, productOrderId, failureReason, failureCode, attempts, lastAction, resolvedAt}`, `FalloutAction{action, comment}` (action: retry, skip, compensate or cancel), `Error`; `Idempotency-Key`; 404/409 shapes |
| `contracts/openapi/product-catalog.yaml` (base `/tmf-api/productCatalogManagement/v5`) | `createProductSpecification`, `patchProductSpecification` (merge-patch `lifecycleStatus`), `getProductSpecification` (`?fields=`) | archetype declaration (`archetype`, `modifiers[]`), `characteristics[]` (`name, valueType, required, cardinality, constraints`), `id` (the version id used as `productSpecificationVersionId`), `lifecycleStatus` (draft, test, active or retired) |
| `contracts/openapi/service-catalog.yaml` (base `/tmf-api/serviceCatalogManagement/v5`) | `createServiceSpecification`, `patchServiceSpecification`, `createFulfillmentPattern`, `patchFulfillmentPattern`, `dryRunFulfillmentPattern` (`POST /fulfillmentPattern/{id}/dryRun`), `attachFulfillmentPattern` (`PUT /serviceSpecification/{id}/fulfillmentPatternRef`), `createDecompositionRule`, `patchDecompositionRule` | `FulfillmentPatternCreate{name, serviceSpecification{id}, dslVersion, steps[]}`; `Step` variants (`callSystem{system, operation, completionMode, pollInterval, dependsOn, retryPolicy, timeout, jeopardyAfter, ponr, name}`, `compensation{compensates, system, operation}`); `RetryPolicy` (maxAttempts 1..10, intervals PT..S or PT..M); `Duration` ≤ `P365D`; `PlanPreview{patternId, itemCount, items[]}`; `DryRunRequest{sampleOrderItem{productSpecificationVersionId, characteristics, sites[]}}`; `DecompositionRuleCreate{productSpecificationVersionId, condition[], targets[]{serviceSpecificationId, serviceRole, multiplicity: perSite or perItem, characteristicMappings[{from, to}]}}`; `fulfillable: true` after attach |
| `contracts/openapi/product-ordering.yaml` (base `/tmf-api/productOrderingManagement/v5`) | `createProductOrder` (`POST /productOrder`), `getProductOrder` (`GET /productOrder/{id}`) | `ProductOrder{id, state, productOrderItem[], place[], relatedParty[]}`, `state` enum (acknowledged, inProgress, completed, partial, failed, cancelled, rejected), TMF `Error` `400 InvalidInput` for a non-active specification version |
| `contracts/openapi/service-ordering.yaml` (base `/tmf-api/serviceOrderingManagement/v5`) | read via events (no direct call needed; `GET /decomposition/{productOrderId}` optional for diagnostics) | per-site decomposition items (`siteId`, `productOrderItemId`) |
| `contracts/openapi/project-management.yaml` (base `/tmf-api/projectManagement/v5`) | `listCustomerProject` (`?customerExternalId=&limit=`), `listMilestone` (`?customerProjectId=&limit=`), `listProjectSite` (`?customerProjectId=&limit=`) | `CustomerProject{id, customerExternalId, state}`, `Milestone{id, customerProjectId, orderId, state, jeopardy, jeopardyReason, dueDate, achievedDate}`, `ProjectSite{id, customerProjectId, siteCode, rolledUpStatus, services[]{orderItemId, orderId, fulfillmentStatus}}` |
| `contracts/openapi/simulators/cosmos.yaml` / `oso.yaml` | `PUT /_sim/<sys>/config`, `GET /_sim/<sys>/config`, `POST /_sim/<sys>/reset`, `GET /_sim/<sys>/workRecords`, vendor `acceptWork`/`getWork`/`cancelWork`/`listWork` (via the hub) | `SimulatorConfig{scenario, seed, latencyMs, failureRate, callbackDelayMs, callbackUrl, timeoutHoldMs}`, `SimulatorConfigUpdate` (merge, closed); `WorkOrder{workOrderId, status, workType, orderItemRef, siteRef, error{code, reason}}` / `ProvisioningJob{provisioningJobId, ...}`; `WorkOrderRequest{workType, orderItemRef, siteRef}`; `WorkOrderCancellationRequest{workOrderId, reason}`; `VendorError` |
| `contracts/openapi/simulators/cpq.yaml` (`/_sim/cpq/*`) | `getOrderTemplate` (`GET /templates/{id}`), `selectScenario` (`PUT /scenario`), `putConfig` (`PUT /config`), `createSubmission` (`POST /submissions`), `resetSimulator` (`POST /reset`) | `OrderTemplate{id, productOrder}`; `SubmissionCreate{channel, externalId?, idempotencyKey?, templateId?}`, `Submission{id, status (completed, rejected or failed), orderId, request, responseStatus, responseBody, attempts}`; template row is read-only via the API (board m-0281) |
| `contracts/asyncapi/event-hub.yaml` | envelope shape (referenced by the seeded dead-letter message) | CloudEvents 1.0 `specversion, id, source, type, subject, datacontenttype, time, correlationid, orderid, data{eventId, eventTime, eventType, correlationId, event}` |

Versioning notes: none — no version is bumped and no consumer is added or changed. The Studio
uses the existing generated `@galaxy/api-clients` event-hub client (`packages/api-clients/src/clients.ts` `createEventHubClient`; `src/generated/event-hub.ts` paths `/deadLetter`, `/deadLetter/{id}`, `/deadLetter/{id}/redrive`, `redriveDeadLetter` `params.header['Idempotency-Key']` required, `requestBody?: never`).

### Data model

**No DDL, no migration, no new table, key or index.** No new AWS resource. The demo writes only
existing data through delivered interfaces:

| Store (existing) | Row / key | Write path | Restored |
|---|---|---|---|
| CPQ simulator state table (`Galaxy-dev-CpqSimulator.StateTableName`) | `pk = TEMPLATE#tpl-ott-dia-3site`, `sk = TEMPLATE`; attributes `productOrder.productOrderItem[0].product.productSpecification.id` and `productOrder.relatedParty[0].partyOrPartyRole.id` (seeded item shape: `simulators/cpq/src/cpq_simulator/seed.py:936-948`) | operator `dynamodb:UpdateItem` (D2) — the CPQ control API is read-only for templates | `finally` + the refusal leg: the original two values, read first via `GET /_sim/cpq/templates/tpl-ott-dia-3site` |
| Simulator run state (cosmos/oso/cpq state tables) | `CONFIG#global`, `WORK#`, `RECORD#`, `IDEM#`, `SUBMISSION#` | control APIs (`PUT /_sim/<sys>/config`, `POST /_sim/<sys>/reset`) | `reset` in `finally`; `callbackUrl` re-set (reset preserves it) |
| Event-hub subscriptions (`event_subscription`), queues/DLQs, rules | one `hub` row + queue `galaxy-eventhub-walking-skeleton-demo` (4-day retention) and DLQ `…-dlq` (14-day), provisioned by `POST /hub` (`services/event-hub/src/event_hub/provisioning.py:483-488`) | `POST /tmf-api/event/v4/hub`; the DLQ seed is one operator SQS `SendMessage` | no delete needed; the listener can be unregistered (`DELETE /hub/{id}`) and the redriven copy expires by the 4-day source-queue retention |
| `event_redrive_audit` (event-hub DSQL) | audit row per redrive | delivered `redriveDeadLetter` | — |
| Callback correlation (`galaxy-hub-callback-correlation`, DynamoDB) and idempotency records | `pk = <systemId>#<externalRef>`, TTL; idempotency records | delivered hub/orchestration | TTL |
| Catalog/plan/order rows (DSQL) | new run-suffixed `product_specification`, `service_specification`, `fulfillment_pattern` (version 1), `decomposition_rule`, `product_order` (main + probe), `service_order`, `orchestration_plan`, `orchestration_plan_item`, `fallout_task`, projections | delivered APIs + events | no DELETE routes; operator cleanup / dev-stack teardown (documented) |

**Keys and indexes:** unchanged. **Outbox, DynamoDB and OCC:** no outbox, TTL row or table
change. The known OCC hot spots remain the delivered ones and are not touched by this change
(the coordinator's plan row on every item event, `db.transaction` retried at most 5 times on
`40001`/`OC000`); the script reads projections and issues single commands, never a DSQL write.

**Note on the plan items the demo creates:** with the callSystem-only pattern (C-2), each
per-site service-order item expands to four items (`pilot-check`, `cosmos-activate`,
`oso-activate`, `service-live`); the three-site main order has 12 plan items; the one-site
probe has 4.

### Workflows

**No durable function, coordinator, pattern engine, simulator or scheduler is changed.**
Everything below is the delivered behaviour the demo drives, with the exact parameters the
demo sets (delivered step names in `services/orchestration/src/orchestration/item_execution.py`;
coordinator in `coordinator.py`).

**Plan-item durable execution (one per plan item, unchanged):**

- Invocation: async `Event` invoke of the qualified alias `live`
  (`galaxy-dev-orchestration-plan-item:live`), execution name
  `<planItemId>-g<generation>-a<attempt>`, payload `{planItemId, executionGeneration, attempt}`
  (`coordinator.py:930-961`; `item_execution.py:289-321`).
- Named steps in order: `load-context` (item/plan rows, published pattern version, mapped
  payload `{serviceOrderItemId, siteId, serviceCharacteristic}`, PONR position, compensation
  list, correlation id `orch-<itemId>-g<gen>-a<attempt>`); `rollover-guard` before every wait
  (`365d − elapsed − 7d margin`, `resume_state` + self-invoke at generation `g+1`, finish
  `rolled_over`); `invoke-system` (hub `POST /invoke`, idempotency key `<planItemId>-a<attempt>`
  and `-r<reentry>` on a retry/amend re-run, callback id from `create_callback`);
  `wait-for-completion` (`CallbackConfig(timeout = jeopardyAfter or timeout)`, one active
  callback carries `{kind:"result"}` or `{kind:"control"}`); `poll-for-completion`
  (`wait_for_condition` at `pollInterval` on hub `/poll`, `max_attempts = timeout // pollInterval`);
  `raise-jeopardy`; `fallout`; `wait-for-operator`; `retry-item`; `skip`;
  `compensate-<stepId>` (reverse order) + `compensate-finalize`; `complete-item`;
  `rollover`.
- Per-step retry policy = the pattern step's `retryPolicy` mapped onto the SDK retry strategy
  (`item_execution.py:116-137`): only a retryable hub failure whose code is not in
  `nonRetryableErrors` is retried in the step; exhausted retries (SDK `StepError`) and
  non-retryable failures go straight to fallout — layered, never doubled.
- Jeopardy timer: the wait timeout is `jeopardyAfter` when declared (`item_execution.py:489-491`);
  `CallbackTimeoutError` → `raise-jeopardy` (item `jeopardy=true`, `PlanJeopardyRaisedEvent`)
  → `_run_polling`; `complete-item` clears the flag (`record_completion` in
  `item_completion.py`) and the coordinator emits `PlanJeopardyClearedEvent` on the effective
  flip (`coordinator.py:643-691`).
- Failure: `_handle_failure` → `_handle_fallout` (one transaction: item `fallout`, fallout task
  `open`, `PlanItemFalloutEvent`, audit) → `wait-for-operator` (long callback wait; timeout
  finalises `failed`).
- Operator actions (delivered `POST /falloutTask/{id}/actions`, `commands.py:1800-2017`):
  `retry` (fallout → running, attempt+1, `retry-item` then re-invoke with `<itemId>-a<new>`
  `-r<reentry>` and re-wait; control callback when the execution is waiting, coordinator
  re-invoke when it ended); `skip` (→ `skipped`, dependents eligible); `compensate`/`cancel`
  (pre-PONR only; sends the control callback; the execution runs its saga and `compensate-finalize`
  sets `compensated` when at least one compensation ran, else `cancelled`).
- Plan-item eligibility (coordinator): an item is ready when `state == pending`, the plan is
  `active`, and every `depends_on` id is `completed` or `skipped` (`domain.py:298-324`); the
  advance core marks ready items `running` in a conditional transaction, rolls the plan up
  (all terminal → `completed` if all completed; else `partial` if any completed; else `failed`
  if any failed; else `partial` — `domain.py:364-397`), upserts `orderStatus`, then invokes the
  started items and maps report signals upstream.
- 1-year rollover guard: unchanged; it only triggers near the 365-day cap (the demo's waits are
  `PT18S` wait / `PT30M` timeout), so no rollover is expected — the pattern's `timeout` is
  `PT30M`, far below the cap; the design leaves the delivered guard untouched and asserts no
  `rolled_over` state appears.

**The Act 3/4 leg the demo drives (callSystem-only pattern, C-1/C-4/C-5/C-6):**

| Step | Collection / wait | Result asserted |
|---|---|---|
| Main order (three sites, `partial-failure` cosmos with `callbackUrl: null`; OSO `late-callback` 25000 ms) | `ProductOrderCreateEvent` → service-ordering per-site decomposition (3 SOIs, `site-a/b/c`) → `ServiceOrderCreateEvent` → orchestration plan build (12 items) → coordinator starts the 3 `pilot-check` (sync `cosmos.listWork`) → 3 `cosmos-activate` + 3 `oso-activate` | plan state `active`, 12 jobs (per site: `pilot-check`, `cosmos-activate`, `oso-activate`, `service-live`), `processFlowSpecification` = the CFS name, each job carries `patternId`/`patternVersion` 1 |
| Jeopardy raise + poll fallback | each `cosmos-activate`/`oso-activate` wait times out at `PT18S` → `raise-jeopardy` → poll `PT5S` | every activate job observed `waiting`+`jeopardy: true` within 20 s of first `waiting`; OSO jobs complete via poll at ≈ 23 s (`completed`, `jeopardy` cleared); cosmos site-a/b completed via poll; site-c cosmos `failed` → fallout |
| Fallout | `GET /falloutTask?state=open&orderId=<mainOrderId>` | exactly one open task, `itemId` = the site-c `cosmos-activate` job id, `planId` = main plan id, `productOrderId` = main order id, `failureReason` = `polling reported failure`, `attempts` 1 |
| Jeopardy via the PM projection | PM `GET milestone?customerProjectId=<projectId>` (the milestone with `orderId == mainOrderId`) | `jeopardy: true` with `jeopardyReason == "order item 1 in jeopardy"` (`project-management/domain/__init__.py:699-713`) while the item is in fallout |
| Retry | `PUT /_sim/cosmos/config {scenario: "happy-path", callbackDelayMs: 500, callbackUrl: "<hub>/callbacks/cosmos"}`; `POST /falloutTask/{taskId}/actions {action: "retry", comment: "Target recovered; retrying."}` (`Idempotency-Key`) | 200 task `state: resolved`, `lastAction: "retry"`; site-c `cosmos-activate` job `completed` with `attempt: 2` ≤ 90 s after the action (new attempt, new idempotency key `<itemId>-a2-r1`, new work accepted, signed callback resolves the wait); all 12 jobs `completed`; plan `completed`; `orderStatus` `completed`, `jeopardy: false`, `itemsCompleted: 12`; product order `completed`; cosmos simulator `workRecords` `X-Total-Count == 4` (3 first attempts + 1 retry — proof the retry accepted a new work); OSO `workRecords` count 3 (the late OSO calls arrived to a completed correlation row → duplicate no-op, no second work) |
| Act 4 | PM reads `customerProject?customerExternalId=customer-a`, `milestone?...`, `projectSite?...` | the order's milestone `state: achieved`, `achievedDate` set, `jeopardy: false`; sites include `site-a/b/c`; the site-a service for the order `fulfillmentStatus: completed` |
| Compensation probe (after Act 4 assertions) | TMF622 `POST /productOrder` (one item, `productCharacteristic` `bandwidthMbps` 500, place `site-probe`, `relatedParty` customer `customer-a`, `requestedCompletionDate` `2027-01-20T00:00:00Z`, `Idempotency-Key`, `X-Correlation-Id`) with cosmos `rejection-after-accept` (`callbackUrl: null`) and OSO `happy-path` | probe plan built (4 items on `site-probe`); `oso-activate` and `service-live` (depends on `oso-activate`) complete; `cosmos-activate` → wait timeout → jeopardy → poll `failed` → fallout (one open task, `orderId` = probe order); `POST /falloutTask/{taskId}/actions {action: "compensate"}` → 200 `lastAction: "compensate"`; job `cosmos-activate@site-probe` → `cancelled`; probe plan → `partial`; probe product order remains `inProgress` (documented open probe order) |

Compensation (delivered `_run_compensation`): for the published no-compensation-step pattern
the saga has zero compensation steps, so `compensate-finalize` sets `cancelled`; item terminal;
probe plan all-terminal with completed > 0 → `partial` (C-4). HLD D9(b) (amended in loop
cycle 2, m-5296) adopts this variant and records the rejected alternative (a probe-only
pattern version with a `cancelWork` compensation step: job `compensated` with a vendor 4xx
from the unmappable body, probe plan still `active` with the compensation item pending); no
variant switch is planned, so `probe_compensation()` asserts the `cancelled`/`partial` result
only.

**Jeopardy leg (D10, delivered producer):** the same waiting steps of the main order carry
`jeopardyAfter: PT18S`; OSO is set to `late-callback` with `callbackDelayMs: 25000` so a
healthy OSO work completes (≈ 11 s) but its callback is due ≈ 36–38 s — after the wait timer;
the timer raises `PlanJeopardyRaisedEvent`, the poll `PT5S` confirms at ≈ 23 s
(`PlanJeopardyClearedEvent`), and the late callback arrives to an already-completed
correlation row (`receiver` → `store.complete` → `DUPLICATE` → 200 no-op). This is the D10
mechanism with the timer correction above (C-6).

### Handlers and modules

**No Lambda handler, route table or Powertools middleware is added or changed.** The browser
entry points and the script entry points this change adds:

| Entry point (new) | Trigger | Inputs | Operation(s) issued | Authorization | Idempotency / correlation | Events |
|---|---|---|---|---|---|---|
| `/operations/dead-letter` — `DeadLetterScreen` (`apps/studio/src/features/order-operations/DeadLetterScreen.tsx`) | route mount after `RoleGate` passes | optional search param `messageId`; no user-entered ids | `listDeadLetter` `GET /deadLetter` (`limit: 100`); when `messageId` is set `retrieveDeadLetter` `GET /deadLetter/{id}` | Cedar `listDeadLetter` / `retrieveDeadLetter` (`eventOperator`; `admin` via `adminFullAccess`; `orderOperations` denied) — the API is the enforcement; the `RoleGate` is fail-closed and issues no read | `X-Correlation-Id` per request (existing `authFetch`); no command | none emitted; no live subscription; list and detail re-read at `FALLBACK_POLL_MS` (30 000 ms) |
| Redrive confirmation in `DeadLetterScreen` | operator confirms in `ConfirmAction` | `messageId`, `Idempotency-Key` created once per dialog instance | `redriveDeadLetter` `POST /deadLetter/{id}/redrive` — header `Idempotency-Key`, **no body** (`requestBody?: never`) | Cedar `redriveDeadLetter` (fail closed; 403 leaves the message in the list) | key generated at dialog mount (`idempotencyKey()`), reused on resubmission, rotated after settle; `X-Correlation-Id` | none; `event_redrive_audit` row written by the handler |
| `deadLetterQueries.ts` hooks (`apps/studio/src/features/order-operations/deadLetterQueries.ts`) | called by the screen | `enabled`, `messageId` | the three operations above through `useApi().eventHub` | n/a (client side) | keys `['deadLetters']`, `['deadLetter', messageId]`; mutation `['redriveDeadLetter']` | — |
| `scripts/demo-walking-skeleton.py` stage functions | operator runs the command | CLI flags + stack outputs | see Integration and the stage table below | Cognito JWT `galaxy-admin` (all management/setup + orchestration commands + Act 4 probe reads) and `galaxy-pm` (the scoped project/site/milestone reads); operator IAM profile for Secrets Manager, DynamoDB, SQS | `Idempotency-Key` on every command (hub registration, product order, fallout actions, redrive); `X-Correlation-Id` on every request | none itself; it drives the delivered events |

Demo script module surface (`scripts/demo-walking-skeleton.py`; stdlib only, `boto3` and
`tests/integration/cognito_auth.py` imported lazily after argument parsing so `--help` works
offline):

| Symbol | Kind | Responsibility |
|---|---|---|
| `Config` (frozen dataclass) | config | guarded bases for integration-hub management (`<ApiUrl>/tmf-api/integrationHubManagement/v5`), event hub (`<EventHubApiUrl>/tmf-api/event/v4`), product-catalog, service-catalog, product-ordering, service-ordering, orchestration, project-management, simulator control bases (`<ApiEndpoint>/_sim/{cosmos,oso,cpq}`), `integration_hub_url`, `studio_url`, `portal_url`, `cpq_state_table`, Cognito `domain`/`pool_id`/`web_client_id`, `account` (for the seeded EventBridge body, from `sts:GetCallerIdentity`? — omitted, not needed by the listing) |
| `Runtime` (dataclass) | seams | `http` callable, `aws` seams object, `sleep`, `monotonic`, `now_utc` — the only I/O the stages touch; the integration test injects fakes |
| `load_outputs(path)`, `load_config(outputs, allow_url)` | config | reads `--outputs` JSON (default `infra/cdk-outputs.dev.json`); missing/unreadable → `DemoBlocked`; every API URL passes `_guarded_api_url` (`https` + `*.execute-api.us-east-2.amazonaws.com`, no userinfo; `--allow-url` skips only the host check) |
| `stage_preflight(rt, cfg, args)` | stage | reads `galaxy/dev/identity/admin-user-password` and `…/pm-user-password` (in memory only), signs in `galaxy-admin` and `galaxy-pm` via `cognito_auth.sign_in(USER_PASSWORD_AUTH)`; allocates the run suffix (`--run-id` or `uuid4().hex[:8]`, alphanumeric); starts the overall timer |
| `ensure_registry(rt, cfg, state)` | stage | mirrors the API key, resolves the adopted callback-hmac ARN, ensures the `cosmos`/`oso` entries + 12 mappings (Integration), sets `callbackUrl`, ensures the CPQ `targetUrl` and `scenario` |
| `ensure_hub_listener(rt, cfg, admin)` | stage | `POST /hub` or reuses the existing active `sqs:walking-skeleton-demo` registration (409 `AlreadyRegistered`) |
| `act1_catalog(rt, cfg, state)` | stage | product spec (draft → test → active), CFS (draft → test → active), pattern (draft → test → dryRun → published → attach), decomposition rule (draft → active), the throwaway `draft` refusal spec; returns ids |
| `align_cpq_template(rt, cfg, state, spec_id)` | stage | reads the original template values via the read-only control API, then saves the template row's spec id/customer (Integration) and returns the origin for restore |
| `act2_intake(rt, cfg, state, order_state)` | stage | CPQ scenario `happy`; submission 1 (sync) → main order id; duplicate submission with the same target identity → same order id; refusal leg (template → draft spec, submit, assert 400 `InvalidInput` naming the draft, restore template); returns the main order id and the sub identities |
| `act3_main_order(rt, cfg, state, order_id)` | stage | configures the simulators for the leg, waits for decomposition/plan, asserts the plan graph and jeopardy raise, asserts the fallout task, drives the retry, asserts completion and the simulator work-record counts |
| `act4_projections(rt, cfg, state, order_id)` | stage | PM-token reads: finds the customer-a project and the order's milestone, asserts sites/milestone jeopardy/achievement, prints the deep links |
| `probe_compensation(rt, cfg, state)` | stage | API-direct TMF622 probe order under `rejection-after-accept`, fallout, `compensate` action, asserts the terminal state and plan roll-up |
| `dead_letter_leg(rt, cfg, state, order_id)` | stage | seeds one DLQ message, lists, inspects, (auto or `--hold-dead-letter`) redrives, asserts the message left the list and the same key replays the original 200 |
| `restore_all(rt, cfg, state)` | cleanup | restores the CPQ template row and resets/re-wires the simulators; returns the number of failed restore attempts |
| `main(argv=None, *, runtime=None, config=None)` | entry | parse args, run the stages in order inside `try`/`finally`, print the summary and links, return the exit code |

Assertion helpers: `check(name, ok, detail, ref)` prints `PASS`/`FAIL  <name>  — <detail>` and
records the check; `expect(...)` raises `DemoFailed`; `_safe_body(body)` returns only
`code/reason/message` or sorted key names (never a token, secret, password or header);
`wait_until(rt, fetch, predicate, timeout_s, interval_s=3, label, ref)` polls with a monotonic
deadline and raises `DemoFailed` naming the last observed value.

### Integration

#### Studio ↔ event hub

- `apps/studio/src/lib/auth/config.ts`: `StudioEnv.eventHubApiBaseUrl: string` = `env.VITE_EVENT_HUB_API_BASE_URL ?? ''` — **`''` means not configured** (the view shows the notice and issues no request); **`'/'` means same-origin** (the local dev proxy path); `window.__GALAXY_CONFIG__` overrides the build env through `appEnv()` exactly like `VITE_IDENTITY_ACCESS_API_BASE_URL`.
- `apps/studio/src/lib/api/clients.tsx`: `EVENT_HUB_TMF_BASE = '/tmf-api/event/v4'`; `type EventHubClient = Client<EventHubPaths>` from `@galaxy/api-clients/generated/event-hub`; `GalaxyStudioClients.eventHub: EventHubClient | null`; `ClientFactoryOptions.eventHubApiBaseUrl?: string`; `createGalaxyStudioClients` builds `eventHub: (opts.eventHubApiBaseUrl ?? '') === '' ? null : createEventHubClient(joinUrl(opts.eventHubApiBaseUrl ?? '', EVENT_HUB_TMF_BASE), { fetch: authFetch })`. `joinUrl('/')` returns `/tmf-api/event/v4` (`clients.tsx:62-65`), so same-origin works with the existing helper. The existing `authFetch` adds the in-memory `Authorization: Bearer …`, `X-Correlation-Id` (when absent) and throws `ApiError` (TMF `Error` + response `X-Correlation-Id`) on non-2xx; `openapi-fetch` keeps the operation's `Idempotency-Key` header.
- `apps/studio/src/App.tsx`: `AppInner` passes `eventHubApiBaseUrl: env.eventHubApiBaseUrl` and adds it to the `useMemo` dependency list.
- `apps/studio/vite.proxy.ts` + `apps/studio/vite.config.ts` (dev server only): env var **`GALAXY_EVENT_HUB_PROXY_TARGET`** (non-`VITE_`, read with `process.env` in the Vite config, never exposed to `import.meta.env` or the bundle). `resolveEventHubProxyTarget(raw)`: unset/blank → `null`; otherwise parse with `URL`, require `https:` (no other scheme), no `username`/`password`, and a hostname equal to or ending in `.execute-api.us-east-2.amazonaws.com`; anything else throws at config load (fail fast, never a silent fallback). The Vite config sets `server: { port: 5174, host: '127.0.0.1', strictPort: true, proxy: target ? { '/tmf-api/event': { target: target.origin, changeOrigin: true, secure: true } } : undefined }`. No `rewrite` (the browser's `/tmf-api/event/v4/…` path is the API's own path); request headers (`Authorization`, `X-Correlation-Id`, `Idempotency-Key`) are forwarded unchanged; no `configure` hook and no header logging; `build` has no proxy (dev-only by construction). A missing target is simply no proxy — `/tmf-api/event/*` 404s locally and the view's requests fail with the error state.

#### Demo script → integration-hub management API (registry, mappings, callbacks)

Entry bodies (`POST /tmf-api/integrationHubManagement/v5/integrationSystem`; idempotent ensure
below). `<simBase>` is the stack output `ApiEndpoint` without a trailing slash; `<apiKeyArn>`
is the hub-managed registry secret ARN; `<callbackArn>` is the adopted registry-namespace
callback secret ARN.

```json
{
  "id": "cosmos",
  "name": "Cosmos Simulator",
  "description": "Galaxy Cosmos fulfillment simulator — in-house OTT-security/third-party stand-in (walking-skeleton-demo).",
  "kind": "fulfillment",
  "mode": "simulator",
  "baseUrl": "<Galaxy-dev-CosmosSimulator.ApiEndpoint>",
  "auth": {"type": "api-key", "headerName": "X-Api-Key", "secretArn": "<apiKeyArn>"},
  "callback": {"mode": "webhook", "verification": "hmac-sha256", "secretArn": "<callbackArn>"},
  "timeouts": {"connectMs": 3000, "readMs": 15000},
  "retry": {"maxAttempts": 1, "initialInterval": "PT0S", "backoffCoefficient": 1.0, "maxInterval": "PT0S"},
  "rateLimit": {"requestsPerSecond": 10, "burst": 20},
  "operations": [
    {"name": "activateWork", "transport": "rest", "method": "POST", "path": "/v1/workOrders", "completion": "callback",
     "requestMapping": "cosmos-activate-req", "responseMapping": "cosmos-activate-resp", "externalRefPath": "$.workOrderId",
     "status": {"path": "/v1/workOrders/{id}", "responseMapping": "cosmos-activate-status"}},
    {"name": "getWorkStatus", "transport": "rest", "method": "GET", "path": "/v1/workOrders/{id}", "completion": "sync",
     "responseMapping": "cosmos-getwork-resp"},
    {"name": "cancelWork", "transport": "rest", "method": "POST", "path": "/v1/workOrderCancellations", "completion": "sync",
     "requestMapping": "cosmos-cancel-req"},
    {"name": "listWork", "transport": "rest", "method": "GET", "path": "/v1/workOrders", "completion": "sync",
     "requestMapping": "cosmos-listwork-req", "queryParams": {"siteRef": "siteId"}}
  ],
  "health": {"path": "/v1/workOrders", "intervalMinutes": 5}
}
```

The `oso` entry is identical in shape with `baseUrl` = `Galaxy-dev-OsoSimulator.ApiEndpoint`,
paths `/v1/provisioningJobs`, `/v1/provisioningJobs/{id}`, `/v1/provisioningJobCancellations`,
`externalRefPath: "$.provisioningJobId"`, mappings `oso-*`, and `health.path
/v1/provisioningJobs`.

Mappings (direction + expression; all bare kebab-case ids, created `status: "active"`; JSONata
evaluated against the payload/response **root** — verified to compile and evaluate with the
hub's pinned evaluator `jsonata-python==0.7.2`, including `null` → no body and `error.code` on a
null `error` → key omitted):

| System | id | direction | expression | referenced by |
|---|---|---|---|---|
| cosmos | `cosmos-activate-req` | request | `{ "workType": "ott-security-activation", "orderItemRef": serviceOrderItemId, "siteRef": siteId }` | `activateWork.requestMapping` |
| cosmos | `cosmos-activate-resp` | response | `{ "state": status, "workRef": workOrderId, "errorCode": error.code }` | `activateWork.responseMapping` (callback validation at the receiver; sync `data`) |
| cosmos | `cosmos-activate-status` | response | `( $s := $string(status); $s = 'completed' ? 'completed' : $s = 'failed' ? 'failed' : 'pending' )` | `activateWork.status.responseMapping` (poll fallback) |
| cosmos | `cosmos-getwork-resp` | response | `{ "state": status, "workRef": workOrderId, "errorCode": error.code }` | `getWorkStatus.responseMapping` |
| cosmos | `cosmos-cancel-req` | request | `{ "workOrderId": serviceOrderItemId, "reason": "pre-PONR compensation — walking-skeleton demo" }` | `cancelWork.requestMapping` (best-effort: the payload carries no external ref, C-3; not invoked in the recommended probe) |
| cosmos | `cosmos-listwork-req` | request | `null` | `listWork.requestMapping` (evaluates to no body; the `siteRef` query is appended by `queryParams` from `siteId`) |
| oso | `oso-activate-req` | request | `{ "workType": "dia-activation", "orderItemRef": serviceOrderItemId, "siteRef": siteId }` | `activateWork.requestMapping` |
| oso | `oso-activate-resp` | response | `{ "state": status, "workRef": provisioningJobId, "errorCode": error.code }` | `activateWork.responseMapping` |
| oso | `oso-activate-status` | response | same `$s` expression as cosmos | `activateWork.status.responseMapping` |
| oso | `oso-getwork-resp` | response | `{ "state": status, "workRef": provisioningJobId, "errorCode": error.code }` | `getWorkStatus.responseMapping` |
| oso | `oso-cancel-req` | request | `{ "provisioningJobId": serviceOrderItemId, "reason": "pre-PONR compensation — walking-skeleton demo" }` | `cancelWork.requestMapping` |
| oso | `oso-listwork-req` | request | `null` | `listWork.requestMapping` |

12 mappings (6 per system, within the NFR budget). The poll status mapping is mandatory: the
hub `/poll` reads the mapped value as the canonical state (`poll.py:143-185`); without it a
vendor `status` field is never seen. The `workType` constant selects the seeded work type
(`ott-security-activation` for cosmos, `dia-activation` for OSO; `profile.py`).

Idempotent ensure logic (never a direct DSQL write; save-time validation runs):

1. **Secrets.** `describe_secret('galaxy/dev/integration-hub/registry/<sys>/api-key')`; absent → read `galaxy/dev/<sys>-simulator/api-key` (exit 2 if missing) and `create_secret` with the same value (never printed); present → use its ARN. `describe_secret('galaxy/dev/integration-hub/registry/<sys>/callback-hmac')` → ARN (adopted, not duplicated); missing → exit 2.
2. **Entry.** `GET integrationSystem/<sys>`: 404 → `POST integrationSystem` (201; a 409 `StateConflict` from a race → `GET`); 200 → compare the live entry with the desired one (`baseUrl`, `auth`, `callback`, `timeouts`, `retry`, `rateLimit`, `operations` including mapping refs and the `status` block, `health`); equal → skip; drift → `PATCH integrationSystem/<sys>` with `application/merge-patch+json` carrying only the changed fields (arrays replaced wholesale; a new immutable audit version). The entry is created before its mappings (the mapping create requires a live entry; operation mapping refs are format-validated at save time, resolved at call time — `registry.py:336-362, 608-618`).
3. **Mappings.** `GET mapping?systemId=<sys>&limit=100`; for each desired mapping: absent → `POST mapping` `{id, systemId, direction, description, status: "active", expression}` (201; 409 → `GET`); present active with the same expression → skip; present active with a different expression → `POST mapping/<id>/versions` `{expression, description}` (201, proposed) then `POST mapping/<id>/activate` `{}` (200); present but not active → `POST mapping/<id>/activate` `{}`.
4. **Callback URL.** `GET /_sim/<sys>/config`; if `callbackUrl != "<IntegrationHub.ApiUrl>/callbacks/<sys>"` → `PUT /_sim/<sys>/config` `{callbackUrl: …}` (merge; the simulator URL-guards the value); assert the config shows it.
5. **CPQ target/scenario.** `GET /_sim/cpq/config`; if `targetUrl != <ProductOrdering.ApiEndpoint>` → `PUT /_sim/cpq/config {targetUrl}`; `PUT /_sim/cpq/scenario {scenario: "happy"}`.

The hub's invocation contract the mappings rely on: request mapping evaluated against
`{serviceOrderItemId, siteId, serviceCharacteristic}` (`item_execution.py:421-425`); callback
receiver extracts `externalRefPath` (`$.workOrderId` / `$.provisioningJobId`) from the vendor
work resource and validates the payload with the operation's response mapping
(`receiver.py:234-279`); the durable callback is `{kind:"result", externalRef, confirmationId,
data, error}` (`delivery.py:117-155`); `/poll` returns `confirmed`/`pending`/`failed` from the
status mapping (`poll.py:143-185`).

#### CPQ template alignment (the one data write, D2)

Read the current template through the read-only control API
(`GET /_sim/cpq/templates/tpl-ott-dia-3site`, admin) and record
`origin = (productOrder.productOrderItem[0].product.productSpecification.id,
productOrder.relatedParty[0].partyOrPartyRole.id)`. Update (operator IAM, table
`Galaxy-dev-CpqSimulator.StateTableName`):

```text
UpdateItem
  Key: {"pk": {"S": "TEMPLATE#tpl-ott-dia-3site"}, "sk": {"S": "TEMPLATE"}}
  UpdateExpression: SET productOrder.productOrderItem[0].product.productSpecification.id = :vid,
                        productOrder.relatedParty[0].partyOrPartyRole.id = :cid
  ExpressionAttributeValues: {":vid": {"S": "<created active spec id>"}, ":cid": {"S": "customer-a"}}
```

Restore with the same `UpdateExpression` and `origin`'s two values: immediately after the
draft-refusal leg and again in `finally` (idempotent). The template item shape is the seeded
one (`simulators/cpq/src/cpq_simulator/seed.py:936-948`); `productSpecification.version` stays
`"1"` (the created family's first version). `infra/lambda/order-operations-seed` needs **no
change** (the Context's seeded identities cover `galaxy-admin`, `galaxy-pm`→`customer-a`,
`orderOperations`, `ops-1`, `eventOperator`).

#### Simulator scenario plan (per leg)

| Leg | System | Call | Body | Effect |
|---|---|---|---|---|
| Registration | cosmos, oso | `PUT /_sim/<sys>/config` | `{"callbackUrl": "<IntegrationHub.ApiUrl>/callbacks/<sys>"}` | environment wiring (persists across reset) |
| Pre-run | cosmos, oso, cpq | `POST /_sim/<sys>/reset` | — | clears run state; restores seeded defaults, preserves `callbackUrl` |
| Act 2 | cpq | `PUT /_sim/cpq/scenario` | `{"scenario": "happy"}` | selects `tpl-ott-dia-3site` for submissions |
| Act 3 main order | cosmos | `PUT /_sim/cosmos/config` | `{"scenario": "partial-failure", "callbackUrl": null, "callbackDelayMs": 500}` | site-a/site-b complete, **site-c fails** (seed `demo-seed-1`, threshold 0.5); callbacks suppressed so the failure is observed by polling (C-1) |
| Act 3 main order | oso | `PUT /_sim/oso/config` | `{"scenario": "late-callback", "callbackDelayMs": 25000}` | completes at ≈ 11 s; callback due ≈ 36–38 s (after the 18 s wait timer) → jeopardy raised, poll confirms at ≈ 23 s, late callback is a duplicate no-op |
| Retry leg | cosmos | `PUT /_sim/cosmos/config` | `{"scenario": "happy-path", "callbackDelayMs": 500, "callbackUrl": "<hub>/callbacks/cosmos"}` | the retry's new work completes by signed callback |
| Probe | cosmos | `PUT /_sim/cosmos/config` | `{"scenario": "rejection-after-accept"}` (`callbackUrl` stays `null`) | the probe's single work fails in flight |
| Probe | oso | `PUT /_sim/oso/config` | `{"scenario": "happy-path", "callbackDelayMs": 500}` | the probe's OSO step completes so `service-live` completes |
| `finally` | cpq, cosmos, oso | `POST /_sim/<sys>/reset` | — | restores seeded defaults (`happy-path`, seed `demo-seed-1`, latency 0, failureRate 0, callbackDelayMs 500, timeoutHoldMs 20000) and clears run state |
| `finally` | cosmos, oso | `PUT /_sim/<sys>/config` | `{"callbackUrl": "<IntegrationHub.ApiUrl>/callbacks/<sys>"}` | re-sets cosmos (reset preserved the `null`) and re-asserts OSO; assert the read-back |

#### Pattern and decomposition rule documents (Act 1)

All artifacts carry the run suffix and are created fresh per run (D13).

- **Product specification (product-catalog).** `POST /productSpecification` with the
  `add-archetype-registry` declaration (`archetype: "pure-service"`, `modifiers` as in
  `scripts/smoke_capability_routing.py` `ARCHETYPE_DECLARATION`) and `characteristics`
  `bandwidthMbps` (integer, required, constraints min 10 / max 1000), `vendor` (string,
  optional), `country` (string, optional) — the same shape the capability-routing smoke
  proved. `PATCH` `{"lifecycleStatus": "test"}` then `{"lifecycleStatus": "active"}`
  (`application/merge-patch+json`) — 200 each. The returned `id` is the
  `productSpecificationVersionId` (version `"1"`) used by the rule and by the orders. A
  second spec of the same shape (name `… Draft <run>`) is created and left in `draft` for
  the refusal leg.
- **CFS specification (service-catalog).** `POST /serviceSpecification` `{name: "Walking
  Skeleton CFS <run>", description, serviceRole: "CFS", characteristics: <same three>}`,
  `PATCH` `test` then `active`.
- **Fulfillment pattern (service-catalog), callSystem-only (C-2):** `POST
  /fulfillmentPattern` `{name: "walking-skeleton <run>", serviceSpecification: {id: <CFS>},
  dslVersion: "1.0", steps: [...]}` (the step `retryPolicy` is the durable step-retry layer of
  `item_execution.py:116-137`):

  ```json
  [
    {"id": "pilot-check", "kind": "callSystem", "system": "cosmos", "operation": "listWork",
     "completionMode": "sync", "dependsOn": [],
     "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT1S", "backoffCoefficient": 1.0, "maxInterval": "PT1S"},
     "timeout": "PT30M", "ponr": false},
    {"id": "cosmos-activate", "kind": "callSystem", "system": "cosmos", "operation": "activateWork",
     "completionMode": "callback", "pollInterval": "PT5S", "dependsOn": ["pilot-check"],
     "retryPolicy": {"maxAttempts": 2, "initialInterval": "PT5S", "backoffCoefficient": 2.0, "maxInterval": "PT10S"},
     "timeout": "PT30M", "jeopardyAfter": "PT18S", "ponr": false},
    {"id": "oso-activate", "kind": "callSystem", "system": "oso", "operation": "activateWork",
     "completionMode": "callback", "pollInterval": "PT5S", "dependsOn": ["pilot-check"],
     "retryPolicy": {"maxAttempts": 2, "initialInterval": "PT5S", "backoffCoefficient": 2.0, "maxInterval": "PT10S"},
     "timeout": "PT30M", "jeopardyAfter": "PT18S", "ponr": false},
    {"id": "service-live", "name": "Service live", "kind": "callSystem", "system": "cosmos",
     "operation": "listWork", "completionMode": "sync", "dependsOn": ["oso-activate"],
     "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT1S", "backoffCoefficient": 1.0, "maxInterval": "PT1S"},
     "timeout": "PT30M", "ponr": true}
  ]
  ```

  Notes: `pilot-check` is the non-fanned pre-flight read (a `GET /v1/workOrders` with the
  `siteRef` query from `siteId`, no inbound work); `cosmos-activate` and `oso-activate` are
  the activation calls; `service-live` is a named (milestone) `callSystem` step flagged PONR
  that depends on `oso-activate` only — making `cosmos-activate` a **leaf** (no dependents),
  which is what lets the probe's compensation leave every other probe item `completed` and the
  probe plan roll up `partial` (C-4); no `fanOut`, `waitForEvent`, `manualTask` or
  `compensation` steps are declared (C-2/C-3). Validation: `validate.py` six phases pass
  (`jeopardyAfter` < `timeout`; `ponr` on a named call step; no compensation on/after PONR —
  there is none; every system is a known registry id `cosmos`/`oso`).
- **Dry run:** `PATCH` pattern `{"lifecycleStatus": "test"}` → `POST
  /fulfillmentPattern/{id}/dryRun` `{"sampleOrderItem": {"productSpecificationVersionId":
  "<created spec id>", "characteristics": {"bandwidthMbps": 1000}, "sites": [{"id":
  "site-a"}, {"id": "site-b"}, {"id": "site-c"}]}}` → 200 `PlanPreview`, assert
  `itemCount == 4`, the four `stepId`s in topological order (`pilot-check`,
  `cosmos-activate`, `oso-activate`, `service-live`), `siteId: null` on each (no fan-out
  step), `dependsOn` edges as above, `ponr: true` only on `service-live`, `completionMode`
  `sync`/`callback` as declared → `PATCH` `{"lifecycleStatus": "published"}` → `PUT
  /serviceSpecification/{cfs}/fulfillmentPatternRef` `{"id": <pattern>}` → 200 with
  `fulfillable: true`. A dry run records the content-hash validation (`dryRunValidated`),
  which is the publication gate (`publish` before dry run is `409 DryRunRequired`).
- **Decomposition rule (service-catalog):** `POST /decompositionRule` `{"productSpecificationVersionId":
  <spec>, "condition": [{"characteristic": "bandwidthMbps", "op": "between", "value": {"min":
  100, "max": 1000}}], "targets": [{"serviceSpecificationId": <CFS>, "serviceRole": "CFS",
  "multiplicity": "perSite", "characteristicMappings": [{"from": "bandwidthMbps", "to":
  "bandwidthMbps"}, {"from": "vendor", "to": "vendor"}, {"from": "country", "to": "country"}]}]}`
  → `PATCH` `{"lifecycleStatus": "active"}`. `between` is inclusive (`conditions.py:5`), so
  the template's `bandwidthMbps` 1000 matches; `perSite` yields one CFS service-order item
  per order site (`site-a`, `site-b`, `site-c`), each carrying its site — delivering the
  per-site fan-out without a `fanOut` step; the mapped characteristics (only those present on
  the order) become the service-order item's `serviceCharacteristic`, the hub mapping payload
  (`evaluate.py:188-207`).

#### Projections, polling and deep links

- **Orchestration reads (admin token):** `GET /processFlow?orderId=<orderId>&limit=10` →
  plan id; `GET /processFlow/{planId}` → `job[]` (states, `jeopardy`, `stepId`, `siteId`,
  `attempt`, `stepName`); `GET /orderStatus/{orderId}`; `GET /falloutTask?state=open&orderId=<orderId>&limit=100`; `GET /falloutTask/{id}`, `POST /falloutTask/{id}/actions`.
- **Product-ordering read:** `GET productOrder/{orderId}` → `state` (`completed` for the main
  order; `inProgress` for the probe).
- **Project-management reads (PM token `galaxy-pm`, assigned to `customer-a`):**
  `GET customerProject?customerExternalId=customer-a&limit=100` → projects; for each,
  `GET milestone?customerProjectId=<id>&limit=100` → find the milestone with `orderId ==
  <mainOrderId>` (`Milestone.orderId` is returned; the contract has no `orderId` filter — the
  ADV-2 carry-forward); `GET projectSite?customerProjectId=<id>&limit=100` → sites and their
  services. The probe order's `site-probe` joins the same customer project (find-or-create),
  which is why the probe runs after the Act 4 assertions.
- **Polling:** the script polls with a 3 s sleep and per-stage deadlines (plan built ≤ 60 s;
  jeopardy raise ≤ 20 s from the first `waiting` observation; fallout readable ≤ 60 s; clear
  ≤ 60 s after completion; retry completes ≤ 90 s after the action; probe plan `partial`
  ≤ 30 s after the action; PM projections ≤ 30 s to reflect a transition). Every loop checks
  the overall `--timeout` budget first.
- **Deep links printed (ids and links only; never tokens, passwords or secrets):**
  `{StudioUrl}/operations/orders/{mainOrderId}`,
  `{PortalUrl}/projects/{projectId}/status`,
  `http://127.0.0.1:5174/operations/dead-letter` (and `?messageId=<seeded_id>` in
  `--hold-dead-letter`). Also printed: run id; the active spec, draft spec, CFS, pattern and
  rule ids; the hub listener id; the main order id, plan id, fallout task id; the probe order
  id and probe plan id; the DLQ-seeded message id; the restored/left-open status.

#### Dead-letter leg mechanics (D8)

1. **Listener:** `POST /tmf-api/event/v4/hub` with `Idempotency-Key` and body
   `{"callback": "sqs:walking-skeleton-demo", "query": "component=orchestration"}` → 201 `Hub`
   (the hub provisions the rule, queue `galaxy-eventhub-walking-skeleton-demo` (4-day retention)
   and DLQ `galaxy-eventhub-walking-skeleton-demo-dlq` (14-day), and verifies delivery active
   before acknowledging; allow the 20 s activation budget). 409 `AlreadyRegistered` → `GET /hub?state=active&limit=100`, find the entry with `consumerId == "walking-skeleton-demo"` and `query == "component=orchestration"` → reuse its id (assert found).
2. **Seed message (one):** `s3`-free, build the EventBridge event and `sqs:SendMessage` to the
   DLQ queue URL (`sqs:GetQueueUrl(QueueName="galaxy-eventhub-walking-skeleton-demo-dlq")`).
   Body:

   ```json
   {
     "version": "0", "id": "<eventId uuid>",
     "detail-type": "galaxy.orchestration.PlanItemFalloutEvent",
     "source": "urn:galaxy:orchestration",
     "time": "<rfc3339 now>", "region": "us-east-2", "resources": [],
     "detail": {
       "specversion": "1.0", "id": "<eventId uuid>",
       "source": "urn:galaxy:orchestration",
       "type": "galaxy.orchestration.PlanItemFalloutEvent",
       "subject": "<site-c cosmos-activate plan item id>",
       "datacontenttype": "application/json", "time": "<rfc3339 now>",
       "correlationid": "<corr uuid>", "orderid": "<main order id>",
       "data": {
         "eventId": "<eventId uuid>", "eventTime": "<rfc3339 now>",
         "eventType": "PlanItemFalloutEvent", "correlationId": "<corr uuid>",
         "event": {
           "planItem": {"id": "<plan item id>", "state": "fallout", "productOrderId": "<main order id>", "stepId": "cosmos-activate", "siteId": "site-c"},
           "falloutTask": {"id": "<fallout task id>", "state": "open", "failureReason": "polling reported failure"}
         }
       }
     }
   }
   ```

   The `SendMessage` response `MessageId` is the DLQ `MessageId` the dead-letter API exposes as
   `id`/`messageId`; the script keeps it as `seeded_id`.
3. **List:** `GET /deadLetter?limit=100` (admin token) → 200 array; assert an item with
   `messageId == seeded_id` and `consumerId == "walking-skeleton-demo"` is present (the list
   searches every active registration's DLQ live, receive-without-delete with visibility 0,
   `dead_letters.py` docstring; other leftover messages may exist and are not asserted against).
4. **Inspect:** `GET /deadLetter/{seeded_id}` → 200; assert `consumerId`, `messageId`, and
   `body.detail.type == "galaxy.orchestration.PlanItemFalloutEvent"` with
   `body.detail.orderid == <main order id>`.
5. **Redrive (default mode):** `POST /deadLetter/{seeded_id}/redrive` with header
   `Idempotency-Key: <key>` and **no body** → 200 `RedriveResult`; assert `messageId == seeded_id`,
   `consumerId == "walking-skeleton-demo"`, `eventId == <eventId uuid>`, `redrivenAt` present.
   Then `GET /deadLetter?limit=100` → the `seeded_id` is absent.
6. **Duplicate key:** `POST /deadLetter/{seeded_id}/redrive` again with the same
   `Idempotency-Key` → 200 with the original result (idempotency gateway replay; no second
   redrive), and the list still omits the message.
7. **`--hold-dead-letter`:** after steps 3–4 the script prints
   `http://127.0.0.1:5174/operations/dead-letter?messageId=<seeded_id>` and waits (bounded by
   `--hold-timeout`, default 120 s) polling `GET /deadLetter` every 3 s without redriving;
   when the operator confirms in the Studio and the message leaves the list, assert absence
   and continue; on timeout fail with the last observed list state (exit 1).

### MCP and agents

**None.** No MCP tool, AgentCore Gateway route, ADK agent, model profile, prompt, guardrail or
eval set is added or changed. The Studio view and the script call the delivered REST APIs with
human or operator credentials.

### UI

#### Routes and screens

| App | Route | Screen (new file) | Role gate | Reads | Live channel |
|---|---|---|---|---|---|
| Studio | `/operations/dead-letter` (optional search `messageId`) | `DeadLetterScreen` — dead-letter list + one message's detail + confirmed redrive | `eventOperator` or `admin` (`RoleGate`, fail closed, no read on a miss) | `listDeadLetter`, `retrieveDeadLetter` | none — no AppSync channel; list/detail re-read at `FALLBACK_POLL_MS` (30 s) |

`router.tsx`: `deadLetterRoute = createRoute({ getParentRoute: () => rootRoute, path: '/operations/dead-letter', validateSearch: (search) => { const messageId = typeof search.messageId === 'string' ? search.messageId.trim() : ''; return messageId.length > 0 ? { messageId } : {}; }, component: DeadLetterScreen })`, added to `routeTree`. `RootLayout.tsx`: nav link `Dead letter` → `/operations/dead-letter` rendered only when `hasAnyRole(user?.groups ?? [], EVENT_OPERATOR_ROLES)` (the existing Orders/Umbrella orders/Fallout links keep `ORDER_OPERATIONS_VIEW_ROLES`); the route itself is gated by `RoleGate` (the nav is convenience only).

`DeadLetterScreen` composition:
`<RoleGate roles={EVENT_OPERATOR_ROLES}><DeadLetterScreenContent/></RoleGate>` — the content
(and therefore every hook) mounts only on a role pass; a miss renders the shared
`AccessRefused` with the RoleGate default message `This screen requires one of these roles: eventOperator, admin.` and issues **zero** requests. Inside the content: `clients = useApi()`; `configured = clients.eventHub !== null`; when `!configured` render only the notice (no query is enabled → no request, no empty list); otherwise render the list section (DataTable-style columns) and, when `messageId` is set, the detail section.

Columns (list): Consumer (`consumerId`, cell `dead-letter-consumer-{messageId}`), Message id (`messageId`, `dead-letter-message-id-{messageId}`), Receive count (`approximateReceiveCount ?? '—'`, `dead-letter-receive-count-{messageId}`, end-aligned), Event type (`deadLetterEventType(body) ?? 'Unknown event type'`, `dead-letter-event-type-{messageId}`), Actions (Inspect button `dead-letter-open-{messageId}` that navigates to `/operations/dead-letter?messageId={id}`; Redrive trigger `dead-letter-redrive-{messageId}`). Row `dead-letter-row-{messageId}` (row key = `messageId`). The detail section (`dead-letter-detail`) shows consumer (`dead-letter-detail-consumer`), message id (`dead-letter-detail-message-id`), receive count (`dead-letter-detail-receive-count`), event type (`dead-letter-detail-event-type`), the body as a text node in `<pre data-testid="dead-letter-detail-body">`, and Close (`dead-letter-detail-close` → clears the search param).

#### States and `data-testid` conventions (pinned)

| State | `data-testid` | Notes |
|---|---|---|
| root | `dead-letter-screen` | heading `Dead-letter queue` |
| role gate miss | `access-refused` (+ `access-refused-message`, `access-refused-reason`, `access-refused-correlation-id`) | no mount of the content → zero reads |
| not configured (empty `eventHubApiBaseUrl`) | `dead-letter-not-configured` (`role="status"`) | text: `The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app.`; no list, no empty state, no request |
| loading (list) | `dead-letter-loading` (`role="status"`, skeletons) | while the list query is pending |
| list 403 | `access-refused` (+ reason + correlation id) | message `You do not have permission to view the dead-letter queue.`; no data |
| list/detail 503/5xx/network | `error-state` (ui-kit) + `error-correlation-id` + `error-retry` | network error text `Could not reach the API.`, no correlation id; Retry refetches the failed queries |
| empty list | `dead-letter-empty` (`EmptyState`) | title `No dead-lettered messages`; description names the next action (`Nothing is waiting in any active consumer's dead-letter queue.`) |
| list footer | `dead-letter-footer` | shown only when `X-Total-Count` > rows (`Showing the first 100 of N dead-lettered messages.`) |
| list row | `dead-letter-row-{messageId}`, cells `dead-letter-consumer-{id}`, `dead-letter-message-id-{id}`, `dead-letter-receive-count-{id}`, `dead-letter-event-type-{id}`, `dead-letter-open-{id}`, `dead-letter-redrive-{id}` | event type = `body.detail.type` or `Unknown event type` |
| detail loading | `dead-letter-detail-loading` | — |
| detail 403 | `access-refused` (+ reason + correlation id) | no body |
| detail 404 (not found) | `dead-letter-not-found` (`EmptyState`) | text `Dead-lettered message {messageId} was not found.`; no body; the detail query resolves 404 to `data: null`, not an error |
| detail error (non-403, non-404) | `error-state` + `error-correlation-id` + `error-retry` | retry refetches the detail |
| detail body | `dead-letter-detail` (+ the detail fields above) | body = `JSON.stringify(body, null, 2)` text node |
| redrive dialog | `dead-letter-redrive-dialog-{id}`, confirm `dead-letter-redrive-confirm-{id}`, dismiss `dead-letter-redrive-dialog-{id}-cancel`, dialog error `dead-letter-redrive-dialog-{id}-error` | `ConfirmAction` (Radix dialog: focus trap, Escape, keyboard) — label `Redrive`, title `Redrive dead-lettered message "{id}"?`, description `Moves the message back to the consumer's queue. The action is audited with you as the operator.`, confirm `Redrive message` |
| redrive refusal/error banner | `dead-letter-redrive-error` (`role="alert"`) + `dead-letter-redrive-error-reason`, `-message`, `-correlation-id` | 403/404/5xx: reason, message, correlation id; network: message only (`Could not reach the API.`), no correlation id |
| redrive result banner | `dead-letter-redrive-status` (`role="status"`) | `Redriven message {messageId} to {consumerId}` (+ ` (event {eventId})` when present) ` at {redrivenAt}.` |

State precedence (list/detail): role gate → not configured → loading → 403 (`AccessRefused`,
no data) → detail not-found (404) → error (`ErrorState`, first non-403 failure, with its
correlation id, Retry refetches every failed query) → empty → list/detail. The refusal banner
of a redrive never replaces the list with the detail not-found state (a redrive 404
`NotFound` / `Dead-lettered message not found` renders in `dead-letter-redrive-error`, not
`dead-letter-not-found`).

#### Env wiring (`StudioEnv.eventHubApiBaseUrl`)

- `readStudioEnv(env)` returns `eventHubApiBaseUrl: env.VITE_EVENT_HUB_API_BASE_URL ?? ''`; `appEnv()` merges `import.meta.env` with `window.__GALAXY_CONFIG__` so the hosting stack (row 33) can override at runtime without a frontend change.
- Semantics pinned by tests (`runtimeConfig.test.ts`): `readStudioEnv({}).eventHubApiBaseUrl === ''` (not configured); `readStudioEnv({ VITE_EVENT_HUB_API_BASE_URL: 'https://<api>.execute-api.us-east-2.amazonaws.com' })` returns it; `window.__GALAXY_CONFIG__ = { VITE_EVENT_HUB_API_BASE_URL: '/' }` → `readStudioEnv().eventHubApiBaseUrl === '/'` (same-origin).
- `createGalaxyStudioClients`: empty → `eventHub: null` (a null client cannot issue a request); `'/'` → base `/tmf-api/event/v4`; a host → `<host>/tmf-api/event/v4`. `EVENT_HUB_TMF_BASE` is exported beside the existing `*_TMF_BASE` constants.

#### Event-type parsing and body rendering

- `deadLetterEventType(body: unknown): string | null`: returns `body.detail.type` only when `body` is a non-null object, `body.detail` is a non-null object, and `body.detail.type` is a non-empty string; otherwise `null`. No fallback to `detail-type` or the row id, nothing fabricated.
- `UNKNOWN_EVENT_TYPE = 'Unknown event type'` — the placeholder shown in the list cell and the detail when the parse returns `null` (S2: `{"raw": "not-json"}` → placeholder, request still succeeds).
- `deadLetterBodyText(body: unknown): string` = `JSON.stringify(body ?? null, null, 2)` (stable 2-space indent; the parsed key order is preserved), with a `try/catch` falling back to `String(body)`. Rendered as `{bodyText}` inside `<pre data-testid="dead-letter-detail-body">` — a React text node; never `dangerouslySetInnerHTML`; no URL, link or HTML is derived from the body.

#### Queries (`apps/studio/src/features/order-operations/deadLetterQueries.ts`)

| Hook | Operation | Query key | Poll | Enabled / errors |
|---|---|---|---|---|
| `useDeadLetterList(enabled)` | `GET /deadLetter` `{query: {limit: 100}}` | `['deadLetters']` | `refetchInterval: FALLBACK_POLL_MS` | `enabled = configured`; returns `{data, totalCount, error, refetch, …}` (`totalCount` from `X-Total-Count`, `null` when absent/malformed); any failure rethrows the `ApiError` unchanged |
| `useDeadLetterDetail(messageId, enabled)` | `GET /deadLetter/{id}` `{path: {id: messageId}}` | `['deadLetter', messageId]` | `refetchInterval: FALLBACK_POLL_MS` | `enabled = configured && Boolean(messageId)`; **404 resolves to `data: null`** (the not-found state), every other failure rethrows the `ApiError` |
| `useRedriveDeadLetter()` | `POST /deadLetter/{id}/redrive` `{path: {id}, header: {'Idempotency-Key': key}}`, no body | mutation key `['redriveDeadLetter']` | — | variables `{messageId, key}`; throws `ApiError`; `onSettled` invalidates `['deadLetters']` and `['deadLetter', messageId]` (list refresh after every settle: success, 403, 404, 5xx, network) |

Polling is never faster than 30 s (`FALLBACK_POLL_MS` imported from `@galaxy/ui-kit`, asserted
`=== 30_000` in the component tests); no live subscription is registered. **Redrive
confirmation (`DeadLetterRedriveTrigger`, modelled on `FalloutActionTrigger`):** `const [key,
setKey] = useState(() => idempotencyKey())`; on confirm `await onSubmit(key)` then
`setKey(idempotencyKey())` in `finally` — one key per dialog instance, reused on resubmission,
rotated after settle; `ConfirmAction`'s busy guard prevents double submission; a dismissed
dialog sends nothing. On 200: set the status banner, clear the error banner; the `onSettled`
invalidation re-reads the list so the message leaves it. On refusal: set the error banner from
the `ApiError` (reason, message, correlation id) and the invalidation still refreshes. On a
non-`ApiError`: `Could not reach the API.` with no correlation id.

### Security and IAM

**No new IAM, role, policy, secret, table or bucket.** Least-privilege permissions exercised:

| Principal | Status | Permissions relevant here | Notes |
|---|---|---|---|
| Studio browser (`eventOperator` / `admin` Cognito user) | existing | none (no AWS credentials); presents the in-memory JWT to the event-hub API | `RoleGate` over `[eventOperator, admin]` is fail-closed and issues no read; the API's Cedar decision (`listDeadLetter`/`retrieveDeadLetter`/`redriveDeadLetter`) is the enforcement and fails closed (403 / 503) |
| event-hub API handler role | existing | `verifiedpermissions:IsAuthorized`, DSQL `event_subscription`/`event_redrive_audit`, SQS receive/send/delete on active DLQs/queues | unchanged; `orderOperations` is **not** granted the dead-letter actions (`infra/lib/event-hub-stack.ts`) |
| Operator workstation (script) | existing human credentials `aws-toolkit` | `secretsmanager:GetSecretValue`/`DescribeSecret` (and `CreateSecret` on `galaxy/dev/integration-hub/registry/<sys>/api-key` when absent), `dynamodb:GetItem`/`UpdateItem` on the CPQ state table, `sqs:GetQueueUrl`/`SendMessage` on `galaxy-eventhub-walking-skeleton-demo-dlq`, `cognito-idp:InitiateAuth` | no IAM user or role created; no ephemeral users |
| `galaxy-admin` user (Cognito) | seeded | `adminFullAccess` (covers management writes, `orchestrationCommand`, `viewOrchestrationData`, the event-hub actions) | used for setup, Act 1–3, the probe and the dead-letter leg |
| `galaxy-pm` user (Cognito) | seeded | assigned to `customer-a`; `readProjectData` row-scoped | the Act 4 project/site/milestone reads only |
| integration-hub / simulators / orchestration / project-management roles | existing | unchanged | exercised through their APIs |

**Secrets (existing only; names only, never values):**
`galaxy/dev/<sys>-simulator/api-key` (cosmos, oso; mirrored), `galaxy/dev/integration-hub/registry/<sys>/api-key` (created/mirrored when absent), `galaxy/dev/integration-hub/registry/<sys>/callback-hmac` (adopted), `galaxy/dev/identity/admin-user-password`, `galaxy/dev/identity/pm-user-password`. The script reads them in memory only, never prints them, and `_safe_body` returns only TMF `code/reason/message` or sorted key names. No secret is placed in the Studio bundle (`VITE_EVENT_HUB_API_BASE_URL` is a non-secret URL; the `VITE_*KEY*` source assertion is extended to the new view and `deadLetterQueries.ts`). The Vite proxy target env var is non-`VITE_` and never bundled.

**Callback authentication (unchanged, exercised):** simulator → hub `POST /callbacks/{systemId}` with `X-Galaxy-Signature` = HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"` (epoch seconds, 5-minute replay window, constant-time compare) using `galaxy/dev/integration-hub/registry/<sys>/callback-hmac`; hub → vendor `X-Api-Key` from the registry api-key secret; SSRF guard and rate limit on every hub call. The demo listener's DLQ is seeded by operator credentials (SQS IAM), not through a public endpoint.

**Input validation and exposure:** the only user-controlled value reaching the API is the
`messageId` path parameter taken from the list response, passed as `params.path.id` to the
generated client (encoded at the boundary; no hand-built URL, no interpolation); the message
body is untrusted text rendered as a text node (no `dangerouslySetInnerHTML`, no URL built
from the body, no `localStorage`/`sessionStorage`, tokens in memory only); the script's URL
guard refuses non-`https`, non-`*.execute-api.us-east-2.amazonaws.com`, userinfo and other
hosts (`--allow-url` skips only the host check and is never used in tests or docs); secret-shaped
values are handled by the delivered guards (hub envelope secret guard, orchestration
`assert_no_secrets`).

**Controls the security tests assert:** URL guard rejections (http, non-us-east-2 execute-api
host, private/loopback/link-local/metadata addresses, credentials in URL) and the local
override; no secret value appears in captured stdout/stderr (sentinel secrets in the fake
Secrets Manager); no `dangerouslySetInnerHTML`, no `localStorage`, no hand-written `fetch` in
the new view/queries; `X-Correlation-Id` present on every Studio request (wrapper);
`Idempotency-Key` present and body empty on redrive; zero requests when unconfigured or
role-refused; `vite.proxy.ts` is dev-only and target-guarded; `GALAXY_EVENT_HUB_PROXY_TARGET`
is absent from `apps/studio/src`; the hosted Studio renders the notice (no address);
no secret value in docs/tests.

### Configuration

| App / tool | Variable | Required | Default / example | Effect |
|---|---|---|---|---|
| Studio | `VITE_EVENT_HUB_API_BASE_URL` (build env, overridable by `window.__GALAXY_CONFIG__`) | optional; **empty/unset = not configured** | `'/'` for the local dev proxy, or `https://<event-hub>.execute-api.us-east-2.amazonaws.com` | event-hub API base (`/tmf-api/event/v4` appended); empty ⇒ `eventHub` client `null` ⇒ notice and no request |
| Studio dev server | `GALAXY_EVENT_HUB_PROXY_TARGET` (non-`VITE_`, dev only) | optional (needed only for the local dead-letter walkthrough) | `https://<event-hub>.execute-api.us-east-2.amazonaws.com` | enables `server.proxy['/tmf-api/event']` → target; must be `https://*.execute-api.us-east-2.amazonaws.com` (no credentials/path) else the dev server refuses to start |
| Studio | existing `VITE_COGNITO_*, VITE_PRODUCT_CATALOG_API_BASE_URL, VITE_SERVICE_CATALOG_API_BASE_URL, VITE_ORCHESTRATION_API_BASE_URL, VITE_IDENTITY_ACCESS_API_BASE_URL, VITE_APPSYNC_EVENTS_URL` | unchanged | — | unchanged (no AppSync URL is set in dev → no-live leg) |
| Demo script | `--outputs` | no | `infra/cdk-outputs.dev.json` | stack outputs source (`Galaxy-dev-{Identity,IntegrationHub,EventHub,ProductCatalog,ServiceCatalog,ProductOrdering,ServiceOrdering,Orchestration,ProjectManagement,CosmosSimulator,OsoSimulator,CpqSimulator,WebHosting}`) |
| Demo script | `--timeout` | no | `480` s (hard cap; target 5 min) | overall wall clock; exceeded → exit 2 |
| Demo script | `--run-id` | no | random 8 hex | run suffix for catalog names/families |
| Demo script | `--allow-url` | no | off | local self-check only: skips the execute-api host check (still `https`, no userinfo) |
| Demo script | `--hold-dead-letter` / `--hold-timeout` | no | off / `120` s | operator confirms the redrive in the local Studio; bounded wait |
| Demo script | `--dry-run` | no | off | prints the planned bodies (entries, mappings, pattern, rule) and exits 0 without network |
| Demo script | `AWS_PROFILE` | operator | `aws-toolkit` | region `us-east-2`, lazy `boto3` |
| Tests | `GALAXY_STUDIO_BASE_URL`, `GALAXY_E2E_USERNAME`, `GALAXY_E2E_PASSWORD`, optional `GALAXY_E2E_NONROLE_USERNAME`/`_PASSWORD`, `GALAXY_E2E_DEAD_LETTER=1`, optional `GALAXY_E2E_DEAD_LETTER_LIVE=1`, optional `GALAXY_PORTAL_BASE_URL` + `GALAXY_E2E_PROJECT_ID` | e2e only | — | gate the Playwright spec (skip cleanly when unset) |
| — | SSM parameters | none added | — | — |
| — | Feature flags | none | — | the view is switched solely by the event-hub address; `FALLBACK_POLL_MS` is a constant (30 000 ms), never configurable faster |

Build/deploy note: no `infra/**` change. The hosted Studio build receives no event-hub address
(row 33 sets the runtime config and forwarding); promoting the local proxy path is
`VITE_EVENT_HUB_API_BASE_URL=/` + the dev-server env var only.

### Error model

Every Studio failure is rendered from the server's TMF `Error` (or a generic message when no
TMF body exists); the UI never fabricates state. `ApiError.parsed` carries `status`, `code`,
`reason`, `message`, `correlationId`.

| Situation | Source / status | UI rendering | Hooks |
|---|---|---|---|
| Role gate miss | UI (no request) | `AccessRefused` naming `eventOperator, admin` | `access-refused` |
| No event-hub address | UI (no request) | notice, no list, no empty state | `dead-letter-not-configured` |
| Cedar deny on list/detail | 403 | `AccessRefused` with TMF `reason` + correlation id, no dead-letter data | `access-refused`, `access-refused-reason`, `access-refused-correlation-id` |
| List/detail 503 or 500 (incl. policy outage) | 503/500 | `ErrorState` with TMF message, correlation id, Retry refetching the failed queries | `error-state`, `error-correlation-id`, `error-retry` |
| List/detail network failure | fetch rejects | `ErrorState` `Could not reach the API.` without correlation id, Retry | `error-state` |
| Unknown dead-letter id (detail) | 404 `NotFound`, message `Dead-lettered message not found` | `dead-letter-not-found` naming the id, no body | `dead-letter-not-found` |
| Empty dead-letter queue | 200 `[]` | `dead-letter-empty` | `dead-letter-empty` |
| Redrive accepted (incl. key replay) | 200 `RedriveResult` | status banner with the returned result; list refreshed | `dead-letter-redrive-status` |
| Redrive refused: already redriven elsewhere | 404 `NotFound` `Dead-lettered message not found` | refusal banner (reason, message, correlation id) — **not** the detail not-found state; list refreshed (message leaves) | `dead-letter-redrive-error` (+ `-reason`, `-message`, `-correlation-id`) |
| Redrive forbidden | 403 `Forbidden` | refusal banner with reason/correlation id; message remains listed | same |
| Redrive 5xx / 400 / 409 absent (no 409 path) | 5xx/400 | refusal banner with reason/correlation id; list refreshed | same |
| Redrive network failure | fetch rejects | banner `Could not reach the API.` with no correlation id; list refreshed | same |
| Non-TMF gateway error | 502/504/HTML | `parseTmfError` → `code: Unknown`, `reason: unknownError`, `Request failed (<status>)`, correlation id from header when present | `error-state` / banner |
| Token expired | 401 then silent renew; failed refresh signs out (existing) | `ErrorState` with TMF reason | `error-state` |

Demo-script mapping (exit codes and messages): every assertion prints `FAIL  <check>  — <detail>`
with ids/states/reasons only and the run stops (exit 1). Expectation failures map as: missing
stack output / URL-guard refusal / sign-in failure / simulator secret missing / overall
`--timeout` → `BLOCKED`-style message and **exit 2**; an act assertion (HTTP status, projection
value, timing) → **exit 1**; a restore failure in `finally` → `RESTORE FAILED` message naming
the failing call and its runbook command and **exit 1** even when every act held.
Downstream HTTP errors are validated as TMF-shaped where the contract requires it (non-empty
`code` and `reason`): the draft-spec refusal is `400` with reason `InvalidInput` and a message
containing `in state 'draft'`; a fallout-action conflict is `409`; unknown ids are `404`; the
hub's redrive 404 is `NotFound`; hub invoke business outcomes are the `200 {status: failed,
error: {code, retryable, message}}` envelope (never an HTTP error).

### Test design hooks

**Test levels and locations.** Studio component/hook tests in
`apps/studio/src/test/deadLetter*.test.tsx` (Vitest + Testing Library + axe); the script
integration test and the delivered event-hub WSGI harness in
`tests/integration/test_walking_skeleton_demo.py`; payload/contract checks in
`tests/contract/test_walking_skeleton_demo.py`; security checks in
`tests/security/test_walking_skeleton_demo.py`; the gated Playwright spec in
`tests/e2e/walking-skeleton-demo.spec.ts`. Commands: `npm --prefix apps/studio run test`,
`npm --prefix apps/studio run typecheck`, `npm --prefix apps/studio run lint`,
`uv run pytest tests/integration/test_walking_skeleton_demo.py tests/contract/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q`,
`npx openspec validate wire-walking-skeleton-demo --strict`.

**Studio test doubles (`apps/studio/src/test/helpers.tsx`, extended).** `fakeEventHubClient(opts, calls)` — a path-dispatching GET/POST fake (`fakeCatalogClient`) that records `{method, path, body, headers, query, pathParams}` on the shared call log and throws `ApiError` from `{error}` results; `fakeStudioClients` adds `eventHub: fake.eventHub.client` (`GalaxyStudioClients.eventHub` becomes non-null); `renderStudioProviders(ui, {user, clients, endpoint})` mounts it unchanged (existing `ClientsProvider` + `AuthContext` with `rolesOfGroups(user.groups)`). Fixtures: `deadLetterFixture({id, consumerId, body, approximateReceiveCount})` with the spec seeds — `dl-1` (consumer `walking-skeleton-demo`, receive count 5, body `{version:"0", id, "detail-type":"galaxy.product-ordering.ProductOrderStateChangeEvent", source:"urn:galaxy:product-ordering", detail:{specversion:"1.0", id, source:"urn:galaxy:product-ordering", type:"galaxy.product-ordering.ProductOrderStateChangeEvent", subject:"po-1", correlationid:"corr-1", orderid:"po-1", data:{eventId, eventTime, eventType:"ProductOrderStateChangeEvent", correlationId:"corr-1", event:{productOrder:{id:"po-1", state:"inProgress"}}}}}`), `dl-2` (consumer `project-management`, `detail.type` `galaxy.orchestration.PlanItemFalloutEvent`), `dl-3` (body `{"raw": "not-json"}`); `redriveResultFixture({messageId, consumerId, eventId, redrivenAt})`; `tmfError(status, reason, message, correlationId)` returns the `{error}` result the fake throws.

**Studio scenario → test mapping (S1–S17, as pinned in the HLD Test criteria):**

| ID | Test file → case | Key assertions |
|---|---|---|
| S1 | `deadLetterScreen.test.tsx` `studio__dead_letter_list__shows_active_consumers` | rows `dl-1`, `dl-2` with consumer, message id, receive count, event type from `body.detail.type`; no `dl-3`-like extras; footer only when total > rows |
| S2 | `deadLetterScreen.test.tsx` `studio__dead_letter_list__unparseable_body_unknown_type` | `dl-3` row shows `Unknown event type`, consumer/id/count present, request succeeded (200) |
| S3 | `deadLetterScreen.test.tsx` `studio__dead_letter_list__empty_state` | `dead-letter-empty`, no `dead-letter-row-*` |
| S4 | `deadLetterScreen.test.tsx` `studio__dead_letter_detail__body_as_text` | detail consumer/id/count; `dead-letter-detail-body` text equals `JSON.stringify(body, null, 2)`; no markup interpretation |
| S5 | `deadLetterScreen.test.tsx` / `deadLetterQueries.test.tsx` `studio__dead_letter_states__list_503_retry` | 503 + `corr-9` → `error-correlation-id` `corr-9`; Retry issues a second `GET /deadLetter` (call count 2) |
| S6 | `deadLetterScreen.test.tsx` `studio__dead_letter_states__403_access_refused` | 403 `Forbidden` + `corr-3` → `access-refused-reason` `Forbidden`, `access-refused-correlation-id` `corr-3`, no rows |
| S7 | `deadLetterScreen.test.tsx` `studio__dead_letter_detail__not_found_naming_id` | detail 404 → `dead-letter-not-found` contains the id, no body |
| S8 | `deadLetterScreen.test.tsx` `studio__dead_letter_gate__non_role_refused_no_reads` and `orderOperationsSecurity.test.tsx` | groups without `eventOperator`/`admin` (`orderOperations`, `catalogManager`) → `access-refused` message names the roles; fake calls length 0 |
| S9 | `deadLetterScreen.test.tsx` `studio__dead_letter_gate__order_operations_refused` | `ops-1` (`orderOperations`) → `access-refused`, zero calls |
| S10 | `deadLetterScreen.test.tsx` `studio__dead_letter_redrive__confirmed_once_and_refreshed` | exactly one `POST /deadLetter/{id}/redrive`, `headers['Idempotency-Key']` set, no `body`; status banner reports the result; list re-read and `dl-1` absent |
| S11 | `deadLetterScreen.test.tsx` `studio__dead_letter_redrive__dismiss_sends_nothing` | open the dialog, dismiss (`dead-letter-redrive-dialog-{id}-cancel`) → no redrive call; `dl-1` still listed |
| S12 | `deadLetterScreen.test.tsx` `studio__dead_letter_redrive__404_not_found_banner_and_refresh` | redrive 404 `NotFound` / `Dead-lettered message not found` / `corr-4` → `dead-letter-redrive-error` (+ reason, message, correlation id), not `dead-letter-not-found`; list refreshed → `dl-1` gone |
| S13 | `deadLetterScreen.test.tsx` `studio__dead_letter_redrive__403_leaves_message_listed` | redrive 403 `Forbidden` / `corr-5` → banner; refresh still lists `dl-1` |
| S14 | `deadLetterScreen.test.tsx` `studio__dead_letter_redrive__same_key_resubmitted_once` + `tests/integration/test_walking_skeleton_demo.py` (WSGI harness) | the same dialog submitted twice carries the same key; the delivered handler returns the original 200 and redrives once |
| S15 | `deadLetterScreen.test.tsx` `studio__dead_letter_redrive__network_failure_no_correlation` | fake rejects → banner `Could not reach the API.` with no `dead-letter-redrive-error-correlation-id`; list refreshed |
| S16 | `deadLetterScreen.test.tsx`, `deadLetterQueries.test.tsx`, `runtimeConfig.test.ts` `studio__dead_letter_notice__unconfigured_no_reads` | `eventHub` null / env empty → `dead-letter-not-configured`, no `dead-letter-empty`, no `dead-letter-row-*`, zero calls; `readStudioEnv({}).eventHubApiBaseUrl === ''` |
| S17 | `deadLetterScreen.test.tsx` `studio__dead_letter_notice__configured_replaces_notice` | with the event-hub client present the list or empty state renders and no notice is shown |

Additional component/unit assertions: every query's `refetchInterval === FALLBACK_POLL_MS`
(30 000); a list load issues exactly one `GET /deadLetter`; detail issues one
`GET /deadLetter/{id}`; `useRedriveDeadLetter` invalidates both keys on settle; axe
(`wcag2a`, `wcag2aa`, `wcag21a`, `wcag21aa`, `wcag22aa`) clean on the loaded list, the detail,
the refusal/error/notice states and with the redrive dialog open; `deadLetterProxy.test.ts`
asserts `resolveEventHubProxyTarget` returns `null` for unset/blank, accepts a valid
`https://<api>.execute-api.us-east-2.amazonaws.com`, and throws for `http:`, another host,
a lookalike suffix, userinfo and a path/query; `orderOperationsSecurity.test.tsx` adds
`DeadLetterScreen.tsx` to `NO_DANGEROUS_HTML_FILES`, asserts no `dangerouslySetInnerHTML`,
no `localStorage`, no `GALAXY_EVENT_HUB_PROXY_TARGET` in `apps/studio/src`, no `VITE_*KEY*`,
and keeps the token/header logging checks.

**Demo integration test (`tests/integration/test_walking_skeleton_demo.py`).** `Runtime`
seams: `FakeHttp` dispatches `(method, path)` to (a) an in-process fake management API
(integration-hub `GET/POST/PATCH integrationSystem`, `GET/POST /mapping`, `POST
/mapping/{id}/versions`, `POST /mapping/{id}/activate`; catalog/ordering/decomposition/plan/
orchestration/project-management fakes with programmable projections; simulator control
`GET/PUT /_sim/<sys>/config`, `POST /_sim/<sys>/reset`, `GET /_sim/<sys>/workRecords`; CPQ
template/scenario/config/submission fakes), and (b) the **delivered event-hub WSGI harness**
(`tests/contract/event_hub_wsgi.py`): `/tmf-api/event/v4/*` is called through its `app` with
the `_call`-style environ (`test_event_hub_contract.py:252-293`), the harness's
`reset_harness()`/`events_client()`/`sqs_client()` fakes, the moto-backed idempotency table
(`galaxy-idempotency-contract`, module fixture `test_event_hub_contract.py:171-197`), and
`FakeSqs` seeded with `seed_queue("galaxy-eventhub-walking-skeleton-demo-dlq")` + `seed_messages`
(with `sqs.message(id, body)`); `FakeAws` supplies sentinel secrets (`describe_secret`/`get_secret_value`/`create_secret`), a moto DynamoDB CPQ state table holding the template row, and a moto SQS queue capturing the seeded `SendMessage`. Cases: Act 1 call order (spec before CFS before pattern attach; rule active before the order; dry run before publish) and payloads; registration entry-before-mapping, drift PATCH, idempotent re-run (no duplicate POSTs, request counts ≤ 30 management calls first run, ≤ 160 total, ≤ 90 on re-run); CPQ template update/restore and the draft refusal (`400 InvalidInput`); the main-order leg in order (partial-failure config, fallout, retry, completion), the probe leg (`compensate` → `cancelled`, plan `partial`), the dead-letter leg over the WSGI harness (register listener, seed, list contains `seeded_id`, inspect `body.detail.type`, redrive 200 `RedriveResult`, list omits it, duplicate key returns the original 200), exit codes (assertion fail → 1, missing output/URL-guard/sign-in → 2, restore failure → 1 with the message), and the secret-redaction check (capture stdout/stderr, assert no sentinel value appears).

**Contract test (`tests/contract/test_walking_skeleton_demo.py`).** Static payload fixtures
validated against the contracts and the delivered validator: the two `IntegrationSystemCreate`
bodies and the 12 `MappingCreate` bodies against `integration-hub.yaml` schemas; the pattern
document against `service-catalog.yaml` `FulfillmentPatternCreate`/`Step` and
`galaxy_fulfillment_dsl.validate.validate` (valid, zero issues); the decomposition rule,
product spec and CFS bodies; the probe `ProductOrder` body and the refusal TMF body against
`product-ordering.yaml`/`Error`; the seeded EventBridge/CloudEvents body against
`asyncapi/event-hub.yaml` envelope invariants; `DeadLetterMessage`/`RedriveResult` list and
redrive responses against `event-hub.yaml`. (No Schemathesis required for the static shapes;
the WSGI-driven list/inspect/redrive calls live in the integration test.)

**Security tests (`tests/security/test_walking_skeleton_demo.py`).** URL guard: refuses
`http://`, non-`us-east-2` execute-api hosts, lookalike suffixes, private/loopback/link-local/
metadata hosts and credentials in URLs; `--allow-url` still refuses http and userinfo;
`--dry-run` performs no network call; sentinel secrets never appear in stdout/stderr or in
raised messages; the redrive command body is absent and `Idempotency-Key` is present; the
draft refusal happens before any order exists; the seeded DLQ body contains no secret-shaped
value (`assert_no_secrets`-style check); the Studio source assertions listed above.

**Playwright e2e (`tests/e2e/walking-skeleton-demo.spec.ts`, gated).** Skips unless
`GALAXY_STUDIO_BASE_URL`, `GALAXY_E2E_USERNAME`, `GALAXY_E2E_PASSWORD` and
`GALAXY_E2E_DEAD_LETTER=1` are set (a locally run Studio with the same Cognito env; sign-in
helper as `studio-order-operations.spec.ts`). The dead-letter view is driven with
`page.route('**/tmf-api/event/v4/deadLetter**', …)` returning the spec fixtures (list
`dl-1`/`dl-2`/`dl-3`, detail 200/404, 503, 403, redrive 200/404/403/network abort) unless
`GALAXY_E2E_DEAD_LETTER_LIVE=1` (then the Vite-proxied dev event hub is used), covering S1,
S2, S3, S4, S5, S6, S7, S10, S11, S12, S13, S15 and the notice (launch with an empty
`VITE_EVENT_HUB_API_BASE_URL`; S16/S17). The refusal legs (S8/S9) run only with the optional
`GALAXY_E2E_NONROLE_USERNAME`/`_PASSWORD`. The Portal leg (gated on `GALAXY_PORTAL_BASE_URL` +
`GALAXY_E2E_PROJECT_ID`) opens `/projects/$projectId/status`, asserts the no-live stale banner
(`live-stale-banner[data-reason="not-configured"]`) and the milestone's jeopardy/state from the
delivered projection.

**Operator-gated evidence (recorded, not CI):** `scripts/demo-walking-skeleton.py` exit 0 with
every assertion held; `scripts/smoke_capability_routing.py --legs 5,perf` unchanged with p50/p95/p99
within the inherited budgets; results summarised in `docs/runbooks/walking-skeleton-demo.md` and
the change's `factory/` records (ids/states/links only, no secrets).

**Seed data and timings the tests rely on:** CPQ template row `tpl-ott-dia-3site` (one item,
`bandwidthMbps` 1000 + `ottSecurity` true, places `site-a/b/c`, customer `customer-a`,
requested completion `2027-01-15T00:00:00Z`); seed `demo-seed-1` (partial-failure site-c fails);
`jeopardyAfter` `PT18S`, `pollInterval` `PT5S`, `timeout` `PT30M`, retryPolicy
`maxAttempts 1, PT1S, 1.0, PT1S` on sync steps and `maxAttempts 2, PT5S, 2.0, PT10S` on the
activate steps (a retryable invoke failure retries once inside the step; the scripted failures
are non-retryable at the poll/fallback layer); deadlines: plan built ≤ 60 s, jeopardy raise
≤ 20 s after the waiting step starts, clear ≤ 60 s after completion, fallout task readable
≤ 60 s, retry completes ≤ 90 s after the action, probe plan `partial` ≤ 30 s after the action.

### HLD "For detailed design" question → answer

| HLD question | Answered in |
|---|---|
| 1. Studio route and module layout, `data-testid`s, RoleGate placement | UI › Routes and screens; UI › States and `data-testid` conventions |
| 2. Env wiring, `EVENT_HUB_TMF_BASE`, runtime-config override, Vite proxy var and guard | UI › Env wiring; Integration › Studio ↔ event hub; Configuration; UI›Queries |
| 3. Event-type parsing (`body.detail.type`), unknown placeholder, body text | UI › Event-type parsing and body rendering |
| 4. Queries, polling, keys, error mapping, refresh after redrive | UI › Queries |
| 5. Demo script structure, flags, stage functions, seams, exit codes, assertions | Handlers and modules (script table); Workflows (Act 3/4 leg); Configuration; Error model |
| 6. Registry entries and mappings, ensure/version/activate, secret mirror/adoption | Integration › Demo script → integration-hub management API |
| 7. CFS spec, pattern graph, retry/timeout/jeopardy, dry-run, rule | Integration › Pattern and decomposition rule documents; Workflows (Act 3/4 leg) |
| 8. Simulator scenario plan, callback URL, delays, scopes, restore | Integration › Simulator scenario plan; Workflows (jeopardy leg); Verification C-5/C-6 |
| 9. Dead-letter leg mechanics, seed shape, assertions, `--hold-dead-letter` | Integration › Dead-letter leg mechanics |
| 10. CPQ template alignment, draft spec, seed confirmation | Integration › CPQ template alignment; (seed: no change) |
| 11. Projections, polling, deep links, printed output | Integration › Projections, polling and deep links; Workflows (Act 3/4 leg) |
| 12. Failure and restore handling, exit codes, runbook commands | Error model; Handlers and modules (`restore_all`); Integration › Simulator scenario plan (`finally`); Docs content |
| 13. Test doubles, WSGI harness wiring, e2e routes, counts/timings | Test design hooks |
| 14. Docs content | Docs content |

### Docs content

- `docs/demo/wire-walking-skeleton-demo.md`: purpose and the two-leg Act 3 reconciliation (D9 as amended); preconditions (deploy order per `docs/runbooks/deploy-dev.md` §3r, `aws login --profile aws-toolkit`, `uv run --with boto3`); the one command; the act-by-act walkthrough with the exact `PASS` lines, the plan/depth assertions, the probe explanation and its open `inProgress` probe order, the deep links (hosted Studio order, hosted Portal status, local Studio dead letter); the local Studio dead-letter moment (`VITE_EVENT_HUB_API_BASE_URL=/`, `GALAXY_EVENT_HUB_PROXY_TARGET=<dev event hub>`, `npm run dev -w apps/studio`, port 5174, sign in as `galaxy-admin` or an `eventOperator` user, the confirmed redrive, `--hold-dead-letter`); the plain statement that the **hosted Studio shows the not-configured notice until `assign-projects-through-user-groups` (row 33) forwards `/tmf-api/event/*` and sets the address**; carry-forwards (row 19 live channels + ADV-2, row 33 Portal live/forwarding + ADV-2 `orderId` filter, row 24 brief, CHANGELOG other change); talking points (TMF conformance, config-only wiring, signed callbacks, hmac, projections not executions, fail-closed Cedar).
- `docs/runbooks/walking-skeleton-demo.md`: preconditions; exact commands (demo run, `--dry-run`, leg 5/perf `--legs 5,perf`); budgets (run ≤ 5 min target / 8 min cap, ≤ 30 management calls, ≤ 160 HTTP requests first run / ≤ 90 re-run, jeopardy ≤ 20 s / cleared ≤ 60 s, fallout ≤ 60 s, retry ≤ 90 s; inherited smoke perf budgets) with where each is asserted; recording p50/p95/p99 and pass/fail in the change records; run-suffixed artifacts list and cleanup (no DELETE routes; simulator reset; listener unregister; DLQ redrive; dev teardown §5); recovery commands (CPQ template restore `aws dynamodb update-item …` with `:vid`/`:cid`; `POST /_sim/<sys>/reset`; `PUT /_sim/<sys>/config {"callbackUrl": …}`; `DELETE /tmf-api/event/v4/hub/{id}`; `POST /deadLetter/{id}/redrive` with a fresh `Idempotency-Key`; `aws login --profile aws-toolkit`); the hosted-notice statement and the carry-forward list.
