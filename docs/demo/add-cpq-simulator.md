# Demo: add-cpq-simulator — the order-intake edge, scripted

**Change 3 of the order-walking-skeleton roadmap**
(`docs/roadmap/order-walking-skeleton.md`). The CPQ simulator — the
platform's first delivered simulator — stands in for the sales CPQ system and
submits multi-site TMF622 enterprise orders to a configurable order-intake
target. An operator drives its admin-protected control API with curl: submit
a three-site "OTT Security + DIA" order and watch the submission history
show the request, the target's 201 and the returned order id; switch the
scenario **live** to `duplicate-submission` and see the original result
returned with no second order; switch to `invalid-payload` and see a TMF-
shaped 400 naming the offending item; set the failure rate to 100% and watch
the simulator retry with the **same idempotency key**, recording every
attempt — **all without a redeployment**, proving the order-intake edge is
scriptable and idempotent before any real CPQ exists.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3h):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-CpqSimulator` and
  `Galaxy-dev-OrderIntakeStub`. `infra/cdk-outputs.dev.json` then carries
  `ApiEndpoint` (CpqSimulator), `ApiEndpoint`/`QueueUrl` (OrderIntakeStub)
  and `UserPoolId` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (the `admin` role is the control
    API's gate);
  - `PM_TOKEN` — the `galaxy-pm` user for the 403 leg.
- **Point the simulator at the stub** (the fail-safe default is
  `targetUrl: null` — submissions are rejected `TargetNotConfigured` until an
  operator points them; this is the change-9 repoint seam, config only):

  ```bash
  API_URL=<CpqSimulator ApiEndpoint output>
  STUB_URL=<OrderIntakeStub ApiEndpoint output>
  BASE="$API_URL/_sim/cpq"
  curl -s -X PUT "$BASE/config" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d "{\"targetUrl\": \"$STUB_URL\", \"seed\": \"demo-seed-1\"}"
  ```

  **Expected:** `200` with the updated configuration (`targetUrl` set,
  scenario `happy`, sync channel).

## Steps and expected results

### 1. Guard rails — no token 401, wrong role 403 (0:30)

```bash
curl -si "$BASE/config" | head -1                                  # no token
curl -si -X PUT "$BASE/scenario" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "slow"}'                                        # galaxy-pm, no admin
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body (non-empty
`code`/`reason`) — there are no anonymous endpoints; then `403` `Forbidden`
and the scenario is **unchanged** (`GET /config` still shows `happy`).
Talking point: the `admin` role is the gate — handler-side Cognito JWT +
role check, fail closed, no state change on rejection.

### 2. Happy submission — the history shows request, 201 and the order id (1:00)

```bash
curl -si -X POST "$BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-cpq-$(uuidgen)" \
  -d '{"channel": "sync"}'
```

**Expected:** `201` + `Location` with the submission record:
`status: "completed"`, `responseStatus: 201`, `orderId: "po-1"`,
`attempts: 1`, and the full built `ProductOrder` in `request` — **three
`place` entries** (one per site), `productOrderItem[]` with `action: add`,
`relatedParty[]`, `billingAccount`, and the deterministic identity
`externalId: cpq-tpl-ott-dia-3site-1` /
`idempotencyKey: cpq-key-tpl-ott-dia-3site-1`. Confirm the history:

```bash
curl -si -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/submissions?limit=10" | head -8
```

**Expected:** `X-Total-Count: 1`, `X-Result-Count: 1`, the record newest
first. Talking point: the record is written **before** the first attempt, so
history survives even a timeout; the order was built from a seeded
**template** (data, not code) and the target is the stub receiver — a real
CPQ posting the same payload would be accepted identically (TMF622 v5).

### 3. Duplicate — the original result, no second order (1:00)

```bash
curl -s -X PUT "$BASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "duplicate-submission"}'

curl -si -X POST "$BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-cpq-dup-$(uuidgen)" \
  -d '{"channel": "sync"}'
```

**Expected:** the scenario switch is `200` (live, no redeployment). The
submission returns `201` with a record carrying the **same** `externalId`
and `idempotencyKey` as step 2 (the `repeat-last` identity policy) and
`orderId: "po-1"` — the target's **original** result replayed. The stub
dedupes on `Idempotency-Key` and `externalId`: **no second order exists**.
Talking point: two-layer idempotency — the control command's own
`Idempotency-Key` (required on `POST /submissions`) vs the target-facing
identity the submission carries; retries and duplicates converge on exactly
one order.

### 4. Invalid payload — a TMF 400 naming the offending item (1:00)

```bash
curl -s -X PUT "$BASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "invalid-payload"}'

curl -si -X POST "$BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-cpq-invalid-$(uuidgen)" \
  -d '{"channel": "sync"}'
```

**Expected:** `201` with the record — but `status: "rejected"`,
`responseStatus: 400`, `attempts: 1` and the target's TMF `Error` body in
`responseBody`: `message: "productOrderItem[1].product is required"` (the
template variant omits `product` on one item). **No retry** — a 4xx
validation error is non-retryable. Talking point: the rejection is a
*recorded outcome*, not an API error — `POST /submissions` returns `201`
regardless of the target's verdict, and the history is the read model.

### 5. Failure rate 100% — retries with the same key, every attempt recorded (1:30)

```bash
curl -s -X PUT "$BASE/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "downstream-error", "failureRate": 100}'

curl -si -X POST "$BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-cpq-retry-$(uuidgen)" \
  -d '{"channel": "sync"}'
```

**Expected:** the config change is `200` (live). The submission returns
`201` with `status: "failed"` and `attempts: 3` (the retry policy's
`maxAttempts`): the `attemptLog` shows **every attempt** — each `injected:
true` with the synthetic 503, each carrying the **same** `externalId` and
`idempotencyKey` as the first attempt, with the bounded backoff between
them. The failure pattern is **deterministic under the seed** — reset and
re-run replays the identical attempt log. Two guard-rail extras if time
allows:

```bash
# Invalid config → 400, previous config kept:
curl -si -X PUT "$BASE/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"failureRate": 150}' | head -1        # → 400 InvalidInput

# Reset → empty history:
curl -s -X POST "$BASE/reset" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-cpq-reset"
curl -si -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/submissions" | head -8
# → X-Total-Count: 0
```

Talking point: injected failures are **synthetic** (no real HTTP call), which
is what makes them replayable — a real flaky target could not. The retry
policy (max attempts, backoff), latency, failure rate and even the **target
endpoint** are all configuration: pointing `targetUrl` at a different
order-intake URL needs no code change — that is exactly how change 9 will
repoint this simulator at the real product-ordering endpoint.

## Talking points

- **TMF standards:** TMF622 v5 **as a client** — `ProductOrder` create
  (sync + async), `cancelProductOrder`, revision referencing an in-flight
  order — with payloads that validate against the published TMF622 schema;
  the simulator's own control API is TMF630-styled (`id`/`href`/`@type`,
  paging with totals headers, `fields=`, TMF `Error` bodies,
  `Idempotency-Key`). One contract
  (`contracts/openapi/simulators/cpq.yaml`), Schemathesis-verified, kept
  strictly conformant so it doubles as the future MCP tool surface.
- **Sync + async on the same edge:** the same template, `externalId` and
  `Idempotency-Key` go over sync REST or an async channel (SQS by default,
  EventBridge by config) — a target that dedupes sees exactly one order
  either way.
- **Scriptable, deterministic scenarios:** seven seeded scenarios; the same
  seed + scenario replays the same outcome pattern — the order-intake edge
  is testable before any real CPQ exists.
- **Configuration, not code:** scenario, latency, failure rate, retry policy
  and the target endpoint change live through the control API; the
  simulator deploys like a real external system with its own endpoint, so a
  future integration-hub registry entry (change 7) points at it by URL and
  the simulator→live swap is configuration.
- **No events, by design:** the simulator is a pure external client — it
  emits nothing; the order-intake events (`ProductOrderCreateEvent`,
  `ProductOrderStateChangeEvent`) belong to product-ordering (change 4).
- **Fail-closed security:** no anonymous endpoints (401), non-admin 403,
  SSRF-guarded target URLs (https-only, private/metadata ranges rejected on
  every config write and submission), and the dedicated M2M client's secret
  and token never appear in logs, records or responses.

## Cleanup (after the demo)

`POST /reset` (step 5) restores the seeded state — the demo is re-runnable.
Optional full environment teardown (including the dedicated M2M client and
its secret — the provisioner delete is a no-op by design, ADR-0004):
`docs/runbooks/deploy-dev.md` §5 (CPQ-simulator teardown).

---

*Status note: the steps above match the delivered API behaviour as specified
by `contracts/openapi/simulators/cpq.yaml` and the design (LLD §1–§5); the
service code was built in parallel with these docs (tasks group 8) and the
contract/security suites land with the test stage (tasks 7.1–7.7). **The
dry-run against dev happens in deploy task 9.2** (the `Galaxy-dev-CpqSimulator`
and `Galaxy-dev-OrderIntakeStub` stacks deploy in the deploy stage, group 9 —
not yet run at the time of writing); 9.2 records the smoke results in
`factory/deploy-report.md`.*