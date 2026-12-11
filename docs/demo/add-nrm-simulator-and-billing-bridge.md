# Demo: add-nrm-simulator-and-billing-bridge — order-to-bill closes the loop

**The billing edge of the showcase.** Fulfillment ends at activation, but
nothing told the revenue-management system that a product is now billable. This
change delivers the `billing-bridge` component and the NRM simulator: a
fulfillment-step charge-start instruction is accepted idempotently
(`201 accepted` → `sent` → `confirmed`), the order item's billing state flips
to `active` with **exactly one charge** in the NRM simulator; the operator
switches the simulator to `reject-charge-start` mid-demo and the next
activation raises a **visible fallout item** naming the order item and the
reason; a retry after switching back reaches `active` with the **same
idempotency key** — no double-billing; cancellation after PONR sends
charge-stop instructions moving the items to `stopped`; and the registry
`baseUrl`/`mode` flip to a live NRM is the **configuration-only swap** moment.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

> **Timing note — the reject leg.** The delivered retry policy defaults to 5
> attempts with exponential backoff (PT2S initial, ×2.0) and the reconciliation
> sweeper runs `rate(1 minute)`, so a rejected instruction reaches `failed` +
> fallout within a few minutes, not seconds. Pre-warm the reject leg (submit
> the rejected instruction a couple of minutes before the demo) or lower
> `GALAXY_BILLING_MAX_ATTEMPTS` in `infra/lib/billing-bridge-stack.ts` for a
> snappier demo — the knob is documented in `docs/runbooks/deploy-dev.md` §3n.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3n):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-IntegrationHub`, `Galaxy-dev-NrmSimulator` and
  `Galaxy-dev-BillingBridge`; the registry entry `nrm-simulator` (kind
  `billing`) registered via `scripts/register-nrm-simulator.py`.
  `infra/cdk-outputs.dev.json` then carries `ApiEndpoint` (BillingBridge),
  `IntakeQueueUrl` and `SubmitterRoleArn` (BillingBridge), `ApiEndpoint`
  (NrmSimulator) and `UserPoolId` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (commands pass Cedar via the
    delivered `adminFullAccess` blanket permit; the control API's gate);
  - `PM_TOKEN` — the `galaxy-pm` user for the 403 leg.
- **A registered listener** for the event leg (the reliable pattern —
  register with `component=billing-bridge`, the m-0082 caveat):

  ```bash
  HUB_URL=<EventHub ApiEndpoint output>
  curl -s -X POST "$HUB_URL/tmf-api/hub/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-bb-$(uuidgen)" \
    -d '{"query": "component=billing-bridge", "callback": "sqs:<consumerId>"}'
  ```

- **Reset the simulator** to a clean, deterministic state:

  ```bash
  SIM_URL=<NrmSimulator ApiEndpoint output>
  SIMBASE="$SIM_URL/_sim/nrm"
  curl -s -X POST "$SIMBASE/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
  curl -s -X POST "$SIMBASE/seed" -H "Authorization: Bearer $ADMIN_TOKEN"
  ```

  **Expected:** the seeded default configuration (scenario `happy`, seed
  `demo-seed-1`) and `{"seeded": true, "billingAccounts": 2}` — the demo
  accounts `ba-77` and `ba-88`.

- **Seed a billable product spec** (the bridge reads billability from
  product-catalog, D12 — deploy-1: this seed is a prerequisite for the
  charge-start flow):

  ```bash
  CATALOG_URL=<ProductCatalog ApiEndpoint output>
  CATALOG_BASE="$CATALOG_URL/tmf-api/productCatalogManagement/v5"
  curl -s -X POST "$CATALOG_BASE/productSpecification" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-bb-seed-$(uuidgen)" \
    -d '{
      "name": "OTT Security (billable demo)",
      "familyName": "OTT Security (demo-bb)",
      "description": "Demo seed — a billable product spec.",
      "characteristics": [
        {"name": "billable", "valueType": "boolean", "required": true,
         "cardinality": {"min": 1, "max": 1}}
      ]
    }'
  # → 201, lifecycleStatus "draft". Then promote it:
  BILLABLE_SPEC_ID=<id from the 201 body>
  curl -s -X PATCH "$CATALOG_BASE/productSpecification/$BILLABLE_SPEC_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/merge-patch+json" \
    -d '{"lifecycleStatus": "test"}'
  curl -s -X PATCH "$CATALOG_BASE/productSpecification/$BILLABLE_SPEC_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/merge-patch+json" \
    -d '{"lifecycleStatus": "active"}'
  ```

  **Expected:** the version is `active` with the `billable` boolean
  characteristic (existence of the boolean characteristic ⇒ billable, D12).

## Steps and expected results

Set the targets once:

```bash
API_URL=<BillingBridge ApiEndpoint output>
BASE="$API_URL/tmf-api/billingBridgeManagement/v5"
```

### 1. Guard rails — no token 401, wrong role 403 (0:30)

```bash
curl -si -X POST "$BASE/billingInstruction" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{}' | head -1                                              # no token
curl -si -X POST "$BASE/billingInstruction" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{}' | head -1             # galaxy-pm, no action
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body (no anonymous
endpoints); `403` `Forbidden` for the PM (Cedar deny on
`submitBillingInstruction`, fail closed, audited). Talking point: a machine
never retries a failed instruction either — `/retry` additionally requires a
**user** principal.

### 2. Happy path — 201 accepted → confirmed, billing state active, exactly one charge (1:30)

```bash
curl -si -X POST "$BASE/billingInstruction" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-bb-start-$(uuidgen)" \
  -d '{
    "kind": "charge-start",
    "orderId": "po-demo-bb-1",
    "orderItemId": "poi-demo-bb-1",
    "productSpecification": {"id": "'"$BILLABLE_SPEC_ID"'"},
    "billingAccount": {"id": "ba-77"},
    "chargeStartDate": "2026-12-01"
  }'
```

**Expected:** `201` + `Location` — the instruction in state `accepted`
(`assignedSystemId` = the `nrm-simulator` registry entry, resolved at
submission; the submitted `billingAccountId` is recorded **verbatim** — m-0778).
Poll it:

```bash
ID=<id from the 201 body>
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/billingInstruction/$ID"
```

**Expected:** `state: "sent"` (then `"confirmed"` within the confirmation
window — the simulator's signed callback arrives ~500 ms after the hub
accepts) with `externalChargeRef` = the deterministic charge id (`ch-…`). The
projection:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$BASE/billingState?orderId=po-demo-bb-1"
```

**Expected:** one entry — `state: "active"`, `externalChargeRef` set,
`lastTransitionAt` set. The projection changed **only after** the billing
system confirmed. Exactly one charge in the simulator:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$SIMBASE/chargeRecords?orderItemRef=poi-demo-bb-1"
```

**Expected:** `X-Total-Count: 1` — one `start` record, one charge. On the
listener's queue: `BillingInstructionStateChangeEvent` per transition **and**
`CustomerBillStateChangeEvent` (TMF678) for the confirmation — the same events
the Studio cockpit and Project Portal will consume. Talking point: the `201`
never gates on dispatch — the lifecycle is driven by plain Lambdas + the
reconciliation sweeper (ADR-0012, no durable executions).

### 3. Duplicate — the original result, applied exactly once (0:45)

```bash
# Same key, sync entry:
curl -si -X POST "$BASE/billingInstruction" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-bb-start-<same as step 2>" \
  -d '<same body as step 2>' | head -1
```

**Expected:** `201` with the **original** instruction (same `id`) — no second
instruction, no second event. The async entry (optional, needs the submitter
role — the queue policy is its authorization boundary):

```bash
ROLE_ARN=<SubmitterRoleArn output>
CREDS=$(aws sts assume-role --role-arn "$ROLE_ARN" --role-session-name demo \
  --profile aws-toolkit --region us-east-2)
# export the returned credentials, then:
aws sqs send-message --queue-url <IntakeQueueUrl output> \
  --message-body '<same body as step 2>' \
  --message-attributes '{"Idempotency-Key":{"StringValue":"demo-bb-start-<same>"}}' \
  --profile aws-toolkit --region us-east-2
```

**Expected:** the consumer resolves the message to the **original**
instruction (`UNIQUE(idempotency_key)` is the cross-entry, cross-principal
guard). And the billing system's own idempotency is the third layer: even a
re-dispatch with the same key returns the original charge — **no double-bill**.
Talking point: three idempotency layers (gateway + DSQL unique constraint +
the billing system's key), and retries **never** use a new key.

### 4. Reject → fallout → operator retry — no double-billing (1:15)

```bash
curl -s -X PUT "$SIMBASE/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "reject-charge-start"}'

curl -si -X POST "$BASE/billingInstruction" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-bb-reject-$(uuidgen)" \
  -d '{
    "kind": "charge-start",
    "orderId": "po-demo-bb-2",
    "orderItemId": "poi-demo-bb-2",
    "productSpecification": {"id": "'"$BILLABLE_SPEC_ID"'"},
    "billingAccount": {"id": "ba-88"},
    "chargeStartDate": "2026-12-01"
  }'
```

**Expected:** `201` `accepted` — then, within the retry policy's budget (see
the timing note), `failed`: the simulator's vendor-style 409
`CHARGE_START_REJECTED` is retried with the **same key**, attempts exhaust,
and the instruction + billing state become `failed`. The fallout queue:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$BASE/billingFallout?orderId=po-demo-bb-2"
```

**Expected:** an open fallout item **naming the order item, the instruction,
the target system and the reason**; no charge exists for `poi-demo-bb-2`
(`chargeRecords?orderItemRef=poi-demo-bb-2` → `X-Total-Count: 0`). Switch the
scenario back and retry as an operator:

```bash
curl -s -X PUT "$SIMBASE/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "happy"}'
curl -si -X POST "$BASE/billingInstruction/<failed id>/retry" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

**Expected:** `200` — the instruction re-enters the lifecycle with the **same
idempotency key**, reaches `confirmed`, the billing state flips to `active`
and the open fallout item is **resolved** in the confirmation transaction.
`chargeRecords?orderItemRef=poi-demo-bb-2` → `X-Total-Count: 1` — the retry
started the charge exactly once. Talking point: a failed billing instruction
is never silent loss — it is a visible ops item with a one-command recovery,
and the key guarantees at most one charge.

### 5. Cancellation after PONR — charge-stop moves items to stopped (0:45)

```bash
# Cancel an already-dispatched instruction → past the point of no return:
curl -si -X POST "$BASE/billingInstruction/<step-2 id>/cancel" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | head -1
```

**Expected:** `409` `PastPointOfNoReturn` — dispatch is the PONR; the
instruction is never recalled, the charge keeps running. Cancellation after
confirmation is **instructed**, not recalled — send a charge-stop for the
active item:

```bash
curl -si -X POST "$BASE/billingInstruction" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-bb-stop-$(uuidgen)" \
  -d '{
    "kind": "charge-stop",
    "orderId": "po-demo-bb-1",
    "orderItemId": "poi-demo-bb-1"
  }'
```

**Expected:** `201` — the bridge resolves the active charge from the order
item's billing state (the payload may carry `externalChargeRef` for
validation; disagreement → 409), and `stopCharge` is a **sync** completion:
`sent → confirmed` within the same call. The projection:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$BASE/billingState?orderId=po-demo-bb-1"
```

**Expected:** `state: "stopped"` (the external charge ref is retained for
audit) + a `CustomerBillStateChangeEvent` (`active → stopped`). A charge-stop
for an item with no active charge → `409 StateConflict`.

### 6. The live-NRM swap — configuration, no deploy (0:30)

The bridge resolves its billing system as the single live registry entry of
kind `billing` — it never holds a URL or credential. Point the entry at a live
NRM endpoint (the hub management API — the same path Studio's onboarding
wizard drives):

```bash
HUB_MGMT=<IntegrationHub management base, /tmf-api/integrationHubManagement/v5>
curl -si -X PATCH "$HUB_MGMT/integrationSystem/nrm-simulator" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"baseUrl": "https://nrm.example-customer.com", "mode": "live"}'
```

**Expected:** `200` — the next instruction (after the 30 s resolution cache
expires) dispatches to the new `baseUrl` through the hub's SSRF guard and the
entry's JSONata mappings; no platform deploy, no code change. (In the demo,
flip it back to the simulator URL + `mode: simulator` afterwards, or re-run
`scripts/register-nrm-simulator.py` — it is idempotent.) Talking point: this
is the platform's live-onboarding promise — onboarding a real system is
registry configuration (endpoint, auth secret reference, mappings), the same
seam the integration hub's onboarding wizard drives.

## Talking points

- **TMF standards:** the `billingAccount` reference is the TMF666 v5 shape and
  the confirmed billing state is announced as a TMF678
  `CustomerBillStateChangeEvent`; the instruction/projection/fallout resources
  are TMF630-styled **Galaxy extensions** (clearly marked — no TMF API defines
  charge start/stop instructions), so the contract doubles as the future MCP
  tool surface (roadmap #12).
- **Catalog-driven, config-not-code:** billability is a product-spec
  characteristic (`billable`), the billing system is a registry entry of kind
  `billing`, and the TMF ↔ vendor translation is JSONata mappings — swapping
  the simulator for a live NRM is configuration, the same seam the onboarding
  wizard drives.
- **Sync + async on the same edge:** one idempotent handler serves sync REST
  and the SQS channel; duplicates on either entry — even from different
  principals — converge on exactly one instruction, and the billing system's
  own key guarantees at most one charge.
- **PONR at dispatch:** before dispatch a cancel is free; after it the charge
  is never recalled — cancellation is instructed as a charge-stop, and a
  failed stop keeps the charge `active` (the stop is visible as in-flight).
- **No silent loss:** rejections and timeouts retry within the bounded policy
  with the same key, then land in a visible fallout queue with one-command
  operator recovery (user-principal gated).
- **Fail-closed security:** no anonymous endpoints (401), Cedar-gated commands
  (403/503 fail closed), the callback receiver verifies an HMAC signature with
  a 5-minute replay window and constant-time comparison, and the split
  callback-secret topology means no external system ever holds the receiver
  secret.

## Cleanup (after the demo)

`POST /_sim/nrm/reset` (setup) restores the seeded state — the demo is
re-runnable. Optional full environment teardown (including the dedicated M2M
client and its secret — the provisioner delete is a no-op by design, ADR-0004):
`docs/runbooks/deploy-dev.md` §5 (billing-bridge teardown).

---

*Status note: the steps above match the delivered API behaviour as specified
by `contracts/openapi/billing-bridge.yaml` + `contracts/openapi/simulators/
nrm.yaml` and design §1–§14; all 44 spec-delta scenarios are covered by
passing local tests (`factory/test-report.md`), and the change is deployed to
dev (`factory/deploy-report.md`). The real-AWS integration leg (task 9.3 —
including this walkthrough's dry-run) is the test-engineer's post-deploy
dispatch; the billable product-spec seed (deploy-1) is part of its setup and
is included above.*
