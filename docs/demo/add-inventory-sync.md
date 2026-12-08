# Demo: add-inventory-sync — order-to-activate closes the loop

**Change 3 of the full-platform initiative.** The walking skeleton ends at
fulfillment: Cosmos and OSO complete the work, but nothing records what was
actually sold and activated in the customer's systems of record. This change
delivers the `inventory-sync` component and the inventory simulator: an
enterprise order's fulfillment step submits inventory-update instructions,
which are dispatched as TMF637/638/639 updates to the inventory simulator
registered as the source of truth, confirmed, and reflected in the **local
projection** the order and project views will query. An operator drives both
APIs with curl: submit a product-inventory activation and watch the
instruction move `accepted → sent → confirmed` while the projection flips the
order item to `active` with a confirmation timestamp and a hub listener
receives `InventoryUpdateStateChangeEvent` + `ProductStateChangeEvent`; resend
the **same idempotency key** and see the original result with no second
instruction; switch the simulator to its `reject` scenario and watch the next
update fail into a visible fallout item, which order operations retries to
confirmed; repoint the service-inventory assignment to a second registered
system and see subsequent updates follow — **all configuration, no deploy**.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

> **Prerequisite — the dispatch seam (board m-0345 / test-report TEST-IS-5).**
> Steps 2, 4 and 5 need the component to **dispatch**: the deployed stack's
> `GALAXY_HUB_SEAM` must resolve to a working hub (change 7's hub via
> `GALAXY_HUB_SEAM=http` + `GALAXY_HUB_URL`, or the factory-arbitrated stack
> fix). Until then the deployed component accepts but does not dispatch —
> instructions stay `accepted` and the dispatch-dependent legs below cannot
> run. Steps 1 and 3 (and the accept side of step 2) work regardless.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3j):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-InventorySimulator` and `Galaxy-dev-InventorySync`.
  `infra/cdk-outputs.dev.json` then carries `ApiEndpoint` (InventorySync),
  `ApiEndpoint` (InventorySimulator), `IntakeQueueUrl` and
  `SubmitterRoleArn` (InventorySync) and `UserPoolId` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`).
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (commands pass Cedar via the
    delivered `adminFullAccess` blanket permit; the control API's gate);
  - `PM_TOKEN` — the `galaxy-pm` user for the 403 leg.
- **A registered listener** for the event leg (the reliable pattern —
  register with `component=inventory-sync`, the m-0082 caveat):

  ```bash
  HUB_URL=<EventHub ApiEndpoint output>
  curl -s -X POST "$HUB_URL/tmf-api/hub/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-inv-$(uuidgen)" \
    -d '{"query": "component=inventory-sync", "callback": "sqs:<consumerId>"}'
  ```

- **Reset the simulator** to a clean, deterministic state:

  ```bash
  SIM_URL=<InventorySimulator ApiEndpoint output>
  SIMBASE="$SIM_URL/_sim/inventory"
  curl -s -X POST "$SIMBASE/reset" -H "Authorization: Bearer $ADMIN_TOKEN"
  ```

  **Expected:** `200` with the seeded default configuration (scenario
  `happy-path`, default seed, `apiKeyConfigured: true`).

## Steps and expected results

Set the targets once:

```bash
API_URL=<InventorySync ApiEndpoint output>
BASE="$API_URL/tmf-api/inventorySyncManagement/v5"
```

### 1. Guard rails — no token 401, wrong role 403, unassigned type 400 (0:30)

```bash
curl -si -X POST "$BASE/inventoryUpdate" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{}' | head -1                                              # no token
curl -si -X POST "$BASE/inventoryUpdate" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{}' | head -1             # galaxy-pm, no action
curl -si -X POST "$BASE/inventoryUpdate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"inventoryType":"resource","action":"activate","orderId":"po-demo-1",
       "orderItemId":"poi-demo-1","inventory":{"resourceSpecification":{"id":"rs-1"}}}' | tail -3
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body (no anonymous
endpoints); `403` `Forbidden` for the PM (Cedar deny, fail closed, audited);
and `400` `NoSourceOfTruthAssigned` **naming the type** — the deploy seeds
resource → NULL, and **no instruction is created** (assignment resolution
happens before any write). Talking point: a machine never repoints a source of
truth — `manageInventoryAssignment` excludes system clients by design.

### 2. Happy path — accepted → sent → confirmed, projection active, events on the bus (1:30)

```bash
curl -si -X POST "$BASE/inventoryUpdate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-inv-happy-$(uuidgen)" \
  -d '{"inventoryType":"product","action":"activate","orderId":"po-demo-1",
       "orderItemId":"poi-demo-1","siteId":"site-1",
       "inventory":{"productSpecification":{"id":"ps-ott-1","version":"1.0"}}}'
```

**Expected:** `201` + `Location` — the instruction in state `accepted`
(`assignedSystemId` = the simulator's registry entry, resolved at submission).
Poll it:

```bash
ID=<id from the 201 body>
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/inventoryUpdate/$ID"
```

**Expected:** `state: "sent"` (then `"confirmed"` within the confirmation
window) with `externalRef` = the simulator's inventory item id
(`inv-…`, deterministic from the seed). The projection:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$BASE/inventoryProjection?orderId=po-demo-1&inventoryType=product"
```

**Expected:** one entry — `state: "active"`, `confirmedAt` set, grain
(order item × type × site). The projection changed **only after** the source
of truth confirmed. On the listener's queue: `InventoryUpdateStateChangeEvent`
per transition **and** `ProductStateChangeEvent` for the confirmation — the
same events the Project Portal will consume. Talking point: the `201` never
gates on dispatch — the submit reports the creation state; the lifecycle is
driven by plain Lambdas + the reconciliation sweeper (ADR-0010, no durable
executions).

### 3. Duplicate — the original result, applied exactly once (1:00)

```bash
# Same key, sync entry:
curl -si -X POST "$BASE/inventoryUpdate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-inv-happy-<same as step 2>" \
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
  --message-attributes '{"Idempotency-Key":{"StringValue":"demo-inv-happy-<same>"}}' \
  --profile aws-toolkit --region us-east-2
```

**Expected:** the consumer resolves the message to the **original**
instruction (`UNIQUE(idempotency_key)` is the cross-entry, cross-principal
guard — the consumer's principal differs from the submitter's). Talking
point: two-layer idempotency — the principal-scoped `IdempotencyGateway`
covers the same caller retrying on the sync entry; the global unique constraint
covers every other path. A redelivered **confirmation** is likewise a no-op
(confirmation processing is idempotent on the `confirmationId`).

### 4. Reject → fallout → operator retry (1:00)

```bash
curl -s -X PUT "$SIMBASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "reject"}'

curl -si -X POST "$BASE/inventoryUpdate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-inv-reject-$(uuidgen)" \
  -d '{"inventoryType":"product","action":"activate","orderId":"po-demo-2",
       "orderItemId":"poi-demo-2",
       "inventory":{"productSpecification":{"id":"ps-dia-1","version":"1.0"}}}'
```

**Expected:** `201` `accepted` — then within seconds `failed` (the simulator's
TMF 409 is a **permanent** rejection: policy exhausted at attempt 1). The
fallout queue:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$BASE/inventoryFallout?orderId=po-demo-2"
```

**Expected:** an open fallout item **naming the order item, the target system
and the reason**; the projection is **unchanged** (confirmed-state only).
Switch the scenario back and retry as an operator:

```bash
curl -s -X PUT "$SIMBASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "happy-path"}'
curl -si -X POST "$BASE/inventoryUpdate/<failed id>/retry" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

**Expected:** `200` — the instruction re-enters the lifecycle with the **same
idempotency key** (attempts reset), reaches `confirmed`, and the open fallout
item is **resolved** in the confirmation transaction. Talking point: a failed
update is never silent loss — it is a visible ops item with a one-command
recovery.

### 5. Assignment switch — configuration, no deploy (0:30)

Register a second registry entry for the **same** simulator endpoint (a
different `systemId`, e.g. `inventory-simulator-2` — via the hub registry once
change 7 lands), then repoint the service assignment:

```bash
curl -si -X PUT "$BASE/inventoryAssignment/service" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"systemId": "inventory-simulator-2"}'
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/inventoryAssignment"
```

**Expected:** `200` (full replace, idempotent); the collection shows the new
`systemId` for service while product keeps the original entry. A subsequent
service-inventory instruction carries the **new** `assignedSystemId` and its
updates land on the new registry entry — none on the old. Talking point:
inventory-sync points at registry entry **ids** only — it never holds a URL,
credential or mapping; switching a source of truth (simulator → a live system)
is configuration, the same seam the integration hub's onboarding wizard drives.

### 6. Cancellation — before dispatch cancels, after dispatch is past PONR (0:30)

```bash
# A fresh instruction, cancelled while still accepted:
curl -si -X POST "$BASE/inventoryUpdate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-inv-cancel-$(uuidgen)" \
  -d '{"inventoryType":"product","action":"activate","orderId":"po-demo-3",
       "orderItemId":"poi-demo-3",
       "inventory":{"productSpecification":{"id":"ps-ott-1","version":"1.0"}}}'
curl -si -X POST "$BASE/inventoryUpdate/<id>/cancel" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | head -1
# A dispatched instruction:
curl -si -X POST "$BASE/inventoryUpdate/<step-2 id>/cancel" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | head -1
```

**Expected:** the `accepted` instruction cancels (`200`, state `cancelled`,
**no call** to the source of truth); the dispatched one returns `409`
`PastPointOfNoReturn` — the update is never recalled; when the order is
cancelled after confirmation, the submitter sends a **new** `terminate`
instruction instead, and on confirmation the projection moves to `terminated`.

## Talking points

- **TMF standards:** outbound updates are TMF637 v4 `Product`, TMF638 v4
  `Service` and TMF639 v4 `Resource` bodies (schema-verified in the contract
  suite) built from a simple submitter payload — the submitter never needs the
  TMF inventory shapes; the instruction/projection/assignment/fallout
  resources are TMF630-styled Galaxy extensions (clearly marked), so the
  contract doubles as the future MCP tool surface (change 12).
- **Catalog-driven, config-not-code:** the source of truth is a per-type
  **assignment** to a registered hub system; switching it (or swapping the
  simulator for a live inventory system) redirects updates with no deploy.
- **Sync + async on the same edge:** one idempotent handler serves sync REST
  and the SQS channel; duplicates on either entry — even from different
  principals — converge on exactly one instruction.
- **Confirmed-state projection:** order and project views answer inventory
  questions from a local read model updated only after the source of truth
  confirms — never by querying external systems; a failed or cancelled update
  never touches it.
- **No silent loss:** permanent rejections and exhausted retries land in a
  visible fallout queue with one-command operator recovery; a cancel-vs-dispatch
  divergence is recorded (log + metric + fallout), never dropped.
- **Fail-closed security:** no anonymous endpoints (401), Cedar-gated commands
  (403/503 fail closed), assignment changes exclude machine clients, the
  callback receiver verifies an HMAC signature with a 5-minute replay window
  and constant-time comparison, and the split callback-secret topology means
  no source of truth ever holds the receiver secret.

## Cleanup (after the demo)

`POST /_sim/inventory/reset` (setup) restores the seeded state — the demo is
re-runnable. Optional full environment teardown (including the dedicated M2M
client and its secret — the provisioner delete is a no-op by design, ADR-0004):
`docs/runbooks/deploy-dev.md` §5 (inventory-sync teardown).

---

*Status note: the steps above match the delivered API behaviour as specified
by `contracts/openapi/inventory-sync.yaml` + `contracts/openapi/simulators/
inventory.yaml` and design §1–§14; all 52 spec-delta scenarios are covered by
passing local tests (`factory/test-report.md`). **The dry-run against dev
happens in the deploy stage** (tasks 11.1/11.2 — not yet run at the time of
writing), and the dispatch-dependent legs (steps 2, 4, 5) additionally require
the hub-seam resolution recorded as board red-flag m-0345 / test-report
TEST-IS-5; the deploy report will record the smoke results in
`factory/deploy-report.md`.*
