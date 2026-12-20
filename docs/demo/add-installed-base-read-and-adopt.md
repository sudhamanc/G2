# Demo: add-installed-base-read-and-adopt — the platform sees what is already live

**~5 minutes.** A CPQ-style submission of a **TMF622 change order** (item
`action: modify`) referencing an installed-base entry is **accepted**: the
platform reads the live entry through inventory-sync at intake and records the
validated reference on the order. The **same order against a `terminated`
entry is rejected** with a TMF-shaped 400 naming the item, the entry and its
state — no order created. Against an **unreachable inventory system** intake
fails cleanly with **503** and the same-key retry creates **exactly one**
order. Then the migration act: an operator bulk-loads **50 pre-existing
services** as one `adoptionBatch` — per-entry results, **no orders, plans or
fulfillment instructions**, progress and confirmations streaming as events —
and a **freshly submitted change order referencing an adopted service passes
intake validation**: the migrated estate is now manageable like any other.

Everything runs against the deployed dev environment; every step is one
command with its expected result.

## Setup (before the demo)

- Stacks deployed in the change's order (`docs/runbooks/deploy-dev.md` §3s):
  `Galaxy-dev-IntegrationHub`, `Galaxy-dev-Identity`,
  `Galaxy-dev-InventorySimulator`, `Galaxy-dev-InventorySync`,
  `Galaxy-dev-ProductOrdering` (plus the delivered `Galaxy-dev-CpqSimulator`
  and `Galaxy-dev-ProductCatalog`).
- **Registry read-operation seeding** (the six declared read operations on the
  inventory-simulator entries — idempotent, run once after deploy):

  ```bash
  AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/register-inventory-simulator.py
  # → [create|skip] inventory-simulator … six read operations present
  ```

- Endpoints + admin token (outputs from `infra/cdk-outputs.dev.json`):

  ```bash
  PO_URL=<Galaxy-dev-ProductOrdering ApiEndpoint output>
  IS_URL=<Galaxy-dev-InventorySync ApiEndpoint output>
  SIM_URL=<Galaxy-dev-CpqSimulator ApiEndpoint output>
  ISIM_URL=<Galaxy-dev-InventorySimulator ApiEndpoint output>
  PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
  ISBASE="$IS_URL/tmf-api/inventorySyncManagement/v5"
  SIM_BASE="$SIM_URL/_sim/cpq"
  ISIM_BASE="$ISIM_URL/_sim/inventory"
  ADMIN_TOKEN=<galaxy-admin access token>
  ```

- **Seed the installed-base estate** (the demo's pre-existing services — the
  lifecycle-accept target and the terminated 400-state target):

  ```bash
  curl -s -X POST "$ISIM_BASE/seed" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d '{
      "entries": [
        {"inventoryType": "service", "customerId": "cust-1", "siteId": "site-1",
         "id": "svc-seed-0001",
         "item": {"@type": "Service", "state": "active",
                  "serviceSpecification": {"id": "7d2e3f4a-0000-4000-8000-000000000001", "version": "1"},
                  "place": [{"id": "site-1", "role": "install"}]}},
        {"inventoryType": "service", "customerId": "cust-1", "siteId": "site-2",
         "id": "svc-seed-terminated-0001",
         "item": {"@type": "Service", "state": "terminated",
                  "serviceSpecification": {"id": "7d2e3f4a-0000-4000-8000-000000000001", "version": "1"},
                  "place": [{"id": "site-2", "role": "install"}]}}
      ]}' | jq '{seeded}'
  # → {"seeded": 2}
  ```

- **Point the CPQ simulator's target at product-ordering** (if not already —
  the fail-safe default is null; configuration only):

  ```bash
  curl -s -X PUT "$SIM_BASE/config" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d "{\"targetUrl\": \"$PO_URL\"}"
  # → 200 (targetUrl set)
  ```

- The lifecycle-demo product spec (`ee2ff0aa-fe4d-5c52-a316-25bac14436df`,
  "Enterprise DIA circuit (legacy)") is seeded **active** by
  `Galaxy-dev-ProductCatalog`'s ContentSeed. If the retired-versions demo has
  retired it, leave it — the action-aware version-state rule accepts `retired`
  for `modify`/`delete` items (lifecycle actions against the installed base).

- **A registered listener** for the event leg (optional — the reliable pattern,
  register with `component=inventory-sync`):

  ```bash
  HUB_URL=<EventHub ApiEndpoint output>
  curl -s -X POST "$HUB_URL/tmf-api/hub/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-ib-$(uuidgen)" \
    -d '{"query": "component=inventory-sync", "callback": "sqs:<consumerId>"}'
  ```

Shell shorthand for the steps below — submit one CPQ template and print the
platform's verdict (the submission record carries the target's response):

```bash
submit() { # submit <templateId> [idempotencyKey]
  local key="${2:-demo-ib-$(uuidgen)}"
  curl -s -X POST "$SIM_BASE/submissions" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d "{\"templateId\": \"$1\", \"channel\": \"sync\", \"idempotencyKey\": \"$key\"}"
}
verdict() { jq -r '{status, responseStatus, orderId, message: .responseBody.message}' ; }
```

## Steps and expected results

### 1. Change order accepted — the installed-base reference recorded (1:00)

```bash
submit tpl-lifecycle-change-active | verdict
```

**Expected:** `status: "accepted"`, `responseStatus: 201`, an `orderId` — the
order is `acknowledged`. The validated reference is retrievable from the order:

```bash
ORDER_ID=<orderId from above>
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$PO_BASE/productOrder/$ORDER_ID" \
  | jq '.productOrderItem[0].installedBaseReference'
# → {"id": "svc-seed-0001", "inventoryType": "service",
#    "sourceSystem": "inventory-simulator", "readAt": "<timestamp>"}
```

Talking point: intake read the entry **live from the assigned source of truth**
(product-ordering → inventory-sync → hub → simulator) — the local projection is
never consulted — and recorded entry id, type, source system and read timestamp
on the order item in the same transaction.

### 2. Terminated entry rejected — the state named (0:45)

```bash
submit tpl-lifecycle-change-terminated | verdict
# optional variant: submit tpl-lifecycle-change-unknown | verdict
```

**Expected:** `status: "rejected"`, `responseStatus: 400`, reason
`InstalledBaseValidationFailed` — the message names the item, the entry
`svc-seed-terminated-0001` **and its state** `terminated` (the unknown-entry
variant names the unknown entry). **No order is created** and the idempotency
key is not consumed. Talking point: changes to live services are validated
against reality at intake — a terminated circuit cannot be "modified".

### 3. Unreachable inventory — clean 503, retry creates exactly one order (1:00)

```bash
# Make the source of truth unreachable for reads:
curl -s -X PUT "$ISIM_BASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "timeout"}'

KEY=demo-ib-retry-$(uuidgen)
submit tpl-lifecycle-change-active "$KEY" | verdict
# → status "failed", responseStatus 503, reason InstalledBaseUnavailable —
#   NO order, the key NOT consumed.

# Recover, then retry with the SAME key:
curl -s -X PUT "$ISIM_BASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "happy-path"}'
submit tpl-lifecycle-change-active "$KEY" | verdict
# → status "accepted", responseStatus 201, an orderId — exactly ONE order.
```

Talking point: an unavailable installed base fails intake **cleanly** — no
order stored, no stale/empty fallback exists in the code — and the delivered
failed-command idempotency makes the retry safe. On the async entry the 503
classifies as transient (redelivery → DLQ after 5); the 400 rejections are
permanent (logged + acked).

### 4. The migration act — 50 entries, one batch, zero fulfillment work (1:30)

```bash
# The 50-entry migration payload is demo data on the CPQ simulator —
# read it and submit it as ONE adoptionBatch:
curl -s "$SIM_BASE/templates/tpl-adoption-migration-50" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.adoptionBatch' > /tmp/adoption-batch.json

curl -si -X POST "$ISBASE/adoptionBatch" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-ib-migration-$(uuidgen)" \
  -d @/tmp/adoption-batch.json | head -1
# → 201 — the batch in state "accepted" (TMF630 resource shape: id, href,
#   @type, state, rollup counts).
```

Poll the batch (the inline dispatch runs in chunks of 10; the sweeper finishes
undispatched chunks within one minute — poll until the rollup state):

```bash
BATCH_ID=<id from the 201 body>
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$ISBASE/adoptionBatch/$BATCH_ID" \
  | jq '{state, entryCount, adoptedCount, rejectedCount, failedCount, dispatchedAt}'
# → state "inProgress" while entries resolve; then "completed" with
#   adoptedCount 50 — every entry adopted.

curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$ISBASE/adoptionEntry?batchId=$BATCH_ID&limit=5" \
  | jq '[.[] | {entryIndex, result, inventoryItemId}]'
# → per-entry results (result "adopted", the simulator's item ids).
```

**No fulfillment work was created** — the dev integration suite asserts it by
querying all three components; in the demo, confirm no new product order:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$PO_BASE/productOrder?limit=5&fields=id,state,creationDate" | jq 'length'
# → the order count is unchanged from step 3 (no adoption order exists).
```

On the listener's queue: `InventoryAdoptionStateChangeEvent` per committed
batch transition (`accepted → inProgress → completed`) **and** a
`ServiceStateChangeEvent` per confirmed entry carrying the **batch reference**
(`adoptionBatch.id` + `confirmedAt`). Talking points: adoption is **not** a
TMF622 order — it creates inventory only, with partial-success semantics and
per-entry idempotency (`<batchId>#e<index>` — the source of truth applies each
entry exactly once); it runs as plain Lambdas + the reconciliation sweeper
(ADR-0012 extension — no durable execution, so a batch may sit open for months
with no rollover machinery).

### 5. A fresh change order against an adopted service passes intake (0:45)

Adopted entries are first-class installed-base entries — readable through the
read surface with their adoption reference:

```bash
ENTRY_ID=$(curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$ISBASE/installedBase/serviceInventory?customerId=cust-1&limit=5" \
  | jq -r '[.[] | select(.serviceCharacteristic[]?.name == "galaxyAdoptionBatchId")][0].id')
# → an adopted entry's id (inv-…); the entry carries the galaxyAdoptionBatchId
#   stamp (the adoption body's serviceCharacteristic).
```

Submit a change order referencing it (the template's payload with the reference
swapped — demo data, no platform change):

```bash
curl -s "$SIM_BASE/templates/tpl-lifecycle-change-active" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq --arg eid "$ENTRY_ID" '.productOrder
      | .externalId[0].id = "ext-adopted-1"
      | .productOrderItem[0].installedBaseReference.id = $eid' > /tmp/order.json

curl -si -X POST "$PO_BASE/productOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-ib-adopted-$(uuidgen)" \
  -d @/tmp/order.json | head -1
# → 201 + Location — the migrated service is a valid lifecycle target.
```

Talking point: **the migrated estate is now manageable like any other** — the
same intake validation, the same reference recording, the same read surface.
And the "new orders, never edits" rule holds: amending a **completed** order to
change a live service is a TMF 409 (the delivered final-state guards) — the
supported path is exactly this: a new lifecycle order.

## Talking points

- **TMF standards:** the reads are TMF630-style Galaxy extensions over
  TMF637/638/639 v4 shapes (the sources of truth are TMF-conformant by
  assumption — identity mappings); the adoption batch/entry resources are
  TMF630-styled (state machine, rollup counts, `@type` strict); the lifecycle
  reference is a declared Galaxy extension on TMF622 items, the
  `agreementReference` precedent.
- **Catalog-driven, config-not-code:** the source of truth is a per-type
  **assignment** to a registered hub system; the six read operations are
  registry **data** (`queryParams`, ADR-0025) — onboarding a live
  TMF-conformant inventory system re-declares them, no deploy.
- **Sync + async on the same edge:** adoption submits over sync REST and the
  dedicated `inventory-adoption-intake` queue over **one** idempotent handler;
  a duplicate on either entry — even from a different principal — returns the
  original batch.
- **Live reads, never projection-served:** every installed-base read resolves
  the assignment per call and fails cleanly (503 naming the source) — there is
  no code path from a read to the projection; lifecycle intake validates
  against reality, not against a stale view.
- **No silent loss:** downstream rejections land as `failed` entries + fallout
  items with one-command operator retry (same per-entry key — applied exactly
  once); a cancel-vs-dispatch divergence is recorded, never dropped.
- **Fail-closed security:** reads gated by `readInstalledBase`; adoption batch/
  entry reads gated by `viewAdoptionBatch` — `customerProjectManager` and
  system clients **excluded** (batches carry cross-customer inventory
  payloads); cancel/retry exclude machine clients — a machine never drives
  fallout recovery.

## Cleanup (after the demo)

`POST /_sim/inventory/reset` (setup) clears the seeded estate — the demo is
re-runnable (fresh `externalId`/`Idempotency-Key` values each run). Adoption
batches are audit-relevant (no TTL) and remain readable; the demo orders
remain in their states. Optional full environment teardown:
`docs/runbooks/deploy-dev.md` §5 (inventory-sync teardown, incl. the adoption
tables).

---

*Status note: the steps above match the delivered API behaviour as specified
by `contracts/openapi/inventory-sync.yaml` 1.1.0,
`contracts/openapi/product-ordering.yaml` 1.3.0,
`contracts/openapi/simulators/inventory.yaml` 1.1.0 and the change's design;
all 42 spec-delta scenarios are covered by passing tests
(`factory/test-report.md`). **The dry-run against dev happens in the deploy
stage** (tasks 10.1/10.2 — not yet run at the time of writing); the deploy
report will record the smoke results in `factory/deploy-report.md`.*