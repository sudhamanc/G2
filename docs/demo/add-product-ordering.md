# Demo: add-product-ordering — Act 4, the order-intake edge

**Act 4 of the order-walking-skeleton roadmap**
(`docs/roadmap/order-walking-skeleton.md`). The CPQ simulator submits a
three-site "OTT Security + DIA" enterprise order (TMF622) and Galaxy accepts
it idempotently — `201` with state `acknowledged`, and a
`ProductOrderCreateEvent` lands on a registered hub listener. Switching to
`duplicate-submission` shows the original result returned with no second
order; `invalid-payload` shows a TMF-shaped 400 naming the offending item;
then the `cancellation` scenario walks the order through `pendingCancellation`
to `cancelled` with cancellation events on the hub — proving the intake edge
is idempotent, catalog-validated and cancellable before any fulfillment
exists.

The act is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3i):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub` (**redeployed** with
  the m-0044/m-0045/m-0046 fixes and the `product_ordering_outbox` sweeper
  registry entry — the listener legs depend on that redeploy, Migration Plan
  step 0), `Galaxy-dev-ProductCatalog`, `Galaxy-dev-CpqSimulator` and
  `Galaxy-dev-ProductOrdering`. `infra/cdk-outputs.dev.json` then carries
  `ApiEndpoint` (ProductCatalog, CpqSimulator, ProductOrdering),
  `EventHubApiUrl` (EventHub) and `UserPoolId` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
  — needed for the queue-polling leg and the template re-point.
- One access token: `ADMIN_TOKEN` — the `galaxy-admin` user (the
  `adminFullAccess` blanket permit covers `manageProductOrder` for the status
  reports and order reads below). The CPQ simulator authenticates its own
  target calls with its dedicated M2M client — no operator token involved.
- **Seed an active catalog version** (the validation source for the order —
  a unique family name per run keeps the demo re-runnable, since the seeded
  template cites version `"1"`):

  ```bash
  CATALOG_URL=<ProductCatalog ApiEndpoint output>
  CATALOG_BASE="$CATALOG_URL/tmf-api/productCatalogManagement/v5"
  FAMILY="OTT Security + DIA Bundle (act4-$(date +%s))"
  curl -s -X POST "$CATALOG_BASE/productSpecification" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: act4-seed-$(uuidgen)" \
    -d "{
      \"name\": \"OTT Security + DIA Bundle\",
      \"familyName\": \"$FAMILY\",
      \"description\": \"Act-4 demo seed — the order-intake validation source.\",
      \"characteristics\": [
        {\"name\": \"bandwidthMbps\", \"valueType\": \"integer\", \"required\": true,
         \"cardinality\": {\"min\": 1, \"max\": 1},
         \"constraints\": {\"minValue\": 10, \"maxValue\": 1000}},
        {\"name\": \"ottSecurity\", \"valueType\": \"boolean\", \"required\": true,
         \"cardinality\": {\"min\": 1, \"max\": 1}}
      ]
    }"
  # → 201, lifecycleStatus "draft", version 1. SPEC_ID=<id from the response>
  curl -s -X PATCH "$CATALOG_BASE/productSpecification/$SPEC_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/merge-patch+json" \
    -d '{"lifecycleStatus": "test"}'     # → 200
  curl -s -X PATCH "$CATALOG_BASE/productSpecification/$SPEC_ID" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/merge-patch+json" \
    -d '{"lifecycleStatus": "active"}'   # → 200 — now order-referenceable
  VERSION_ID=$SPEC_ID
  ```

  **Expected:** the version is `active` with both characteristics (the seeded
  order template cites `bandwidthMbps: 1000` and `ottSecurity: true` — inside
  the bounds, both required characteristics present).
- **Point the simulator's happy template at the seeded version.** The
  simulator's control API is read-only for templates (board m-0281), so the
  re-point is a direct update of the template row in the simulator's state
  table — data, not code:

  ```bash
  aws dynamodb update-item --table-name cpq-simulator-state \
    --key '{"pk": {"S": "TEMPLATE#tpl-ott-dia-3site"}, "sk": {"S": "TEMPLATE"}}' \
    --update-expression 'SET productOrder.productOrderItem[0].product.productSpecification.id = :vid' \
    --expression-attribute-values "{\":vid\": {\"S\": \"$VERSION_ID\"}}" \
    --profile aws-toolkit --region us-east-2
  ```

  **Expected:** `Attributes` unchanged, no error. (The template's
  `productSpecification.version` stays `"1"` — the freshly seeded family's
  first version is `1`, so the version-string check passes.)
- **Register a hub listener** for the component's events (TMF688 `POST /hub`;
  register with `component=` — the `eventType=` query can silently miss events
  on the free plan, board m-0082; the hub provisions queue
  `galaxy-eventhub-ordering-demo` + DLQ + bus rule):

  ```bash
  HUB_URL=<EventHubApiUrl output>
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:ordering-demo",
         "query": "component=product-ordering"}'
  ```

  **Expected:** `201` with the subscription resource.
- **Point the simulator at the real endpoint** (the fail-safe default is
  `targetUrl: null`; this is the change-3 repoint seam — configuration only,
  no simulator change):

  ```bash
  SIM_URL=<CpqSimulator ApiEndpoint output>
  PO_URL=<ProductOrdering ApiEndpoint output>
  SIM_BASE="$SIM_URL/_sim/cpq"
  curl -s -X PUT "$SIM_BASE/config" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d "{\"targetUrl\": \"$PO_URL\"}"
  ```

  **Expected:** `200` with the updated configuration (`targetUrl` set,
  scenario `happy`, sync channel).

Shell shorthand for the steps below:

```bash
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-ordering-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
```

> **Blocked-on-fix note (board m-0280):** the simulator-driven legs (steps 2,
> 3, 4a, 5b) require the CPQ simulator's body shape to conform to
> product-ordering's closed create/cancel payloads — until that fix lands,
> those submissions are rejected 400 naming `creationDate` (the simulator
> stamps a server-assigned field the contract explicitly rejects). The
> direct-curl legs (1, 4b, 5a, 5c) run against the delivered API regardless.

## Steps and expected results

### 1. No token → 401 (0:20)

```bash
curl -si "$PO_BASE/productOrder" | head -1          # no token
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body (non-empty
`code`/`reason`) — there are no anonymous endpoints; authentication is
required-by-default on every route.

### 2. Happy — the three-site order is accepted, 201 `acknowledged` (1:15)

```bash
curl -si -X POST "$SIM_BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act4-happy-$(uuidgen)" \
  -d '{"channel": "sync"}'
```

**Expected:** `201` with the submission record: `status: "completed"`,
`responseStatus: 201`, `orderId: <ORDER_ID>` (the new order's UUID),
`attempts: 1`, and the full built `ProductOrder` in `request` — **three
`place` entries** (Site A/B/C), the item citing the seeded active version,
and the deterministic identity `externalId: cpq-tpl-ott-dia-3site-<n>`. Read
the order back:

```bash
ORDER_ID=<orderId from the record>
curl -s "$PO_BASE/productOrder/$ORDER_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | head -12
```

**Expected:** `state: "acknowledged"`, `@type: "ProductOrder"`, the three
places, the item with the seeded version reference, and a server-assigned
`creationDate` (the accepted payload never carries a caller-supplied one —
`creationDate` on a create is a 400 naming the key). Acceptance is the
initial state: `acknowledged`. Record the collection baseline for step 3:

```bash
curl -si "$PO_BASE/productOrder?limit=1" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | grep -i x-total-count
```

Then the event on the listener:

```bash
aws sqs receive-message --queue-url "$QUEUE_URL" \
  --max-number-of-messages 10 --wait-time-seconds 20 \
  --profile aws-toolkit --region us-east-2 \
  --query 'Messages[].Body' --output text
```

**Expected:** exactly one envelope whose `detail` (the SQS body is the
EventBridge event JSON; `detail` is the CloudEvents envelope) shows:
`type = galaxy.product-ordering.ProductOrderCreateEvent`,
`source = urn:galaxy:product-ordering`, `subject` = the order id, **both
`orderid` and `correlationid` extensions** (order-scoped events, hub ruling
m-0025), and `data.event.productOrder` = the **full accepted resource** (so
change 5 can decompose without a read-back hop). Talking point: the outbox
row was written in the **same DSQL transaction** as the order insert, then
published through the hub boundary with the component's dedicated M2M client
(ADR-0003/0004) — a hub outage delays an event, never loses it (the sweeper
republishes; consumers dedupe on `eventId`).

### 3. Duplicate — the original result, no second order (0:45)

```bash
curl -s -X PUT "$SIM_BASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "duplicate-submission"}'

curl -si -X POST "$SIM_BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act4-dup-$(uuidgen)" \
  -d '{"channel": "sync"}'
```

**Expected:** the scenario switch is `200` (live, no redeployment). The
submission returns `201` with a record carrying the **same** `externalId` and
target-facing `idempotencyKey` as step 2 (`repeat-last` identity policy) and
`orderId: <ORDER_ID>` — the **original result replayed**. The collection
baseline is **unchanged** (step 2's `X-Total-Count`), and polling the listener
queue returns **nothing new** — no second order, no second event. Talking
point: two dedupe layers converge on exactly one order — the
principal-scoped `Idempotency-Key` gateway (same caller, same key) **and** the
DSQL `UNIQUE(external_id)` natural-key guard (cross-entry, cross-principal:
the same order submitted over the async SQS channel resolves to the original
too — proven by the integration suite, task 8.4).

### 4a. Invalid payload — a TMF 400 naming the offending item (0:45)

```bash
curl -s -X PUT "$SIM_BASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "invalid-payload"}'

curl -si -X POST "$SIM_BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act4-invalid-$(uuidgen)" \
  -d '{"channel": "sync"}'
```

**Expected:** `201` with the record — but `status: "rejected"`,
`responseStatus: 400`, `attempts: 1` and the target's TMF `Error` body in
`responseBody`: `message` names `productOrderItem[1]` (the delivered invalid
variant omits `product` on item 2 — the closed-payload validation rejects it
naming the item; **no retry** — a 4xx is non-retryable). The collection
baseline is unchanged — nothing stored, all-or-nothing.

### 4b. (Optional) The draft-version citation — 400 naming the item (0:30)

The proposal's framing of the rejection leg: an order citing a
**draft-state** catalog version is refused. Create a draft spec (do **not**
activate it) and cite it directly:

```bash
curl -s -X POST "$CATALOG_BASE/productSpecification" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act4-draft-$(uuidgen)" \
  -d '{"name": "Draft-only spec", "familyName": "act4-draft-'"$(date +%s)"'",
       "characteristics": []}'
# → 201, draft. DRAFT_ID=<id>

curl -si -X POST "$PO_BASE/productOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act4-draft-order-$(uuidgen)" \
  -d '{"productOrderItem": [{"id": "1", "action": "add",
       "product": {"productSpecification": {"id": "'"$DRAFT_ID"'", "version": "1"}}}]}'
```

**Expected:** `400` with a TMF `Error` body naming the item and the reason —
the cited version is not `active`; **no order stored** (validation runs before
any write). Talking point: catalog validation is the contract between the
catalog (change 1) and intake (this change) — new products need catalog data,
not code.

### 5. Cancellation — `pendingCancellation` → `cancelled`, with events (1:45)

**5a. Advance the order first** — the fulfillment status report is the seam
change 6's plan coordinator will call (today the operator plays the role of
the downstream fulfillment system):

```bash
curl -s -X POST "$PO_BASE/productOrder/$ORDER_ID/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act4-report-$(uuidgen)" \
  -H "X-Correlation-Id: act4-corr-inprogress" \
  -d '{"signal": "firstActivity"}'
```

**Expected:** `200`, the order is now `inProgress`. The listener queue
receives a `ProductOrderStateChangeEvent` (`state: "inProgress"`,
`correlationid = act4-corr-inprogress` — one trace follows the event). A
redelivered report (same `Idempotency-Key`) would return the original result —
no second state change, no second event.

**5b. Cancel the in-flight order** (the simulator's `cancellation` scenario
posts the TMF622 `CancelProductOrder` for the related order):

```bash
curl -s -X PUT "$SIM_BASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "cancellation"}'

curl -si -X POST "$SIM_BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act4-cancel-$(uuidgen)" \
  -d "{\"channel\": \"sync\", \"relatedOrderId\": \"$ORDER_ID\"}"
```

**Expected:** the record shows `responseStatus: 201` — the cancellation was
accepted. The order is now **`pendingCancellation`** (confirm with
`GET $PO_BASE/productOrder/$ORDER_ID`): fulfillment work must stop before the
order is cancelled, so it waits for confirmation. The listener queue receives
three envelopes in the acceptance transaction:
`CancelProductOrderCreateEvent`, `CancelProductOrderStateChangeEvent` and
`ProductOrderStateChangeEvent` (`pendingCancellation`) — all order-scoped,
`subject` = the order id. (`CANCEL_ID` = the cancellation resource id from
the record's `responseBody`.)

**5c. Confirm — all fulfillment work has stopped:**

```bash
curl -s -X POST "$PO_BASE/productOrder/$ORDER_ID/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: act4-confirm-$(uuidgen)" \
  -H "X-Correlation-Id: act4-corr-cancelled" \
  -d '{"signal": "cancellationConfirmed"}'
```

**Expected:** `200`, the order is now `cancelled` — and the cancellation
resource is `done` with an `effectiveCancellationDate`:

```bash
curl -s "$PO_BASE/cancelProductOrder/$CANCEL_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool | head -14
```

The listener queue receives the closing events: `ProductOrderStateChangeEvent`
(`cancelled`, `correlationid = act4-corr-cancelled`) +
`CancelProductOrderStateChangeEvent` (`done`). Guard-rail extras if time
allows: cancelling a **final-state** order is a `409` (state unchanged, no
event), and a status report carrying `pastPONR: true` during a cancellation is
**attached to the cancellation record** (`pastPonrReport`, retrievable above)
— reported for follow-on handling, never a silent `cancelled`; the PONR
decision belongs to orchestration (change 6).

## Talking points

- **TMF standards:** TMF622 v5 `productOrder` + `cancelProductOrder` under
  TMF630 conventions — `id`/`href`/`@type`, paging with totals headers,
  `fields=`, `application/merge-patch+json` on a closed patchable allowlist,
  TMF `Error` bodies on every rejection (401/403/404/409/503), required
  `Idempotency-Key` on the commands; one contract
  (`contracts/openapi/product-ordering.yaml`), Schemathesis-verified, kept
  strictly conformant (Galaxy extensions marked) so it doubles as the future
  `order-intake` agent's MCP tool surface.
- **Dual entry, one idempotent handler:** the same order goes over sync REST
  or the async SQS channel — both run one accept module; `Idempotency-Key`
  (caller retry) and the `externalId` natural key (cross-entry,
  cross-principal) converge on exactly one order. A failed command does not
  consume its key: a 503-then-retry produces exactly one order.
- **Catalog-driven validation:** every item is validated against the active
  catalog version's typed constraints **before any write** — all-or-nothing,
  400 naming the item; a catalog outage fails intake 503 with nothing stored
  (the sender retries with the same key). New products need catalog data, not
  code.
- **The 12-month rule is structural:** no TTL, no aging job, no expiry column
  anywhere — an order open for years stays valid by construction (the 1-year
  rollover guard is a plan-item concern, change 6).
- **Sync + async on the same edge:** commands are sync REST; the events they
  produce are async, delivered through the transactional outbox → hub
  boundary → per-listener queue, with sweeper recovery and consumer dedupe
  (at-least-once, exactly-once effect).
- **PONR: reported, never decided.** Work past the point of no return is
  attached to the cancellation record for follow-on handling; the decision
  belongs to orchestration (change 6), which will also drive progression
  through the same status-report endpoint.
- **Fail-closed security:** no anonymous endpoints (401), one Cedar decision
  per command (`manageProductOrder`; deny → 403 + audit, VP outage → 503),
  reads auth-only, and the publisher is a dedicated M2M client bound to
  `sourceComponent == "product-ordering"` (ADR-0003) — it can never forge
  another component's events.
- **Configuration, not code:** the simulator's target endpoint is
  configuration — the same payloads the test stub accepted in change 3 are
  accepted by the real component today, with no simulator change.

## Cleanup (after the demo)

None required — the demo is re-runnable: each run seeds a fresh catalog family
and submits with a new counter-derived identity, so a second run simply
creates the next orders. Optional: unregister the listener
(`DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id>` with an operator
token — the hub deletes its own queue) and reset the simulator history
(`POST $SIM_BASE/reset` with an admin token). Full environment teardown,
including the dedicated M2M client and its secret (the provisioner delete is
a no-op by design): `docs/runbooks/deploy-dev.md` §5 (product-ordering
teardown).

---

*Status note: the steps above match the delivered contracts
(`contracts/openapi/product-ordering.yaml`,
`contracts/asyncapi/product-ordering.yaml`) and the change design; the service
code was built in parallel with these docs and the contract/security/integration
suites land with the test stage (tasks 8.1–8.5). **The dry-run against dev
happens in the deploy stage** (task 10.2, which also records the demo
transcript in `factory/deploy-report.md`). Two dependencies gate the
simulator-driven legs: board **m-0280** (the CPQ simulator's body shape must
conform to the closed create/cancel payloads — until then steps 2, 3, 4a and
5b are blocked-on-fix, never silently skipped) and the `Galaxy-dev-EventHub`
redeploy with the m-0044/m-0045/m-0046 fixes (Migration Plan step 0 — the
listener legs). The template re-point uses a direct DynamoDB update because
the simulator's control API is read-only for templates (board **m-0281**).*