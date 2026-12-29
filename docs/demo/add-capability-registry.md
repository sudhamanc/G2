# Demo: add-capability-registry — capability routing, vendor swap by configuration, manual fallback

**~5 minutes.** Fulfillment-pattern call steps invoke an **abstract capability**
instead of a fixed system operation. An integration engine registers the
capability vocabulary (`activateService`, `provisionDevice`), binds each
capability to a registered system's operation through a **capability adapter**,
and configures **effective-dated, context-keyed routing rules**. When an order
runs:

1. its `activateService` step resolves by order context (vendor/region) to
   the matching vendor adapter — **the published pattern does not change**;
2. its `provisionDevice` step has no matching route, so it runs as a **manual
   task** for order operations — no external system is called; the operator
   enters a serial number, the task completes, and the **next step of the same
   workflow version runs unchanged**;
3. a new higher-priority rule with a future effective date **does not touch
   the in-flight order** (its routing is pinned). The **next order** picks up
   the new adapter at the rule's effective instant with **no deploy and no new
   workflow**; a delivered fixed-system pattern is unchanged.

> **Operator-gated.** Automatic deployment is OFF. Every step in this script
> runs against the deployed **dev** environment in `us-east-2`
> (`AWS_PROFILE=aws-toolkit`) and is **not executable** until a human approves
> the dev deploy. Release order after both reviews PASS and
> `factory/test-report.md` is green: `Galaxy-dev-Identity` →
> `Galaxy-dev-IntegrationHub` → `Galaxy-dev-ServiceCatalog` →
> `Galaxy-dev-Orchestration`; confirm migrations `0024`–`0029` (hub) and
> `0025`–`0033` (orchestration) were applied through `schema_migrations`. The
> approved dev deploy, the post-deploy smoke, and `factory/deploy-report.md`
> (idle cost ≈ $0) are an operator gate — no executable deployment task exists
> in the change plan. The post-deploy smoke and performance harness is
> [`scripts/smoke_capability_routing.py`](../../scripts/smoke_capability_routing.py).

## Setup (before the demo)

**Endpoints and tokens** (stack outputs in `infra/cdk-outputs.dev.json`; the
smoke harness resolves them itself):

```bash
HUB_URL=<Galaxy-dev-IntegrationHub ApiUrl or ApiEndpoint output>
ORCH_URL=<Galaxy-dev-Orchestration ApiEndpoint output>
SC_URL=<Galaxy-dev-ServiceCatalog ApiEndpoint output>
PC_URL=<Galaxy-dev-ProductCatalog ApiEndpoint output>
PO_URL=<Galaxy-dev-ProductOrdering ApiEndpoint output>
SO_URL=<Galaxy-dev-ServiceOrdering ApiEndpoint output>
SIM_COSMOS=<Galaxy-dev-CosmosSimulator ApiEndpoint output>/_sim/cosmos
SIM_OSO=<Galaxy-dev-OsoSimulator ApiEndpoint output>/_sim/oso

HUB_BASE="$HUB_URL/tmf-api/integrationHubManagement/v5"
ORCH_BASE="$ORCH_URL/tmf-api/processFlowManagement/v4"
SC_BASE="$SC_URL/tmf-api/serviceCatalogManagement/v5"
PC_BASE="$PC_URL/tmf-api/productCatalogManagement/v5"
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
SO_BASE="$SO_URL/tmf-api/serviceOrderingManagement/v5"

ADMIN_TOKEN=<galaxy-admin Cognito access token>
IE_TOKEN=<integrationEngineer Cognito access token>      # registry author
OPS_TOKEN=<order operations Cognito access token>         # manual-task operator
# No token value is ever stored in config, a script or a log line.
```

**Registered systems behind the adapters.** The delivered Cosmos and OSO
simulators are registered `hub_system` entries with a declared `activateService`
operation (the smoke defaults `--system-a cosmos --system-b oso` and resolves
each system's operation automatically). A **second vendor adapter** is
configuration only — no simulator or code change.

**Run the operator-gated smoke harness** (creates its own run-suffixed catalog
and registry data; needs `infra/cdk-outputs.dev.json` and AWS credentials):

```bash
python3 scripts/smoke_capability_routing.py --help     # no network / AWS needed
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_capability_routing.py --legs 1,2,3,4
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_capability_routing.py --legs 5      # demo path
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_capability_routing.py --legs perf    # budgets
```

The harness creates run-suffixed names (`activateService<run>`,
`provisionDevice<run>`) because there is **no DELETE route** for
capabilities/adapters/routes by design, so repeat runs leave identifiable demo
content; its throwaway Cognito users are deleted in `finally` unless
`--keep-users` is given. `--results <path>` writes a JSON summary (checks +
perf stats, no secrets).

**Catalog seed for the demo pattern.** The smoke seeds it through the delivered
APIs: `POST $PC_BASE/productSpecification` (characteristics `bandwidthMbps`,
`vendor`, `country`) → `test` → `active`; `POST $SC_BASE/serviceSpecification`
(CFS) → `test` → `active`; `POST $SC_BASE/fulfillmentPattern` with two
capability-target `callSystem` steps — `device` (`capability: provisionDevice`)
and `activate` (`capability: activateService`, depending on `device`) —
(`dslVersion` `1.0`), `PATCH` to `test`, `POST .../dryRun`, `PATCH` to
`published`, then `PUT $SC_BASE/serviceSpecification/{cfs}/fulfillmentPatternRef`;
`POST $SC_BASE/decompositionRule` mapping `bandwidthMbps`/`vendor`/`country`
→ `active`. The dry run previews the capability steps **unresolved** (carrying
only `capability` — no adapter/system/operation) and makes no hub call.

## Steps and expected results

### 1. Register the capability vocabulary, adapters and effective-dated rule (0:45)

```bash
# Two capabilities — valid lowerCamelCase names matching ^[a-z][A-Za-z0-9]{0,63}$:
curl -s -X POST "$HUB_BASE/capability" \
  -H "Authorization: Bearer $IE_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"name": "activateService", "description": "Activate a service on a vendor platform"}'
# -> 201 + Location; body: id, href, @type Capability, name, createdAt, updatedAt

curl -s -X POST "$HUB_BASE/capability" \
  -H "Authorization: Bearer $IE_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"name": "provisionDevice", "description": "Provision a device (manual fallback)"}'

# Adapter A and adapter B bind activateService to two registered systems' declared operations:
curl -s -X POST "$HUB_BASE/capabilityAdapter" \
  -H "Authorization: Bearer $IE_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"capability": "activateService", "systemId": "cosmos", "operation": "activateService"}'
# -> 201 + Location; body: id, href, @type CapabilityAdapter, capability, systemId, operation, createdAt
# Repeat for systemId "oso" (adapter B). A save naming an unregistered capability,
# an unregistered/deleted system or an undeclared operation is 400 UnknownReference.

# Rule R1: ACME / US -> adapter A, priority 20, effective from one hour ago:
curl -s -X POST "$HUB_BASE/capabilityRoute" \
  -H "Authorization: Bearer $IE_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"capability": "activateService", "conditions": {"vendor": "ACME", "region": "US"},
       "priority": 20, "adapterId": "<adapter-A-id>",
       "effectiveFrom": "<RFC3339 UTC now minus 1 hour>"}'
# -> 201 + Location; body: id, version 1, conditions {vendor, region}, priority 20,
#    adapterId, effectiveFrom, effectiveTo null
```

Check the side-effect-free resolution query (no write, no target call, no
event):

```bash
curl -s -G "$HUB_BASE/capabilityResolution" \
  -H "Authorization: Bearer $IE_TOKEN" \
  --data-urlencode "capability=activateService" \
  --data-urlencode "vendor=ACME" --data-urlencode "region=US" \
  --data-urlencode "customerId=customer-b" \
  --data-urlencode "instant=<RFC3339 UTC now>"
# -> 200 {capability, instant, resolvedAt (identical), adapterKind: "automated",
#         adapterId: <A>, routingRuleId: <R1>, routingRuleVersion: 1,
#         systemId: "cosmos", operation: "activateService", completionMode: ...}

curl -s -G "$HUB_BASE/capabilityResolution" \
  -H "Authorization: Bearer $IE_TOKEN" \
  --data-urlencode "capability=provisionDevice" \
  --data-urlencode "vendor=ACME" --data-urlencode "instant=<RFC3339 UTC now>"
# -> 200 {capability, instant, resolvedAt, adapterKind: "manual"} — no ids.
```

Smoke leg 1 covers the integrationEngineer CRUD/versioning/resolution matrix
(`POST /capability` 201, `POST /capabilityAdapter` 201, `POST /capabilityRoute`
201, `PATCH /capabilityRoute/{id}` → version 2, `GET .../versions` returns both,
`GET /capabilityResolution` 200). Talking point: adapters and routes are
registry **data**; there is no `DELETE` and `capability` is immutable on patch.

### 2. Run order 1 — `activateService` resolves by context, `provisionDevice` becomes manual (1:00)

The smoke's `create_order` places a **TMF622 product order** through the
delivered product-ordering and service-ordering APIs — product item
characteristics `vendor=ACME`, `country=US`, `bandwidthMbps=500` at site code
`site-beta`, customer `customer-b` — then decomposes it:

```bash
curl -s -X POST "$PO_BASE/productOrder" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" -d @order.json   # -> 201
curl -s -X POST "$SO_BASE/decomposition" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{"productOrderId": "<product-order-id>"}'                                        # -> 201 service order
```

Build the plan (sync trigger; the coordinator's async path calls the same
builder):

```bash
curl -s -X POST "$ORCH_BASE/planBuildingTrigger" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{"serviceOrderId": "<service-order-id>"}'
# -> 200 plan; read GET $ORCH_BASE/processFlow/{id}
```

**Expected** on `GET $ORCH_BASE/processFlow/{planId}` (embedded `job[]`):

- the `activate` job reports `capability: "activateService"`,
  `adapterKind: "automated"`, `adapterId: <A>`, `routingRuleId: <R1>`,
  `systemId: "cosmos"`, `operation: "activateService"` — resolved from the order
  context (`customerId` from the service order `relatedParty` role `customer`,
  `productSpecificationId` from the product order item, `region` from the
  service order item characteristic `country`, `vendor` from characteristic
  `vendor`) **at the resolution instant captured once for the plan**;
- the `device` job reports `capability: "provisionDevice"`,
  `adapterKind: "manual"`, a `manualTaskId`, and **no** `adapterId`,
  `routingRuleId`, `systemId` or `operation` (no route matched → the
  capability's generic manual adapter);
- a duplicate trigger returns the original plan with **zero** hub resolution
  calls; the same pattern/version is used.

Talking point: resolution happens at **plan-item creation**, never at
execution; one hub call per distinct `(capability, context)` pair.

### 3. Order operations sees the manual task; no external system is called (0:45)

```bash
curl -s "$ORCH_BASE/manualTask?orderId=<product-order-id>&state=open&capability=provisionDevice" \
  -H "Authorization: Bearer $OPS_TOKEN" -H "Accept: application/json"
# -> 200 array + X-Total-Count / X-Result-Count: exactly ONE open task
#    {id, href, @type ManualTask, state: "open", planItemId, planId, productOrderId,
#     serviceOrderId, serviceOrderItemId, siteId: "site-beta",
#     capability: "provisionDevice", characteristics: [...], createdAt, updatedAt}
#    (NO completionData on the ManualTask resource)

curl -s "$ORCH_BASE/manualTask/<task-id>" -H "Authorization: Bearer $OPS_TOKEN"
# -> 200 the task, state "open"
```

The manual fallback made **zero outbound calls**: compare the simulator work
record totals before and after — the smoke asserts `GET workRecords` delta 0 on
both registered systems (e.g.
`curl -s "$SIM_COSMOS/workRecords?limit=1" -H "Authorization: Bearer $ADMIN_TOKEN"`).
Talking point: the task waits on a durable callback only (no polling), uses the
step's `jeopardyAfter`/`timeout`, and inherits the pattern's PONR rules.

### 4. Operator completes the task with a serial number; the next step runs (1:00)

```bash
SERIAL="SN-DEMO-$(date +%Y%m%d%H%M%S)"     # operator-entered demo value; never logged
curl -s -X POST "$ORCH_BASE/manualTask/<task-id>/completion" \
  -H "Authorization: Bearer $OPS_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d "{\"completionData\": {\"serialNumber\": \"$SERIAL\"}}"
# -> 200 ManualTask, state "completed", completedAt/completedBy set;
#    the response carries NO completionData.
```

**Expected:**

- one `PlanItemStateChangeEvent` (`completed`, no completion data) is written
  to the outbox in the same transaction as the task `open → completed` and the
  item `waiting → completed`;
- the same-key retry returns the original `200` with **no second event** and
  no second dependent start; a different key on the completed task is `409`;
- the dependent `activate` item starts (state `running`/`waiting`/`completed`)
  with the **same pattern version**, still pinned to adapter A / rule R1:
  `GET $ORCH_BASE/processFlow/<plan1-id>` → `activate` job state.

Completion data is confined to the plan item and returned **only** by an
authorized job read (order operations / integration engineer /
`viewOrchestrationData`; a `customerProjectManager` is `403`):

```bash
curl -s "$ORCH_BASE/job/<device-job-id>" -H "Authorization: Bearer $OPS_TOKEN"
# -> 200 Job: {capability: "provisionDevice", adapterKind: "manual",
#              completionData: {"serialNumber": <the entered serial>}, ...}
```

Never log or paste the serial: it appears in no log line, event, audit value,
callback payload or step result.

### 5. Effective-dated vendor swap — in-flight order keeps its routing, next order picks it up (1:00)

Create a new higher-priority rule **effective at the current instant**:

```bash
curl -s -X POST "$HUB_BASE/capabilityRoute" \
  -H "Authorization: Bearer $IE_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"capability": "activateService", "conditions": {"vendor": "ACME", "region": "US"},
       "priority": 10, "adapterId": "<adapter-B-id>",
       "effectiveFrom": "<RFC3339 UTC now>"}'
# -> 201; rule R2, priority 10 (smallest wins), adapter B (system "oso")
```

**Resolution window (half-open `effectiveFrom <= instant < effectiveTo`):**

- an `instant` **before** R2's `effectiveFrom` → rule R1 / adapter A;
- an `instant` **at** R2's `effectiveFrom` → both rules are effective, priority
  10 wins → rule R2 / adapter B.

**Pinning:** re-read the in-flight order 1 plan — its `activate` job still
reports **adapter A / rule R1** after R2 takes effect (the item keeps its
pinned routing for its lifetime; the execution never re-resolves).

**Next order (no deploy, no new workflow):** place and decompose order 2 with
the same context and trigger plan building; its `activate` job reports
**adapter B / rule R2**, with the **same `patternId` and `patternVersion`** as
order 1. A rule change with an effective date is all it takes.

Smoke leg 5 asserts every check above end-to-end.

### 6. Fixed-system pattern unchanged (0:20)

A pattern whose `callSystem` step uses the delivered system-target form
(`system`, `operation`, `completionMode`) builds exactly as before: the job
reports **no** `capability`, `adapterKind`, `adapterId`, `routingRuleId`,
`systemId`, `operation` or `manualTaskId`. Existing plans and patterns need no
re-publication or rebuild (`dslVersion` stays `1.0`).

### 7. Authorization guardrails (smoke legs 2–4, 0:30)

- **integrationEngineer** — 201/200 on `POST/GET capability`,
  `capabilityAdapter`, `capabilityRoute`, `.../versions`, `capabilityResolution`
  (smoke leg 1).
- **customerProjectManager** — `403` TMF-shaped on hub create/read/
  `capabilityResolution` and on `GET /manualTask` and
  `POST /manualTask/{id}/completion` (smoke leg 2); **no token** → `401`.
- **orchestration M2M client** — `200` on `GET /capabilityResolution` (the
  additive named-Client Cedar policy) and `403` on capability create / config
  reads (least privilege — it cannot enumerate or mutate routing) (smoke leg 3).
- **Fail closed** — policy-store outage maps to `503` (covered by unit tests;
  the deploy smoke confirms the test-only force-fail flag is off and an invalid
  token is `401`) (smoke leg 4).

## Performance budgets (operator-gated — `perf` leg)

Warm-Lambda timing loop **N = 20** with p50/p95/p99 (design §15.5); record the
measured numbers in `openspec/changes/archive/2026-12-29-add-capability-registry/factory/test-report.md`
and `factory/deploy-report.md`:

| Operation | Budget (p95 / p99) |
|---|---|
| `GET /capabilityResolution` | ≤ 250 ms / ≤ 500 ms |
| capability / adapter / route create, read, list, merge-patch | ≤ 500 ms / ≤ 1 s |
| `GET /manualTask` | ≤ 300 ms |
| `POST /manualTask/{id}/completion` | ≤ 700 ms / ≤ 1.5 s |
| plan build, 10 distinct contexts (added overhead vs fixed-system) | p95 ≤ 500 ms |
| resolution call counts | 1 per distinct `(capability, context)`; 0 on duplicate trigger |

The `perf` leg also asserts the call counts from the integration-hub router
Lambda's CloudWatch Logs (two identical items → one resolution call; ten
distinct contexts → ten calls; duplicate trigger → zero).

## Talking points

- **TMF standards:** `capability`, `capabilityAdapter`, `capabilityRoute` and
  `capabilityResolution` are TMF630-style Galaxy extensions under the existing
  `/tmf-api/integrationHubManagement/v5` management base (TMF652/TMF640
  southbound-registry style; TMF `Error` bodies, paging headers, `fields=`,
  merge-patch, `Idempotency-Key`); `manualTask` is a Galaxy extension under the
  TMF701 v4 base path with a synchronous completion command. The capability
  target is an **additive** form of the delivered `callSystem` step —
  `dslVersion` stays `1.0` (ADR-0036).
- **Catalog-driven, config-not-code:** a pattern names a capability, not a
  vendor; adapters and effective-dated routing rules are registry data, so a
  second vendor or a scheduled swap is a configuration change with **no deploy
  and no new workflow** (ADR-0037/ADR-0038).
- **Sync + async on the same edge:** resolution is a side-effect-free GET; the
  sync plan-building trigger and the async coordinator both resolve to the
  same pinned target (one instant per plan, deduped calls); an unregistered
  capability is a sync `400 UnknownCapability` and a logged + acknowledged
  permanent rejection on the async path; a transient hub failure is `503`
  (sync) / SQS redelivery (async) with no partial plan or event. Completion is
  one idempotent synchronous command whose single completed event starts
  dependents.
- **AI agents / UI:** no UI, MCP tool or agent ships in this change — the new
  API read shapes (`manualTask`, resolved routing on `job`) and the capability
  registry are the seam for the later Studio routing-config / order-operations
  task views and the integration-onboarding and orchestration agents.
- **Live onboarding / configuration:** a new vendor is an adapter bound to an
  already-registered system's operation plus a routing rule; changing the
  route's effective date or adapter flips vendors without a release. Vendor
  codes reference the operational vendor reference-data vocabulary (validated
  here as non-empty strings only).
- **Fail-closed security:** Cedar actions `manageCapabilityRouting`,
  `viewCapabilityRouting` and `resolveCapability`; `integrationEngineer` (and
  admin) only, orchestration's M2M client restricted to resolution; the
  customer project manager is denied everywhere. **No completion data leaves
  `orchestration_plan_item.completion_data`** — never in logs, events, audit
  values, callback payloads, durable step results or the `ManualTask` resource;
  returned only by an authorized job read. The hub publishes **no events** for
  routing configuration (versioned and audited instead); no new event type,
  stack, API, Lambda, queue, schedule or secret was added (idle cost ≈ $0).

## Cleanup (after the demo)

- There is **no DELETE route** for capabilities, adapters or routes by design;
  the smoke's run-suffixed registry entries persist as identifiable demo data.
  Demo orders and plans remain in their states. Re-runs use a fresh `--run-id` /
  run suffix and fresh idempotency keys.
- Throwaway Cognito users created by the smoke (`smoke-ie-<run>`,
  `smoke-ops-<run>`) are removed in `finally` unless `--keep-users` is given.
- Optional environment teardown: `docs/runbooks/deploy-dev.md` §5 (the human
  decides whether to keep or clean up deployed resources).

---

*Status note: the steps above match the contracts as built —
`contracts/openapi/integration-hub.yaml` 1.3.0,
`contracts/openapi/orchestration.yaml` 1.2.0,
`contracts/openapi/service-catalog.yaml` 1.2.0,
`contracts/asyncapi/orchestration.yaml` 1.1.0 — and the change design. At docs
time the build-gate unit suites for the affected packages are green; the
contract/integration/e2e suites (tasks 5.1–5.3), the approved dev deploy and the
operator-gated smoke run
(`scripts/smoke_capability_routing.py`, legs 1–5 + `perf`) follow in the test
and deploy stages, and their results and measured p50/p95/p99 values are
recorded in `factory/test-report.md` and `factory/deploy-report.md`. No step
above has been run against dev at the time of writing.*
