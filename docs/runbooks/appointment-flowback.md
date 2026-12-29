# Runbook: appointment flowback operations

Operates the appointment-flowback path delivered by
`add-appointment-flowback` (OM-PM-51): the integration hub's inbound
notification ingress (`POST /notifications/{systemId}` → one TMF646-named
event per accepted notification, ADR-0030) and project-management's flowback
consumer (hub events → the single appointment view, ADR-0031).

Two operational surfaces, both delivered:

1. **Flowback DLQ redrive** — the bus side: a flowback message that failed
   transiently 5 times parks in the flowback DLQ; the delivered operator path
   is the event-hub dead-letter API (the Studio operations-cockpit surface).
2. **`hub_outbox` quarantine redrive** (threat-model tm-4 / task 8.5) — the
   hub side: an accepted notification's event that failed 5 consecutive
   sweeper attempts is quarantined; how to spot it, why re-deliveries ack
   `200 duplicate` while the row stays unpublished, and how to redrive it.

Component behaviour is documented in the component READMEs:
`services/integration-hub/README.md` › Inbound appointment notifications and
`services/project-management/README.md` › Appointment flowback.

## 0. Prerequisites

- Stacks deployed (`docs/runbooks/deploy-dev.md`): `Galaxy-dev-IntegrationHub`
  (notifications route + migrations 0016–0023) and
  `Galaxy-dev-ProjectManagement` (flowback queue + DLQ + consumer + second
  hub registration + migrations 0115–0121), plus `Galaxy-dev-EventHub` with
  `hub_outbox` in the sweeper's `GALAXY_OUTBOX_TABLES`.
- Endpoints and tokens (same pattern as the other runbooks):

  ```bash
  EH_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-EventHub']['EventHubApiUrl'])")
  HUB_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IntegrationHub']['ApiUrl'])")
  EH_BASE="$EH_URL/tmf-api/event/v4"

  WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")
  ADMIN_PASSWORD=$(aws secretsmanager get-secret-value \
    --secret-id galaxy/dev/identity/admin-user-password \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  ADMIN_TOKEN=$(aws cognito-idp initiate-auth \
    --auth-flow USER_PASSWORD_AUTH --client-id "$WEB_CLIENT_ID" \
    --auth-parameters USERNAME=galaxy-admin,PASSWORD="$ADMIN_PASSWORD" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2)
  # The order-operations role carries the eventOperator policy
  # (listDeadLetter / retrieveDeadLetter / redriveDeadLetter); admin rides the
  # delivered adminFullAccess blanket. Both work below.
  ```

- DSQL admin access for the audit queries in §4 (the dev-suite pattern:
  `GALAXY_DSQL_HOST` from the Foundation stack's `DsqlClusterEndpoint`
  output, `GALAXY_DSQL_REGION=us-east-2`, `GALAXY_DSQL_USER=admin`, IAM auth
  via the DSQL connector — `galaxy_common.db`).

## 1. Spotting a flowback problem

| Signal | Where | Meaning |
|---|---|---|
| `FlowbackOutcomes` metric (namespace `Galaxy`) | the flowback consumer's structured logs / CloudWatch | per-message outcome (`processed` / `duplicate` / `rejected-*` / `failed-transient`) |
| DLQ depth > 0 | `galaxy-eventhub-project-management-flowback-dlq` | messages exhausted 5 receive attempts — §2 |
| Alarm `galaxy-dev-eventhub-sweeper-publish-failures` in ALARM | CloudWatch (alarm on the `PublishFailures` metric, `Sum >= 1` over 5 min) | a persistent publish failure in **any** registered outbox table — including `hub_outbox` (tm-4/8.5: the alarm is dimensionless and table-agnostic) — §3 |
| `QuarantinedRows` metric + ERROR log `outbox row quarantined after 5 failed attempts (TM-06)` | the event-hub sweeper's logs (carries `table` + `row_id`) | a specific outbox row is quarantined — §3 |
| `rejected-*` outcomes with reason codes | `project_flowback_rejection` (§4) | permanent rejections — audited, acked, **never** in the DLQ |

A message reaches the DLQ only on **transient** failures (DSQL/OCC
exhaustion, publish-secret unavailability). Permanent outcomes — malformed
envelopes, unresolvable projects/sites, disallowed transitions — are acked and
audited in `project_flowback_rejection`; they never retry into a double
effect and never dead-letter.

## 2. Flowback DLQ redrive (the delivered operator path)

The dead-letter view is **live, not an index**: list/inspect receive
without deleting across the active registrations' DLQs. The resource id is
the SQS **`MessageId`** (preserved when SQS moves a message to a standard-queue
DLQ); the envelope `eventId` travels in the body and is recorded in the
redrive audit, but is not the lookup key.

```bash
# 1. List the flowback consumer's dead letters (consumerId filter):
curl -s "$EH_BASE/deadLetter?consumerId=project-management-flowback" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool

# 2. Inspect one message (body, receive count, first-receive time):
curl -s "$EH_BASE/deadLetter/<MessageId>" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | python3 -m json.tool

# 3. Redrive it (Idempotency-Key REQUIRED — the command is idempotent via
#    the gateway; the message is SendMessage'd back to the SOURCE queue
#    (the receive counter restarts) and DeleteMessage'd from the DLQ, then
#    audited in event_redrive_audit (outcome=redriven, operator subject)):
curl -s -X POST "$EH_BASE/deadLetter/<MessageId>/redrive" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Idempotency-Key: fb-redrive-$(uuidgen)" | python3 -m json.tool
# → 200 {messageId, consumerId, eventId, redrivenAt}
```

**Why a redrive is safe (three layers):**

- the consumer **releases** its dedupe claim on a transient failure *before*
  raising — so a post-fix redrive finds no claim and **reprocesses** (this is
  the designed behaviour, not a gap);
- reprocessing is effect-free against already-applied facts: the consumer
  dedupes on `eventId`, matches appointments by
  `(source_system_id, source_external_ref)` (match-first — a re-sent create
  updates the one record), and the unique index on that pair is the backstop;
- the rejection audit's unique `event_id` key refuses a second rejection row
  for the same event if a redrive ever slips past the claim TTL.

**Operational rule (TM-07): redrive within 7 days** of the message
dead-lettering. The dedupe claim TTL is 7 days but the DLQ retention is 14 —
a redrive after day 7 finds no claim and the consumer would re-apply the
effect (accepted for the showcase; the flowback policy's forward-only machine
and the match-first ingestion contain the blast radius: a re-applied create is
a no-op duplicate, a re-applied state change is a no-op).

A redrive failure after the receive audits `outcome=failed` → `503`; the
message stays in the DLQ (the receive visibility expires and it returns).
Unknown `MessageId` → `404 NotFound`, nothing touched.

**Raw-SQS fallback** (only if the event-hub API itself is down): receive from
`galaxy-eventhub-project-management-flowback-dlq` with
`aws sqs receive-message --profile aws-toolkit --region us-east-2`, then
`send-message` the body + attributes back to
`galaxy-eventhub-project-management-flowback` and `delete-message` from the
DLQ. The API path above is the delivered, audited one — prefer it.

## 3. `hub_outbox` quarantine redrive (tm-4 / task 8.5)

**Background.** The hub's accept transaction commits the `hub_notification`
audit row **and** the `hub_outbox` row in one DSQL transaction, then publishes
immediately. If the immediate publish fails, the route answers `503`
(retryable) and the event-hub **sweeper** (EventBridge Scheduler, `rate(1
minute)`, `GALAXY_OUTBOX_TABLES` includes `hub_outbox` — config only, zero
event-hub code change) republishes the unpublished row within ~60–120 s.
After **5 consecutive failed attempts** the row is **quarantined** in
`event_sweep_state` and the eligibility query excludes it from further sweeps
(starvation closed).

**How to spot a quarantined row:**

```sql
-- DSQL (admin): every quarantined hub_outbox row with its attempt count and
-- the truncated last error (never the payload or a secret):
SELECT outbox_table, row_id, attempts, first_failed_at, last_failed_at, last_error
FROM event_sweep_state
WHERE outbox_table = 'hub_outbox' AND quarantined;
```

Plus the delivered alarms/metrics (tm-4 evidence — the alarm construction is
table-agnostic per m-1952, so it covers `hub_outbox` with no per-table
allowlist):

- alarm **`galaxy-dev-eventhub-sweeper-publish-failures`** — on the
  `PublishFailures` metric (namespace `Galaxy`, `Sum >= 1` over 5 min,
  dimensionless: absence is the healthy state);
- the **`QuarantinedRows`** metric + the ERROR log
  `outbox row quarantined after 5 failed attempts (TM-06)` carrying the
  `table` and `row_id`.

**Why re-deliveries ack `200 duplicate` while the row stays unpublished.**
The dedupe row (`hub_notification`) was committed in the winning transaction,
so an identical re-delivery hits the unique triple, rolls back, runs the
dedupe-hit branch (best-effort single republish of the unpublished row —
which fails while the defect persists) and answers `200 {result: duplicate}`
**unconditionally**: the notification is durably accepted, so a 5xx would push
the external system into a retry loop against a committed fact. The external
system therefore sees success while the event is stuck off the bus — the
quarantine residual is surfaced by the alarm/metric/ERROR log, never silent.
(The hub's own `hub_notification` audit links `event_id` → the outbox row, so
you can always trace a stuck event back to its delivery.)

**How to redrive:**

1. **Fix the root cause first.** A quarantined row fails `validate_envelope`
   or the publish boundary on every attempt — a persistently failing row is a
   defect (malformed envelope, boundary outage, secret problem), not a retry
   problem. The sweeper re-runs the full boundary validation (rules 0–6 incl.
   the secrets guard) per row before each put.
2. **Clear the row's sweep state** so the next sweep re-eligibilizes it.
   There is no un-quarantine API — the sweeper's own success path deletes the
   state row, so the operator path is the same delete (DSQL admin):

   ```sql
   DELETE FROM event_sweep_state
   WHERE outbox_table = 'hub_outbox' AND row_id = '<row-id>';
   ```

3. **The sweeper republishes within ~60–120 s** (eligibility:
   `published_at IS NULL AND created_at < now() - 60s`, no quarantine state).
   A rare double-publish is effect-free — consumers dedupe on `eventId`.
4. **Verify:** the row's `published_at` is set, the alarm returns to OK, and
   the appointment appears in the PM view (§4's rejection/audit queries show
   the consumer ingested it).

A row whose envelope can never pass validation stays quarantined until the
data or code defect is fixed — that is the intended containment (one bad row
never starves the table's other rows).

## 4. Audit tables and diagnostics

**Hub side — `hub_notification`** (append-only; every received notification
with its outcome):

```sql
-- Recent deliveries for a system (accepted / rejected_mapping):
SELECT outcome, event_type, external_ref, notification_id, event_id,
       correlation_id, received_at
FROM hub_notification
WHERE system_id = 'ext-sched'
ORDER BY received_at DESC
LIMIT 50;

-- Rejected deliveries — mapping failure or closed-model validation failure
-- (including a malformed participant/place shape, refused at ingress):
-- external_ref/notification_id are NULL on rejected rows — every rejected
-- delivery appends its own row:
SELECT payload_hash, correlation_id, received_at
FROM hub_notification
WHERE system_id = 'ext-sched' AND outcome = 'rejected_mapping'
ORDER BY received_at DESC;
```

`payload_hash` is the SHA-256 of the raw body — it proves *which* payload was
accepted/rejected without storing customer data (the body is never stored or
logged).

**PM side — `project_flowback_rejection`** (append-only; permanent rejections):

```sql
-- Rejections by reason (closed set: project-unresolvable,
-- site-unresolvable, initial-state-not-allowed,
-- state-transition-not-allowed, terminal-reschedule-not-allowed,
-- payload-invalid):
SELECT reason_code, count(*) AS n, max(created_at) AS latest
FROM project_flowback_rejection
GROUP BY reason_code ORDER BY n DESC;

-- One rejection end to end (the correlation id ties it to the consumer logs
-- and the hub's audit row):
SELECT source_system_id, source_external_ref, customer_project_id, event_id,
       reason_code, reason_message, correlation_id, created_at
FROM project_flowback_rejection
ORDER BY created_at DESC
LIMIT 20;
```

**The appointment view itself:** `GET {PM_URL}/tmf-api/projectManagement/v5/appointment?customerProjectId=<id>`
with a PM token — external rows carry `source: "external"`, `sourceSystemId`,
`sourceExternalRef` alongside native rows (same scoping, same headers).

## 5. Related operations

- **Fix a notification mapping without a deploy:** create a new version
  (`POST {HUB_URL}/tmf-api/integrationHubManagement/v5/mapping/{id}/versions`,
  `Idempotency-Key` required) and activate it
  (`POST .../mapping/{id}/activate`, from `proposed` only). The route resolves
  the **active** version with no cache — the newly activated version governs
  the very next delivery.
- **Repoint a registry entry from simulator to live:** one PATCH on the
  registry entry — the delivered live-onboarding path
  (`docs/runbooks/intake-routing-and-agreement.md`). The notifications route
  reads the registry per delivery (no cache), so the repoint takes effect on
  the next delivery.
- **Retire a system's notification channel:** remove the `inbound`
  declaration (PATCH the entry — `inbound` is replaced wholesale). Deliveries
  to the system then answer `404 NotFound` (no declaration), nothing mapped,
  nothing published.
- **Consumer health:** the flowback consumer is a plain ESM-backed Lambda —
  its errors surface as `FlowbackOutcomes` `failed-transient` outcomes and
  DLQ depth (§1). There is no scheduled sweep of its own; the sweeper covers
  only the outbox tables.

## Links

- Component docs: `services/integration-hub/README.md` › Inbound appointment
  notifications (ADR-0030); `services/project-management/README.md` ›
  Appointment flowback (ADR-0031)
- ADRs: `docs/adr/0030-hub-inbound-notifications-published-as-tmf646-events.md`,
  `docs/adr/0031-external-appointments-external-system-authoritative.md`
- Dead-letter API: `services/event-hub/README.md` › Dead letters (list /
  inspect / redrive); contract `contracts/openapi/event-hub.yaml`
- Sweeper + quarantine: `services/event-hub/README.md` › Outbox sweeper;
  alarm construction `infra/lib/event-hub-stack.ts` (tm-4 comment)
- Demo: `docs/demo/add-appointment-flowback.md`
- Change: `openspec/changes/archive/2026-12-28-add-appointment-flowback/` (proposal, design
  D1–D12, `factory/test-report.md`, `factory/review-code.md`)