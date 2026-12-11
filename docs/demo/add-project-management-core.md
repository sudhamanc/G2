# Demo: add-project-management-core — the customer project assembles itself

**Change 6 of the full-platform roadmap** (`docs/roadmap/full-platform.md`).
A viewer accepts a CPQ order for a multi-site enterprise customer and watches a
customer project appear **on its own**: sites registered from the order, a
milestone derived from the requested completion date. A seeded jeopardy signal
flips the milestone to jeopardy and recovery clears it. A PM raises a risk and
assigns a task against the project. A PM who is not assigned to that customer
gets a clean forbidden response — the scoping story in one click.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result. All steps
match the deployed behaviour proven by the task 8.3 real-AWS run (14/14 tests,
all 24 spec-delta scenarios, 2026-12-09 — `factory/test-report.md`).

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3o):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`, …,
  `Galaxy-dev-ProjectManagement`. `infra/cdk-outputs.dev.json` then carries
  `ApiEndpoint` (ProjectManagement), `EventHubApiUrl` (EventHub),
  `ApiEndpoint` (ProductOrdering, ProductCatalog, CpqSimulator, PartySimulator,
  PartyAccount).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
  — needed for the listener-queue polling and the jeopardy-seed leg.
- Two access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user (sign in as `galaxy-admin` at the
    hosted UI and copy the access token);
  - `PM_TOKEN` — the `galaxy-pm` user, assigned to **customer-a** by the
    delivered identity-access machinery (the delivered PM→customer-a
    assignment). Confirm it is still PM→customer-a (the Act-3 identity demo
    flips it; restore per `docs/runbooks/deploy-dev.md` §5 "Demo state after
    Act 3" if needed).
- **Party references** — the party simulator is seeded at deploy time with
  `customer-a` "Acme Enterprises" and `customer-b` "Globex Corporation"
  (external ids aligned with the identity-access demo keys); project them into
  party-account with an on-demand sync:

  ```bash
  PA_URL=<PartyAccount ApiEndpoint output>
  curl -s -X POST "$PA_URL/galaxy/party-account/v1/syncRun" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-pm-sync-$(uuidgen)" \
    -d '{"scope": "all"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])'
  ```

  **Expected:** `completed`.
- **Seed an active product specification** (the order must cite a published
  catalog version; skip if the product-ordering demo already seeded one and
  reuse its `VERSION_ID`):

  ```bash
  CATALOG_URL=<ProductCatalog ApiEndpoint output>
  CAT="$CATALOG_URL/tmf-api/productCatalogManagement/v5"
  curl -s -X POST "$CAT/productSpecification" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo-pm-spec-$(uuidgen)" \
    -d '{"name": "Demo PM Product", "familyName": "Demo PM Product family",
         "description": "project-management demo seed.",
         "characteristics": [
           {"name": "bandwidthMbps", "valueType": "integer", "required": true,
            "cardinality": {"min": 1, "max": 1},
            "constraints": {"minValue": 10, "maxValue": 100000}},
           {"name": "ottSecurity", "valueType": "boolean", "required": true,
            "cardinality": {"min": 1, "max": 1}}]}' > pm-spec.json
  SPEC_ID=$(python3 -c 'import json; print(json.load(open("pm-spec.json"))["id"])')
  for S in test active; do
    curl -s -X PATCH "$CAT/productSpecification/$SPEC_ID" \
      -H "Authorization: Bearer $ADMIN_TOKEN" \
      -H "Content-Type: application/merge-patch+json" \
      -d "{\"lifecycleStatus\": \"$S\"}" > /dev/null
  done
  ```

  **Expected:** both PATCHes return 200 — the version is `active` and
  order-referenceable.
- **Align the CPQ happy template** (`tpl-ott-dia-3site` — three sites
  site-a/b/c, `requestedCompletionDate` 2027-01-15) with the demo customer and
  the seeded spec. The simulator's control API is read-only for templates
  (board m-0281), so the re-point is a direct update of the template row in the
  simulator's state table — data, not code:

  ```bash
  SIM_URL=<CpqSimulator ApiEndpoint output>
  SIM_BASE="$SIM_URL/_sim/cpq"
  # Check the template's customer (the live dev template may still carry the
  # old unresolvable default 'party-acme' — it dead-letters the projection):
  curl -s "$SIM_BASE/templates/tpl-ott-dia-3site" \
    -H "Authorization: Bearer $ADMIN_TOKEN" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["productOrder"]["relatedParty"][0]["partyOrPartyRole"]["id"])'
  # If it is not 'customer-a', re-point it (and the spec):
  aws dynamodb update-item --table-name cpq-simulator-state \
    --key '{"pk": {"S": "TEMPLATE#tpl-ott-dia-3site"}, "sk": {"S": "TEMPLATE"}}' \
    --update-expression 'SET productOrder.relatedParty[0].partyOrPartyRole.id = :cid,
                         productOrder.productOrderItem[0].product.productSpecification.id = :vid' \
    --expression-attribute-values "{\":cid\": {\"S\": \"customer-a\"}, \":vid\": {\"S\": \"$SPEC_ID\"}}" \
    --profile aws-toolkit --region us-east-2 > /dev/null
  ```

  **Expected:** no error. (The template's `productSpecification.version` stays
  `"1"` — the freshly seeded family's first version is `1`.)
- **Point the simulator at the real product-ordering endpoint** (the
  change-3 repoint seam — configuration only; usually already done by the
  product-ordering demo):

  ```bash
  PO_URL=<ProductOrdering ApiEndpoint output>
  curl -s -X PUT "$SIM_BASE/config" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d "{\"targetUrl\": \"$PO_URL\"}" > /dev/null
  ```

- **Register a hub listener** for the component's events (TMF688 `POST /hub`;
  register with `component=` — the `eventType=` query can silently miss events
  on the free plan, board m-0082; the hub provisions queue
  `galaxy-eventhub-pm-demo` + DLQ + bus rule). Register it **now** — a fresh
  rule only matches events published after it activates:

  ```bash
  HUB_URL=<EventHubApiUrl output>
  curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: $(uuidgen)" \
    -d '{"callback": "sqs:pm-demo",
         "query": "component=project-management"}'
  ```

  **Expected:** `201` with the subscription resource.

Shell shorthand for the steps below:

```bash
PM_URL=<ProjectManagement ApiEndpoint output>
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-pm-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
```

## Steps and expected results

### 1. No token → 401 (0:15)

```bash
curl -si "$PM_BASE/customerProject" | head -1          # no token
```

**Expected:** `HTTP/2 401` with a TMF-shaped `Error` body
(`{"code": "401", "reason": "MissingToken", "status": 401}`) — there are no
anonymous endpoints; authentication is required-by-default on every route.

### 2. Accept a CPQ order — the project appears on its own (1:15)

Submit the three-site enterprise bundle through the CPQ simulator (sync
channel; the scenario is set explicitly so the run does not depend on leftover
simulator state):

```bash
curl -s -X PUT "$SIM_BASE/scenario" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario": "happy"}' > /dev/null
curl -s -X POST "$SIM_BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-pm-order-$(uuidgen)" \
  -d '{"channel": "sync"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["orderId"])'
```

**Expected:** `201` with the submission record; the printed `ORDER_ID` is the
accepted order. **Nobody created a project** — the order's acceptance event
(`ProductOrderCreateEvent`) travels product-ordering → bus → the hub rule →
the project-management delivery queue → the consumer, which reads the
**current** order back (the event is a trigger, not a data source), resolves
the customer through party-account, and find-or-creates the project. Wait for
the projection to settle (the async path takes seconds):

```bash
ORDER_ID=<the order id printed above>
sleep 20
curl -s "$PM_BASE/customerProject?customerExternalId=customer-a" \
  -H "Authorization: Bearer $PM_TOKEN" | python3 -m json.tool
PROJECT_ID=$(curl -s "$PM_BASE/customerProject?customerExternalId=customer-a" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
curl -s "$PM_BASE/projectSite?customerProjectId=$PROJECT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; [print(s["siteCode"], s["rolledUpStatus"]) for s in json.load(sys.stdin)]'
curl -s "$PM_BASE/milestone?customerProjectId=$PROJECT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" | python3 -m json.tool
```

**Expected:** exactly **one** project — `customerExternalId: "customer-a"`,
`source: "orderFeed"`, `state: "active"`; **three sites** (`site-a`, `site-b`,
`site-c` — registered from the order's `place[]`, deduplicated by
`(project, site_code)`); **one milestone** with `dueDate` starting
`2027-01-15` (the order's requested completion date), `state: "pending"`,
`jeopardy: false`. The PM token reads it because the PM is assigned to
customer-a.

**The event leg** — the create event reached the listener (poll the queue; a
fresh rule may take a moment to activate):

```bash
aws sqs receive-message --queue-url "$QUEUE_URL" \
  --max-number-of-messages 10 --wait-time-seconds 20 \
  --profile aws-toolkit --region us-east-2 \
  --query 'Messages[].Body' --output text \
  | python3 -c 'import json,sys
for line in sys.stdin.read().splitlines():
    if not line.strip():
        continue
    d = json.loads(line)["detail"]
    if d["type"].endswith("CustomerProjectCreateEvent"):
        print(d["type"], "| subject:", d["subject"], "| orderid:", d.get("orderid"))'
```

**Expected:** exactly one `galaxy.project-management.CustomerProjectCreateEvent`
with `subject` = the project id, `orderid` = the order, and a populated
`correlationid`. Talking point: the outbox row was written in the **same DSQL
transaction** as the project creation, then published through the hub boundary
with the component's dedicated M2M client — a hub outage delays an event, never
loses it (the sweeper republishes; consumers dedupe on `eventId`).

### 3. A second order joins — no duplication (0:30)

```bash
curl -s -X POST "$SIM_BASE/submissions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-pm-order2-$(uuidgen)" \
  -d '{"channel": "sync"}' > /dev/null
sleep 20
curl -s "$PM_BASE/customerProject?customerExternalId=customer-a" \
  -H "Authorization: Bearer $PM_TOKEN" | python3 -c 'import json,sys; print("projects:", len(json.load(sys.stdin)))'
curl -s "$PM_BASE/projectSite?customerProjectId=$PROJECT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" | python3 -c 'import json,sys; print("sites:", len(json.load(sys.stdin)))'
```

**Expected:** still **one** project and **three** sites — the second order
joined the existing project and its sites (the find-or-create is idempotent; a
redelivered or out-of-order event changes nothing). The second order's item now
appears under its sites in the per-site `services[]` roll-up.

### 4. Seeded jeopardy flips the milestone — and recovery clears it (1:00)

Orchestration (skeleton #6) raises jeopardy on plan items and maps it to the
originating order item; **its producer is not delivered yet**, so the signal is
seeded directly — exactly what the test suite does (the consumer branches on
the pinned payload `{orderId, orderItemId, jeopardy, reason, at}`, not the
event name, so the reconciliation when skeleton #6 lands needs no change
here). Build the synthetic envelope and invoke the deployed consumer:

```bash
CONSUMER_FN=$(aws cloudformation describe-stack-resources \
  --stack-name Galaxy-dev-ProjectManagement --profile aws-toolkit --region us-east-2 \
  --query "StackResources[?ResourceType=='AWS::Lambda::Function' && contains(LogicalResourceId, 'ProjectManagementConsumerFunction')].PhysicalResourceId" \
  --output text)
python3 - "$ORDER_ID" <<'JEOF' > pm-jeopardy.json
import json, sys, uuid
from datetime import datetime, timezone
order_id = sys.argv[1]
event_id, correlation = str(uuid.uuid4()), str(uuid.uuid4())
at = datetime.now(timezone.utc).isoformat()
envelope = {
    "specversion": "1.0", "id": event_id,
    "source": "urn:galaxy:orchestration",
    "type": "galaxy.orchestration.PlanItemJeopardySignal",
    "subject": "1", "datacontenttype": "application/json",
    "correlationid": correlation, "orderid": order_id,
    "data": {"eventId": event_id, "eventTime": at,
             "eventType": "PlanItemJeopardySignal", "correlationId": correlation,
             "event": {"orderId": order_id, "orderItemId": "1",
                       "jeopardy": True, "reason": "demo: plan item delayed", "at": at}},
}
eb = {"version": "0", "id": event_id, "detail-type": envelope["type"],
      "source": envelope["source"], "detail": envelope, "time": at,
      "region": "us-east-2"}
print(json.dumps({"Records": [{"messageId": str(uuid.uuid4()),
                               "attributes": {"approximateReceiveCount": "1"},
                               "body": json.dumps(eb)}]}))
JEOF
aws lambda invoke --function-name "$CONSUMER_FN" \
  --cli-binary-format raw-in-base64-out --payload file://pm-jeopardy.json \
  pm-jeopardy-result.json --profile aws-toolkit --region us-east-2 > /dev/null
cat pm-jeopardy-result.json; echo
sleep 5
curl -s "$PM_BASE/milestone?customerProjectId=$PROJECT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; m=json.load(sys.stdin)[0]; print("jeopardy:", m["jeopardy"], "| reason:", m.get("jeopardyReason"))'
```

**Expected:** the invocation reports no batch-item failures, and the milestone
is now `jeopardy: true` with a reason **naming the order item** (`1`) — the
milestone's jeopardy is **recomputed from the projection rows**, never trusted
from the raw signal. A `MilestoneStateChangeEvent` for the flip reaches the
listener queue (same polling as step 2). Now seed the **recovery** signal —
re-run the same block with `"jeopardy": False` and `"reason": None` in the
envelope:

**Expected:** `jeopardy: false`, the reason cleared — and exactly one more
`MilestoneStateChangeEvent`.

### 5. The PM raises a risk and assigns a task (1:00)

```bash
curl -s -X POST "$PM_BASE/raItem" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-pm-risk-$(uuidgen)" \
  -d "{\"customerProjectId\": \"$PROJECT_ID\", \"raType\": \"risk\",
       \"title\": \"Cabinet space unconfirmed at Site B\", \"owner\": \"galaxy-pm\",
       \"status\": \"open\"}" > pm-risk.json
RISK_ID=$(python3 -c 'import json; print(json.load(open("pm-risk.json"))["id"])')
curl -s -X PATCH "$PM_BASE/raItem/$RISK_ID" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo-pm-risk-close-$(uuidgen)" \
  -d '{"status": "closed"}' \
  | python3 -c 'import json,sys; r=json.load(sys.stdin); print(r["status"], [(t["from"], t["to"], t["at"]) for t in r["transitions"]])'
curl -s -X POST "$PM_BASE/projectTask" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-pm-task-$(uuidgen)" \
  -d "{\"customerProjectId\": \"$PROJECT_ID\",
       \"title\": \"Confirm Site B access window\", \"owner\": \"galaxy-pm\",
       \"dueDate\": \"2027-01-31T00:00:00Z\", \"status\": \"open\"}" > pm-task.json
TASK_ID=$(python3 -c 'import json; print(json.load(open("pm-task.json"))["id"])')
curl -s -X PATCH "$PM_BASE/projectTask/$TASK_ID" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo-pm-task-done-$(uuidgen)" \
  -d '{"status": "completed"}' \
  | python3 -c 'import json,sys; t=json.load(sys.stdin); print(t["status"], len(t["transitions"]), "transitions")'
```

**Expected:** the risk is created `open` (one creation transition), then
`closed` with **two timestamped transitions** (`open → closed`); the task is
created `open` and `completed` with two timestamped transitions. Each
transition appends a server-side `{from, to, at, by}` entry — the actor comes
from the authenticated principal, never from the payload. Re-submitting a
create with the **same** `Idempotency-Key` returns the original result — one
row, no duplicate.

### 6. Scoping — the unassigned customer gets a clean forbidden (0:45)

Create a project for **customer-b** (the customer the PM is *not* assigned to)
with a direct one-site order, then try to read it as the PM (get its id from
the admin's listing first):

```bash
curl -s -X POST "$PO_BASE/productOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-pm-custb-$(uuidgen)" \
  -d "{\"productOrderItem\": [{\"id\": \"1\", \"action\": \"add\", \"quantity\": 1,
        \"product\": {\"@type\": \"Product\", \"productSpecification\":
          {\"@type\": \"ProductSpecificationRef\", \"id\": \"$SPEC_ID\", \"version\": \"1\"},
          \"productCharacteristic\": [{\"name\": \"bandwidthMbps\", \"valueType\": \"integer\", \"value\": 1000},
          {\"name\": \"ottSecurity\", \"valueType\": \"boolean\", \"value\": true}]}}],
       \"place\": [{\"@type\": \"GeographicSite\", \"name\": \"Globex Site\",
          \"code\": \"site-globex\", \"status\": \"active\"}],
       \"relatedParty\": [{\"role\": \"customer\", \"partyOrPartyRole\":
          {\"@type\": \"PartyRef\", \"id\": \"customer-b\", \"name\": \"customer-b\"}}],
       \"requestedCompletionDate\": \"2027-02-28T00:00:00Z\"}" > /dev/null
sleep 20
PROJECT_B_ID=$(curl -s "$PM_BASE/customerProject?customerExternalId=customer-b" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
curl -si "$PM_BASE/customerProject/$PROJECT_B_ID" -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -s "$PM_BASE/customerProject/$PROJECT_B_ID" -H "Authorization: Bearer $PM_TOKEN"
curl -si "$PM_BASE/customerProject?customerExternalId=customer-b" \
  -H "Authorization: Bearer $PM_TOKEN" | head -1
curl -s "$PM_BASE/customerProject?limit=100" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print([p["customerExternalId"] for p in json.load(sys.stdin)])'
```

**Expected:** the PM's direct request for customer-b's project is
`HTTP/2 403` with a TMF `Error` body (`Forbidden`) and **no project data** —
the denial discloses nothing; filtering by the unassigned customer is also
`403`; the PM's collection lists **only customer-a** (the row-filter). The same
per-item gate covers every one of the 16 operations, and an unavailable policy
service fails closed with a TMF `503`. (The proposal's story calls this "a
second PM not assigned to that customer" — the delivered mechanism is the
Cedar assignment check itself: **any** PM not assigned to customer-b gets
exactly this response; `galaxy-pm` is assigned only to customer-a.)

### 7. Closer — the order completes, the milestone is achieved (0:30)

```bash
curl -s -X POST "$PO_BASE/productOrder/$ORDER_ID/fulfillmentStatusReport" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-pm-complete-$(uuidgen)" \
  -d '{"signal": "workComplete"}' > /dev/null
sleep 15
curl -s "$PM_BASE/milestone?customerProjectId=$PROJECT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; m=json.load(sys.stdin)[0]; print(m["state"], m.get("achievedDate"))'
```

**Expected:** the milestone is `achieved` with its completion timestamp — the
roll-up re-evaluated from the order's state change, with a
`MilestoneStateChangeEvent` on the bus. (Cancelling an order instead shows its
items as `cancelled` and excludes them from the active roll-up — the task 8.3
suite proves that leg.)

## Talking points

- **TMF standards:** a Galaxy-custom `customerProject` resource (clearly
  marked — there is no published TMF schema for a customer project) under
  strict TMF630 conventions: `id`/`href`/`@type`, paging with
  `X-Total-Count`/`X-Result-Count`, `fields=`, merge-patch, the TMF `Error`
  schema on every failure (401/403/404/400/409/503), closed command payloads,
  required `Idempotency-Key` on the six commands. One contract
  (`contracts/openapi/project-management.yaml`), Schemathesis-verified. The
  **#7 boundary is hard**: no appointment (TMF646) and no report resource —
  exactly the 16 contracted operations.
- **Catalog-driven, event-fed orchestration:** nobody curates a project — an
  accepted order creates it (sites from `place[]`, milestone from the requested
  completion date), order state moves the per-site roll-up and the milestone,
  and the jeopardy signal rolls up to the milestone. The projection is the
  source for UIs, never a query into executions.
- **Sync + async on every edge, idempotent end to end:** events are triggers,
  not data sources (the consumer reads the current order back with its M2M
  identity); dedupe on `eventId` before any side effect makes redelivery,
  sweeper republish and DLQ redrive effect-free; find-or-create makes a second
  order join without duplication; feeding never blocks or fails order
  acceptance (a downstream outage retries → DLQ after 5 attempts).
- **Fail-closed, scoped security:** Cedar `readProjectData` /
  `manageProjectData` with the delivered assignment context — collection
  row-filter + per-item decisions, 403 with **no data**, 503 when the policy
  service is unavailable; the M2M publish client is bound to
  `sourceComponent == "project-management"` and can never forge another
  component's events; the only outbound URLs are fixed stack configuration
  (no SSRF surface).
- **AI agents:** the contract is kept strictly TMF-conformant so it doubles as
  the future project-status agent's (roadmap #13) AgentCore Gateway tool
  surface without rework — until then, everything these APIs return is
  untrusted tool output for any agent.
- **Forward seams land without rework:** the jeopardy producer (orchestration
  skeleton #6) reconciles against the pinned payload shape; the Project Portal
  (#20–23) consumes the five events + the contract as generated-client source;
  appointments/reports (#7) add resources, not changes.

## Cleanup (after the demo)

Optional: unregister the listener (`DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id>`
with an admin token — the hub deletes its own queue) and remove the scratch
files (`pm-spec.json`, `pm-jeopardy.json`, `pm-jeopardy-result.json`,
`pm-risk.json`, `pm-task.json`). **Re-running the demo:** the projection is
find-or-create, so a second run's order *joins* the existing customer-a
project — no fresh `CustomerProjectCreateEvent` fires (that itself is the
idempotency story). For a fresh create-event leg, purge the customer-a
projection rows first (the task 8.3 suite's setup purge — `DELETE` the
`project_*` rows for the customer, or run
`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_project_management_dev.py -q`,
which purges and cleans its own rows). Full environment teardown, including
the dedicated M2M client and its secret (the provisioner delete is a no-op by
design): `docs/runbooks/deploy-dev.md` §5 (project-management teardown).

---

*Status note: the steps above match the deployed API behaviour and were
exercised against dev by the task 8.3 real-AWS run (2026-12-09, 14/14 tests,
all 24 spec-delta scenarios — `factory/test-report.md`; the deploy smoke in
`factory/deploy-report.md` §4). One deliberate mapping from the proposal's
demo story: the "second PM not assigned to that customer" is delivered as the
Cedar assignment check itself (step 6) — there is a single PM user in dev
(`galaxy-pm` → customer-a), and any unassigned caller gets the identical clean
403. The jeopardy leg seeds the orchestration signal directly because the
producer lands with skeleton #6 (noted in step 4).*
