# Demo: add-project-reporting-and-appointments — book it, fix it, report it

**Change 7 of the full-platform roadmap** (`docs/roadmap/full-platform.md`),
the additive extension of the customer-project core (change #6). A viewer
books a site-visit appointment for a project's site — participants, place and
time window — and watches it appear in the project view; reschedules it while
it is still `initialized`, then confirms it; a second attempt to reschedule
after confirmation is **cleanly refused** with a state-conflict error. Then,
for a project with a milestone in jeopardy, the viewer generates a status
report — per-site progress, the jeopardy roll-up naming the at-risk milestone
and its reason, open RAID items and the upcoming appointment — and exports it
as a downloadable document. A PM not assigned to the customer gets a forbidden
response on both the appointment and the report — the scoping story again, in
one click.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result. All steps
match the deployed behaviour proven by the task 8.3 real-AWS run (29/29 tests,
all 21 spec-delta scenarios, 2026-12-11 — `factory/test-report.md`) and the
deploy smoke (12/12 legs — `factory/deploy-report.md` §5).

## Setup (before the demo)

- Stacks deployed (change #6 §3o + the #7 additive extension,
  `docs/runbooks/deploy-dev.md` §3o): `Galaxy-dev-Foundation`,
  `Galaxy-dev-Identity`, `Galaxy-dev-ComponentIdentities`,
  `Galaxy-dev-EventHub`, …, `Galaxy-dev-ProjectManagement`.
  `infra/cdk-outputs.dev.json` then carries `ApiEndpoint`
  (ProjectManagement), `EventHubApiUrl` (EventHub), `ApiEndpoint`
  (ProductOrdering, ProductCatalog, CpqSimulator, PartyAccount).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
  — needed for the jeopardy-seed leg.
- Three access tokens:
  - `ADMIN_TOKEN` — the `galaxy-admin` user;
  - `PM_TOKEN` — the `galaxy-pm` user, assigned to **customer-a** by the
    delivered identity-access machinery;
  - `UNASSIGNED_PM_TOKEN` — the `galaxy-pm-unassigned` user (group
    `customerProjectManager`, **no** `identity_customer_assignment` rows —
    created by the deploy stage, `factory/deploy-report.md` §5).
- **Seed a project with a milestone in jeopardy** (the report needs both).
  If a customer-a project already exists from an earlier demo, reuse it and
  skip to the jeopardy seed. Otherwise follow the change-#6 demo setup
  (`docs/demo/add-project-management-core.md`): seed an active product
  specification, align the CPQ happy template (`tpl-ott-dia-3site` — three
  sites site-a/b/c, customer-a) with it, point the simulator at
  product-ordering, then submit:

  ```bash
  SIM_URL=<CpqSimulator ApiEndpoint output>
  SIM_BASE="$SIM_URL/_sim/cpq"
  curl -s -X PUT "$SIM_BASE/scenario" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -d '{"scenario": "happy"}' > /dev/null
  curl -s -X POST "$SIM_BASE/submissions" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
    -H "Idempotency-Key: demo7-order-$(uuidgen)" \
    -d '{"channel": "sync"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["orderId"])'
  ```

  **Expected:** `201` with the submission record; the printed `ORDER_ID` is
  the accepted order. The project assembles itself (change-#6 story): wait
  for the projection, then capture the ids:

  ```bash
  PM_URL=<ProjectManagement ApiEndpoint output>
  PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
  ORDER_ID=<the order id printed above>
  sleep 20
  PROJECT_ID=$(curl -s "$PM_BASE/customerProject?customerExternalId=customer-a" \
    -H "Authorization: Bearer $PM_TOKEN" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
  SITE_ID=$(curl -s "$PM_BASE/projectSite?customerProjectId=$PROJECT_ID" \
    -H "Authorization: Bearer $PM_TOKEN" \
    | python3 -c 'import json,sys; print([s for s in json.load(sys.stdin) if s["siteCode"]=="site-a"][0]["id"])')
  ```

  **Expected:** one project (`customerExternalId: "customer-a"`), three sites,
  one milestone (`dueDate` 2027-01-15, `jeopardy: false`).

  **Seed the jeopardy signal** — orchestration's producer is not delivered
  yet, so the signal is seeded through the forward seam exactly as the test
  suite does (the consumer branches on the pinned payload
  `{orderId, orderItemId, jeopardy, reason, at}`, not the event name). Build
  the synthetic envelope and invoke the deployed consumer:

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
  sleep 5
  curl -s "$PM_BASE/customerProject/$PROJECT_ID/jeopardySummary" \
    -H "Authorization: Bearer $PM_TOKEN" | python3 -m json.tool
  ```

  **Expected:** the roll-up lists the milestone **"Order completion"** under
  **each** covered site (`site-a`, `site-b`, `site-c` — the order spans all
  three) with a reason naming the order item (`order item 1 in jeopardy`).
  (The milestone's own jeopardy is recomputed from the projection rows, never
  trusted from the raw signal — the #6 story.)

Shell shorthand for the steps below:

```bash
PM_URL=<ProjectManagement ApiEndpoint output>
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
```

## Steps and expected results

### 1. Book a site-visit appointment (1:00)

```bash
curl -s -X POST "$PM_BASE/appointment" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo7-book-$(uuidgen)" \
  -d "{\"customerProjectId\": \"$PROJECT_ID\", \"siteId\": \"$SITE_ID\",
       \"category\": \"site-survey\",
       \"description\": \"Site visit: survey cabinet space at Site A\",
       \"validFor\": {\"start\": \"2027-01-08T09:00:00Z\", \"end\": \"2027-01-08T11:00:00Z\"},
       \"relatedParty\": [{\"id\": \"galaxy-pm\", \"role\": \"attendee\", \"name\": \"Galaxy PM\"},
                          {\"id\": \"acme-site-eng\", \"role\": \"attendee\", \"name\": \"Acme Site Engineer\"}],
       \"relatedPlace\": {\"name\": \"Site A — Acme HQ\"}}" > pm-appt.json
APPT_ID=$(python3 -c 'import json; print(json.load(open("pm-appt.json"))["id"])')
python3 -c 'import json; a=json.load(open("pm-appt.json")); print(a["status"], a["validFor"], a["relatedPlace"]["name"])'
```

**Expected:** `201` with `status: "initialized"` — an appointment is **always
created `initialized`** (`status` is not settable on create), with the
participants, place and window as booked. It appears in the project view:

```bash
curl -s "$PM_BASE/appointment?customerProjectId=$PROJECT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; [print(a["id"], a["status"], a["category"]) for a in json.load(sys.stdin)]'
```

**Expected:** the appointment listed under the project (paging headers
`X-Total-Count`/`X-Result-Count` per TMF630).

### 2. Reschedule while `initialized` — allowed (0:30)

```bash
curl -s -X PATCH "$PM_BASE/appointment/$APPT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo7-resched-$(uuidgen)" \
  -d '{"validFor": {"start": "2027-01-09T09:00:00Z", "end": "2027-01-09T11:00:00Z"}}' \
  | python3 -c 'import json,sys; a=json.load(sys.stdin); print(a["status"], a["validFor"]["start"])'
```

**Expected:** `200`, still `initialized`, the window moved to 2027-01-09 —
and **no event published** (a reschedule is not a state change).

### 3. Confirm — then the refused reschedule (1:00)

```bash
curl -s -X PATCH "$PM_BASE/appointment/$APPT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo7-confirm-$(uuidgen)" \
  -d '{"status": "confirmed"}' \
  | python3 -c 'import json,sys; a=json.load(sys.stdin); print(a["status"], [t["to"] for t in a["transitions"]])'

curl -si -X PATCH "$PM_BASE/appointment/$APPT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo7-refuse-$(uuidgen)" \
  -d '{"validFor": {"start": "2027-01-12T09:00:00Z", "end": "2027-01-12T11:00:00Z"}}' \
  | head -1
curl -s -X PATCH "$PM_BASE/appointment/$APPT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo7-refuse2-$(uuidgen)" \
  -d '{"validFor": {"start": "2027-01-12T09:00:00Z", "end": "2027-01-12T11:00:00Z"}}'
curl -s "$PM_BASE/appointment/$APPT_ID" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["validFor"]["start"])'
```

**Expected:** the confirm is `200` `confirmed` with a timestamped
`initialized → confirmed` transition (the actor is the authenticated
principal, never the payload). The reschedule after confirmation is
**`HTTP/2 409`** with the TMF `Error` body (`reason: "StateConflict"`) —
**ADR-0018:** once confirmed the window is fixed; a change requires
cancel-and-rebook. The window is **unchanged** (still 2027-01-09) and the
refusal **published nothing** — the outbox row is written only inside the
successful transaction.

### 4. The events (optional leg, 0:30)

If a hub listener was registered with `component=project-management` (the
change-#6 demo setup), poll its queue:

```bash
QUEUE_URL=$(aws sqs get-queue-url --queue-name galaxy-eventhub-pm-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
aws sqs receive-message --queue-url "$QUEUE_URL" \
  --max-number-of-messages 10 --wait-time-seconds 20 \
  --profile aws-toolkit --region us-east-2 \
  --query 'Messages[].Body' --output text \
  | python3 -c 'import json,sys
for line in sys.stdin.read().splitlines():
    if not line.strip():
        continue
    d = json.loads(line)["detail"]
    if "Appointment" in d["type"]:
        print(d["type"], "| subject:", d["subject"], "| orderid:", d.get("orderid"))'
```

**Expected:** exactly one `AppointmentCreateEvent` (subject = the appointment
id, carrying the full created resource) and one `AppointmentStateChangeEvent`
reporting `confirmed` — and **no `orderid`** on either (appointments carry no
order tie). The refused reschedule published nothing.

### 5. Generate the status report — jeopardy roll-up included (1:00)

```bash
curl -s -X POST "$PM_BASE/statusReport" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo7-report-$(uuidgen)" \
  -d "{\"customerProjectId\": \"$PROJECT_ID\"}" > pm-report.json
REPORT_ID=$(python3 -c 'import json; print(json.load(open("pm-report.json"))["id"])')
python3 - <<'PYEOF'
import json
s = json.load(open("pm-report.json"))["snapshot"]
print("sections:", sorted(s.keys()))
print("sites:", [(x["siteCode"], x["rolledUpStatus"]) for x in s["sites"]])
print("jeopardy:", [(g["siteCode"], [(m["name"], m["jeopardyReason"]) for m in g["milestones"]])
                    for g in s["jeopardySummary"]["bySite"]])
print("open RAID:", [(r["raType"], r["title"]) for r in s["openRaItems"]])
print("upcoming:", [(a["status"], a["validFor"]["start"]) for a in s["upcomingAppointments"]])
PYEOF
```

**Expected:** `201` with the immutable snapshot — the six sections
(`project`, `sites`, `milestones`, `jeopardySummary`, `openRaItems`,
`upcomingAppointments`): per-site progress, the milestone in jeopardy under
each covered site **with its reason**, open RAID items (raise one first with
the #6 demo's `POST /raItem` if you want a non-empty list) and the upcoming
appointment (the confirmed one from step 3). Generating again produces a
**new** instance — the first is never mutated.

### 6. Export it as a downloadable document (0:45)

```bash
curl -s -X POST "$PM_BASE/statusReport/$REPORT_ID/export" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo7-export-$(uuidgen)" > pm-export.json
python3 -c 'import json; e=json.load(open("pm-export.json")); print(e["format"], e["expiresAt"])'
curl -s -o pm-report.pdf "$(python3 -c 'import json; print(json.load(open("pm-export.json"))["downloadUrl"])')"
file pm-report.pdf && head -c 4 pm-report.pdf; echo
```

**Expected:** `200` with `format: "application/pdf"` and an `expiresAt`
**15 minutes** out; the presigned URL fetches the PDF (`%PDF` magic bytes).
The URL is a bearer credential — it appears **only in the response body,
never in the function's logs** (verified by the task 8.3 export leg). The S3
key is server-generated (`project-reports/{projectId}/{reportId}.pdf`, ids
UUID-validated before construction); re-exporting re-renders the same stored
snapshot — effect-free.

### 7. Scoping — the unassigned PM gets a clean forbidden (0:30)

```bash
curl -si "$PM_BASE/appointment/$APPT_ID" -H "Authorization: Bearer $UNASSIGNED_PM_TOKEN" | head -1
curl -s -X POST "$PM_BASE/statusReport" \
  -H "Authorization: Bearer $UNASSIGNED_PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo7-un-$(uuidgen)" \
  -d "{\"customerProjectId\": \"$PROJECT_ID\"}"
```

**Expected:** both are `HTTP/2 403` with the TMF `Error` body (`Forbidden`)
and **no item data** — the denial discloses nothing. The same per-item Cedar
gate covers all nine new operations (and the #6 sixteen), and an unavailable
policy service fails closed with a TMF `503`.

## Talking points

- **TMF standards:** the `appointment` resource is the **published TMF646 v4
  shape** (`validFor` time period, `relatedParty`/`relatedPlace`/
  `relatedEntity`, `category`, the official status enum) under strict TMF630
  conventions — paging, `fields=`, merge-patch, the TMF `Error` schema, closed
  payloads, required `Idempotency-Key`. The state machine is a **testable
  Galaxy decision** (ADR-0018): TMF646 does not forbid patching a confirmed
  appointment; Galaxy fixes the window at confirmation so the lifecycle is
  deterministic. One contract (`contracts/openapi/project-management.yaml`,
  25 operations), Schemathesis-verified.
- **Sync + async on every edge, idempotent end to end:** every command is
  accepted both synchronously (REST) and asynchronously (the
  `project-management-commands` queue) — the consumer invokes the **same**
  handler through the **shared** idempotency gateway, so a duplicate command
  on either entry returns the original result and creates nothing twice. The
  async envelope's `principal` is an **assertion by a trusted producer** (the
  R1 trust invariant — queue write access is CDK-restricted; the consumer
  fails closed on anything malformed and makes the same Cedar decision on
  every message).
- **Fail-closed, scoped security:** appointments and reports inherit the
  project's customer scoping — collection row-filter + per-item Cedar
  decisions, 403 with **no data**, 503 when the policy service is unavailable.
  The report export is the security showpiece: plain-text-only PDF rendering
  (never `write_html` on untrusted strings), server-generated S3 keys,
  15-minute single-object presigned URLs that never touch a log.
- **Live data, recorded:** the jeopardy roll-up is a **read-time aggregation**
  (no stored roll-up to keep in sync — entries clear when the milestone
  recovers); the report is an **immutable snapshot** of live projections —
  regenerate to get a new instance, never a mutation.
- **AI agents:** the contract is kept strictly TMF-conformant so it doubles as
  the future project-status agent's (roadmap #13) AgentCore Gateway tool
  surface without rework; the Portal screens (#22–23) consume the two new
  events as their live-update feed.

## Cleanup (after the demo)

Optional: delete the seeded rows (the task 8.3 suite's teardown pattern —
`DELETE` the `project_appointment` / `project_status_report` rows for the
project, or run
`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_project_management_dev.py -q`,
which purges and cleans its own rows), remove the scratch files
(`pm-appt.json`, `pm-report.json`, `pm-export.json`, `pm-report.pdf`,
`pm-jeopardy.json`, `pm-jeopardy-result.json`) and unregister the demo
listener if one was registered. Full environment teardown:
`docs/runbooks/deploy-dev.md` §5 (project-management teardown + the #7
rollback). **Re-running the demo:** a second run's CPQ submission *joins* the
existing customer-a project (the find-or-create idempotency story) — book a
fresh appointment each time; the report always generates a new instance.

---

*Status note: the steps above match the deployed API behaviour and were
dry-run against dev by the docs stage (2026-12-11); the full behaviour is
proven by the task 8.3 real-AWS run (29/29 legs, all 21 spec-delta scenarios —
`factory/test-report.md`) and the deploy smoke (12/12 legs —
`factory/deploy-report.md` §5). One deliberate mapping from the proposal's
demo story: the "PM not assigned to the customer" is the delivered
`galaxy-pm-unassigned` user (group `customerProjectManager`, no assignment
rows) — any unassigned PM gets the identical clean 403. The jeopardy leg seeds
the orchestration signal directly because the producer lands with skeleton #6
(`add-orchestration`).*