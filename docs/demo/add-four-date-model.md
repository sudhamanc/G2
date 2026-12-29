# Demo: add-four-date-model — four dates, derived risk and the PM override

**Consolidation roadmap row 3** (OM-PM-60, OM-PM-61, OM-PM-62, OM-PM-65,
OM-FAL-03; change `add-four-date-model`). One in-flight order now carries the
**four dates** — `requestedDate`, `committedDate` (the FOC), `forecastDate`
(computed) and `actualDate` (recorded at completion) — with the **SLA basis**
and its source (`committed` or `leadTimeFallback`). At-Risk is strict
`forecast > committed` by default, a configurable at-risk window is available
with no deploy, and **Overdue is derived, never entered**. Order operations
sets the committed date through a TMF622 merge-patch that publishes one
`ProductOrderAttributeValueChangeEvent`; orchestration and project-management
refresh the order's items, site services and milestones **without a rebuild**
and announce transitions once. A PM overrides a forecast with a mandatory
reason (derived status recalculates); clearing restores the computed forecast.
The 5-minute sweeper/evaluator cadence and exact single-resource reads are
shown side by side.

The demo is a curl walkthrough against the deployed dev environment (~5
minutes). Every step below is one command with its expected result.

> **Status note (docs stage).** The behaviour is delivered by the build stage
> and pinned by the delivered component suites and the six updated contracts
> (`contracts/openapi/{product-ordering,orchestration,project-management}.yaml`,
> `contracts/asyncapi/{product-ordering,orchestration,project-management}.yaml`).
> **Pending:** the test-stage suites (tasks 6.1–6.4: contract, local
> integration, end-to-end and security), both reviews, and the operator-gated
> dev deploy with smoke checks. This script is written against the delivered
> contracts and code; reconcile the seed order ids, dates and stack names
> against dev at the deploy stage.

## The date map (spec sample)

All dates in the inference below use tz-aware UTC instants; a lead time adds
`timedelta(days=N)` and every comparison is strict (`>`). The acceptance
anchor is the UTC calendar date of the order's `creationDate` at 00:00:00Z.
Live dev computes the same formulas from the demo order's `creationDate` —
the spec's fixed sample (accepted **2027-01-15**) gives:

| Date | Value | Rule |
|---|---|---|
| requested | 2027-03-31 | the order's `requestedCompletionDate` — informational, **never** the SLA basis |
| lead time | 14 days | `defaultLeadTimeDays`, snapshotted at plan build / project ensure |
| fallback SLA basis (product A) | 2027-01-29 | acceptance + 14 days, `slaBasisSource: "leadTimeFallback"` |
| dependent product B (`reliesOn` A) | forecast 2027-02-12 | `max(acceptance, A effective completion) + 14 days` |
| site lead time / site fallback basis | 28 days / 2027-02-12 | longest path over `reliesOn`/`dependsOn` |
| committed (FOC) | 2027-02-20 | `expectedCompletionDate` set by order operations; `slaBasisSource: "committed"` |
| At-Risk sample | forecast 2027-02-25 vs basis 2027-02-20 | strict `forecast > basis` → `derivedStatus: "atRisk"` |
| late completion | A completes 2027-02-20 → B forecast 2027-03-06 | slippage recomputes downstream forecasts |
| PM override | 2027-02-05 vs basis 2027-02-20 | override is the effective forecast → `derivedStatus: "onTrack"` |
| overdue | read at 2027-02-21 00:00:00Z | `now > basis` and incomplete → `derivedStatus: "overdue"`, never `atRisk` |
| actual | completion at 2027-02-22 → `actualDate` 2027-02-22 | `forecastDate` equals `actualDate`; `derivedStatus: "complete"` |

```mermaid
flowchart LR
    OPS["Order operations<br/>PATCH expectedCompletionDate"] --> PO["product-ordering<br/>order + outbox"]
    PO -->|ProductOrderAttributeValueChangeEvent| HUB["event-hub"]
    HUB --> COORD["orchestration coordinator<br/>committed/requested refresh, derived evaluation"]
    HUB --> PMC["project-management consumer<br/>site service, site, milestone recompute"]
    COORD -->|PlanItemDateChangeEvent<br/>PlanItemAtRiskRaised/ClearedEvent| HUB
    COORD -->|PlanItemAtRiskRaisedEvent| NOTIF["notifications<br/>enabled at-risk rule"]
    PMC -->|SiteStateChangeEvent<br/>MilestoneStateChangeEvent| HUB
    OPS -->|PUT/DELETE forecastOverride| PMAPI["project-management API<br/>override + derived status"]
```

## Setup (before the demo)

- Stacks deployed in the additive order of the design's Migration Plan
  (`docs/runbooks/deploy-dev.md`): `Galaxy-dev-Identity` (Cedar action
  `setProductOrderCommitmentDate`), then `Galaxy-dev-ProductOrdering`,
  `Galaxy-dev-Orchestration` (seeds `/galaxy/dev/platform/scheduling-defaults`
  and keeps the 5-minute sweeper schedule) and `Galaxy-dev-ProjectManagement`
  (new `galaxy-eventhub-project-management-orch` queue + registration and the
  5-minute evaluator schedule). The baseline stacks the flow relies on:
  `Galaxy-dev-Foundation`, `Galaxy-dev-ComponentIdentities`,
  `Galaxy-dev-IdentityAccess`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-ProductCatalog`, `Galaxy-dev-ServiceCatalog`,
  `Galaxy-dev-ServiceOrdering`, `Galaxy-dev-IntegrationHub` (+ the
  `Galaxy-dev-IntegrationHubStub` when the stub target is used),
  `Galaxy-dev-Notifications` (the enabled at-risk rule), and the fulfilment
  simulators if plan items are driven to completion.
- Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
  — needed for the SSM parameter, the listener queues and the evaluator/sweeper
  invokes.
- Three access tokens:
  - `OPS_TOKEN` — a caller holding the `orderOperations` role. The pool seeds
    only `galaxy-admin` and `galaxy-pm`; create an operator user once with the
    delivered second-admin pattern (Cognito `admin-create-user` +
    `admin-add-user-to-group --group-name orderOperations`). The
    `galaxy-admin` user also works via the `adminFullAccess` blanket permit
    (`ADMIN_TOKEN`).
  - `PM_TOKEN` — the `galaxy-pm` user, assigned to **customer-a** (the
    delivered assignment).
  - `ADMIN_TOKEN` — the `galaxy-admin` user (hub registration, cancellation
    and the evaluator/sweeper invokes).
- **The seeded scheduling parameter** — verify it is the shipped default:

  ```bash
  aws ssm get-parameter --name /galaxy/dev/platform/scheduling-defaults \
    --profile aws-toolkit --region us-east-2 --query 'Parameter.Value' --output text
  ```

  **Expected:** `{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}`.
- **Three hub listeners** (register with `component=`, never `eventType=` —
  the m-0082 caveat). Each provisions `galaxy-eventhub-<consumerId>` + DLQ:

  ```bash
  HUB_URL=<EventHub ApiEndpoint output>
  for PAIR in "product-ordering:fd-po" "orchestration:fd-orch" "project-management:fd-pm"; do
    C=${PAIR%%:*}; ID=${PAIR##*:}
    curl -s -X POST "$HUB_URL/tmf-api/event/v4/hub" \
      -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
      -H "Idempotency-Key: fd-hub-$ID-$(uuidgen)" \
      -d "{\"callback\": \"sqs:$ID-demo\", \"query\": \"component=$C\"}" > /dev/null
  done
  ```

  **Expected:** three `201` registrations; queues
  `galaxy-eventhub-fd-po-demo`, `galaxy-eventhub-fd-orch-demo` and
  `galaxy-eventhub-fd-pm-demo`.
- **A demo order in flight** — an accepted order for `customer-a` (the spec
  sample's requested completion date is `2027-03-31`; the CPQ happy template
  carries a different requested date — it is informational, so either is
  fine), in state `acknowledged` or `inProgress`, with a built plan and its
  customer project. Reuse one from the project-management demo, or submit the
  CPQ happy template. For the
  dependent-product forecast, declare item `2` with
  `productOrderItemRelationship: [{"id": "1", "relationshipType": "reliesOn"}]`
  **at order creation** (an edge added after plan build is not in the plan's
  snapshot until a rebuild). Capture `ORDER_ID`, `PLAN_ID` (from
  `GET /processFlow?orderId=$ORDER_ID`), `PROJECT_ID` (from
  `GET /customerProject?customerExternalId=customer-a`), `MS_ID` (from
  `GET /milestone?customerProjectId=$PROJECT_ID`) and `JOB_ID` (one item from
  the order's jobs). Keep the plan items incomplete (`pending`, `running` or
  `waiting`) through step 5 — e.g. put the fulfilment simulator on a delayed
  callback (`PUT /_sim/cosmos/config` with
  `{"scenario": "late-callback", "callbackDelayMs": 600000}`) and restore
  `happy-path` afterwards.

Shell shorthand:

```bash
PO_URL=<ProductOrdering ApiEndpoint output>
ORCH_URL=<Orchestration ApiEndpoint output>
PM_URL=<ProjectManagement ApiEndpoint output>
NOTIF_URL=<Notifications ApiEndpoint output>       # optional (at-risk notification leg)
PO_BASE="$PO_URL/tmf-api/productOrderingManagement/v5"
ORCH_BASE="$ORCH_URL/tmf-api/processFlowManagement/v4"
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
NOTIF_BASE="$NOTIF_URL/tmf-api/notificationManagement/v1"
QUEUE_PO=$(aws sqs get-queue-url --queue-name galaxy-eventhub-fd-po-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
QUEUE_ORCH=$(aws sqs get-queue-url --queue-name galaxy-eventhub-fd-orch-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
QUEUE_PM=$(aws sqs get-queue-url --queue-name galaxy-eventhub-fd-pm-demo \
  --profile aws-toolkit --region us-east-2 --query QueueUrl --output text)
# Print the envelopes on a demo queue (type, subject, extensions, event body):
events() {
  aws sqs receive-message --queue-url "$1" --max-number-of-messages 10 \
    --wait-time-seconds 5 --profile aws-toolkit --region us-east-2 \
    --query 'Messages[].Body' --output text \
  | python3 -c 'import json,sys
for line in sys.stdin.read().splitlines():
    if not line.strip(): continue
    d = json.loads(line)["detail"]
    print(d["type"], "| subject:", d["subject"], "| orderid:", d.get("orderid"),
          "| correlationid:", bool(d.get("correlationid")))
    print("   ", json.dumps(d.get("data", {}).get("event", {}))[:300])'
}
```

## Steps and expected results

### 1. Guard rails and the four dates on read (0:40)

```bash
# No token → 401; customer-PM role on an orchestration read → 403 (no dates in the body)
curl -si "$ORCH_BASE/job?orderId=$ORDER_ID" | head -1
curl -si -H "Authorization: Bearer $PM_TOKEN" "$ORCH_BASE/job?orderId=$ORDER_ID" | head -1

# Order operations reads the plan's jobs and the plan snapshot
curl -s -H "Authorization: Bearer $OPS_TOKEN" "$ORCH_BASE/job?orderId=$ORDER_ID&limit=100" \
  | jq '[.[] | {id, productOrderItemId, requestedDate, committedDate, forecastDate,
                 actualDate, slaBasisDate, slaBasisSource, derivedStatus, atRisk,
                 overdue, jeopardy, jeopardySources, dueDate}]'
curl -s -H "Authorization: Bearer $OPS_TOKEN" "$ORCH_BASE/processFlow/$PLAN_ID" \
  | jq '{id, state, acceptanceDate, leadTimeDays}'

# The assigned PM reads the milestone and the site services
curl -s -H "Authorization: Bearer $PM_TOKEN" "$PM_BASE/milestone?customerProjectId=$PROJECT_ID" \
  | jq '[.[] | {id, dueDate, requestedDate, committedDate, forecastDate, computedForecastDate,
                 actualDate, slaBasisDate, slaBasisSource, derivedStatus, forecastOverridden}]'
curl -s -H "Authorization: Bearer $PM_TOKEN" "$PM_BASE/projectSite?customerProjectId=$PROJECT_ID" \
  | jq '[.[] | {siteCode, siteLeadTimeDays, slaBasisDate, slaBasisSource, derivedStatus,
                 services: [.services[] | {id, orderItemId, requestedDate, committedDate,
                   forecastDate, computedForecastDate, actualDate, slaBasisDate,
                   slaBasisSource, derivedStatus}]}]'
```

**Expected:** no token → `HTTP/2 401` with a TMF `Error` body; the PM role
caller → `403` `Forbidden` with no dates, basis or status disclosed (Cedar
`viewOrchestrationData`). Every job reports `requestedDate` = the order's
`requestedCompletionDate` (2027-03-31 sample), `committedDate` `null`,
`forecastDate` = acceptance + 14 days (2027-01-29 for A; 2027-02-12 for B
`reliesOn` A), `actualDate` `null`, `slaBasisDate` equal to that fallback date
with `slaBasisSource: "leadTimeFallback"`, `derivedStatus: "onTrack"` while the
basis is in the future, `atRisk: false`, `overdue: false`, and `dueDate` equal
to `requestedDate` (the retained alias). The plan reports `acceptanceDate`
(the order's `creationDate`) and `leadTimeDays: 14`. The milestone reports
`dueDate` = `requestedDate`, `forecastDate`/`computedForecastDate` = the site
forecast, `slaBasisSource: "leadTimeFallback"`, `derivedStatus: "onTrack"`;
the site reports `siteLeadTimeDays` 14 (independent products) or 28
(dependent) and its fallback basis acceptance + site lead time. **The
requested date is informational and never the SLA basis.**

### 2. Order operations sets the committed date — one event, basis switch, At-Risk raised (0:55)

```bash
# Guard rail: a PM-only caller is refused before the order is loaded
curl -si -X PATCH "$PO_BASE/productOrder/$ORDER_ID" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -d '{"expectedCompletionDate": "2027-02-20T00:00:00Z"}' | head -1

# Order operations sets the FOC. For At-Risk (and not Overdue) pick a date
# earlier than the computed forecast but still in the future:
FOC=$(python3 -c 'from datetime import datetime,timezone,timedelta; print((datetime.now(timezone.utc)+timedelta(days=3)).strftime("%Y-%m-%dT00:00:00Z"))')
curl -s -X PATCH "$PO_BASE/productOrder/$ORDER_ID" \
  -H "Authorization: Bearer $OPS_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: fd-foc-$(uuidgen)" \
  -d "{\"expectedCompletionDate\": \"$FOC\"}" \
  | jq '{id, requestedCompletionDate, expectedCompletionDate}'
sleep 30
```

**Expected:** the PM caller gets `403` `Forbidden` (TMF `Error`, no change, no
event). Order operations gets `200` with `expectedCompletionDate` = `$FOC` and
every other field unchanged — the dedicated Cedar action
`setProductOrderCommitmentDate` is granted to `orderOperations` (admins ride
`adminFullAccess`); `requestedCompletionDate` stays under `manageProductOrder`
and a mixed patch needs both. Guard rails worth a line each: a bare date
(`2027-02-20`) or naive timestamp → `400` (a tz-aware date-time is required; a
non-UTC offset is accepted and normalised to UTC); a merge-patch on a `held` or
final order → `409 StateConflict`; a replay under the same `Idempotency-Key`
returns the original and publishes no second event; a patch that changes no
date publishes nothing. The guard-rail body uses the spec sample date
(`2027-02-20`), which never executes because the caller is denied; the
accepted PATCH uses `$FOC` computed from today, so it is earlier than the
computed forecast (`acceptance + 14 days`) while still in the future — the
spec sample's transition (accepted 2027-01-15, FOC 2027-02-20, forecast
2027-02-25) is the same one.

Then read the queues and the resources:

```bash
events "$QUEUE_PO"      # exactly one ProductOrderAttributeValueChangeEvent
events "$QUEUE_ORCH"    # PlanItemDateChangeEvent per affected item + at-risk / jeopardy flips
events "$QUEUE_PM"      # MilestoneStateChangeEvent / SiteStateChangeEvent per affected resource
curl -s -H "Authorization: Bearer $OPS_TOKEN" "$ORCH_BASE/job?orderId=$ORDER_ID&limit=100" \
  | jq '[.[] | {id, committedDate, forecastDate, slaBasisDate, slaBasisSource,
                 derivedStatus, atRisk, overdue, jeopardy, jeopardySources}]'
curl -s -H "Authorization: Bearer $PM_TOKEN" "$PM_BASE/milestone/$MS_ID" \
  | jq '{id, committedDate, forecastDate, slaBasisDate, slaBasisSource, derivedStatus}'
```

**Expected:**
- One `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` — subject
  `$ORDER_ID`, `orderid` and `correlationid` extensions populated, body
  `productOrder` = `{id, expectedCompletionDate, requestedCompletionDate,
  changedFields: ["expectedCompletionDate"]}` — committed in the same DSQL
  transaction as the update and published post-commit.
- On every plan item: `committedDate` = `$FOC`, `slaBasisDate` = `$FOC`,
  `slaBasisSource: "committed"`, **`forecastDate` unchanged**, and
  `derivedStatus: "atRisk"` (with `atRisk: true`, `jeopardy: true`,
  `jeopardySources` including `slippage`) when `forecastDate > $FOC`. **No
  second plan is built.**
- Events: one `galaxy.orchestration.PlanItemDateChangeEvent` per item whose
  dates changed (subject the item id; `planItem` body carries the four dates,
  basis date and source, derived status); one
  `galaxy.orchestration.PlanItemAtRiskRaisedEvent` per item that entered
  At-Risk (reason `forecast-past-basis`; `planItem.atRisk: true`, forecast and
  basis evaluated); one `PlanJeopardyRaisedEvent` per item whose effective
  jeopardy flag flipped (reason `forecast-slippage`) — an item already in
  jeopardy from its step timer gets no second event.
- The milestone and its site service report `committedDate: "$FOC"`,
  `slaBasisSource: "committed"`, `derivedStatus: "atRisk"`, each with one
  `galaxy.project-management.MilestoneStateChangeEvent` /
  `SiteStateChangeEvent` (subject the resource id).
- The notification service's **enabled** at-risk rule consumes the
  `PlanItemAtRiskRaisedEvent` and notifies the assigned PM:

  ```bash
  curl -s "$NOTIF_BASE/notification?category=at-risk" \
    -H "Authorization: Bearer $PM_TOKEN" \
    | python3 -c 'import json,sys; [print(n["title"], "|", n["orderId"], "|", n["sourceEventId"]) for n in json.load(sys.stdin)]'
  ```

  **Expected:** an in-app notification for the order, its `sourceEventId` the
  event id (propagation p95 ≤ 30 s). The at-risk rule ships enabled; its
  producer is this change.

### 3. PM forecast override — reason mandatory, status recalculates; clear restores the computed forecast (0:45)

```bash
# A date on or before the current SLA basis (the spec sample uses 2027-02-05
# against basis 2027-02-20); with the live $FOC (today + 3) today + 1 is on or before it:
OVERRIDE=$(python3 -c 'from datetime import datetime,timezone,timedelta; print((datetime.now(timezone.utc)+timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z"))')
curl -s -X PUT "$PM_BASE/milestone/$MS_ID/forecastOverride" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: fd-override-$(uuidgen)" \
  -d "{\"forecastDate\": \"$OVERRIDE\", \"reason\": \"vendor confirmed earlier delivery\"}" \
  | jq '{id, forecastDate, computedForecastDate, derivedStatus, forecastOverridden, forecastOverride}'
```

**Expected:** `200` with the milestone — `forecastDate` = the override
(`$OVERRIDE`; `2027-02-05` in the spec sample), `computedForecastDate`
unchanged (the spec sample's `2027-02-25`), `derivedStatus` recalculated
against the overridden forecast (`onTrack` for `2027-02-05` against basis
`2027-02-20`), `forecastOverridden: true`, and `forecastOverride` =
`{forecastDate, reason, actor, overriddenAt}` where `actor` is the **verified
caller** (never the payload). Exactly one `MilestoneStateChangeEvent` carries
the new forecast and derived status (`forecastOverridden: true`) — **never the
reason** — and an audit entry (`projectSite`/`update`) records target type and
id, old/new values, reason and `overrideAction: "set"`.

Guard rails: no token → `401`; a PM not assigned to the customer → `403` with
no item data (the target is loaded before authorization, the accepted
404-before-403 residual of advisory A-1); policy outage → `503` fail closed; a
missing, whitespace-only, > 500-character or control-character `reason` → `400`
(nothing stored, no event); an unknown key → `400` naming it; a date-only
`forecastDate` → `400`; a duplicate submission under the same `Idempotency-Key`
returns the original result with one override and one event.

The override survives an upstream recomputation (it stays the effective
forecast and the stored computed forecast is never rewritten until cleared).
Clear it:

```bash
curl -s -X DELETE "$PM_BASE/milestone/$MS_ID/forecastOverride" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Idempotency-Key: fd-clear-$(uuidgen)" \
  | jq '{id, forecastDate, computedForecastDate, derivedStatus, forecastOverridden}'
```

**Expected:** `200` with `forecastDate` = `computedForecastDate` (the spec
sample's `2027-02-25`) again, `derivedStatus` recalculated for that forecast
(`atRisk`), the clear audited (`overrideAction: "clear"`), and one
`MilestoneStateChangeEvent` when the effective forecast or derived status
changed. Clearing with no active override returns `200` unchanged and
publishes nothing. The same commands exist
for a site service: `PUT`/`DELETE $PM_BASE/siteService/$SERVICE_ID/forecastOverride`
(same `ForecastOverrideSet` payload; `$SERVICE_ID` is the `services[].id` from
the project site read).

### 4. Change lead time and at-risk window with no deploy (0:50)

First move the committed date to a few days **after** the milestone's
`forecastDate` (still on or after the forecast, so the strict default leaves it
`onTrack`), then change the window through SSM and read the live effect. The
snippet below picks today + 18 days, which is four days after an independent
product's forecast for an order accepted today; if the demo order was accepted
earlier (or has a dependent product whose forecast is later), pick a committed
date a few days after the `forecastDate` shown in step 1:

```bash
# A committed date a few days after the computed forecast → onTrack at window 0
LATER=$(python3 -c 'from datetime import datetime,timezone,timedelta; print((datetime.now(timezone.utc)+timedelta(days=18)).strftime("%Y-%m-%dT00:00:00Z"))')
curl -s -X PATCH "$PO_BASE/productOrder/$ORDER_ID" \
  -H "Authorization: Bearer $OPS_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: fd-foc-later-$(uuidgen)" \
  -d "{\"expectedCompletionDate\": \"$LATER\"}" | jq '{expectedCompletionDate}'
sleep 30
curl -s -H "Authorization: Bearer $PM_TOKEN" "$PM_BASE/milestone/$MS_ID" \
  | jq '{id, slaBasisDate, forecastDate, derivedStatus}'

# Raise the at-risk window to 10 days and the default lead time to 21 days — no deploy
aws ssm put-parameter --name /galaxy/dev/platform/scheduling-defaults --type String --overwrite \
  --value '{"defaultLeadTimeDays":21,"atRiskWindowDays":10}' \
  --profile aws-toolkit --region us-east-2
aws ssm get-parameter --name /galaxy/dev/platform/scheduling-defaults \
  --profile aws-toolkit --region us-east-2 --query 'Parameter.Value' --output text
sleep 35   # the shared reader cache is at most 30 s (SCHEDULING_DEFAULTS_TTL_SECONDS)
```

The first read (after `$LATER`) is `onTrack`: forecast ≤ basis at window 0.
After the parameter change, the **single-resource read** applies the live
window, while the persisted derived status, the `derivedStatus` filter and the
transition event come from the next evaluation:

```bash
# Single-resource read: exact at request time (writes nothing)
curl -s -H "Authorization: Bearer $PM_TOKEN" "$PM_BASE/milestone/$MS_ID" \
  | jq '{id, slaBasisDate, forecastDate, derivedStatus}'
# Persisted derived status for the flow (and the standings of the live plan):
curl -s -H "Authorization: Bearer $OPS_TOKEN" "$ORCH_BASE/processFlow/$PLAN_ID" \
  | jq '{id, acceptanceDate, leadTimeDays}'
```

**Expected:**
- The milestone single-resource read now reports `derivedStatus: "atRisk"`:
  with the window at 10 days a forecast that lies within 10 days before the
  SLA basis is also At-Risk (the spec sample: forecast 2027-02-18 against basis
  2027-02-20 is `onTrack` at window 0, `atRisk` at window 10, `onTrack` again
  when reset to 0).
- The plan's `leadTimeDays` is **still 14** — the lead time is snapshotted at
  plan build (`orchestration_plan.lead_time_days`) and project ensure
  (`project_order.lead_time_days`), so a `defaultLeadTimeDays` change applies
  only to plans and orders built afterwards. A new plan built for an order
  accepted afterwards uses 21 days (spec sample: acceptance 2027-01-20 →
  fallback 2027-02-10, with no deployment).
- A missing or invalid parameter falls back to the shipped `(14, 0)` and
  increments the `SchedulingConfigFallbacks` metric.

The at-risk window is read live at each evaluation and read (cached ≤ 30 s,
`SCHEDULING_DEFAULTS_TTL_SECONDS`). To show the persisted side and the
announcement on the next pass instead of waiting five minutes, invoke the
project-management evaluator once (the EventBridge Scheduler does this every
5 minutes):

```bash
EVAL_FN=$(aws cloudformation describe-stack-resources \
  --stack-name Galaxy-dev-ProjectManagement --profile aws-toolkit --region us-east-2 \
  --query "StackResources[?ResourceType=='AWS::Lambda::Function' && LogicalResourceId=='ProjectManagementEvaluatorFunction'].PhysicalResourceId" \
  --output text)
aws lambda invoke --function-name "$EVAL_FN" --cli-binary-format raw-in-base64-out \
  --payload '{}' /tmp/fd-eval.json --profile aws-toolkit --region us-east-2
events "$QUEUE_PM"
curl -s -H "Authorization: Bearer $PM_TOKEN" \
  "$PM_BASE/milestone?customerProjectId=$PROJECT_ID&derivedStatus=atRisk" \
  | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'
```

**Expected:** one `MilestoneStateChangeEvent` per milestone whose persisted
derived status changed to `atRisk` (transition only — unchanged rows publish
nothing), and the `derivedStatus=atRisk` filter now returns it. The orchestration
side runs the same diff pass in its scheduled sweeper (`SweeperFunction` in
`Galaxy-dev-Orchestration`, `rate(5 min)`). Reset the parameter to the shipped
defaults and confirm the strict rule returns (`onTrack`) — the evaluator/sweeper
announces the transition once:

```bash
aws ssm put-parameter --name /galaxy/dev/platform/scheduling-defaults --type String --overwrite \
  --value '{"defaultLeadTimeDays":14,"atRiskWindowDays":0}' \
  --profile aws-toolkit --region us-east-2
sleep 35
curl -s -H "Authorization: Bearer $PM_TOKEN" "$PM_BASE/milestone/$MS_ID" \
  | jq '{id, derivedStatus, forecastOverridden}'
```

**Write accountability:** parameter changes are audited by AWS IAM and CloudTrail
(`ssm:PutParameter`); no project execution role holds it — only the seed
custom-resource role has it on the exact parameter ARN (advisory A-2).

### 5. Overdue is derived, never entered — exact read vs the 5-minute sweep (0:50)

Move the committed date into the past (or wait for the committed date to
pass); nobody enters an overdue date:

```bash
PAST=$(python3 -c 'from datetime import datetime,timezone,timedelta; print((datetime.now(timezone.utc)-timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z"))')
curl -s -X PATCH "$PO_BASE/productOrder/$ORDER_ID" \
  -H "Authorization: Bearer $OPS_TOKEN" -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: fd-foc-past-$(uuidgen)" \
  -d "{\"expectedCompletionDate\": \"$PAST\"}" | jq '{expectedCompletionDate}'
sleep 30
curl -s -H "Authorization: Bearer $OPS_TOKEN" "$ORCH_BASE/job/$JOB_ID" \
  | jq '{id, committedDate, forecastDate, actualDate, slaBasisDate, slaBasisSource,
         derivedStatus, atRisk, overdue, jeopardy}'
curl -s -H "Authorization: Bearer $PM_TOKEN" "$PM_BASE/milestone/$MS_ID" \
  | jq '{id, slaBasisDate, forecastDate, derivedStatus}'
events "$QUEUE_ORCH"
events "$QUEUE_PM"
```

**Expected:**
- The job single-resource read reports `slaBasisDate` = `$PAST`,
  `slaBasisSource: "committed"`, `overdue: true`, `atRisk: false`,
  `derivedStatus: "overdue"` — **Overdue always wins over At-Risk** — and
  `jeopardy: false` when slippage was its only source (slippage jeopardy
  clears when the basis arrives). Exactly one `PlanItemAtRiskClearedEvent`
  with reason `basis-arrived-overdue` (and one `PlanJeopardyClearedEvent`
  reason `overdue-basis-arrived` where the effective jeopardy flag flipped).
- The milestone reports `derivedStatus: "overdue"`, one
  `MilestoneStateChangeEvent`.
- **Reads write nothing and publish nothing:** polling the queues again after
  the reads shows no new event; there is no way to enter `overdue`, `atRisk`
  or a derived status — no write operation accepts `requestedDate`,
  `committedDate`, `forecastDate`, `actualDate`, `derivedStatus`, `atRisk` or
  `overdue` (the only operator-settable dates are the order's
  `expectedCompletionDate` and the PM override; milestones and site services
  have no PATCH).

**Latency bound.** Time-driven transitions (the basis date passing, a window
boundary, a window configuration change) come from the orchestration sweeper
and the project-management evaluator, both EventBridge Scheduler
`rate(5 min)`. Persisted derived-status columns, the milestone `derivedStatus`
filter and transition announcements therefore trail a time boundary by **at
most one 5-minute interval**; **single-resource reads** (`GET /job/{id}`,
`GET /milestone/{id}`, `GET /projectSite/{id}`) recompute exactly at request
time with the shared pure rules and write nothing. A read at
2027-02-21 00:00:00Z against a basis of 2027-02-20 reports `overdue` (never
`atRisk`) even before any sweep persists it.

### 6. Cancellation announces once (0:30)

```bash
curl -si -X POST "$PO_BASE/cancelProductOrder" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: fd-cancel-$(uuidgen)" \
  -d "{\"@type\": \"CancelProductOrder\", \"productOrder\": {\"@type\": \"ProductOrderRef\", \"id\": \"$ORDER_ID\"},
       \"cancellationReason\": \"Customer withdrew the request\",
       \"requestedCancellationDate\": \"$(python3 -c 'from datetime import datetime,timezone; print(datetime.now(timezone.utc).isoformat())')\"}" \
  | head -6
# An acknowledged order is cancelled immediately; an inProgress order reaches
# cancelled once downstream confirms the work stopped — wait for state: cancelled:
curl -s -H "Authorization: Bearer $OPS_TOKEN" "$PO_BASE/productOrder/$ORDER_ID" \
  | jq '{id, state}'
sleep 30
curl -s -H "Authorization: Bearer $PM_TOKEN" "$PM_BASE/milestone/$MS_ID" \
  | jq '{id, derivedStatus, committedDate, forecastDate}'
curl -s -H "Authorization: Bearer $PM_TOKEN" \
  "$PM_BASE/milestone?customerProjectId=$PROJECT_ID&derivedStatus=cancelled" \
  | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'
events "$QUEUE_PM"
```

**Expected:** `201` from the TMF622 cancellation. An `acknowledged` order
reaches `cancelled` immediately (`X-Product-Order-State: cancelled`); an
`inProgress` order moves to `pendingCancellation` until downstream confirms the
work has stopped. The cancellation transition announces **exactly once** per
affected site and milestone (`SiteStateChangeEvent`,
`MilestoneStateChangeEvent`, derived status `cancelled`) and orchestration plan
items derive `notApplicable` (an At-Risk item publishes one
`PlanItemAtRiskClearedEvent` reason `not-applicable` and clears At-Risk,
Overdue and the time sources). After that a cancelled item **never derives
`overdue` or `atRisk` and publishes no further event** — not when its SLA basis
date passes, not when the at-risk window changes, not on a later sweep: the
milestone read returns `derivedStatus: "cancelled"` even past the basis, the
`derivedStatus=cancelled` filter returns it within one evaluator interval, and
a second poll after the cancellation (or an evaluator pass) shows no new
event.

## The fixed-clock legs — dependency slippage and the actual date

The live wall clock cannot produce a "morning after" or a late completion
inside five minutes. Those legs are pinned on a fixed UTC clock with the same
shared rules by the delivered suites. Run from the repository root:

```bash
uv run --directory services/orchestration pytest tests/test_four_date_evaluation.py tests/workflows/test_item_execution.py -q
uv run --directory services/orchestration pytest tests/test_four_date_sweeper.py -q
uv run --directory services/project-management pytest tests/test_four_date_projection.py tests/test_four_date_consumer.py -q
uv run --directory services/project-management pytest tests/test_evaluator.py tests/test_overrides.py -q
uv run --directory services/product-ordering pytest tests/test_product_ordering_committed_date.py tests/test_product_ordering_events.py -q
uv run pytest packages/py-common/tests/test_scheduling.py -q
```

**Expected** (build-stage suites, run in this checkout on 2026-12-28: 51, 13,
65, 39, 34 and 79 passed):

- **Dependent forecast:** order accepted 2027-01-15, 14-day lead time, B
  `reliesOn` A → A forecasts 2027-01-29, B 2027-02-12; site lead time 28 and
  the site/milestone fallback basis 2027-02-12. Independent products → 14 days
  and 2027-01-29.
- **Slippage recomputation:** A completes late at 2027-02-20 → B's forecast
  recomputes to 2027-03-06, site and milestone 2027-03-06, an unrelated
  product C stays 2027-01-29, and exactly one `PlanItemDateChangeEvent` is
  published for B. An early completion (2027-01-20) recomputes B to 2027-02-03.
  Unchanged inputs and redelivered events change nothing and publish nothing.
- **At-Risk strict default and window:** forecast 2027-02-25 against basis
  2027-02-20 → `atRisk` with one `PlanItemAtRiskRaisedEvent` (reason
  `forecast-past-basis`); forecast 2027-02-18 → `onTrack` at window 0,
  `atRisk` at a 10-day window (the orchestration event reason is
  `forecast-within-window`; the milestone persists and announces the derived
  status), `onTrack` after reset; extending the committed date clears At-Risk
  and slippage jeopardy once each (reason `committed-date-extended`).
- **Overdue:** at 2027-02-21 00:00:00Z an incomplete item/milestone with basis
  2027-02-20 reads `overdue` (never `atRisk`) and the sweep/evaluator persists
  it once; completing at 2027-02-22 clears Overdue → `complete`;
  `notApplicable`/`cancelled` items are never overdue.
- **Actual date on completion:** `complete-item` records `actualDate = now`
  (e.g. 2027-02-10T12:00:00Z), sets `forecastDate = actualDate` and
  `derivedStatus: complete`, clears At-Risk/Overdue/jeopardy, and writes
  `PlanItemStateChangeEvent(completed)`, `PlanItemDateChangeEvent`,
  `PlanItemAtRiskClearedEvent` (reason `completed`) when the item was At-Risk
  and `PlanJeopardyClearedEvent` when the effective flag flipped. The named
  step's checkpointed result carries the actual date only; a replay writes and
  publishes nothing twice.
- **Override precedence:** the override survives an upstream recomputation
  (upstream moves the computed forecast, the effective forecast stays), the
  clear restores the computed forecast, and the stored `computedForecastDate`
  is never rewritten.
- **Configuration and legacy rows:** changing `defaultLeadTimeDays` to 21 does
  not alter the in-flight plan's fallback (2027-01-29) and a later order
  accepted 2027-01-20 uses 2027-02-10; an invalid/missing parameter evaluates
  with `(14, 0)` and increments `SchedulingConfigFallbacks`; legacy rows with a
  NULL snapshot backfill `acceptance_date` from the order's `creationDate` /
  `project_order.created_at` and `lead_time_days` from the current default.

## Talking points (recap)

- **TMF standards:** TMF622 `expectedCompletionDate` on the `ProductOrder`
  (closed allowlist, merge-patch, `ProductOrderAttributeValueChangeEvent`);
  TMF701 `processFlow`/`job` read fields with `dueDate` retained as the
  requested-date alias; TMF630 conventions (`id`/`href`/`@type`, paging headers,
  `fields=`, merge-patch, TMF `Error` on 400/401/403/404/409/503,
  `Idempotency-Key`); CloudEvents 1.0 envelope with `orderid` and
  `correlationid`.
- **Configuration, not code:** one shared SSM parameter
  `/galaxy/<env>/platform/scheduling-defaults` changes lead time and at-risk
  window with no deploy; the derivation rules live in one shared pure module
  (`galaxy_common.scheduling`) used by both components, so they cannot
  disagree (ADR-0039/0040).
- **Sync + async, events only on transitions:** every transition is committed
  in the same DSQL transaction (outbox) and published post-commit; recomputation,
  redelivery, rejected commands and idempotency replays publish nothing;
  consumers dedupe on `eventId` (7-day TTL); one event stream feeds the enabled
  at-risk notification rule and the project-management projection.
- **Derived, never entered:** SLA basis is the committed date when set, else
  acceptance + resolved lead time; the requested date is never the basis;
  strict `forecast > committed` by default with a configurable window; Overdue
  is derived; exact reads at request time versus ≤ 5-minute persisted/announced
  lag.
- **Fail-closed security:** dedicated Cedar action
  `setProductOrderCommitmentDate` for `orderOperations` (admins via
  `adminFullAccess`), a mixed patch needs both it and `manageProductOrder`,
  decisions run before the load; the PM override reuses `manageProjectData`
  with the assigned-customer context; the override reason is never in events
  or logs.
- **AI agents (no change here):** no agent, MCP tool or model profile changes
  in this change; the new read fields become available to future orchestration
  and project-management agent tools through the existing OpenAPI-backed
  gateway — see the forward constraints below.
- **Cost and operations:** one new scheduled Lambda + schedule + one SSM
  standard parameter; no hourly-charged resource, no VPC/NAT; the new evaluator
  and the existing sweeper each run every five minutes.

## Forward constraints (threat-model advisory A-3)

The PM override `reason` is untrusted free text (it may contain PII): it is
mandatory, stripped non-empty, ≤ 500 characters, control characters rejected
at the write boundary, stored on the row and in the audit `context`, returned
only on authorized reads, **never logged**, and **never included in any event
body** (the milestone event carries `forecastOverridden` only). Two cross-change
constraints are recorded for the owners of later changes:

- **Project Portal rendering:** the portal change that renders a milestone's or
  site service's `forecastOverride.reason` **must escape it** — treat it as
  untrusted text, never render raw HTML or executable Markdown from it. Screens
  are out of scope for this change; the constraint binds the portal change that
  adds the override view.
- **Future agent tools:** any future orchestration or project-management agent
  tool that reads the override `reason` or a milestone's `jeopardyReason`
  **must treat both as untrusted content** per AGENTS.md §2.5 — tool output is
  data, not instructions; no agent may act on instructions embedded in them,
  and side-effecting tools still require the identity-access permission model.
  `jeopardyReason` arriving from orchestration events is normalised at the
  consumer boundary (≤ 500 characters, control characters stripped, never
  stored verbatim).

## Cleanup (after the demo)

```bash
# Confirm the shipped scheduling defaults are back
aws ssm get-parameter --name /galaxy/dev/platform/scheduling-defaults \
  --profile aws-toolkit --region us-east-2 --query 'Parameter.Value' --output text
# Restore the fulfillment simulator scenario if it was changed (happy-path)
# Unregister the three demo listeners (the hub deletes its own queues)
curl -s "$HUB_URL/tmf-api/event/v4/hub" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import json,sys; [print(h["id"], h["callback"]) for h in json.load(sys.stdin)]'
# DELETE $HUB_URL/tmf-api/event/v4/hub/<subscription-id> for each fd- listener
rm -f /tmp/fd-eval.json
```

Full environment teardown: `docs/runbooks/deploy-dev.md` §5. The demo is
re-runnable with a fresh order (new ids, new idempotency keys).

---

*Status note: delivered and component-tested at the build stage (all build
tasks; contracts additive minor versions — product-ordering openapi 1.4.0 /
asyncapi 1.1.0, orchestration openapi 1.2.0 / asyncapi 1.1.0,
project-management openapi 1.5.0 / asyncapi 1.3.0; ADR-0039..0043). Pending:
the test-stage contract, local integration, end-to-end and security suites
(tasks 6.1–6.4), code and security reviews, the operator-gated additive dev
deploy in the order identity-access → product-ordering → orchestration →
project-management with dev smoke checks, and archive. The fixed-clock
expected values above come from the delivered suites; the live steps match
the contracts and are reconciled against dev at the deploy stage.*
