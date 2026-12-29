# Demo: allow-retired-versions-for-lifecycle-orders — lifecycle orders against a retired catalog version

**~5 minutes.** Products get retired while the installed base keeps running
them — and enterprise managed-service orders stay open for months (and can
exceed 12 months), amended or disconnected long after a catalog version is
retired. The viewer **retires the lifecycle-demo product-spec version**
(delivered TMF620 transition), then submits from the CPQ simulator:

1. a **disconnect** order — item `action: delete` — citing that retired
   version: **accepted**, reaches `acknowledged`, publishes
   `ProductOrderCreateEvent`, trackable like any order;
2. a **change** order — `action: modify` — citing the same version:
   **accepted**;
3. a **new-sales** order — `action: add` — citing the same retired version:
   **rejected** with a TMF 400 naming the item, the version, its `retired`
   state and the reason;
4. the same pair as a **revision** of the in-flight disconnect order:
   modify-onto-retired **accepted** (the original untouched apart from the
   revision relationship), add-onto-retired **rejected** (the original
   untouched).

Everything runs against the deployed dev environment; every step is one
command with its expected result.

## Setup (before the demo)

**After deploy** (task 5.1). Stacks deployed in the design's order
(`docs/runbooks/deploy-dev.md`):

1. `Galaxy-dev-ProductCatalog` — its ContentSeed custom resource re-seeds the
   lifecycle-demo spec idempotently;
2. `Galaxy-dev-CpqSimulator` — its seed custom resource re-seeds the five
   `retired-*` templates and the twelve scenario scripts;
3. `Galaxy-dev-ProductOrdering` — the action-aware version-state rule.

No infrastructure change anywhere — the seeds ride the existing carriers, so
there is nothing new to provision.

- Endpoints + admin token (full snippet:
  [`docs/runbooks/intake-routing-and-agreement.md`](../runbooks/intake-routing-and-agreement.md) §0;
  outputs from `infra/cdk-outputs.dev.json`):

  ```bash
  PO_URL=<Galaxy-dev-ProductOrdering ApiEndpoint output>
  CAT_URL=<Galaxy-dev-ProductCatalog ApiEndpoint output>
  SIM_URL=<Galaxy-dev-CpqSimulator ApiEndpoint output>
  PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
  CAT_BASE="$CAT_URL/tmf-api/productCatalogManagement/v5"
  SIM_BASE="$SIM_URL/_sim/cpq"
  ADMIN_TOKEN=<galaxy-admin access token>

  # The lifecycle-demo spec (seeded by Galaxy-dev-ProductCatalog's ContentSeed;
  # deterministic UUIDv5 id, keep-in-sync with cpq_simulator.seed):
  SPEC_ID=ee2ff0aa-fe4d-5c52-a316-25bac14436df
  # "Enterprise DIA circuit (legacy)", family "Lifecycle Demo DIA",
  # one required characteristic bandwidthMbps (integer, 10–1000),
  # seeded ACTIVE at version 1 — the demo retires it in step 1.
  ```

- **Point the simulator's target at product-ordering** (if not already — the
  fail-safe default is null; configuration only):

  ```bash
  curl -s -X PUT "$SIM_BASE/config" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d "{\"targetUrl\": \"$PO_URL\"}"
  # → 200 (targetUrl set)
  ```

- Shell shorthand for the steps below — select the scenario, trigger one
  submission, print the record:

  ```bash
  run() { # run <scenario> [relatedOrderId]
    curl -s -X PUT "$SIM_BASE/scenario" \
      -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
      -d "{\"scenario\": \"$1\"}" > /dev/null
    local body="{\"channel\": \"sync\"}"
    [ -n "$2" ] && body="{\"channel\": \"sync\", \"relatedOrderId\": \"$2\"}"
    curl -s -X POST "$SIM_BASE/submissions" \
      -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
      -H "Idempotency-Key: demo-$(uuidgen)" -d "$body"
  }
  ```

## Steps and expected results

### 1. Retire the lifecycle-demo spec v1 (0:45)

The intended UI is **Galaxy Studio** — the delivered TMF620 lifecycle
transition, no screen change. Until the Studio app ships, the same transition
runs through the catalog API:

```bash
curl -s "$CAT_BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '{name, lifecycleStatus}'
# → "Enterprise DIA circuit (legacy)", "active"   (first run)

curl -s -X PATCH "$CAT_BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus": "retired"}' | jq '{lifecycleStatus}'
# → 200 "retired"   (first run)

curl -s "$CAT_BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{lifecycleStatus, characteristics: [.characteristics[] | {name, constraints}]}'
# → "retired"; content unchanged; bandwidthMbps still exposes minValue 10 / maxValue 1000
```

**Expected:** the version flips `active → retired` through the delivered
TMF620 transition (one `ProductSpecificationStateChangeEvent` is published —
the existing event, no new consumer), and the retired version **remains
readable** with its full content and `lifecycleStatus` exposed — the signal
order intake uses to decide lifecycle-vs-new-sale (spec scenario PC-1).

**Retirement is terminal:** a re-run of the demo (or a smoke) finds the spec
already `retired` — the PATCH answers **409 `StateConflict`** and is skipped;
every later leg still works.

**Sequencing matters:** the lifecycle legs (steps 2, 3, 5) are safe in either
state (`modify`/`delete` are accepted for `active` too), but the new-sales leg
(step 4) only demonstrates the rejection **after** retirement — run the steps
in this order.

### 2. Disconnect order citing the retired version — accepted (1:00)

```bash
REC=$(run retired-disconnect)
echo "$REC" | jq '{status, responseStatus, orderId}'
# → status: "completed", responseStatus: 201, orderId: <id>

ORDER_ID=$(echo "$REC" | jq -r '.orderId')
curl -s "$PO_BASE/productOrder/$ORDER_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{state, item: .productOrderItem[0] | {action, spec: .product.productSpecification.id}}'
# → state: "acknowledged"; action: "delete"; spec: "ee2ff0aa-fe4d-5c52-a316-25bac14436df"
```

**Expected:** the disconnect (`delete`) item citing the **retired** version is
**accepted** — `201`, the order starts `acknowledged`, the retired reference is
retrievable from the order, and **exactly one `ProductOrderCreateEvent`** is
published for it (the outbox row, marked published — the same existing event
as any accepted order; no new event type). A `product_spec_usage` row is
written for the retired reference exactly as for an active one.

### 3. Change order citing the retired version — accepted (0:45)

```bash
run retired-change | jq '{status, responseStatus, orderId}'
# → status: "completed", responseStatus: 201, orderId: <id>
```

**Expected:** the change (`modify`) item citing the same retired version is
also **accepted** — `201` `acknowledged`, the retired reference retrievable
from the accepted order.

### 4. New-sales order citing the retired version — rejected (1:00)

```bash
run retired-new-sales | jq '{status, responseStatus, attempts, reason: .responseBody.reason, message: .responseBody.message}'
```

**Expected:** the submission is recorded `status: "rejected"`,
`responseStatus: 400`, `attempts: 1` (a 4xx is never retried),
`reason: "InvalidInput"`, with a message **naming the item, the version, its
state and the reason**:

> productOrderItem[0] references product specification version
> 'ee2ff0aa-fe4d-5c52-a316-25bac14436df' which is in state 'retired'; retired
> versions are not available for new sales (item action 'add')

**No order is stored** — validation precedes the acceptance transaction, so
there is no order row, no usage row, no outbox row and no event. (A `noChange`
item citing the retired version is rejected the same way; `draft`/`test`
versions remain rejected for **every** action.)

### 5. Revision modify-onto-retired — accepted, original untouched (1:00)

```bash
REC=$(run retired-revision "$ORDER_ID")
echo "$REC" | jq '{status, responseStatus, orderId}'
# → status: "completed", responseStatus: 201, orderId: <revision id>

REV_ID=$(echo "$REC" | jq -r '.orderId')
curl -s "$PO_BASE/productOrder/$REV_ID" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '.orderRelationship'
# → [{id: <disconnect order id>, relationshipType: "supplements", ...}]
curl -s "$PO_BASE/productOrder/$ORDER_ID" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | jq '{state, orderRelationship}'
# → state + items unchanged; the reverse link supplementedBy → <revision id> appears
```

**Expected:** the revision whose `modify` item cites the retired version is
**accepted** (`201`), references the original order (`supplements` from the
revision, `supplementedBy` synthesized on the original), and the original is
**unchanged apart from the revision relationship** — its state and items are
identical before and after.

### 6. Revision add-onto-retired — rejected, original untouched (0:45)

```bash
run retired-revision-rejected "$ORDER_ID" \
  | jq '{status, responseStatus, attempts, message: .responseBody.message}'
```

**Expected:** the revision whose new item (`add`) cites the retired version is
**rejected** — `status: "rejected"`, `responseStatus: 400`, the message naming
the offending item and the version's `retired` state — and the **original order
is untouched** (rejection precedes any write; structural, not a special case).

### Optional — the async leg (0:30, after deploy)

The same rejected new-sales payload over the **async (SQS) channel** is
classified **permanent** by the consumer (400 ∈ permanent statuses): logged
`outcome=rejected-permanent`, acked, **never redelivered, DLQ untouched, no
order created**; a re-send of the identical submission (same `externalId` /
`Idempotency-Key`) returns the same rejection deterministically. Proven
end-to-end by `tests/integration/test_retired_versions_dev.py` (PO-12); the
five-minute demo keeps the sync legs.

## Talking points

- **TMF standards, honestly extended:** the rule keys on the TMF622 item
  `action` (`add | modify | delete | noChange`) — a closed, required field the
  create contract already carries; retirement is the delivered TMF620
  transition; the rejection is the delivered TMF `Error` shape (`400
  InvalidInput`, state + reason in the message) — **no new error code, no new
  event type, no new resource**.
- **Installed-base reality:** enterprise orders stay open for months — and can
  exceed 12 months — while products are retired as they evolve. Change and
  disconnect against the installed base must keep working: the retired
  version's definition is immutable, complete and still readable.
- **One rule, one place:** the action-aware check is a single domain predicate
  (`domain.validate_item_version`) inside the intake accept path — sync REST,
  the async SQS consumer and revision creates all run the same handler and
  inherit the rule with **zero additional code**. All-or-nothing acceptance is
  preserved: one offending item rejects the whole order and nothing is stored.
- **Catalog-driven:** the rule reads `lifecycleStatus` from the catalog at
  validation time — nothing is denormalized into product-ordering. Retired
  versions stay readable and their stored constraints are still enforced
  (`bandwidthMbps` 5000 > 1000 would still be rejected on a retired
  reference).
- **The decision table is the whole rule:** `active` passes any action;
  `retired` passes **iff** the action is `modify`/`delete`; `add`/`noChange`
  on `retired` is rejected with the reason; `draft`/`test` remain rejected for
  **every** action (byte-identical message).
- **No new surface, no new cost:** no new events, screens, MCP tools, agents
  or infrastructure — accepted lifecycle orders publish exactly the existing
  events; idle cost is unchanged.

## Links

- Change: `openspec/changes/archive/2026-12-23-allow-retired-versions-for-lifecycle-orders/`
  (proposal › Demo story; design › Migration Plan + Detailed design §6.4 —
  the demo/smoke runbook sequence this script follows)
- Automated end-to-end proof (same sequence, against dev):
  `tests/integration/test_retired_versions_dev.py`
- Component READMEs:
  [`services/product-ordering/README.md`](../../services/product-ordering/README.md)
  (the action-aware version-state rule),
  [`services/product-catalog/README.md`](../../services/product-catalog/README.md)
  (the lifecycle-demo seed spec),
  [`simulators/cpq/README.md`](../../simulators/cpq/README.md) (the five
  `retired-*` templates and twelve scenarios)
- Deploy/teardown runbook: [`docs/runbooks/deploy-dev.md`](../runbooks/deploy-dev.md)