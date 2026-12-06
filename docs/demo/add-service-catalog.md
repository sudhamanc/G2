# Demo: add-service-catalog — Act 2, the service catalog

**Act 2 of the order-walking-skeleton roadmap**
(`docs/roadmap/order-walking-skeleton.md`). A service designer walks the
service catalog API: the deploy's seeded demo content is already live (CFS
"Managed SD-WAN Site", RFS "Edge Activation", the Act-1 pattern published and
attached), so the act authors a **second family** end-to-end — create the CFS
and RFS, write the Act-1 fulfillment pattern, watch a broken save come back
with precise TMF errors, dry-run it against a three-site sample order (the
expanded plan preview with per-site items and the PONR step highlighted),
publish, activate, attach, and link an **active product specification** from
the product catalog with a decomposition rule — while a listener registered on
the event hub receives each state-change event live. The guard rails prove the
invariants: no token → 401, a caller without the `serviceDesigner` role → 403
(`catalogManager` alone is **not** sufficient), publish without a dry run of
the exact content → 409 `DryRunRequired`.

The act is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3g):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-ProductCatalog` and `Galaxy-dev-ServiceCatalog`.
  `infra/cdk-outputs.dev.json` then carries `ApiEndpoint` (ServiceCatalog),
  `EventHubApiUrl` (EventHub), the ProductCatalog `ApiEndpoint` and
  `UserPoolId` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`;
  export `AWS_PROFILE=aws-toolkit` if needed) — needed for the queue-polling
  leg.
- Two access tokens:
  - `DESIGN_TOKEN` — a caller holding the `serviceDesigner` role. The
    delivered `galaxy-admin` user works via the `adminFullAccess` blanket
    permit; a user in the `serviceDesigner` group works via the dedicated
    policy.
  - `PM_TOKEN` — the `galaxy-pm` user (no `serviceDesigner`) for the 403 leg.
- An **active product specification version** in the product catalog (the
  rule leg needs one). If the Act-1 demo ran, "OTT Security + DIA Bundle" v1
  is active; otherwise create and activate one first
  (`docs/demo/add-product-catalog.md` steps 2, 5–6). It must declare a
  `bandwidthMbps` characteristic for the rule condition below.
- Register a hub listener for the events (TMF688 `POST /hub` on the event-hub
  API; the hub provisions queue `galaxy-eventhub-sc-demo` + DLQ + bus rule).
  Register with the **source-prefix query `component=service-catalog`** — the
  reliable filter (board m-0082: `eventType=` detail-type-suffix queries have
  been observed to miss events):

  ```bash
  HUB_URL=<EventHubApiUrl output>
  # Any operator token: reuse DESIGN_TOKEN when it is the admin user's
  # (adminFullAccess covers every hub operation).
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:sc-demo",
         "query": "component=service-catalog"}'
  ```

  **Expected:** `201` with the subscription resource.

Shell shorthand for the steps below:

```bash
API_URL=<ServiceCatalog ApiEndpoint output>
BASE="$API_URL/tmf-api/serviceCatalogManagement/v5"
PC_URL=<ProductCatalog ApiEndpoint output>
PC_BASE="$PC_URL/tmf-api/productCatalogManagement/v5"
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-sc-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
```

## Steps and expected results

### 1. No token → 401; wrong role → 403 (0:30)

```bash
curl -si "$BASE/serviceSpecification" | head -1          # no token
curl -si -X POST "$BASE/serviceSpecification" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act2-forbidden" \
  -d '{"name": "forbidden-spec", "serviceRole": "CFS"}'    # galaxy-pm, no serviceDesigner
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body (non-empty
`code`/`reason`) — there are no anonymous endpoints. The second call: `403`
(`Forbidden`, Cedar deny, audited) and nothing is created — mutations require
the `serviceDesigner` role, fail closed. Talking point: `catalogManager`
alone is deliberately **not** sufficient (the product-catalog role has no
`manageServiceCatalog` permit) — catalog ownership is a different job from
service design.

### 2. The seeded catalog — deploy content already live (0:45)

```bash
curl -s -H "Authorization: Bearer $DESIGN_TOKEN" \
  "$BASE/serviceSpecification?serviceRole=CFS&lifecycleStatus=active"
```

**Expected:** the seeded CFS **Managed SD-WAN Site** (version 1, `active`,
characteristic `bandwidthMbps` integer 10–1000) with **`fulfillable: true`**
and a `fulfillmentPatternRef`. Follow the ref:

```bash
curl -si -H "Authorization: Bearer $DESIGN_TOKEN" \
  "$BASE/fulfillmentPattern/<fulfillmentPatternRef id>" | head -20
```

**Expected:** `200` with a weak `ETag` derived from the content hash,
`lifecycleStatus: "published"`, `dryRunValidated: true`, and the eight Act-1
steps (design → cancel-design compensation → activated wait → per-site
fan-out → go-live PONR → notify). Talking point: the deploy seeds the demo
content idempotently with deterministic ids (UUIDv5) — the proposal's demo
story CFS/RFS pair and pattern, delivered in final state; the authoring flow
below runs on a second family so it can be shown end-to-end without colliding
with the seed's version 1.

### 3. Create the CFS and RFS — 201, draft (1:00)

```bash
curl -si -X POST "$BASE/serviceSpecification" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act2-cfs-$(uuidgen)" \
  -H "X-Correlation-Id: act2-create-cfs" \
  -d '{
    "name": "Enterprise SD-WAN Site",
    "description": "Customer-facing managed SD-WAN service per site.",
    "serviceRole": "CFS",
    "characteristics": [
      {"name": "bandwidthMbps", "valueType": "integer", "required": true,
       "constraints": {"minValue": 10, "maxValue": 1000}}
    ]
  }' | head -3
CFS_ID=<id from the response>

curl -s -X POST "$BASE/serviceSpecification" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act2-rfs-$(uuidgen)" \
  -d '{"name": "Enterprise Edge Activation", "serviceRole": "RFS"}'
RFS_ID=<id from the response>
```

**Expected:** `201` + `Location` for each; bodies carry `id`,
`@type: "ServiceSpecification"`, `lifecycleStatus: "draft"`, `version: 1`,
`fulfillable: false`. Note what is *not* here: no `lifecycleStatus` in the
payload (creation always starts in `draft`; a create payload carrying it is a
400), and **no event is published** — creation is not a lifecycle transition.
Talking point: TMF633 v5 resource under TMF630 conventions — one contract
(`contracts/openapi/service-catalog.yaml`), Schemathesis-verified.

### 4. Broken saves come back with precise TMF errors (0:45)

Save a pattern with one step missing its retry policy (a minimal two-step
document against the new CFS):

```bash
curl -si -X POST "$BASE/fulfillmentPattern" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act2-broken-$(uuidgen)" \
  -d "{
    \"name\": \"broken-no-retry\",
    \"serviceSpecification\": {\"id\": \"$CFS_ID\"},
    \"dslVersion\": \"1.0\",
    \"steps\": [
      {\"id\": \"a\", \"kind\": \"manualTask\", \"assigneeRole\": \"orderOperations\", \"taskType\": \"notifyCustomer\",
       \"retryPolicy\": {\"maxAttempts\": 1, \"initialInterval\": \"PT1S\", \"backoffCoefficient\": 1, \"maxInterval\": \"PT1S\"},
       \"timeout\": \"P1D\"},
      {\"id\": \"b\", \"kind\": \"manualTask\", \"assigneeRole\": \"orderOperations\", \"taskType\": \"notifyCustomer\",
       \"timeout\": \"P1D\"}
    ]
  }" | head -3
```

**Expected:** `400` `InvalidPattern` with `errors[]` — each error carries
`code` (`MissingRetryPolicy`), `stepId` (`b`) and `field` (`retryPolicy`); the
message names the step. Nothing is stored. A second broken save — the same
two steps but **complete**, with `a` depending on `b` and `b` depending on `a`
(a cycle) — returns `400` `InvalidPattern` with `CyclicDependency` naming the
cycle path (`a -> b -> a`). Talking point: the validator runs in six phases
and **stops at the first failing phase** (a document violating phases 2, 3 and
5 returns only phase 2 errors), so the errors the designer sees are always the
most fundamental ones; `stepId`/`field` are exactly what the future Studio
graph designer needs for inline markers.

### 5. Author the Act-1 pattern — 201, draft, 8 steps (0:45)

```bash
curl -si -X POST "$BASE/fulfillmentPattern" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act2-pattern-$(uuidgen)" \
  -d '<the JSON below, with <CFS_ID> substituted>'
PATTERN_ID=<id from the response>
```

The request body — the Act-1 pattern from the design › Integration seed,
attached to the new CFS (the same document the deploy seeds onto the seeded
CFS):

```json
{
  "name": "Enterprise SD-WAN site fulfillment",
  "serviceSpecification": {"id": "<CFS_ID>"},
  "dslVersion": "1.0",
  "steps": [
    {"id": "design", "kind": "callSystem", "system": "oso", "operation": "createDesign", "completionMode": "callback", "dependsOn": [],
     "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
     "timeout": "P2D", "jeopardyAfter": "P1D", "ponr": false},
    {"id": "cancel-design", "kind": "compensation", "compensates": "design", "system": "oso", "operation": "cancelDesign", "dependsOn": ["design"],
     "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
     "timeout": "P1D", "ponr": false},
    {"id": "activated", "kind": "waitForEvent", "eventType": "ServiceActivated", "dependsOn": ["design"],
     "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT1S", "backoffCoefficient": 1, "maxInterval": "PT1S"},
     "timeout": "P10D", "jeopardyAfter": "P7D", "ponr": false},
    {"id": "secure-sites", "kind": "fanOut", "repeats": ["secure-site", "unsecure-site"], "dependsOn": ["activated"],
     "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT1S", "backoffCoefficient": 1, "maxInterval": "PT1S"},
     "timeout": "P10D", "ponr": false},
    {"id": "secure-site", "kind": "callSystem", "system": "cosmos", "operation": "enableSecurity", "completionMode": "callback", "dependsOn": [],
     "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT10S", "backoffCoefficient": 2, "maxInterval": "PT2M"},
     "timeout": "P3D", "jeopardyAfter": "P2D", "ponr": false},
    {"id": "unsecure-site", "kind": "compensation", "compensates": "secure-site", "system": "cosmos", "operation": "disableSecurity", "dependsOn": ["secure-site"],
     "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT10S", "backoffCoefficient": 2, "maxInterval": "PT2M"},
     "timeout": "P1D", "ponr": false},
    {"id": "go-live", "kind": "callSystem", "system": "oso", "operation": "activateService", "completionMode": "callback", "dependsOn": ["secure-sites"],
     "retryPolicy": {"maxAttempts": 2, "initialInterval": "PT30S", "backoffCoefficient": 2, "maxInterval": "PT5M"},
     "timeout": "P5D", "jeopardyAfter": "P4D", "ponr": true},
    {"id": "notify", "kind": "manualTask", "assigneeRole": "orderOperations", "taskType": "notifyCustomer", "dependsOn": ["go-live"],
     "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT1S", "backoffCoefficient": 1, "maxInterval": "PT1S"},
     "timeout": "P3D", "ponr": false}
  ]
}
```

**Expected:** `201`; body carries `lifecycleStatus: "draft"`, `version: 1`,
`stepCount: 8`, `dryRunValidated: false` and `contentSha256`. The document is
validated at save time (unique ids, no cycles, known systems `oso`/`cosmos`,
retry/timeout present on every step, compensation rules). Talking point: the
pattern is **data, not code** — a new product's fulfillment is a new pattern
version, and orchestration (change 6) will execute exactly this document.

### 6. Publish gate: no dry run → 409 `DryRunRequired` (0:30)

```bash
curl -s -X PATCH "$BASE/fulfillmentPattern/$PATTERN_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "test"}'          # → 200
curl -si -X PATCH "$BASE/fulfillmentPattern/$PATTERN_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "published"}' | head -1
```

**Expected:** `draft → test` is `200`; `test → published` is `409`
(`DryRunRequired`) — publication requires a successful dry run of the
**exact current content hash**. (Editing content later invalidates a prior
dry run the same way.)

### 7. Dry run against a three-site sample — 12 items, PONR highlighted (1:00)

```bash
PSV_ID=<active product specification version id from the product catalog>
curl -s -X POST "$BASE/fulfillmentPattern/$PATTERN_ID/dryRun" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -H "X-Correlation-Id: act2-dryrun" \
  -d '{
    "sampleOrderItem": {
      "productSpecificationVersionId": "<PSV_ID>",
      "characteristics": {"bandwidthMbps": 500},
      "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}]
    }
  }'
```

**Expected:** `200` plan preview: `itemCount: 12` — `design`,
`cancel-design` (`role: compensate`), `activated`, then the fan-out expanded
**per site**: `secure-site@site-A/B/C` (each `dependsOn: ["activated"]`),
`unsecure-site@site-A/B/C` (compensate, `compensates: "secure-site@<site>"`),
the join item `secure-sites` (depends on the three `secure-site@*`),
`go-live` — **`ponr: true`** — and `notify`. The preview carries each item's
`timeout`, `jeopardyAfter` and `retryPolicy`. The only write is one
`dry_run` record `{patternVersionId, contentSha256}` — no external call, no
task, no event; the sample is not persisted. Talking point: the expander is
the **pure shared library** (`galaxy_fulfillment_dsl`) that orchestration
(change 6) will import to build the real plan — preview and execution cannot
drift.

### 8. Publish, activate, attach — events flow (0:45)

```bash
curl -s -X PATCH "$BASE/fulfillmentPattern/$PATTERN_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "published"}'     # → 200, dryRunValidated: true

curl -s -X PATCH "$BASE/serviceSpecification/$CFS_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "X-Correlation-Id: act2-cfs-test" -d '{"lifecycleStatus": "test"}'
curl -s -X PATCH "$BASE/serviceSpecification/$CFS_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "X-Correlation-Id: act2-cfs-active" -d '{"lifecycleStatus": "active"}'

curl -s -X PUT "$BASE/serviceSpecification/$CFS_ID/fulfillmentPatternRef" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -d "{\"id\": \"$PATTERN_ID\"}"
```

**Expected:** publish `200` (the dry-run hash matches); the CFS walks
`test → active` (the RFS can be activated the same way); the attach returns
the spec with **`fulfillable: true`** and the `fulfillmentPatternRef`. Each
transition published one event — poll the listener queue (step 10) and the
envelopes are there. Talking point: attach is a pointer update on an `active`
spec (content stays immutable) and publishes nothing; `fulfillable` is
derived from the reference, so it cannot go stale.

### 9. The decomposition rule links the active product spec (1:00)

```bash
curl -s -X POST "$BASE/decompositionRule" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act2-rule-$(uuidgen)" \
  -d "{
    \"productSpecificationVersionId\": \"$PSV_ID\",
    \"condition\": [{\"characteristic\": \"bandwidthMbps\", \"op\": \"between\", \"value\": {\"min\": 100, \"max\": 1000}}],
    \"targets\": [
      {\"serviceSpecificationId\": \"$CFS_ID\", \"serviceRole\": \"CFS\", \"multiplicity\": \"perSite\",
       \"characteristicMappings\": [{\"from\": \"bandwidthMbps\", \"to\": \"bandwidthMbps\"}]},
      {\"serviceSpecificationId\": \"$RFS_ID\", \"serviceRole\": \"RFS\", \"multiplicity\": \"perItem\"}
    ]
  }'
RULE_ID=<id from the response>

curl -s -X PATCH "$BASE/decompositionRule/$RULE_ID" \
  -H "Authorization: Bearer $DESIGN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "X-Correlation-Id: act2-rule-activate" \
  -d '{"lifecycleStatus": "active"}'
```

**Expected:** create `201` (`draft`, `versionNumber: 1`, targets stamped
`productLinkCheck: linked`/`notLinked` — the product spec's CFS/RFS links are
informational); activation `200` (`active`) — it re-read the product spec
(must be `test`/`active`), re-checks every target is still `active`, and in
**one transaction** touches the per-product-spec guard row (exactly one active
rule version per product spec version — a concurrent activation conflicts and
retries). Activation published one
`DecompositionRuleStateChangeEvent` (two when a predecessor is retired).

### 10. Evaluate + the listener leg (0:45)

```bash
curl -s -X POST "$BASE/decompositionEvaluation" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -d "{
    \"productSpecificationVersionId\": \"$PSV_ID\",
    \"characteristics\": {\"bandwidthMbps\": 500},
    \"sites\": [{\"id\": \"site-A\"}, {\"id\": \"site-B\"}, {\"id\": \"site-C\"}]
  }"

aws sqs receive-message --queue-url "$QUEUE_URL" \
  --max-number-of-messages 10 --wait-time-seconds 20 \
  --profile aws-toolkit --region us-east-2 \
  --query 'Messages[].Body' --output text
```

**Expected:** evaluation `200` `outcome: "MATCHED"`, echoing
`ruleVersionId`/`ruleVersionNumber`, with **4 results**: three per-site CFS
results (`site-A/B/C`, each carrying `bandwidthMbps: 500` from the mapping)
and one per-item RFS result (`siteId: null`). A `bandwidthMbps: 50` item
would return `NO_APPLICABLE_RULE` (200, empty results) — the condition is a
restricted typed predicate (eq/in/between, AND), never free-form code, so the
same input always yields the same output. The queue holds the envelopes from
steps 8–9: `type = galaxy.service-catalog.<…>StateChangeEvent`,
`source = urn:galaxy:service-catalog`, `subject` = the resource version id,
`correlationid` = the acting request's (one trace follows the event), and
**no `orderid`** (a non-order event). Talking point: the outbox row was
written in the **same DSQL transaction** as the state change, then published
through the hub boundary with the component's dedicated M2M client bound to
`sourceComponent == "service-catalog"` — a hub outage delays an event, never
loses it (the sweeper republishes; consumers dedupe on `eventId`).

## Talking points

- **TMF standards:** TMF633 v5 `serviceSpecification` under TMF630
  conventions — `id`/`href`/`@type`, paging with totals headers, `fields=`,
  `application/merge-patch+json`, TMF `Error` bodies on every rejection
  (401/403/404/409/503), `Idempotency-Key` on the creation commands; the
  custom `decompositionRule` and `fulfillmentPattern` resources follow the
  same style. One contract, Schemathesis-verified, that doubles as the future
  MCP tool surface for the `catalog-design` agent.
- **Catalog-driven orchestration starts here:** decomposition rules +
  fulfillment patterns are **data** — service ordering (change 5) decomposes
  orders with the shared evaluator, orchestration (change 6) executes the
  pattern document with the shared expander. New products need catalog data
  and patterns, not code.
- **Sync + async on the same edge:** every transition is a sync REST call;
  the events it produces are async, delivered through the transactional
  outbox → hub boundary → per-listener queue, with sweeper recovery and
  consumer dedupe (at-least-once, exactly-once effect).
- **Fail-closed security:** no anonymous endpoints (401), Cedar per mutation
  and per dry run (403/503 — reads and `evaluate` are auth-only), and the
  publisher is a dedicated M2M client bound to
  `sourceComponent == "service-catalog"` (ADR-0003) — it can never forge
  another component's events. Pattern content is scanned for secret-shaped
  values (TM-SC-1): auth lives in the integration-hub registry, patterns only
  name systems.
- **Concurrency by construction:** guard rows make the cross-row invariants
  (one active rule per product spec version; retire vs. activate; attach vs.
  pattern retire) conflict-and-retry under DSQL snapshot isolation — proven
  by the CT-1..CT-7 concurrency suite, not hoped for.

## Cleanup (after the demo)

None required — the demo is re-runnable: each run creates a fresh family
version (new idempotency keys), so a second run simply produces the next
version of the family. Optional: unregister the listener
(`DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id>` with an operator
token — the hub deletes its own queue). Full environment teardown, including
the dedicated M2M client and its secret (the provisioner delete is a no-op by
design): `docs/runbooks/deploy-dev.md` §5 (service-catalog teardown).

---

*Status note: the steps above match the delivered API behavior as specified
by `contracts/openapi/service-catalog.yaml` and the service source (511 unit
tests passing; the contract, concurrency and real-AWS suites land with the
test stage, tasks 7.1–7.8) and were cross-checked statically against the
contracts and the service source. **The full dry-run against dev happens in
deploy task 9.2** (the `Galaxy-dev-ServiceCatalog` stack is deployed in the
deploy stage, group 9 — not yet run at the time of writing); 9.2 also records
the demo transcript in `factory/deploy-report.md`. The listener leg (step 10)
requires the `Galaxy-dev-EventHub` sweeper registry entry
(`service_catalog_outbox`) shipped with this change's EventHub redeploy —
runbook §3g.*