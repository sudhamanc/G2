# Demo: add-service-ordering — Act 5, the decomposition edge

**Act 5 of the order-walking-skeleton roadmap**
(`docs/roadmap/order-walking-skeleton.md`). The CPQ simulator's three-site
"OTT Security + DIA" order — accepted by product-ordering in Act 4 — is
decomposed by the service catalog's rules into **one `ServiceOrder` whose
items cover all three sites**: a per-site CFS item for each site and a
per-item RFS item, each traceable to its source product order item and rule
version, with `ServiceOrderCreateEvent` landing on a registered hub listener.
Re-triggering returns the original set with nothing duplicated; an order
citing a spec with no active rule fails the **whole order** visibly (TMF-shaped
error naming the item, no partial service orders, `DecompositionFailedEvent`
on the hub); then the order walks its lifecycle — status reports, a hold
freeze, a PONR-blocked cancellation and an immediate cancellation — proving
the decomposition edge is rule-driven, per-site, idempotent and honest about
failures before any fulfillment exists.

The act is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3j):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub` (**redeployed** with
  the `service_ordering_outbox` sweeper registry entry — the listener legs
  depend on that redeploy, the m-0082 caveat), `Galaxy-dev-ProductCatalog`,
  `Galaxy-dev-ServiceCatalog`, `Galaxy-dev-ProductOrdering` and
  `Galaxy-dev-ServiceOrdering`. `infra/cdk-outputs.dev.json` then carries
  `ApiEndpoint` (ProductCatalog, ServiceCatalog, ProductOrdering,
  ServiceOrdering), `EventHubApiUrl` (EventHub) and `UserPoolId` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
  — needed for the queue-polling leg and the template re-point.
- One access token: `ADMIN_TOKEN` — the `galaxy-admin` user (the
  `adminFullAccess` blanket permit covers `manageServiceOrder` for the
  commands below). The component's own M2M client drives the outbound reads —
  no operator token involved there.
- **Seed the catalog** (the decomposition source — a unique family name per
  run keeps the demo re-runnable; the same seeding the real-AWS integration
  suite uses, `tests/integration/test_service_ordering_dev.py`):

  ```bash
  CATALOG_URL=<ProductCatalog ApiEndpoint output>
  CATALOG_BASE="$CATALOG_URL/tmf-api/productCatalogManagement/v5"
  FAMILY="OTT Security + DIA Bundle (act5-$(date +%s))"
  curl -s -X POST "$CATALOG_BASE/productSpecification" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: act5-seed-$(uuidgen)" \
    -d "{
      \"name\": \"OTT Security + DIA Bundle\",
      \"familyName\": \"$FAMILY\",
      \"characteristics\": [
        {\"name\": \"bandwidthMbps\", \"valueType\": \"integer\", \"required\": true,
         \"cardinality\": {\"min\": 1, \"max\": 1},
         \"constraints\": {\"minValue\": 10, \"maxValue\": 1000}},
        {\"name\": \"ottSecurity\", \"valueType\": \"boolean\", \"required\": true,
         \"cardinality\": {\"min\": 1, \"max\": 1}}
      ]
    }"
  # → 201, draft, version 1. SPEC_ID=<id from the response>
  curl -s -X PATCH "$CATALOG_BASE/productSpecification/$SPEC_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/merge-patch+json" \
    -d '{"lifecycleStatus": "test"}'     # → 200
  curl -s -X PATCH "$CATALOG_BASE/productSpecification/$SPEC_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/merge-patch+json" \
    -d '{"lifecycleStatus": "active"}'   # → 200 — now rule-linkable
  PSV_ID=$SPEC_ID
  ```

- **Seed the service specifications** (CFS + RFS, each made **fulfillable** by
  a published fulfillment pattern attached — `fulfillable` is derived solely
  from the pattern reference). For each of the two specs below, run the same
  four-step sequence (create → `test` → dry-run → `published` → attach),
  exactly as the Act-2 demo's steps 5–8 and the integration suite's
  `_seed_service_spec` do:

  ```bash
  SC_URL=<ServiceCatalog ApiEndpoint output>
  SC_BASE="$SC_URL/tmf-api/serviceCatalogManagement/v5"

  # CFS — "Managed Security Site" (per-site target)
  curl -s -X POST "$SC_BASE/serviceSpecification" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: act5-cfs-$(uuidgen)" \
    -d '{"name": "Managed Security Site", "serviceRole": "CFS",
         "characteristics": [{"name": "bandwidthMbps", "valueType": "integer"}]}'
  # → 201, draft. CFS_ID=<id>
  # PATCH lifecycleStatus test → 200; POST /fulfillmentPattern (create,
  # serviceSpecification: {id: CFS_ID}, the proven 4-step IT pattern:
  # design → fan-out secure-site → notify); PATCH test → 200;
  # POST /fulfillmentPattern/<PATTERN_ID>/dryRun (sample: bandwidthMbps 500,
  # sites A/B/C) → 200; PATCH published → 200;
  # PUT /serviceSpecification/<CFS_ID>/fulfillmentPatternRef {"id": PATTERN_ID}
  # → 200 with "fulfillable": true

  # RFS — "Edge Activation" (per-item target): the same sequence,
  # serviceRole "RFS", its own pattern. → RFS_ID, fulfillable: true
  ```

- **Create and activate the decomposition rule** (the single `active` rule
  version of the seeded product spec version — the same shape the Act-2 demo
  and the integration suite use):

  ```bash
  curl -s -X POST "$SC_BASE/decompositionRule" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: act5-rule-$(uuidgen)" \
    -d "{
      \"productSpecificationVersionId\": \"$PSV_ID\",
      \"condition\": [{\"characteristic\": \"bandwidthMbps\", \"op\": \"between\",
                       \"value\": {\"min\": 100, \"max\": 1000}}],
      \"targets\": [
        {\"serviceSpecificationId\": \"$CFS_ID\", \"serviceRole\": \"CFS\",
         \"multiplicity\": \"perSite\",
         \"characteristicMappings\": [{\"from\": \"bandwidthMbps\", \"to\": \"bandwidthMbps\"}]},
        {\"serviceSpecificationId\": \"$RFS_ID\", \"serviceRole\": \"RFS\",
         \"multiplicity\": \"perItem\"}
      ]
    }"
  # → 201, draft, versionNumber 1. RULE_ID=<id>
  curl -s -X PATCH "$SC_BASE/decompositionRule/$RULE_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/merge-patch+json" \
    -d '{"lifecycleStatus": "active"}'   # → 200 — the rule source is live
  ```

- **Point the simulator's happy template at the seeded version** (templates
  are data — a direct update of the simulator's state table, board m-0281;
  the template's `productSpecification.version` stays `"1"`):

  ```bash
  aws dynamodb update-item --table-name cpq-simulator-state \
    --key '{"pk": {"S": "TEMPLATE#tpl-ott-dia-3site"}, "sk": {"S": "TEMPLATE"}}' \
    --update-expression 'SET productOrder.productOrderItem[0].product.productSpecification.id = :vid' \
    --expression-attribute-values "{\":vid\": {\"S\": \"$PSV_ID\"}}" \
    --profile aws-toolkit --region us-east-2
  ```

- **Point the simulator at the real product-ordering endpoint** (the Act-4
  repoint seam — configuration only):

  ```bash
  SIM_URL=<CpqSimulator ApiEndpoint output>
  PO_URL=<ProductOrdering ApiEndpoint output>
  SO_URL=<ServiceOrdering ApiEndpoint output>
  SIM_BASE="$SIM_URL/_sim/cpq"
  curl -s -X PUT "$SIM_BASE/config" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d "{\"targetUrl\": \"$PO_URL\"}"   # → 200, scenario happy, sync channel
  ```

- **Register a hub listener** for this component's events (TMF688 `POST /hub`;
  register with `component=` — the m-0082 caveat; the hub provisions queue
  `galaxy-eventhub-so-demo` + DLQ + bus rule):

  ```bash
  HUB_URL=<EventHubApiUrl output>
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:so-demo", "query": "component=service-ordering"}'
  # → 201 with the subscription resource
  ```

Shell shorthand for the steps below:

```bash
SO_BASE="$SO_URL/tmf-api/serviceOrderingManagement/v5"
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-so-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
```

> **Blocked-on-redeploy note (m-0082):** the event-driven legs (step 3's
> listener delivery, and the async auto-trigger that fires when an order is
> accepted) depend on the `Galaxy-dev-EventHub` redeploy with the
> `service_ordering_outbox` registry entry. Until that lands, those legs are
> **blocked-on-redeploy, never silently skipped**; every other step runs
> against the delivered API regardless.

## Steps and expected results

### 1. No token → 401 (0:15)

```bash
curl -si "$SO_BASE/serviceOrder" | head -1          # no token
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body — no anonymous
endpoints; authentication is required-by-default on every route.

### 2. Happy — the three-site order decomposes, 201 `acknowledged` (1:15)

Submit the CPQ simulator's three-site order (the Act-4 edge accepts it), then
trigger decomposition:

```bash
curl -s -X POST "$SIM_BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-happy-$(uuidgen)" \
  -d '{"channel": "sync"}'
# → 201, status "completed", responseStatus 201. ORDER_ID=<orderId>

curl -si -X POST "$SO_BASE/decomposition" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-decompose-$(uuidgen)" \
  -H "X-Correlation-Id: act5-corr-decompose" \
  -d "{\"productOrderId\": \"$ORDER_ID\"}" | head -8
```

**Expected:** `201` + `Location` with the new `ServiceOrder`: `state:
"acknowledged"`, a `relatedEntity` link to the product order, and **four
`serviceOrderItem` entries** — three per-site CFS items (one per site,
`site-a/b/c`, no site's work merged into another's) and one per-item RFS item.
Read it back and inspect the traceability:

```bash
SO_ID=<serviceOrder id from the response>
curl -s "$SO_BASE/serviceOrder/$SO_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | less
```

**Expected:** every item records `productOrderItemId: "1"` (the source product
order item), `decompositionRuleVersionId` + `decompositionRuleVersionNumber`
(the rule version used), `pastPONR: false`, and the CFS items carry the
**mapped characteristic** `bandwidthMbps: 1000` (the rule's mapping
`from: bandwidthMbps → to: bandwidthMbps`). The collection is filterable and
paginated:

```bash
curl -si "$SO_BASE/serviceOrder?productOrderId=$ORDER_ID&limit=10" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | grep -i x-total-count
# → X-Total-Count: 1 — exactly one service order per product order
```

> If the async channel is already live (EventHub redeployed), the acceptance
> event may have auto-triggered decomposition before this command — the
> trigger then returns `200` with the **original result**. Either way the
> invariant is exactly one set: the dual-entry guard (step 4) is the same
> mechanism.

### 3. The event on the listener (0:30)

```bash
aws sqs receive-message --queue-url "$QUEUE_URL" \
  --max-number-of-messages 10 --wait-time-seconds 20 \
  --profile aws-toolkit --region us-east-2 \
  --query 'Messages[].Body' --output text
```

**Expected:** exactly one envelope whose `detail` (the CloudEvents envelope)
shows `type = galaxy.service-ordering.ServiceOrderCreateEvent`,
`source = urn:galaxy:service-ordering`, `subject` = the **service order id**,
both `orderid` (= the product order id) and `correlationid` extensions
(`act5-corr-decompose` — one trace follows the event), and
`data.event.serviceOrder` = the **full created resource**. Talking point: the
outbox row was written in the **same DSQL transaction** as the service order
insert, then published through the hub boundary with the component's dedicated
M2M client bound to `sourceComponent == "service-ordering"` — a hub outage
delays an event, never loses it (the sweeper republishes; consumers dedupe on
`eventId`).

### 4. Re-trigger — the original result, nothing duplicated (0:30)

```bash
curl -si -X POST "$SO_BASE/decomposition" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-decompose-retry-$(uuidgen)" \
  -d "{\"productOrderId\": \"$ORDER_ID\"}" | head -3

curl -si "$SO_BASE/serviceOrder?productOrderId=$ORDER_ID&limit=1" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | grep -i x-total-count
```

**Expected:** the **original result** (same service order id, `200`/`201` per
the original run's status) — and the collection count is **unchanged** (1).
A redelivered acceptance event behaves identically. Talking point: two guards
converge — the principal-scoped `Idempotency-Key` gateway (same caller, same
key) **and** the DSQL `decomposition_run UNIQUE(product_order_id)` guard
(cross-entry, cross-principal: a sync retry and an async event under a
different principal resolve to the same run). Concurrent triggers execute
once by construction — one INSERT wins, the loser returns the winner's result.

### 5. Missing rule — the whole order fails, visibly (1:00)

Seed a product spec with **no active rule** (create it, activate it, but do
not create a rule for it), cite it in an order, and decompose:

```bash
curl -s -X POST "$CATALOG_BASE/productSpecification" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-norule-$(uuidgen)" \
  -d '{"name": "No-rule spec", "familyName": "act5-norule-'"$(date +%s)"'",
       "characteristics": []}'
# → 201, draft. NORULE_ID=<id>; PATCH test → 200; PATCH active → 200

curl -s -X POST "$PO_BASE/productOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-norule-order-$(uuidgen)" \
  -d '{"productOrderItem": [{"id": "1", "action": "add",
       "product": {"productSpecification": {"id": "'"$NORULE_ID"'", "version": "1"}}}]}'
# → 201. NORULE_ORDER=<id>

curl -si -X POST "$SO_BASE/decomposition" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-norule-decompose-$(uuidgen)" \
  -d "{\"productOrderId\": \"$NORULE_ORDER\"}"
```

**Expected:** `400` with a TMF `Error` body naming the offending item and the
reason — "no applicable rule — product specification version '<id>' has no
active decomposition rule" (`reasonCode: NO_ACTIVE_RULE`). **No service
orders** exist for the order (all-or-nothing: every item is evaluated before
any write). The failure is durable — retrieve the report:

```bash
curl -s "$SO_BASE/decomposition/$NORULE_ORDER" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | head -14
```

**Expected:** `200` — the run record: `status: "failed"`, the failure report
naming the item + reason + the cited spec version. The listener queue holds
exactly one `DecompositionFailedEvent` (`subject` = the **product order id** —
no service order exists; a component event, no TMF641 event covers it).
Talking point: decomposition failures are **reported, not silent** — the
Studio fallout view (change 9) will surface these; a failed run is a committed
result, so re-triggering returns the original report (an explicit re-run after
activating the missing rule is a change-9 fallout-replay concern).

### 6. Status report + hold freeze (0:45)

Advance the happy service order (the operator plays the role of the downstream
fulfillment system — change 6's plan coordinator will call this same
endpoint):

```bash
curl -s -X POST "$SO_BASE/serviceOrder/$SO_ID/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-report-$(uuidgen)" \
  -H "X-Correlation-Id: act5-corr-inprogress" \
  -d '{"signal": "firstActivity"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])'
# → inProgress

curl -s -X POST "$SO_BASE/serviceOrder/$SO_ID/hold" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])'
# → held

curl -si -X POST "$SO_BASE/serviceOrder/$SO_ID/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-held-report-$(uuidgen)" \
  -d '{"signal": "workComplete"}' | head -1
```

**Expected:** `firstActivity` → `inProgress` (the listener queue receives one
`ServiceOrderStateChangeEvent`, `correlationid = act5-corr-inprogress`);
`hold` → `held`; the report while held → **`409`** — the hold freezes reports
(the state machine has no signal listing `held`), state unchanged, no event.
Release:

```bash
curl -s -X POST "$SO_BASE/serviceOrder/$SO_ID/unhold" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])'
# → inProgress
```

A redelivered report (same `Idempotency-Key`) returns the original result —
no second state change, no second event.

### 7. PONR-aware cancellation — reported, not silently cancelled (1:15)

Report a PONR fact on one item (the fact is stored on the item, orthogonal to
any signal), then cancel:

```bash
ITEM_ID=<the site-a CFS item id from step 2>
curl -s -X POST "$SO_BASE/serviceOrder/$SO_ID/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-ponr-$(uuidgen)" \
  -d '{"signal": "firstActivity",
       "items": [{"itemId": "'"$ITEM_ID"'", "pastPONR": true,
                  "reportedBy": "cosmos-simulator",
                  "details": "Installation crew dispatched; materials consumed."}]}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["state"])'
# → inProgress (the PONR fact is stored; it never moves a state by itself)

curl -si -X POST "$SO_BASE/cancelServiceOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-cancel-$(uuidgen)" \
  -d '{"serviceOrder": {"id": "'"$SO_ID"'"},
       "cancellationReason": "Customer withdrew the request"}' | grep -i x-service-order-state
# → X-ServiceOrderState: inProgress — the service order is NOT cancelled
```

**Expected:** the cancellation is **blocked by the PONR fact** — the service
order's state is unchanged (`inProgress`), no cancellation events, and the
situation is durably reported on the cancellation record:

```bash
CANCEL_ID=<cancellation id from the Location header>
curl -s "$SO_BASE/cancelServiceOrder/$CANCEL_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | grep -A6 pastPonrReport
```

**Expected:** `pastPonrReport` names the item and its details. Talking point:
work past the point of no return is **reported, never silently cancelled or
changed** — the follow-on decision (amend, complete, or reject) belongs to
orchestration (change 6). The same honesty applies to revisions: an item past
PONR is never modified by a revision; the situation is reported
(`outcome: "reported"`), and an order fully past PONR is reported as **not
amendable in place**.

### 8. Immediate cancellation — no fulfillment work (0:30)

A second order, decomposed but never started, cancels immediately:

```bash
curl -s -X POST "$PO_BASE/productOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-fast-order-$(uuidgen)" \
  -d '{"productOrderItem": [{"id": "1", "action": "add",
       "product": {"productSpecification": {"id": "'"$SPEC_ID"'", "version": "1"},
                   "productCharacteristic": [
                     {"name": "bandwidthMbps", "valueType": "integer", "value": 500},
                     {"name": "ottSecurity", "valueType": "boolean", "value": true}]}}],
       "place": [{"id": "site-a"}, {"id": "site-b"}, {"id": "site-c"}]}'
# → 201. FAST_ORDER=<id>
curl -s -X POST "$SO_BASE/decomposition" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-fast-decompose-$(uuidgen)" \
  -d "{\"productOrderId\": \"$FAST_ORDER\"}" > /dev/null   # → 201
FAST_SO=$(curl -s "$SO_BASE/serviceOrder?productOrderId=$FAST_ORDER" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')

curl -si -X POST "$SO_BASE/cancelServiceOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act5-fast-cancel-$(uuidgen)" \
  -d '{"serviceOrder": {"id": "'"$FAST_SO"'"},
       "cancellationReason": "Duplicate order"}' | grep -i x-service-order-state
```

**Expected:** `X-ServiceOrderState: cancelled` — an `acknowledged` service
order with no fulfillment work cancels **immediately** (no detour through
`pendingCancellation`). The listener queue receives **three** envelopes in the
acceptance transaction: `CancelServiceOrderCreateEvent`,
`CancelServiceOrderStateChangeEvent` (`done`) and `ServiceOrderStateChangeEvent`
(`cancelled`) — exactly one event per effect. (For an `inProgress` order the
same command moves it to `pendingCancellation` first; it reaches `cancelled`
only when downstream confirms with a `cancellationConfirmed` report.)

## Talking points

- **TMF standards:** TMF641 v5 `serviceOrder` + `cancelServiceOrder` under
  TMF630 conventions — `id`/`href`/`@type`, paging with totals headers,
  `fields=`, `application/merge-patch+json` on a closed patchable allowlist,
  TMF `Error` bodies on every rejection (401/403/404/409/503), required
  `Idempotency-Key` on the commands; one contract
  (`contracts/openapi/service-ordering.yaml`), Schemathesis-verified, kept
  strictly conformant (Galaxy extensions marked) so it doubles as the future
  service-ordering agent's MCP tool surface.
- **Catalog-driven orchestration:** the decomposition is **data** — the rule
  version's condition selects, its mappings produce the targets with mapped
  characteristics, per-site targets expand per site. New products need catalog
  data and patterns, not code; the same rule data feeds orchestration (change
  6), which executes the fulfillment patterns.
- **Dual entry, one idempotent handler:** the sync REST command and the
  hub-delivered `ProductOrderCreateEvent` run the same module; the
  `decomposition_run UNIQUE(product_order_id)` guard is cross-entry and
  cross-principal — a duplicate trigger on either entry returns the original
  result. Transient failures (catalog outage → 503) store **nothing**, so the
  trigger retries and produces exactly one set.
- **Honest failures:** a missing rule, a condition that matches nothing or a
  non-fulfillable target fails the whole order — 400 naming the item, no
  partial service orders, a durable failure report and exactly one
  `DecompositionFailedEvent`.
- **PONR: reported, never decided.** PONR facts are stored per item and block
  silent cancellation or revision; the decision belongs to orchestration
  (change 6), which will also drive progression through the same
  status-report endpoint (and must re-report after a hold release).
- **Sync + async on the same edge:** commands are sync REST; the events they
  produce are async, delivered through the transactional outbox → hub
  boundary → per-listener queue, with sweeper recovery and consumer dedupe
  (at-least-once, exactly-once effect).
- **Fail-closed security:** no anonymous endpoints (401), one Cedar decision
  per command (`manageServiceOrder`; deny → 403 + audit, VP outage → 503),
  reads auth-only, and the publisher is a dedicated M2M client bound to
  `sourceComponent == "service-ordering"` — it can never forge another
  component's events.

## Cleanup (after the demo)

None required — the demo is re-runnable: each run seeds a fresh catalog family
and order (new idempotency keys), so a second run simply creates the next
orders. Optional: unregister the listener
(`DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id>` with an operator
token — the hub deletes its own queue). Full environment teardown, including
the dedicated M2M client and its secret (the provisioner delete is a no-op by
design): `docs/runbooks/deploy-dev.md` §5 (service-ordering teardown).

---

*Status note: the steps above match the delivered contracts
(`contracts/openapi/service-ordering.yaml`,
`contracts/asyncapi/service-ordering.yaml`) and the change design; the
real-AWS integration suite (`tests/integration/test_service_ordering_dev.py`,
task 8.3) exercises the same flows against the deployed stack. **The dry-run
against dev happens in the deploy stage** (task 10.2, which also records the
demo transcript in `factory/deploy-report.md`). The event-driven legs depend
on the `Galaxy-dev-EventHub` redeploy with the `service_ordering_outbox`
registry entry (the m-0082 caveat) — until then they are marked
blocked-on-redeploy, never silently skipped. The template re-point uses a
direct DynamoDB update because the simulator's control API is read-only for
templates (board **m-0281**).*
