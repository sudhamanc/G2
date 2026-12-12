# Demo: add-orchestration — Act 6, catalog-driven orchestration

**Change 6 of the order-walking-skeleton roadmap**
(`docs/roadmap/order-walking-skeleton.md`) — the fulfillment half of demo
narrative **Act 3** ("the order decomposes into service orders, the
orchestration plan is built, and plan items execute as durable executions"),
following the proposal's Act-3 demo story. A decomposed order becomes a
persisted **orchestration plan** whose items execute as **Lambda Durable
Functions** executions through the integration hub: a viewer watches the plan
graph appear, the first item's wait resolved by the target system's signed
callback (the hub-completed durable wait that proves the cross-stack grant),
the plan roll up and the order status served **from events** — never by
querying executions. The guard rails prove the invariants: no token → 401, a
`customerProjectManager`-role caller → 403 on **reads and commands**
(orchestration exposes no customer-scoped read surface), and a hold freezes
progress.

The live act is a curl walkthrough against the deployed dev environment
(~4 minutes). The **durable-execution stress mechanics** — waits, jeopardy on
timers, a scripted failure recovered by saga compensation, a failed item
landing in the fallout queue where an operator's retry resumes it — are shown
by the component's **durable local runner** (the SDK's test runner, the
tested and reproducible artifact) and dry-run against dev at deploy; the full
simulator-driven live matrix lands with the fulfillment simulators (change
`add-fulfillment-simulators`, #8). Every step below is one command with its
expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3p):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-ProductCatalog`, `Galaxy-dev-ServiceCatalog`,
  `Galaxy-dev-ProductOrdering`, `Galaxy-dev-ServiceOrdering`,
  `Galaxy-dev-IntegrationHub`, `Galaxy-dev-IntegrationHubStub` and
  `Galaxy-dev-Orchestration`. `infra/cdk-outputs.dev.json` then carries
  `ApiEndpoint` (Orchestration), `ApiUrl` (IntegrationHub),
  `ApiEndpoint` / `StubSystemId` (IntegrationHubStub), `EventHubApiUrl`
  (EventHub) and `UserPoolId` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`;
  export `AWS_PROFILE=aws-toolkit` if needed) — needed for the queue-polling
  leg.
- Two access tokens:
  - `OPS_TOKEN` — an order-operations caller. The delivered `galaxy-admin`
    user works via the `adminFullAccess` blanket permit (it carries both
    `orchestrationCommand` and `viewOrchestrationData`).
  - `PM_TOKEN` — the `galaxy-pm` user (customer-project-manager role) for the
    403 leg.
- A hub listener for the produced events (TMF688 `POST /hub` on the event-hub
  API; the hub provisions queue `galaxy-eventhub-orch-demo` + DLQ + bus rule).
  Register with the **source-prefix query `component=orchestration`** (board
  m-0082: `eventType=` detail-type-suffix queries have been observed to miss
  events):

  ```bash
  HUB_URL=<EventHubApiUrl output>
  # Any operator token: reuse OPS_TOKEN when it is the admin user's
  # (adminFullAccess covers every hub operation).
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $OPS_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:orch-demo",
         "query": "component=orchestration"}'
  ```

  **Expected:** `201` with the subscription resource.
- **A service order to orchestrate.** The demo starts from a decomposed order
  (the Act-4/Act-5 flow: a CPQ order accepted by product-ordering and
  decomposed by service-ordering into a `ServiceOrder` whose items cite a
  service specification with an attached **published** fulfillment pattern —
  three dependent steps, one PONR-flagged, one named milestone). The pattern's
  system calls route through the integration hub to the registered
  `integration-hub-stub` target (registered as in `docs/demo/add-integration-hub.md`;
  the stub stands in for the change-8 Cosmos/OSO simulators). The exact seed —
  the service order id and the pattern's system registration — is confirmed at
  the deploy dry-run (see the status note).

Shell shorthand for the steps below:

```bash
API_URL=<Orchestration ApiEndpoint output>
BASE="$API_URL/tmf-api/processFlowManagement/v4"
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-orch-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
SO_ID=<service order id from the seed>
PO_ID=<product order (root order) id from the seed>
```

## Steps and expected results

### 1. Guard rails — no token 401, customer-PM role 403 (0:30)

```bash
curl -si "$BASE/processFlow" | head -1                       # no token
curl -si -H "Authorization: Bearer $PM_TOKEN" \
  "$BASE/processFlow" | head -1                              # galaxy-pm (read)
curl -si -X POST "$BASE/planBuildingTrigger" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act6-forbidden" \
  -d "{\"serviceOrderId\": \"$SO_ID\"}" | head -1            # galaxy-pm (command)
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body (non-empty
`code`/`reason`) — there are no anonymous endpoints. The second and third
calls: `403` `Forbidden` (Cedar deny, audited) — **reads are gated too**
(`viewOrchestrationData` is deliberately **not** granted to
customerProjectManager; orchestration plans carry no customer row key, so
row-filtering is not implementable at this layer, and token-only reads would
expose every customer's plans). Talking point: the Project Portal's
customer-scoped status comes from project-management projections row-filtered
by PM assignment (change `add-vertical-slice-ui`), so no customer-facing
capability is lost.

### 2. The plan is built — async event + sync trigger, one result (0:45)

The `ServiceOrderCreateEvent` from the seed's decomposition already triggered
plan building asynchronously. Confirm the plan, then re-trigger synchronously:

```bash
curl -s -H "Authorization: Bearer $OPS_TOKEN" \
  "$BASE/processFlow?serviceOrderId=$SO_ID" | jq '.[0].id'
PLAN_ID=<id from the response>

# The sync twin — the same idempotent handler keyed on the service order:
curl -s -X POST "$BASE/planBuildingTrigger" \
  -H "Authorization: Bearer $OPS_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act6-trigger-$(uuidgen)" \
  -d "{\"serviceOrderId\": \"$SO_ID\"}" | jq '{id, state, generation}'
```

**Expected:** the collection returns the plan for the service order; the sync
trigger returns the **original** plan (same `id`, `state: "active"`,
`generation: 1`) — **no second plan, no second event** (one plan per service
order, `UNIQUE (service_order_id)`). Talking point: the plan was built by
expanding each service item's **published** pattern version with the shared
pure expander (`galaxy_fulfillment_dsl.expand()`) — the same function the
catalog dry run uses, so preview and execution cannot drift. **New products
need catalog data and patterns, not code.**

### 3. Read the plan graph — TMF701 `processFlow` with the embedded `job[]` (0:45)

```bash
curl -s -H "Authorization: Bearer $OPS_TOKEN" \
  "$BASE/processFlow/$PLAN_ID" | jq '{id, state, generation, jeopardy,
    jobs: [.job[] | {id, stepId, state, dependsOn, ponr, pastPONR, siteId}]}'
```

**Expected:** `200` with the plan and its **embedded `job[]` graph** — each
item carries its service-order-item ref, pattern version, `dependsOn` edges,
`ponr` position, `siteId` (per-site fan-out) and state. TMF630 conventions
throughout: `id`/`href`/`@type`, `offset`/`limit` + `X-Total-Count`/
`X-Result-Count` on collections, `fields=` allow-list. Talking point: this is
the read model the Studio order-operations cockpit and the Project Portal
status screens consume (change `add-vertical-slice-ui`) — served from the plan
tables, **never by querying durable executions**.

### 4. Watch an item execute — the callback resolves the wait (1:15)

The coordinator started the first eligible item as its own durable execution.
It invoked the target system through the hub; the target's **signed callback**
correlates and completes the durable wait. Poll the plan graph and the order
status as the items advance:

```bash
# The plan graph as items complete and dependents start:
curl -s -H "Authorization: Bearer $OPS_TOKEN" \
  "$BASE/processFlow/$PLAN_ID" | jq '[.job[] | {stepId, state}]'

# The order-level roll-up projection (keyed on the product order id):
curl -s -H "Authorization: Bearer $OPS_TOKEN" \
  "$BASE/orderStatus/$PO_ID" | jq '{state, jeopardy, itemsTotal,
    itemsCompleted, itemsRunning, lastSignal}'
```

**Expected:** items move `pending → running → waiting → completed`; when an
item completes, the coordinator starts its dependents (no order-level
execution exists — the coordinator is a plain event-driven Lambda). The
`orderStatus` projection rolls up the item states (`itemsCompleted` climbs,
`lastSignal` reflects the latest upstream report). **The wait was completed by
the target system's own signed callback, routed by the hub to the durable
execution via the `callbackId` passed on `/invoke`** — the cross-stack grant
(TM-ORCH-03) exercised end to end. Talking point: **no execution lives at
order level**, so an order can stay open past 12 months; the plan is data, the
coordinator is event-driven, and items roll over their waits (ADR-0020).

### 5. A hold freezes progress; unhold resumes (0:30)

```bash
curl -s -X POST "$BASE/processFlow/$PLAN_ID/hold" \
  -H "Authorization: Bearer $OPS_TOKEN" -H "Idempotency-Key: demo-act6-hold-$(uuidgen)" \
  | jq '{state}'
curl -s -X POST "$BASE/processFlow/$PLAN_ID/unhold" \
  -H "Authorization: Bearer $OPS_TOKEN" -H "Idempotency-Key: demo-act6-unhold-$(uuidgen)" \
  | jq '{state}'
```

**Expected:** `hold` → the plan is `hold` and **frozen** — no new item starts
while the hold is in place (an item completing during the hold does not start
its dependents); `unhold` → `active` and progress resumes. Commands require
`orchestrationCommand` and an `Idempotency-Key` (resubmission returns the
original result).

### 6. The events — served from the transactional outbox (0:45)

```bash
aws sqs receive-message --queue-url "$QUEUE_URL" \
  --max-number-of-messages 10 --wait-time-seconds 20 \
  --profile aws-toolkit --region us-east-2 \
  --query 'Messages[].Body' --output text
```

**Expected:** the envelopes for the plan's lifecycle —
`type = galaxy.orchestration.<EventType>` (`OrchestrationPlanCreateEvent`,
`PlanItemStateChangeEvent`, …), `source = urn:galaxy:orchestration`, `subject`
= the affected resource id (plan id / item id), the `correlationid` extension
**always** present (the acting request's, preserved end to end), the `orderid`
extension **always** present and equal to the **product order** id (every
orchestration event is order-scoped), and `data.eventId == envelope id`
(consumers dedupe on it). Talking point: each event row was written in the
**same DSQL transaction** as the state change, then published through the hub
boundary with the component's dedicated M2M client bound to
`sourceComponent == "orchestration"` — a hub outage delays an event, never
loses it (the sweeper republishes; consumers dedupe on `eventId`).

## The durable execution under stress (the Act-3 showcase)

The live hub+stub completes each wait as soon as the target's callback lands
(the stub delivers its signed callback synchronously), so the stress mechanics
— a wait that **times out into jeopardy**, a **scripted failure** exhausted
into **fallout** and recovered by an operator's retry, a **saga compensation**
on a pre-PONR cancellation, and the **one-year rollover** — are shown by the
component's durable local runner, which scripts the hub seam and the virtual
clock:

```bash
cd services/orchestration
uv run pytest tests/workflows -q
```

**Expected:** 27 passed. The suite drives the `@durable_execution` handler
through the SDK's `DurableFunctionTestRunner` (`skip_time=True`) and looks the
named steps up by name. It proves, against the real handler:

- **Callback completes the wait; a late callback falls back to polling** and
  polling exhaustion falls out (timeout as the failure reason).
- **A wait timeout raises jeopardy** (`PlanJeopardyRaisedEvent`) and jeopardy
  clears on recovery; the at-risk item is visible in the projection.
- **Exhausted retries create a fallout task** (`PlanItemFalloutEvent`, one
  transaction) and an **operator's retry resumes the item** from its failed
  step with a fresh attempt.
- **Pre-PONR cancellation runs the saga compensations in reverse order**
  (named `compensate-<stepId>` steps, each an idempotent hub invoke); a
  **post-PONR** item is **reported upstream, not silently cancelled**.
- **Invalid control commands** (cancel/amend at or past PONR, retry in the
  wrong phase) are a **no-op + audit, never a state change** — the item keeps
  waiting (the PONR TOCTOU rule, TM-ORCH-02).
- **The one-year rollover guard** persists `resume_state`, self-invokes at
  generation `g+1` and continues from `resume_state` — no duplicated work,
  none lost (`rolled_over` continuation, ADR-0020).
- **No secret or PII** ever reaches a step result, a callback payload or a log
  (`assert_no_secrets` before `external_refs` is persisted and before any
  callback/result payload is logged — TM-ORCH-06).

The deployed dry-run of these legs (one hub-completed durable wait, a scripted
failure landing in fallout and an operator retry resuming it, jeopardy raising
and clearing) happens in **deploy task 10.2** and is recorded in
`factory/deploy-report.md`. The full **simulator-driven** live matrix —
configurable callback delay (exercising the polling fallback), scripted
first-failure scenarios (exercising saga/fallout) and slow timers (exercising
jeopardy raise/clear) — lands with the fulfillment simulators (change #8),
whose per-scenario controls the hub forwards; the integration-hub stub's
scenario headers are not forwarded by the hub, so this change's live demo
scripts failures through the hub registry instead (re-pointing an entry — the
live-onboarding promise, config with no deploy).

## Talking points

- **TMF standards:** TMF701 v4 `processFlow` (plan) + `job` (plan item) under
  TMF630 conventions — `id`/`href`/`@type`, paging with totals headers,
  `fields=`, filtering, TMF `Error` bodies on every rejection
  (401/403/404/409/503), `Idempotency-Key` on the six commands. `job`,
  `falloutTask` and `orderStatus` are Galaxy-extension resources under the
  TMF701 base path. One contract
  (`contracts/openapi/orchestration.yaml`), Schemathesis-verified, kept
  strictly conformant so it doubles as the future orchestration agent's MCP
  tool surface.
- **Catalog-driven orchestration:** the plan is built from decomposition output
  + the **published** fulfillment pattern with the **shared pure expander** —
  preview and execution cannot drift, and a new product needs catalog data and
  patterns, not code. The pattern version is stamped at build time, so an
  in-flight plan keeps its version while a newly published version drives new
  plans with no redeployment.
- **Durable executions, one per plan item:** the repository's first Lambda
  Durable Functions use (ADR-0020) — named-execution idempotency, one
  control/result callback per wait, the two generation counters (revision vs.
  execution), and the one-year rollover. **No order-level execution**, so
  orders stay open past 12 months.
- **Sync + async on every edge:** plan building has a sync REST trigger and an
  async hub-event twin sharing one idempotent handler; commands are idempotent
  under `Idempotency-Key`; events flow through the transactional outbox → hub
  boundary → per-listener queue with sweeper recovery and consumer dedupe
  (at-least-once, exactly-once effect).
- **Status from events, never executions:** the plan graph and the order-status
  roll-up are event-fed projections, idempotent under redelivery — the read
  model the Studio cockpit and Project Portal consume.
- **Fail-closed security:** reads gated by `viewOrchestrationData` and commands
  by `orchestrationCommand` (both fail closed — policy outage → 503, never
  access); the customer-project-manager role has **neither**; external-origin
  data is redacted before it is persisted or logged; the publisher is a
  dedicated M2M client bound to `sourceComponent == "orchestration"`.

## Cleanup (after the demo)

None required — the demo is re-runnable: each run orchestrates a fresh service
order (new idempotency keys), so a second run simply builds the next plan.
Optional: unregister the listener
(`DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id>` with an operator
token — the hub deletes its own queue). Full environment teardown, including
the dedicated M2M client and its secret (the provisioner delete is a no-op by
design): `docs/runbooks/deploy-dev.md` §5 (orchestration teardown).

---

*Status note (updated at the m-1253 redeploy, task 10.2): the `Galaxy-dev-
Orchestration` stack and its four additive platform entries are deployed to dev,
and the hub listener-registration defect (m-1253) is **fixed and redeployed** —
three consumers with distinct consumer_ids (`orchestration-so` / `-po` / `-self`),
three delivery queues, three ESMs on the coordinator, the legacy single-consumer
registration retired (verified: three bus rules on the bus, the legacy rule gone,
three ESMs Enabled; `factory/deploy-report.md` › Redeploy). **Verified live:**
the guard rails (step 1 — no-token 401, customer-PM 403 on reads AND commands),
the seed → order → decompose → plan-build chain through the new three-consumer
layout (steps 2–3 — the `ServiceOrderCreateEvent` arrives on the `-so` queue and
the coordinator builds the plan + starts the first items), the hub-completed
durable wait (step 4 — proven in the first dry-run: a plan item's first step ran
`running → completed` with the target's signed callback resolving the wait,
exercising the TM-ORCH-03 cross-stack grant), and the fallout → operator-action
path (a step on an unregistered operation fails deterministically → a fallout
task → the operator registers the operation via the config-driven registry PATCH
→ the retry is accepted). **Still blocked (m-1255, backend scope):** the items
cannot COMPLETE — the stub's deterministic activation ids
(`sha256(GALAXY_STUB_SEED:counter)`, counter resets per warm environment) collide
with the hub's 7-day-TTL correlation store (`duplicate-external-ref`,
non-retryable) on every cold start, and a cold `/invoke` (8.9–14.5 s) exceeds the
5 s hub_client read timeout — so items fall to fallout instead of completing, and
the coordinator's advance to the dependent items (the m-1253 end-to-end proof)
cannot be demonstrated until the stub/hub fix lands (board m-1255; root cause +
evidence in `factory/deploy-report.md` › Blockers). The jeopardy leg needs the
change-#8 slow-timer / never-callback simulator hooks (the stub's synchronous
callback resolves the wait before the `jeopardyAfter` window). The stress-
mechanics legs (fallout/retry, jeopardy) are exercised by the durable local runner
today; the simulator-driven live matrix lands with change #8. The three additive
infra gaps the first dry-run surfaced (known-systems vocabulary, upstream
audience, plan-item/router env) are fixed and recorded in
`factory/deploy-report.md` (board m-1251/m-1252/m-1254).*