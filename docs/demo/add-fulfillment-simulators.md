# Demo: add-fulfillment-simulators — Act 3's fulfillment edge, scriptable and failure-tolerant

**The fulfillment edge of the showcase.** Decomposition produces service
orders and the orchestration plan builds plan items — but until this change
nothing fulfilled them. This change delivers the **Cosmos** (OTT-security +
third-party) and **OSO** (connectivity: DIA, SD-WAN, broadband) fulfillment
simulators: vendor-like work APIs that accept fulfillment work in their own
shapes, return external work references, progress status through plausible
transitions only, and report completion by **signed callbacks** to the
integration hub — with a pollable status fallback. Every behavior is
**scriptable without a redeployment**: six scenarios (including the
deliberate `rejection-after-accept` failure Act 3 recovers from with saga
compensation), configurable latency / failure rate / callback delay /
callback endpoint, and **deterministic replay under a fixed seed** — the same
seed and scenario produce the same outcome pattern, including the exact
three-site `partial-failure` mix.

> **Status note (honest pending markers).** The stacks
> (`Galaxy-dev-CosmosSimulator`, `Galaxy-dev-OsoSimulator`) are committed;
> the deploy is a later stage — Part A below is written against the delivered
> code and the published contracts, and its expected results are pinned by
> the deploy-gated real-AWS suite
> (`tests/integration/test_fulfillment_simulators_dev.py`, 24 checks) which
> runs after the deploy. **Part B (the end-to-end Act-3 leg through the hub
> and orchestration) depends on change 9
> (`wire-walking-skeleton-demo`)** — registration of the two systems, their
> JSONata mappings and the fulfillment-pattern step bindings are that
> change's configuration; this change delivers the targets, not the wiring.
> Reconcile stack names/outputs against `infra/cdk-outputs.dev.json` at
> deploy time (the deploy runbook §3r records them).

The demo is a curl walkthrough against the deployed dev environment (~5
minutes for Part A; Part B is the Act-3 narrative once change 9 lands).

## Setup (before the demo)

- Stacks deployed (`docs/runbooks/deploy-dev.md` §3r):
  `Galaxy-dev-CosmosSimulator` and `Galaxy-dev-OsoSimulator` (order free
  between the two; no deploy-time dependency on IntegrationHub — the
  callback endpoint is runtime configuration). `infra/cdk-outputs.dev.json`
  then carries `ApiEndpoint` (CosmosSimulator) and `ApiEndpoint`
  (OsoSimulator).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (the control API's gate);
  - `PM_TOKEN` — the `galaxy-pm` user for the 403 leg.
- The vendor api-key (read at run time — never hard-code it):

  ```bash
  COSMOS_API_KEY=$(aws secretsmanager get-secret-value \
    --secret-id galaxy/dev/cosmos-simulator/api-key \
    --profile aws-toolkit --region us-east-2 --query SecretString --output text)
  OSO_API_KEY=$(aws secretsmanager get-secret-value \
    --secret-id galaxy/dev/oso-simulator/api-key \
    --profile aws-toolkit --region us-east-2 --query SecretString --output text)
  ```

- **Reset both simulators** to a clean, deterministic state:

  ```bash
  COSMOS_URL=<CosmosSimulator ApiEndpoint output>
  OSO_URL=<OsoSimulator ApiEndpoint output>
  CB="$COSMOS_URL/_sim/cosmos"; OB="$OSO_URL/_sim/oso"
  curl -s -X POST "$CB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
  curl -s -X POST "$OB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
  ```

  **Expected:** `{"reset": true, "clearedRecords": <n>}`; the seeded default
  configuration (scenario `happy-path`, seed `demo-seed-1`, `callbackUrl`
  null). A subsequent `workRecords` read returns an empty collection with
  `X-Total-Count` 0.

- **Point the callbacks at a stub receiver** (or the hub's dev callback
  receiver URL for the assumed registry ids — the deployed smoke asserts the
  simulator's **recorded delivery state**, keeping this demo independent of
  hub registration):

  ```bash
  curl -s -X PUT "$CB/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/json" \
    -d '{"callbackUrl": "https://<stub-receiver>/callbacks/cosmos"}'
  ```

  **Expected:** `200` with the updated config. An unguarded URL (http, or a
  private/link-local/metadata address) is a TMF `400` and the previous config
  stays in effect.

## Part A — drive the simulators directly (this change's delivered surface)

### 1. Guard rails — no token 401, wrong role 403, wrong api-key 401 (0:30)

```bash
curl -si -X PUT "$CB/config" -H "Content-Type: application/json" \
  -d '{"scenario": "timeout"}' | head -1                        # no token
curl -si -X PUT "$CB/config" -H "Authorization: Bearer $PM_TOKEN" \
  -H "Content-Type: application/json" -d '{"scenario": "timeout"}' | head -1
curl -si -X POST "$COSMOS_URL/v1/workOrders" \
  -H "X-Api-Key: wrong-key" -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"workType": "ott-security-activation", "orderItemRef": "oi-1", "siteRef": "site-a"}' | head -1
```

**Expected:** `HTTP/2 401` (TMF `Error`, no state change); `403 Forbidden`
for the PM (scenario unchanged); vendor-style `401`
`{"error": {"code": "UNAUTHORIZED", ...}}` — no record, no work item.
Talking point: the two auth regimes are **disjoint** (`/v1/*` api-key vs
`/_sim/cosmos/*` Cognito JWT + admin); the api-key never authorizes the
control surface, and normalization probes never cross the surfaces.

### 2. Accept + idempotency — 201 with an external reference; the re-send returns the original (0:45)

```bash
curl -si -X POST "$COSMOS_URL/v1/workOrders" \
  -H "X-Api-Key: $COSMOS_API_KEY" -H "Idempotency-Key: demo-wo-1" \
  -H "Content-Type: application/json" \
  -d '{"workType": "ott-security-activation", "orderItemRef": "oi-1", "siteRef": "site-a", "parameters": {"package": "security-pro"}}'
```

**Expected:** `201` with `workOrderId` (`wo-` + 12 deterministic hex), status
`pending`, `orderItemRef`/`siteRef` echoed. Re-send the **same** request with
the same key → the **original** work item, no second work. A missing
`siteRef` → vendor `400` naming the field, **no work item created**.
Talking point: the accept is one conditional DynamoDB transaction — concurrent
same-key requests resolve to one winner, the loser replays the stored
original; a **failed** accept never consumes its key.

### 3. Status materialization — plausible transitions only (0:30)

```bash
WO_ID=<workOrderId from step 2>
for i in 1 2 3 4 5; do
  curl -s "$COSMOS_URL/v1/workOrders/$WO_ID" -H "X-Api-Key: $COSMOS_API_KEY" \
    | python3 -c 'import sys, json; print(json.load(sys.stdin)["status"])'
  sleep 3
done
```

**Expected:** `pending → received → scheduled → in-progress → completed` —
the seeded progression at its planned times (~10 s total), never skipping a
state. An unknown reference → vendor `404 NOT_FOUND`. Talking point: the
status is a **pure function of the persisted plan** — the same function feeds
the status endpoint, the listing, the callback delivery and the record read,
so they always agree; polling completes work whose callback was late or lost.

### 4. `partial-failure` — the deterministic three-site mix (0:45)

```bash
curl -s -X POST "$CB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X PUT "$CB/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"scenario": "partial-failure"}'
for SITE in site-a site-b site-c; do
  curl -s -X POST "$COSMOS_URL/v1/workOrders" \
    -H "X-Api-Key: $COSMOS_API_KEY" -H "Idempotency-Key: demo-pf-$SITE" \
    -H "Content-Type: application/json" \
    -d "{\"workType\": \"ott-security-activation\", \"orderItemRef\": \"oi-1\", \"siteRef\": \"$SITE\"}" > /dev/null
done
sleep 14
curl -s "$CB/workRecords?limit=10" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import sys, json; [print(r["siteRef"], r["status"]) for r in json.load(sys.stdin)["workRecords"]]'
```

**Expected (pinned, seed `demo-seed-1`):** `site-a completed`,
`site-b completed`, `site-c failed` — the seeded per-site draw
(`frac(seed, scenario, "partial", siteRef)` vs threshold 0.5: 0.9856 /
0.8288 / 0.0371). The failed site's work carries
`{"error": {"code": "FULFILLMENT_FAILED", ...}}` and a signed **failure**
callback. Reset → run → reset → run reproduces the **identical** recorded
pattern (the determinism replay suite pins exactly this mix). Talking point:
the draw is **site-keyed, not arrival-ordered** — a fan-out replays with the
same per-site pattern regardless of interleaving.

### 5. `fail-first-succeeds-on-retry` + `timeout` — the retry legs (0:45)

```bash
curl -s -X POST "$CB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X PUT "$CB/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{"scenario": "fail-first-succeeds-on-retry"}'
curl -si -X POST "$COSMOS_URL/v1/workOrders" \
  -H "X-Api-Key: $COSMOS_API_KEY" -H "Idempotency-Key: demo-ff-1" \
  -H "Content-Type: application/json" \
  -d '{"workType": "ott-security-activation", "orderItemRef": "oi-1", "siteRef": "site-a"}' | head -1
# same key again:
curl -si -X POST "$COSMOS_URL/v1/workOrders" \
  -H "X-Api-Key: $COSMOS_API_KEY" -H "Idempotency-Key: demo-ff-1" \
  -H "Content-Type: application/json" \
  -d '{"workType": "ott-security-activation", "orderItemRef": "oi-1", "siteRef": "site-a"}' | head -1
```

**Expected:** the first call → `503` `TEMPORARILY_UNAVAILABLE` (retryable;
the key is **not** consumed); the same-key retry → `201` accepted, the work
completes normally. Then switch to `timeout`: the accept **persists the work
first**, then holds the response `timeoutHoldMs` (default 20 s) — the caller's
read timeout fires first (the hub classifies it retryable), and the same-key
retry hits the idempotency record and returns the original **immediately**
(no second hold). Talking point: history survives the gateway 504 because the
write preceded the hold; retry ownership stays single-layered.

### 6. `late-callback` — the polling fallback (0:45)

```bash
curl -s -X POST "$OB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X PUT "$OB/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"scenario": "late-callback", "callbackDelayMs": 120000}'
curl -s -X POST "$OSO_URL/v1/provisioningJobs" \
  -H "X-Api-Key: $OSO_API_KEY" -H "Idempotency-Key: demo-oso-late" \
  -H "Content-Type: application/json" \
  -d '{"workType": "dia-activation", "orderItemRef": "oi-2", "siteRef": "site-b"}'
```

**Expected:** `201` accepted; the work reaches `completed` by polling
(`GET /v1/provisioningJobs/{id}`) long before the callback is due (120 s —
beyond the platform's callback wait and beyond the 900 s fast-lane ceiling,
so only the `rate(1 minute)` backstop lane covers it). When the callback
finally arrives it is signed and the hub's receiver stores/no-ops it — **no
second completion**. Talking point: the delay is unbounded by design
(ADR-0021); the simulator simply delays — the polling fallback is platform
(orchestration/hub) behavior.

### 7. `rejection-after-accept` — the deliberate failure (0:45)

```bash
curl -s -X POST "$CB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X PUT "$CB/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{"scenario": "rejection-after-accept"}'
curl -s -X POST "$COSMOS_URL/v1/workOrders" \
  -H "X-Api-Key: $COSMOS_API_KEY" -H "Idempotency-Key: demo-wo-rej" \
  -H "Content-Type: application/json" \
  -d '{"workType": "ott-security-activation", "orderItemRef": "oi-1", "siteRef": "site-a"}'
sleep 14
curl -s "$COSMOS_URL/v1/workOrders/<workId>" -H "X-Api-Key: $COSMOS_API_KEY"
```

**Expected:** the work is accepted with a reference, then **fails in flight**
(~2 s after the last intermediate status) with
`{"error": {"code": "FULFILLMENT_FAILED", "reason": "work <workId> failed in
flight — seeded rejection-after-accept scenario"}}`, delivered by a signed
**failure** callback. A compensation `cancelWork` against the already-failed
work is a vendor `409` (settled) — the compensation step records that and
moves on. Talking point: this is the failure Act 3 recovers from with
pre-PONR saga compensation and fallout — the simulator supplies the failing
target; the compensation semantics are orchestration behavior (delivered).

### 8. Cancellation — in-flight cancels, settled refuses (0:30)

```bash
curl -s -X POST "$CB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X PUT "$CB/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{"scenario": "happy-path"}'
curl -s -X POST "$COSMOS_URL/v1/workOrders" \
  -H "X-Api-Key: $COSMOS_API_KEY" -H "Idempotency-Key: demo-wo-cancel" \
  -H "Content-Type: application/json" \
  -d '{"workType": "ott-security-activation", "orderItemRef": "oi-1", "siteRef": "site-a"}'
# immediately cancel it:
curl -si -X POST "$COSMOS_URL/v1/workOrderCancellations" \
  -H "X-Api-Key: $COSMOS_API_KEY" -H "Idempotency-Key: demo-cancel-1" \
  -H "Content-Type: application/json" -d '{"workOrderId": "<workId>"}' | head -1
```

**Expected:** in-flight → `200` cancelled (the work stays retrievable; its
callback is **suppressed**); cancelling completed/failed work → `409` naming
the state, outcome unchanged. Talking point: whether cancellation succeeds
before or after PONR is orchestration behavior — the simulator accepts and
tracks vendor-style cancellations.

## Part B — the end-to-end Act-3 leg (pending change 9's wiring)

Once change 9 (`wire-walking-skeleton-demo`) registers the two systems
(registry ids `cosmos` / `oso` assumed — coordinate before wiring), authors
the JSONata mappings from the published contracts and binds the fulfillment
patterns' steps, the walking skeleton runs the full chain:

```mermaid
sequenceDiagram
    participant SO as Service ordering
    participant ORCH as Orchestration (plan item)
    participant HUB as Integration hub
    participant SIM as Cosmos / OSO simulator
    SO->>ORCH: decomposition → plan items
    ORCH->>HUB: invoke (mapped vendor body, Idempotency-Key, X-Correlation-Id)
    HUB->>SIM: POST /v1/workOrders (X-Api-Key)
    SIM-->>HUB: 201 workOrderId
    Note over SIM: plausible progression (~10 s)
    SIM->>HUB: signed callback (HMAC, epoch-seconds timestamp)
    HUB-->>ORCH: resolves the durable wait exactly once
    Note over ORCH: plan graph lights up (live plan graph in Studio)
```

The demo story's mid-run moments, all **without a redeployment**:

1. **Live plan graph** — as each plan item's work completes, the signed
   callback resolves the hub wait and the item completes; the Studio plan
   graph updates live.
2. **OSO switched to `late-callback`** mid-demo with a delay past the
   platform's callback timeout → the plan item falls back to polling (hub
   `/poll` → the simulator's status endpoint), still completes **exactly
   once**, and the late callback arrives to a no-op.
3. **Cosmos switched to `rejection-after-accept`** → an in-flight item fails,
   the platform runs pre-PONR saga compensation, the item lands in the
   **fallout queue in Studio**, and an operator retries it — the retry with
   the same idempotency key re-drives the work.

Talking points: **TMF standards** (the platform speaks TMF622/641/701; the
simulators deliberately speak vendor shapes — the hub maps between them, so a
live Cosmos/OSO with the same published description replaces the simulator
with no code change); **catalog-driven orchestration** (new work shapes are
seeded data, not code); **sync + async on every edge** (REST accept + signed
callback + pollable status); **live onboarding** (the registry `baseUrl`/`mode`
flip to a live system is configuration); **determinism** (the same seed
replays the same pattern — the demo's failure legs are reproducible, not
luck).

## Cleanup (after the demo)

```bash
curl -s -X POST "$CB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s -X POST "$OB/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
# restore the default scenario (reset already restores the seeded config,
# except callbackUrl — clear it explicitly if the demo pointed it somewhere):
curl -s -X PUT "$CB/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{"callbackUrl": null}'
curl -s -X PUT "$OB/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -d '{"callbackUrl": null}'
```

The simulators are scale-to-zero; no stack teardown is needed between demos
(see `docs/runbooks/deploy-dev.md` §5 for the full teardown).
