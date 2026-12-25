# Demo: add-notification-service — one event, directed attention

A viewer triggers a jeopardy condition on an in-flight order: within seconds
the assigned PM's notification list shows **"Jeopardy on order PO-…"** and an
email lands in the capture inbox — while the external messaging platform's
listener would receive the very same `PlanJeopardyRaisedEvent` (one event
stream feeding both internal and external comms; the external leg is out of
scope here, noted at step 3). A redelivery of the same event produces **no
duplicate**. The viewer then edits the notification rule through the API —
**no deploy** — and watches a failing email transport exhaust its bounded
retries, land in the operations failed-worklist, and recover through the
**audited resend**. The **at-risk rule ships enabled**: an
`PlanItemAtRiskRaisedEvent` for the same in-flight order notifies the assigned
PM as well (the at-risk *producer* remains `add-four-date-model`). A scheduled
deadline sweep notifies a task's owner once per due date; a second sweep is
silent.

The demo is a curl + AWS CLI walkthrough against the deployed dev environment
(~5 minutes). Every step below is one command with its expected result. The
same legs run as the operator smoke gate `scripts/smoke_notifications_deploy.py`
(the smoke script is parity-checked with the deployed API). The steps mirror
the task 9.3 real-AWS suite legs (`tests/integration/test_notifications_dev.py`)
— the suite is the authoritative oracle and runs after the deploy (task 11.1);
the deploy stage reconciles this script against dev (the notification deploy
had not run when this script was written).

## Setup (before the demo)

- Stacks deployed in order (`docs/runbooks/deploy-dev.md` §3q):
  `Galaxy-dev-Foundation`, `Galaxy-dev-Identity`,
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-ProductOrdering`, `Galaxy-dev-ProjectManagement`,
  `Galaxy-dev-IdentityAccess`, `Galaxy-dev-EmailCaptureSimulator`,
  `Galaxy-dev-Notifications`. The notifications stack's deploy-time CRs have
  run: 18 migrations, the **six seed rules**, the three component-scoped hub
  listener registrations.
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
  — needed for the event-publish and secret-read legs.
- Two access tokens (the delivered identity machinery):
  - `ADMIN_TOKEN` — the `galaxy-admin` user (passes both Cedar gates; admins
    ride the rule-management and operations surfaces);
  - `PM_TOKEN` — the `galaxy-pm` user, assigned to **customer-a**.
- **The PM's email must be on file in identity-access** (the resolution reads
  emails from the identity-access `user` resource only — never Cognito
  attributes). The deploy stage seeds the fixture users with emails (board
  m-1876); verify with `GET {IdentityApiUrl}/tmf-api/identityAccessManagement/v1/user/{pm-sub}`
  as admin — the `email` field must be non-empty, or the email legs below
  have nothing to capture (the notification itself is still in-app only, by
  design: a recipient without an email gets no send, no record, not a
  failure). Capture it as `PM_EMAIL`.
- Shorthand for the endpoints (from `infra/cdk-outputs.dev.json`):

  ```bash
  NOTIF_URL=$(python3 -c 'import json;print(json.load(open("infra/cdk-outputs.dev.json"))["Galaxy-dev-Notifications"]["ApiEndpoint"])')
  NOTIF_BASE="$NOTIF_URL/tmf-api/notificationManagement/v1"
  CAPTURE_URL=$(python3 -c 'import json;print(json.load(open("infra/cdk-outputs.dev.json"))["Galaxy-dev-EmailCaptureSimulator"]["ApiEndpoint"])')
  EVENT_BUS=$(python3 -c 'import json;print(json.load(open("infra/cdk-outputs.dev.json"))["Galaxy-dev-EventHub"]["EventBusName"])')
  PM_URL=$(python3 -c 'import json;print(json.load(open("infra/cdk-outputs.dev.json"))["Galaxy-dev-ProjectManagement"]["ApiEndpoint"])')
  PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
  # The capture API is API-key authenticated (the key lives only in Secrets
  # Manager — read it at run time, never hard-code it):
  CAPTURE_KEY=$(aws secretsmanager get-secret-value \
    --secret-id galaxy/dev/email-capture-simulator/api-key \
    --profile aws-toolkit --region us-east-2 --query SecretString --output text)
  # Publish a CloudEvents envelope JSON file on the platform bus (boto3 —
  # the AWS CLI put-events call rejects the --entries + --event-bus-name
  # combination; the same call ships in scripts/smoke_notifications_deploy.py):
  publish_envelope() {
    AWS_PROFILE=aws-toolkit python3 -c 'import json,sys,boto3; e=json.load(open(sys.argv[1])); r=boto3.client("events",region_name="us-east-2").put_events(Entries=[{"EventBusName":sys.argv[2],"Source":e["source"],"DetailType":e["detail-type"],"Detail":json.dumps(e["detail"])}]); assert not r.get("FailedEntryCount"), r; print("published", e["id"])' "$1" "$2"
  }
  ```

- **An in-flight order for customer-a** (the jeopardy event's `orderid` —
  recipient resolution walks order → customer → PM assignment). Reuse one
  from an earlier demo, or create one through the CPQ simulator (the
  change-#6 demo setup): submit the happy template, capture the printed
  `ORDER_ID`.
- **Reset the capture inbox** (the deterministic seed for the demo):

  ```bash
  curl -s -X POST "$CAPTURE_URL/_sim/email/reset" \
    -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-reset-$(uuidgen)"
  ```

  **Expected:** `{"status": "reset", "defaultScenario": "happy"}`.

## Steps and expected results

### 1. The seeded rules — notification policy is data (0:30)

```bash
curl -s "$NOTIF_BASE/notificationRule?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import json,sys; [print(r["name"], r["category"], r["channels"], r["recipientSpecifiers"], "enabled=" + str(r["enabled"])) for r in json.load(sys.stdin)]'
```

**Expected:** exactly the six seed rules, **all `enabled=True`** —
`jeopardy-project-pm`, `milestone-reached-project-pm`,
`po-sent-order-operations` (the only seeded rule with the **email** channel;
recipient specifier `role:orderOperations` — the delivered TMF role name,
matched exactly), `task-due-owner`, `task-overdue-owner` (both
in-app only — the `taskOwner` specifier never carries an email) and
`at-risk-placeholder` (**enabled**, event type `PlanItemAtRiskRaisedEvent`,
recipient `projectPm`).

**Talking point:** every notification on this platform is a DSQL rule row —
adding, changing or enabling one is configuration, not code. The at-risk rule
ships **enabled** now and consumes `PlanItemAtRiskRaisedEvent`; the at-risk
event's **producer** remains the four-date model (`add-four-date-model`).
Recipient specifiers name the delivered TMF role (`role:orderOperations`) or
a resolution kind (`projectPm`, `taskOwner`, `user:<id>`), so audience changes
are data too.

### 2. Edit a rule — no deploy (0:30)

The seeded jeopardy rule is in-app only. Add the email channel through the
API:

```bash
RULE_ID=$(curl -s "$NOTIF_BASE/notificationRule?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import json,sys; print([r for r in json.load(sys.stdin) if r["name"]=="jeopardy-project-pm"][0]["id"])')
curl -s -X PATCH "$NOTIF_BASE/notificationRule/$RULE_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: demo-patch-$(uuidgen)" \
  -d '{"channels": ["in-app", "email"]}' | python3 -m json.tool
```

**Expected:** `200` with `"channels": ["in-app", "email"]`. The edit takes
effect for the **next** event — the consumer loads enabled rules per batch,
no cache, no deploy (design D8). Every rule write is audit-logged (operator,
rule id, changed field **names** only — never values). The same PATCH could
change `recipientSpecifiers` — e.g. adding `{"kind": "role", "value":
"orderOperations"}` notifies every holder of the delivered `orderOperations`
TMF role (the seeded `po-sent-order-operations` rule already carries it).

### 3. Trigger jeopardy — in-app + captured email within seconds (1:15)

Publish a `PlanJeopardyRaisedEvent` for the in-flight order on the platform
bus (the same envelope orchestration publishes; the hub's delivery rule
routes it to the notifications queue):

```bash
EVENT_ID="ev-demo-jeopardy-$(uuidgen)"; CORR_ID="corr-demo-$(uuidgen)"; AT=$(python3 -c 'from datetime import datetime,timezone; print(datetime.now(timezone.utc).isoformat())')
cat > /tmp/jeopardy.json <<EOF
{"version": "0", "id": "$EVENT_ID", "detail-type": "galaxy.orchestration.PlanJeopardyRaisedEvent",
 "source": "urn:galaxy:orchestration", "region": "us-east-2", "time": "$AT",
 "detail": {"specversion": "1.0", "id": "$EVENT_ID", "source": "urn:galaxy:orchestration",
  "type": "galaxy.orchestration.PlanJeopardyRaisedEvent", "subject": "pi-1",
  "datacontenttype": "application/json", "correlationid": "$CORR_ID", "orderid": "$ORDER_ID",
  "data": {"eventId": "$EVENT_ID", "eventTime": "$AT", "eventType": "PlanJeopardyRaisedEvent",
   "correlationId": "$CORR_ID", "event": {"planItem": {"id": "pi-1", "orderId": "$ORDER_ID"}}}}}
EOF
publish_envelope /tmp/jeopardy.json "$EVENT_BUS"
```

Then watch both surfaces (the propagation bound is p95 ≤ 30 s — event
published → notification created; email and live announcements run **after**
the commit, outside the bound):

```bash
# The PM's in-app notification:
curl -s "$NOTIF_BASE/notification?unread=true&category=jeopardy" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; [print(n["title"], "|", n["body"], "|", n.get("emailDelivery")) for n in json.load(sys.stdin)]'
# The captured email:
curl -s "$CAPTURE_URL/v1/emails?to=$PM_EMAIL" -H "X-Api-Key: $CAPTURE_KEY" \
  | python3 -c 'import json,sys; [print(e["subject"], "|", e["body"], "|", e["correlationId"]) for e in json.load(sys.stdin)]'
```

**Expected:** the PM's list shows **"Jeopardy on order $ORDER_ID"** (the
rendered template — stored rendered, never re-rendered), with the
`emailDelivery` summary reading `sent`; the capture inbox holds the email
with the same subject and a body carrying the correlation id. The recipient
resolved at **event time**: order → customer-a → the **currently assigned**
PM (reassign the PM mid-flight and the next event notifies the new one — no
cached roster).

**Talking points:** one event stream — the external messaging platform
(TMF681, out of scope) registers as any other hub listener and receives the
very same event; the two announcements (`NotificationCreateEvent`,
`NotificationStateChangeEvent`) leave through the transactional outbox, so
connected Studio/Portal views update live without polling. The
`correlationid` follows the event → notification row → captured email end to
end.

### 4. At-risk event — the enabled at-risk rule fires (0:30)

The seeded `at-risk-placeholder` rule is enabled on
`PlanItemAtRiskRaisedEvent` (producer ownership stays with
`add-four-date-model`; here the demo publishes the same envelope
orchestration will emit). Publish it for the same in-flight order and read
the assigned PM's at-risk notification:

```bash
AT_RISK_EVENT_ID="ev-demo-atrisk-$(uuidgen)"; AT_RISK_CORR_ID="corr-demo-atrisk-$(uuidgen)"; AT2=$(python3 -c 'from datetime import datetime,timezone; print(datetime.now(timezone.utc).isoformat())')
cat > /tmp/at-risk.json <<EOF
{"version": "0", "id": "$AT_RISK_EVENT_ID", "detail-type": "galaxy.orchestration.PlanItemAtRiskRaisedEvent",
 "source": "urn:galaxy:orchestration", "region": "us-east-2", "time": "$AT2",
 "detail": {"specversion": "1.0", "id": "$AT_RISK_EVENT_ID", "source": "urn:galaxy:orchestration",
  "type": "galaxy.orchestration.PlanItemAtRiskRaisedEvent", "subject": "pi-2",
  "datacontenttype": "application/json", "correlationid": "$AT_RISK_CORR_ID", "orderid": "$ORDER_ID",
  "data": {"eventId": "$AT_RISK_EVENT_ID", "eventTime": "$AT2", "eventType": "PlanItemAtRiskRaisedEvent",
   "correlationId": "$AT_RISK_CORR_ID", "event": {"planItem": {"id": "pi-2", "orderId": "$ORDER_ID"}}}}}
EOF
publish_envelope /tmp/at-risk.json "$EVENT_BUS"
sleep 5
curl -s "$NOTIF_BASE/notification?category=at-risk" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; [print(n["title"], "|", n["body"], "|", n["orderId"], "|", n["sourceEventId"]) for n in json.load(sys.stdin) if n["sourceEventId"]=="'"$AT_RISK_EVENT_ID"'"]'
```

**Expected:** the assigned PM has **"At-risk item on order $ORDER_ID"** — an
in-app notification whose `orderId` is the order and whose `sourceEventId` is
the published event id, within the p95 ≤ 30 s bound (the at-risk rule is
in-app only). No email leg for this category.

**Talking point:** at-risk is delivered now — the rule is enabled on
`PlanItemAtRiskRaisedEvent` and consumed through the orchestration listener
registration, while the four-date model (`add-four-date-model`) remains the
event's producer. The rule name `at-risk-placeholder` is kept stable as the
idempotent seed natural key.

### 5. Redelivery — no duplicate (0:30)

Re-publish the **same** envelope (same `eventId`) — exactly what SQS
redelivery does after a crash:

```bash
publish_envelope /tmp/jeopardy.json "$EVENT_BUS"
sleep 5
curl -s "$NOTIF_BASE/notification?category=jeopardy" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print(sum(1 for n in json.load(sys.stdin) if n["sourceEventId"]=="'"$EVENT_ID"'"))'
```

**Expected:** `1` — the redelivery acks on the dedup marker (and the DSQL
unique key `(source_event_id, recipient_user_id, channel)` is the
authoritative guarantee even when the marker is absent). Two layers, one
notification.

### 6. Failing transport → failed worklist → audited resend (1:00)

Script the capture simulator to reject every send, then trigger a fresh
jeopardy event:

```bash
curl -s -X POST "$CAPTURE_URL/_sim/email/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: demo-reject-$(uuidgen)" \
  -d '{"scenario": "reject-all"}'
# Re-run the step-3 EVENT_ID/CORR_ID export + the heredoc (a NEW eventId —
# the dedup would ack a repeat), then publish it with
#   publish_envelope /tmp/jeopardy.json "$EVENT_BUS"
# and list the failed deliveries:
curl -s "$NOTIF_BASE/notificationDelivery?state=failed&limit=100" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import json,sys; [print(d["id"], d["state"], d["lastError"], len(d["attempts"])) for d in json.load(sys.stdin)]'
```

**Expected:** the consumer's **3 bounded attempts** (≈1 s/2 s backoff, each
recorded as an attempt row) exhaust; the delivery record is `failed` with the
last error — **no further automatic attempts** (the in-app notification and
its announcement are already committed; the propagation bound is unaffected).
Flip the scenario back and resend through operations:

```bash
curl -s -X POST "$CAPTURE_URL/_sim/email/config" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: demo-happy-$(uuidgen)" \
  -d '{"scenario": "happy"}'
DELIVERY_ID=<the failed delivery id from the list above>
curl -s -X POST "$NOTIF_BASE/notificationDelivery/$DELIVERY_ID/resend" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Idempotency-Key: demo-resend-$(uuidgen)" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["state"], [(a["kind"], a.get("operatorUserId")) for a in d["attempts"]])'
```

**Expected:** `sent`, and the attempt history carries the `resend` row with
the **operator user id and time** (the audit). A resend on a `sent` or
`pending` record is refused `409 AlreadySent`/`NotResendable`; a resend whose
transport still fails returns `200` with the record still `failed` + the new
error (the command succeeded; the send didn't).

**Talking point:** retries are layered, never doubled — the consumer's SQS
redrive owns event delivery, the bounded in-invocation attempts own the
transport, and the failed-worklist + audited resend owns human recovery. A
crash between commit and send can never strand a delivery: the bounded
recovery sender re-sends stranded `pending` rows on redelivery/sweep re-run
(RC-N2).

### 7. The deadline sweep — once per due date (0:45)

No upstream event exists for "a task is due" (deadlines are properties, not
state changes), so the service owns a scheduled sweep. Put a task in its
due-date window (the rule's window is 3 days) and trigger a run:

```bash
PROJECT_ID=$(curl -s "$PM_BASE/customerProject?customerExternalId=customer-a" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
DUE=$(python3 -c 'from datetime import datetime,timezone,timedelta; print((datetime.now(timezone.utc)+timedelta(days=2)).replace(hour=0,minute=0,second=0,microsecond=0).isoformat())')
curl -s -X POST "$PM_BASE/projectTask" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: demo-task-$(uuidgen)" \
  -d "{\"customerProjectId\": \"$PROJECT_ID\", \"title\": \"Demo due task\", \"status\": \"open\", \"owner\": \"<pm-sub>\", \"dueDate\": \"$DUE\"}" > /dev/null
curl -s -X POST "$NOTIF_BASE/deadlineSweep" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Idempotency-Key: demo-sweep-$(uuidgen)" -w '\n%{http_code}\n'
sleep 10
curl -s "$NOTIF_BASE/notification?category=task-due" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; [print(n["title"], "|", n["body"]) for n in json.load(sys.stdin)]'
# A second sweep is silent (the checkpoint):
curl -s -X POST "$NOTIF_BASE/deadlineSweep" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Idempotency-Key: demo-sweep2-$(uuidgen)" -w '\n%{http_code}\n' > /dev/null
sleep 10
curl -s "$NOTIF_BASE/notification?category=task-due" -H "Authorization: Bearer $PM_TOKEN" \
  | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'
```

**Expected:** the trigger answers `202` (a run already in flight answers
`429 SweepAlreadyRunning`); the PM's list shows **"Task due: Demo due task"**
(in-app only — the `taskOwner` specifier carries no email); the second sweep
notifies **nothing new** — the final count equals the count before it (the
checkpoint unique on `(task_id, category, due_date)` is the once-per-due-date
guarantee, UTC day boundary). Editing the task's due date is a **new key**
and re-opens notification naturally. Checkpoints are exempt from age-based
retention — a 12-month order never re-notifies.

### 8. Wrap-up (0:15)

- **In-app only, by design:** a recipient without an email on file (the
  `pm-noemail` fixture) gets the in-app notification — no send, no delivery
  record, not a failure.
- **Scoping:** another user's notification id is a `404` indistinguishable
  from missing — the recipient is always the verified token subject; the
  `list_my_notifications` MCP tool (the agents' "what needs my attention?"
  surface) maps to the same owner-scoped endpoint, so a filter naming another
  user can only ever return the caller's rows. The gateway registration and
  the agent eval cases land with roadmap #8/#13.
- **At-risk:** seeded **enabled** on `PlanItemAtRiskRaisedEvent` (step 4) —
  the notifications service consumes the event now; orchestration / the
  four-date model (`add-four-date-model`) remains the event's producer.

## Talking points (recap)

1. **TMF standards** — TMF630-style rule/notification resources
   (`Idempotency-Key`, paging headers, merge-patch, TMF `Error`), TMF688
   hub/listener consumption, the CloudEvents envelope convention.
2. **Catalog/rules-driven, not code-driven** — six seeded rules, all enabled
   (including the at-risk rule on `PlanItemAtRiskRaisedEvent`, producer owned
   by `add-four-date-model`; PO-sent to `role:orderOperations`); a PATCH
   changes the next event with no deploy; new products/categories are data.
3. **Sync + async on every edge** — REST commands **and** the async
   rule-command queue share one idempotent handler and one Cedar decision.
4. **Reliability by construction** — two-layer dedup (skip-cache marker +
   authoritative unique key), the transactional outbox, bounded retries with
   human recovery, checkpointed sweeps.
5. **One event stream, two audiences** — internal notifications here; the
   external messaging platform (TMF681) consumes the same events, out of
   scope by design.