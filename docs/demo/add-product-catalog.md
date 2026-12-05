# Demo: add-product-catalog — Act 1, the product catalog

**Act 1 of the order-walking-skeleton roadmap**
(`docs/roadmap/order-walking-skeleton.md`). A catalog manager creates the
"OTT Security + DIA Bundle" product specification (TMF620) with a constrained
`bandwidthMbps` characteristic, walks it `draft → test → active` while a
listener registered on the event hub receives each
`ProductSpecificationStateChangeEvent`, and the guard rails prove the
invariants: a `draft → retired` jump is refused with a TMF 409 (and publishes
nothing), an edit of the active version is refused with "create a new draft
version", creating version 2 leaves version 1 byte-identical, and a duplicate
`Idempotency-Key` returns the original result instead of a duplicate. The
payoff for the next acts: an order item can now cite a specific **active**
version, and the constraints the catalog exposes are exactly what order intake
validates against in change 4.

The act is a curl walkthrough against the deployed dev environment (~5
minutes). There is no demo script for this change — every step below is one
command with its expected result.

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3e):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`, `Galaxy-dev-EventHub`
  (**redeployed** with the m-0044/m-0045/m-0046 fixes and the
  `GALAXY_OUTBOX_TABLES` registry entry — the listener leg of this act depends
  on that redeploy, Migration Plan step 0) and `Galaxy-dev-ProductCatalog`.
  `infra/cdk-outputs.dev.json` then carries `ApiEndpoint` (ProductCatalog),
  `EventHubApiUrl` (EventHub) and `UserPoolId` (Identity).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`;
  export `AWS_PROFILE=aws-toolkit` if needed) — needed for the queue-polling
  leg.
- Two access tokens:
  - `CATALOG_TOKEN` — a caller holding the `catalogManager` role. The
    delivered `galaxy-admin` user works via the `adminFullAccess` blanket
    permit; a user in the `catalogManager` group works via the dedicated
    policy.
  - `PM_TOKEN` — the `galaxy-pm` user (no `catalogManager`) for the 403 leg.
- Register a hub listener for the event (TMF688 `POST /hub` on the event-hub
  API; the hub provisions queue `galaxy-eventhub-catalog-demo` + DLQ + bus
  rule):

  ```bash
  HUB_URL=<EventHubApiUrl output>
  # Any operator token: reuse CATALOG_TOKEN when it is the admin user's
  # (adminFullAccess covers every hub operation).
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $CATALOG_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:catalog-demo",
         "query": "eventType=ProductSpecificationStateChangeEvent"}'
  ```

  **Expected:** `201` with the subscription resource. (Any operator token —
  `eventOperator` or admin.)

Shell shorthand for the steps below:

```bash
API_URL=<ApiEndpoint output>
BASE="$API_URL/tmf-api/productCatalogManagement/v5"
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-catalog-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
```

## Steps and expected results

### 1. No token → 401; wrong role → 403 (0:30)

```bash
curl -si "$BASE/productSpecification" | head -1          # no token
curl -si -X POST "$BASE/productSpecification" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act1-forbidden" \
  -d '{"name": "forbidden-spec"}'                          # galaxy-pm, no catalogManager
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body (non-empty
`code`/`reason`) — there are no anonymous endpoints, authentication is
required-by-default on every route. The second call: `403` (`Forbidden`,
Cedar deny, audited) and nothing is created — mutations require the
`catalogManager` role, fail closed.

### 2. Create the bundle specification — 201, draft, version 1 (1:00)

```bash
curl -si -X POST "$BASE/productSpecification" \
  -H "Authorization: Bearer $CATALOG_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act1-$(uuidgen)" \
  -H "X-Correlation-Id: act1-create" \
  -d '{
    "name": "OTT Security + DIA Bundle",
    "description": "Enterprise bundle: OTT security cameras plus dedicated internet access.",
    "familyName": "OTT Security + DIA Bundle",
    "characteristics": [
      {"name": "bandwidthMbps", "valueType": "integer", "required": true,
       "cardinality": {"min": 1, "max": 1},
       "constraints": {"minValue": 10, "maxValue": 1000}}
    ],
    "serviceLinks": [
      {"serviceSpecification": {"id": "ss-ott-security", "@type": "ServiceSpecification"},
       "role": "CFS"}
    ]
  }'
```

**Expected:** `201` + a `Location` header; the body carries `id`, `href`,
`@type: "ProductSpecification"`, `lifecycleStatus: "draft"`, `version: 1`, and
the `bandwidthMbps` characteristic with both bounds readable. Note what is
*not* here: no `lifecycleStatus` in the payload (creation always starts in
`draft`; a create payload carrying it is a 400), and **no event is published**
— creation is not a lifecycle transition. The service link is shape-validated
only; existence checking arrives with the service catalog (change 2).
Talking point: TMF620 v5 resource under TMF630 conventions — one contract
(`contracts/openapi/product-catalog.yaml`), Schemathesis-verified.

### 3. Duplicate Idempotency-Key → the original result (0:30)

Re-run step 2 with the **same** `Idempotency-Key` value (same payload).

**Expected:** the original `201` with the **same specification id** — no
second specification. `GET $BASE/productSpecification?name=OTT%20Security%20%2B%20DIA%20Bundle`
returns exactly one item for that request. A different key with the same
payload would create a separate specification (version 2 of the family).

### 4. The illegal jump: draft → retired → 409, no event (0:45)

```bash
SPEC_ID=<id from step 2>
curl -si -X PATCH "$BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "X-Correlation-Id: act1-jump" \
  -d '{"lifecycleStatus": "retired"}'
```

**Expected:** `409` with a TMF `Error` body (`StateConflict`) naming
`draft → retired`; a follow-up `GET` shows the state is still `draft`. Then
poll the listener queue (step 5's command) — **nothing arrives**: a rejected
transition publishes no event. Talking point: the lifecycle is a small
enforced state machine (`draft → test → active → retired`, retired terminal);
backwards moves and no-ops are rejected the same way.

### 5. draft → test — 200 and the listener receives the event (1:00)

```bash
curl -s -X PATCH "$BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "X-Correlation-Id: act1-corr-1" \
  -d '{"lifecycleStatus": "test"}'
# → 200, lifecycleStatus "test"

aws sqs receive-message --queue-url "$QUEUE_URL" \
  --max-number-of-messages 10 --wait-time-seconds 20 \
  --profile aws-toolkit --region us-east-2 \
  --query 'Messages[].Body' --output text
```

**Expected:** exactly one envelope in the queue whose `detail` (the SQS body
is the EventBridge event JSON; `detail` is the CloudEvents envelope) shows:
`type = galaxy.product-catalog.ProductSpecificationStateChangeEvent`,
`source = urn:galaxy:product-catalog`, `subject` = the version id,
`correlationid = act1-corr-1` (the acting request's — one trace follows the
event), `data.event.productSpecification.lifecycleStatus = "test"`, and **no
`orderid`** (a non-order event). Talking point: the outbox row was written in
the **same DSQL transaction** as the state change, then published through the
hub boundary with the component's dedicated M2M client (ADR-0003) — a hub
outage delays an event, never loses it (the sweeper republishes; consumers
dedupe on `eventId`).

### 6. test → active — 200 and a second event (0:30)

```bash
curl -s -X PATCH "$BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "X-Correlation-Id: act1-corr-2" \
  -d '{"lifecycleStatus": "active"}'
```

**Expected:** `200`, `lifecycleStatus: "active"`; the listener queue receives
the second envelope (`correlationid = act1-corr-2`,
`lifecycleStatus = "active"`). The version is now order-referenceable.

### 7. Editing the active version → 409 "create a new draft version" (0:30)

```bash
curl -si -X PATCH "$BASE/productSpecification/$SPEC_ID" \
  -H "Authorization: Bearer $CATALOG_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"description": "sneaky edit"}'
```

**Expected:** `409` — "Active versions are immutable; create a new draft
version"; the stored version is unchanged. (The one legal patch on an active
version is `lifecycleStatus: "retired"`.) And a patch carrying an
immutable-after-creation key — `{"familyName": "x"}` — is a `400` naming
`familyName` in **every** state, never applied (the merge-patch allowlist,
threat-model TM-01): a version can never be moved between families or
renumbered.

### 8. Version 2 leaves version 1 byte-identical (0:45)

```bash
curl -s -X POST "$BASE/productSpecification" \
  -H "Authorization: Bearer $CATALOG_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-act1-v2-$(uuidgen)" \
  -d '{"name": "OTT Security + DIA Bundle",
       "familyName": "OTT Security + DIA Bundle",
       "description": "Version 2 — bandwidth ceiling raised to 2000 Mbps.",
       "characteristics": [
         {"name": "bandwidthMbps", "valueType": "integer", "required": true,
          "cardinality": {"min": 1, "max": 1},
          "constraints": {"minValue": 10, "maxValue": 2000}}
       ]}'
# → 201, version: 2, lifecycleStatus: "draft", a distinct id

curl -s "$BASE/productSpecification/$SPEC_ID"   # version 1 again
```

**Expected:** version 2 is a distinct resource (its own id, `version: 2`,
`draft`); reading version 1 returns its original content **unchanged** —
creating a version never mutates prior versions. `GET
$BASE/productSpecification?lifecycleStatus=active` returns version 1 only.
Talking point: `UNIQUE(family_key, version_number)` makes concurrent version
creation race-safe; the family key is a server-derived slug, never
caller-controlled.

### 9. The seam: an order citing a draft spec will be rejected (0:20)

Nothing to run — say it: *"An order item can now cite a specific active
version, and the `bandwidthMbps` bounds (10–1000) are exactly what order
intake validates against. The rejection leg — an order referencing a
draft-state specification is refused — is owned by product-ordering (change
4 of this initiative); the catalog's obligation, exposing `lifecycleStatus`
and the constraints, is delivered today."* The `product_spec_usage` table is
the fixed seam change 4 writes order references to (the delete guard already
reads it: a referenced version cannot be deleted, only retired).

## Talking points

- **TMF standards:** TMF620 v5 `productSpecification` under TMF630
  conventions — `id`/`href`/`@type`, paging with totals headers, `fields=`,
  `application/merge-patch+json`, TMF `Error` bodies on every rejection
  (401/403/404/409/503), `Idempotency-Key` on the creation commands; one
  contract, Schemathesis-verified, that doubles as the future MCP tool surface.
- **Catalog-driven orchestration starts here:** every later act validates
  against what this API exposes — active versions, typed characteristics,
  service-spec links. New products need catalog data, not code.
- **Sync + async on the same edge:** the transition is a sync REST call; the
  event it produces is async, delivered through the transactional outbox →
  hub boundary → per-listener queue, with sweeper recovery and consumer
  dedupe (at-least-once, exactly-once effect).
- **Fail-closed security:** no anonymous endpoints (401), Cedar per mutation
  (403/503 — reads are auth-only because the catalog has no scoping
  dimension), and the publisher is a dedicated M2M client bound to
  `sourceComponent == "product-catalog"` (ADR-0003) — it can never forge
  another component's events.
- **Versioning invariants by construction:** version-as-row, immutable
  active versions, a closed merge-patch allowlist — the guarantees change 4's
  order validation depends on.

## Cleanup (after the demo)

None required — the demo is re-runnable: each run creates a fresh
specification (new idempotency key), so a second run simply produces the next
version of the family. Optional: unregister the listener
(`DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id>` with an operator
token — the hub deletes its own queue). Full environment teardown, including
the dedicated M2M client and its secret (the provisioner delete is a no-op by
design): `docs/runbooks/deploy-dev.md` §5 (product-catalog teardown).

---

*Status note: the steps above match the delivered API behavior (181 unit
tests; contract and integration suites land with the test stage) and were
cross-checked statically against the contracts and the service source; the
full dry-run against dev happens in deploy task 9.2, which also records the
demo transcript in `factory/deploy-report.md`. The listener leg (steps 5–6)
requires the `Galaxy-dev-EventHub` redeploy with the m-0044/m-0045/m-0046
fixes — Migration Plan step 0; until then those steps are blocked-on-redeploy,
never silently skipped.*