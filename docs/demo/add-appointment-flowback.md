# Demo: add-appointment-flowback — one view, no re-entry

**OM-PM-51** (requirements baseline §8.6), delivered by
`add-appointment-flowback`. A viewer registers an external scheduling system
in the integration hub, and that system books a site-visit appointment against
a project's site. **Without any re-entry in Galaxy**, the appointment appears
in the customer project manager's appointment view for that project, tagged as
externally scheduled. The field crew then confirms, reschedules and completes
the visit in the external tool — and the PM's view updates through the
flowback events. A duplicate delivery, a notification for an unknown project
and a backward transition are each cleanly refused and audited; a PM not
assigned to the customer gets a forbidden response; a native edit of the
external record is refused — the external system is authoritative.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result. All steps
mirror the deployed behaviour proven by the task 9.3 suites
(`factory/test-report.md` — 19/19 spec scenarios + the D8 guard) and the
deploy-gated dev suite (`tests/integration/test_appointment_flowback_dev.py`,
run by task 11.1).

> **Dependency note (board m-1524, option b — design D12):** the Cosmos
> fulfillment simulator (roadmap skeleton #8, `add-fulfillment-simulators`)
> does not exist yet. This demo therefore drives the **registered
> `ext-sched` entry with correctly signed deliveries** — the identical
> platform path a simulator would exercise. When skeleton #8 lands, its
> appointment-booking API + signed notification delivery wire into the **same
> registry entry with no platform change**, and this demo re-cuts against the
> real simulator (the sim's configurable latency/failure/scenarios apply to
> the entry like any system).

## Setup (before the demo)

- Stacks deployed (change `add-appointment-flowback` group 8 + task 11.1):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-IntegrationHub` (notifications route + migrations 0016–0023),
  `Galaxy-dev-ProjectManagement` (flowback queue + DLQ + consumer + second
  hub registration + migrations 0115–0121). `infra/cdk-outputs.dev.json` then
  carries `ApiUrl` (IntegrationHub), `ApiEndpoint` (ProjectManagement),
  `EventHubApiUrl` (EventHub), `DsqlClusterEndpoint` (Foundation).
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
  — needed for the secret + DSQL seed legs.
- Three access tokens (same pattern as the other demos):
  - `ADMIN_TOKEN` — the `galaxy-admin` user (hub management + seeding);
  - `PM_TOKEN` — the `galaxy-pm` user, assigned to **customer-a**;
  - `UNASSIGNED_PM_TOKEN` — the `galaxy-pm-unassigned` user (no assignment
    rows) for the 403 leg.

```bash
HUB_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IntegrationHub']['ApiUrl'])")
PM_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProjectManagement']['ApiEndpoint'])")
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
HUB_MGMT="$HUB_URL/tmf-api/integrationHubManagement/v5"
```

### 1. The external system's callback secret (demo value — never a real credential)

```bash
FB_SECRET="flowback-demo-hmac-secret"   # the demo signs with this
aws secretsmanager create-secret \
  --name galaxy/dev/integration-hub/registry/ext-sched/callback-hmac \
  --secret-string "$FB_SECRET" \
  --profile aws-toolkit --region us-east-2 >/dev/null 2>&1 || true
SECRET_ARN=$(aws secretsmanager describe-secret \
  --secret-id galaxy/dev/integration-hub/registry/ext-sched/callback-hmac \
  --query ARN --output text --profile aws-toolkit --region us-east-2)
```

### 2. The registry entry (the contract's `externalScheduling` example)

Create the entry **first** — a mapping's create requires a live registry entry
(`400 UnknownReference` otherwise), and the `inbound` declaration may name the
mapping before it exists as a forward-looking declaration. The optional
`inbound.notification` declaration **is the switch** — a system without it
answers `404` on the notifications route. The declaration's `mapping` ref
**must** be the prefixed `<systemId>/<mappingId>` form of this system — a bare
mapping id is rejected `400 InvalidInput` at save time. The entry carries one
minimal operation (the registry requires ≥1; the notifications route makes **no
outbound call**, so the operation is inert for the flowback path).

```bash
curl -s -X POST "$HUB_MGMT/integrationSystem" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: fb-demo-sys-$(uuidgen)" \
  -d "{
    \"id\": \"ext-sched\",
    \"name\": \"External Scheduling (flowback demo)\",
    \"kind\": \"fulfillment\",
    \"mode\": \"simulator\",
    \"baseUrl\": \"https://ext-sched-sim.test\",
    \"auth\": {\"type\": \"none\"},
    \"callback\": {\"mode\": \"webhook\", \"verification\": \"hmac-sha256\", \"secretArn\": \"$SECRET_ARN\"},
    \"timeouts\": {\"connectMs\": 3000, \"readMs\": 15000},
    \"retry\": {\"maxAttempts\": 5, \"initialInterval\": \"PT2S\", \"backoffCoefficient\": 2.0, \"maxInterval\": \"PT5M\"},
    \"rateLimit\": {\"requestsPerSecond\": 10, \"burst\": 20},
    \"operations\": [{\"name\": \"bookAppointment\", \"method\": \"POST\", \"path\": \"/appointments\", \"completion\": \"sync\"}],
    \"health\": {\"path\": \"/health\", \"intervalMinutes\": 5},
    \"inbound\": {\"notification\": {\"mapping\": \"ext-sched/appointment-notification\"}}
  }" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])'
```

**Expected:** `201` printing `ext-sched`. (A soft-deleted row for the same id
would answer `409` — revive or hard-delete it first; the hub dev suite's
lesson.)

### 3. The notification mapping (create `proposed`, then activate)

The vendor payload shape is the design's canonical fixture
(`{eventId, appointmentId, projectCode, siteCode, category, windowStart,
windowEnd, changeType, status}`); the mapping translates it to the internal
appointment shape. `notificationId` = the vendor's `eventId` (a vendor that
sends no explicit id must derive a stable one — the README's derivation
contract).

```bash
curl -s -X POST "$HUB_MGMT/mapping" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: fb-demo-map-$(uuidgen)" \
  -d '{
    "id": "appointment-notification",
    "systemId": "ext-sched",
    "direction": "notification",
    "status": "proposed",
    "description": "appointment-flowback demo mapping",
    "expression": "{ \"eventKind\": changeType, \"externalRef\": appointmentId, \"notificationId\": eventId, \"projectRef\": projectCode, \"siteRef\": siteCode, \"category\": category, \"validForStart\": windowStart, \"validForEnd\": windowEnd, \"state\": status }"
  ' > /dev/null
curl -s -X POST "$HUB_MGMT/mapping/appointment-notification/activate" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Idempotency-Key: fb-demo-act-$(uuidgen)" > /dev/null
```

**Expected:** `201` then `200` — the mapping is **active** and now satisfies
the entry's forward-looking `ext-sched/appointment-notification` declaration
(save-time validation accepts a not-yet-existing prefixed ref; a missing or
non-active mapping at delivery time answers `400 InvalidNotificationPayload`
with an audit row). Activation takes effect on the very next delivery with
**no deploy** (the route resolves the active version with no cache).

### 4. A project + site for customer-a (the demo's target)

Seed directly in DSQL (the dev suite's pattern) — or reuse a customer-a
project from an earlier demo and skip to the helpers.

```bash
export GALAXY_DSQL_HOST=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Foundation']['DsqlClusterEndpoint'])")
export GALAXY_DSQL_REGION=us-east-2 GALAXY_DSQL_USER=admin
PROJECT_ID=$(uuidgen | tr '[:upper:]' '[:lower:]')
uv run python - "$PROJECT_ID" <<'PY'
import json, sys
from galaxy_common import db
project_id = sys.argv[1]
def work(conn):
    conn.execute(
        "INSERT INTO project_customer_project "
        "(id, customer_external_id, name, description, state, source) "
        "VALUES (%s, %s, %s, %s, 'active', 'manual')",
        (project_id, "customer-a", "Flowback demo project", None))
    conn.execute(
        "INSERT INTO project_site (customer_project_id, site_code, site_name, place_ref) "
        "VALUES (%s, %s, %s, %s)",
        (project_id, "site-a", "Site A", json.dumps({"code": "site-a"})))
db.transaction(work)
PY
echo "PROJECT_ID=$PROJECT_ID"
```

### 5. The helpers (sign + deliver, poll, audit)

`fb_notify` signs a vendor payload with the delivered HMAC canonical string
`"<X-Galaxy-Timestamp>.<raw body>"` and POSTs it to the notifications route
(the test signing helper's shape — `tests/integration/test_appointment_flowback_dev.py`):

```bash
fb_notify() {  # usage: fb_notify '<json-payload>'
  python3 - "$1" <<'PY'
import hashlib, hmac, json, os, sys, time, urllib.request, urllib.error
body = sys.argv[1]
ts = str(int(time.time()))
sig = hmac.new(os.environ["FB_SECRET"].encode(), f"{ts}.{body}".encode(),
               hashlib.sha256).hexdigest()
req = urllib.request.Request(
    os.environ["HUB_URL"] + "/notifications/ext-sched", data=body.encode(),
    method="POST", headers={"Content-Type": "application/json",
                            "X-Galaxy-Signature": sig, "X-Galaxy-Timestamp": ts})
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        print(r.status, r.read().decode())
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode())
PY
}
export FB_SECRET HUB_URL

wait_appt() {  # usage: wait_appt <external-ref> — polls the PM list until it lands
  local ref="$1" deadline=$((SECONDS+240)) item
  while [ $SECONDS -lt $deadline ]; do
    item=$(curl -s "$PM_BASE/appointment?customerProjectId=$PROJECT_ID&limit=100" \
      -H "Authorization: Bearer $PM_TOKEN" \
      | python3 -c "import json,sys;print(json.dumps([i for i in json.load(sys.stdin) if i.get('sourceExternalRef')=='$ref']))")
    if [ "$item" != "[]" ]; then echo "$item" | python3 -m json.tool; return 0; fi
    sleep 6
  done
  echo "TIMEOUT — the appointment did not flow back within 240s"; return 1
}

fb_rejections() {  # the PM-side rejection audit (runbook §4)
  uv run python - <<'PY'
from galaxy_common import db
def work(conn):
    return conn.execute(
        "SELECT reason_code, source_external_ref, correlation_id, created_at "
        "FROM project_flowback_rejection ORDER BY created_at DESC LIMIT 10")
for r in db.transaction(work):
    print(r)
PY
}
```

## The demo

### Step 1 — The external tool books an appointment (signed delivery → accepted)

```bash
BOOK='{"eventId":"notif-demo-1","appointmentId":"ext-appt-demo-1","projectCode":"'"$PROJECT_ID"'","siteCode":"site-a","category":"siteSurvey","windowStart":"2027-02-10T09:00:00Z","windowEnd":"2027-02-10T11:00:00Z","changeType":"create","status":null}'
fb_notify "$BOOK"
```

**Expected:** `200 {"result": "accepted"}` — the hub authenticated the
delivery (HMAC, 5-minute window), mapped it through the **active** mapping,
committed the dedupe + audit + outbox rows in one transaction and published
exactly one `galaxy.integration-hub.AppointmentCreateEvent`
(`source = urn:galaxy:integration-hub`, extensions `systemid`/`externalid`/
`correlationid`, no `orderid`).

### Step 2 — It appears in the PM's view, without re-entry

```bash
wait_appt ext-appt-demo-1
```

**Expected:** the appointment with `source: "external"`, `sourceSystemId:
"ext-sched"`, `sourceExternalRef: "ext-appt-demo-1"`, the notification's
window (`2027-02-10T09:00:00+00:00` → `11:00:00+00:00`) and category
`siteSurvey` — alongside any natively booked appointments, under the same
scoping and the same `X-Total-Count`/`X-Result-Count` headers. The flowback
leg is asynchronous (bus → queue → consumer): typically sub-second, the helper
polls up to 240 s.

### Step 3 — The lifecycle flows back (confirm → reschedule → complete)

```bash
# Confirm (initialized → confirmed):
fb_notify '{"eventId":"notif-demo-2","appointmentId":"ext-appt-demo-1","projectCode":"'"$PROJECT_ID"'","siteCode":"site-a","category":"siteSurvey","windowStart":"2027-02-10T09:00:00Z","windowEnd":"2027-02-10T11:00:00Z","changeType":"update","status":"confirmed"}'
wait_appt ext-appt-demo-1 | python3 -c 'import json,sys; a=json.load(sys.stdin)[0]; print("status:", a["status"]); print("transitions:", json.dumps(a["transitions"], indent=1))'

# Reschedule WHILE CONFIRMED (the D7 bound — the native rule would refuse a
# confirmed reschedule with 409; the external system owns its own calendar):
fb_notify '{"eventId":"notif-demo-3","appointmentId":"ext-appt-demo-1","projectCode":"'"$PROJECT_ID"'","siteCode":"site-a","category":"siteSurvey","windowStart":"2027-02-12T09:00:00Z","windowEnd":"2027-02-12T11:00:00Z","changeType":"update","status":null}'
wait_appt ext-appt-demo-1 | python3 -c 'import json,sys; print("window:", json.load(sys.stdin)[0]["validFor"])'

# Complete (confirmed → completed):
fb_notify '{"eventId":"notif-demo-4","appointmentId":"ext-appt-demo-1","projectCode":"'"$PROJECT_ID"'","siteCode":"site-a","category":"siteSurvey","windowStart":"2027-02-12T09:00:00Z","windowEnd":"2027-02-12T11:00:00Z","changeType":"update","status":"completed"}'
wait_appt ext-appt-demo-1 | python3 -c 'import json,sys; a=json.load(sys.stdin)[0]; print("status:", a["status"]); print("last transition:", a["transitions"][-1])'
```

**Expected:** `confirmed` → the new window `2027-02-12` → `completed`. Each
applied state change appends a `{from, to, at, by}` entry to the `transitions`
log (`by: "system:ext-sched"`) and publishes one
`AppointmentStateChangeEvent` under the project-management source with the
**inbound event's correlation id carried** (one notification traces end to
end). The applied **reschedule publishes nothing** (a reschedule is not a
state change — the delivered native semantics).

### Step 4 — A duplicate delivery is acknowledged, not re-published

```bash
fb_notify "$BOOK"   # the identical booking body again (same signature)
wait_appt ext-appt-demo-1 | python3 -c 'import json,sys; print("records for ext-appt-demo-1:", len(json.load(sys.stdin)))'
```

**Expected:** `200 {"result": "duplicate"}` — the dedupe triple
`(system_id, external_ref, notification_id)` hits the unique key inside the
transaction; **no second event**, and the PM view still shows **exactly one**
record for `ext-appt-demo-1`.

### Step 5 — The refusals (each cleanly refused, one audited)

```bash
# (a) A notification for an UNKNOWN project — the hub accepts it (the hub does
# not resolve projects; that is the PM side's job), the PM rejects + audits:
fb_notify '{"eventId":"notif-demo-5","appointmentId":"ext-appt-unknown","projectCode":"proj-unknown","siteCode":"site-a","category":"siteSurvey","windowStart":"2027-02-10T09:00:00Z","windowEnd":"2027-02-10T11:00:00Z","changeType":"create","status":null}'
sleep 10; fb_rejections
# → a project_flowback_rejection row: reason_code=project-unresolvable,
#   correlation id; NO appointment is created (wait_appt ext-appt-unknown times out).

# (b) A BACKWARD transition on the completed record — refused + recorded:
fb_notify '{"eventId":"notif-demo-6","appointmentId":"ext-appt-demo-1","projectCode":"'"$PROJECT_ID"'","siteCode":"site-a","category":"siteSurvey","windowStart":"2027-02-12T09:00:00Z","windowEnd":"2027-02-12T11:00:00Z","changeType":"update","status":"confirmed"}'
sleep 10; fb_rejections
# → a state-transition-not-allowed row; the record stays completed
#   (wait_appt ext-appt-demo-1 still shows completed).

# (c) An UNASSIGNED PM — 403 with no data (the delivered Cedar row-filter,
#     zero new policy):
curl -s "$PM_BASE/appointment?customerProjectId=$PROJECT_ID" \
  -H "Authorization: Bearer $UNASSIGNED_PM_TOKEN" | python3 -m json.tool
# → 403 TMF Error, no appointment data.

# (d) A NATIVE edit of the external record — 409 (D8: the external system is
#     authoritative; commits nothing, publishes no event):
APPT_ID=$(curl -s "$PM_BASE/appointment?customerProjectId=$PROJECT_ID&limit=100" \
  -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c "import json,sys;print([i for i in json.load(sys.stdin) if i.get('sourceExternalRef')=='ext-appt-demo-1'][0]['id'])")
curl -s -X PATCH "$PM_BASE/appointment/$APPT_ID" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: fb-demo-d8-$(uuidgen)" \
  -d '{"status":"confirmed"}' | python3 -m json.tool
# → 409 StateConflict: "appointment is externally sourced (system 'ext-sched',
#   external reference 'ext-appt-demo-1'); the external system is authoritative".
```

One-liners for the auth refusals (optional):

```bash
# Unsigned delivery → 401 (nothing mapped, nothing published):
curl -s -X POST "$HUB_URL/notifications/ext-sched" \
  -H "Content-Type: application/json" -d "$BOOK" | python3 -m json.tool
# → 401 InvalidSignature / Unauthorized.

# Unknown system → 404 (nothing mapped, nothing published):
curl -s -X POST "$HUB_URL/notifications/no-such-system" \
  -H "Content-Type: application/json" -d "$BOOK" | python3 -m json.tool
# → 404 NotFound.
```

## Talking points

- **TMF standards end to end:** the external notification maps **into** the
  TMF646 appointment resource (no new TMF resource); the hub publishes the
  TMF646 event names `AppointmentCreateEvent` / `AppointmentStateChangeEvent`
  (hub as `source` disambiguates them from the PM's own); the PM list/get
  serve both sources through the unchanged TMF630 surface (same scoping, same
  headers, `fields=` unchanged).
- **Catalog-driven, config-only integration:** the whole path is data — a
  registry entry with an `inbound` declaration + a `notification` mapping.
  Activating a new mapping version takes effect on the very next delivery with
  **no deploy**; repointing the entry from simulator to live is one PATCH.
  New products need catalog data, not code.
- **Sync and async on every edge:** the hub ingress is synchronous HTTP (the
  external system owns its retries; a `503` converges on the dedupe branch);
  the flowback leg is asynchronous (bus → queue → consumer, DLQ after 5, the
  delivered redrive operator path). Three independent idempotency layers —
  the hub's dedupe triple, the consumer's `eventId` claim, the
  `(system, external ref)` match + unique backstop — make every re-delivery
  effect-free.
- **Live onboarding, no re-entry:** the appointment appears in the PM's single
  view the moment the external tool books it; reschedules, completions and
  cancellations flow back and update it live. The external system stays
  authoritative for its own appointments (native edits refused 409) — one
  writer per record, no split-brain.
- **Audited, never silent:** every notification is audited at the hub
  (`hub_notification`, payload hash only — never the body); every rejected
  flowback is audited at the PM (`project_flowback_rejection`, closed reason
  set); a quarantined outbox row trips the delivered sweeper alarm
  (`docs/runbooks/appointment-flowback.md`).

## Links

- Component docs: `services/integration-hub/README.md` › Inbound appointment
  notifications; `services/project-management/README.md` › Appointment flowback
- Runbook (DLQ redrive, `hub_outbox` quarantine, audit queries):
  `docs/runbooks/appointment-flowback.md`
- ADRs: `docs/adr/0030-hub-inbound-notifications-published-as-tmf646-events.md`,
  `docs/adr/0031-external-appointments-external-system-authoritative.md`
- Contracts: `contracts/openapi/integration-hub.yaml` (1.2.0),
  `contracts/asyncapi/integration-hub.yaml`,
  `contracts/openapi/project-management.yaml` (1.4.0)
- Change: `openspec/changes/archive/2026-12-28-add-appointment-flowback/` (proposal Demo story,
  design D1–D12, `factory/test-report.md`)