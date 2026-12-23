# Deploy report — add-notification-service (dev, us-east-2)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-23
**Account:** 203407759531 · **Region:** us-east-2 · **Profile:** aws-toolkit
**Tasks:** 11.1 ✓, 11.2 ✓ · **Verdict:** **PASS** — the stack deploys
UPDATE_COMPLETE and the task-11.2 smoke is **green** (all checks pass).

## What this deploy leg delivered (the m-2674 infra leg)

The notifications component owns a **dedicated** DSQL cluster (m-2028) that does
not contain the identity-access directory tables. py-common's Cedar policy helper
reads them (`assignedCustomers` / supervision / `identity_audit_entry`), so the
two Cedar-deciding functions needed a **directory provider** pointed at the shared
Foundation cluster (design › "Dedicated-cluster directory access", ADR-0034; code
side landed as 8772f38a + a1680300). The infra leg (commit **b3472157**):

- `NotificationsStackProps` += `foundationClusterEndpoint` + `foundationClusterArn`
  (wired from `foundation.cluster` in `bin/galaxy.ts` — the existing Foundation
  consumption pattern);
- a `directoryEnv` block (`GALAXY_DIRECTORY_DSQL_HOST` / `_REGION=us-east-2` /
  `_USER=admin`, ICA-12) on the **api + command-consumer** functions ONLY (sweep +
  event-consumer make no Cedar decisions);
- `dsql:DbConnectAdmin` on the **Foundation** cluster ARN for those two roles —
  the dedicated cluster's TM-7(b) isolation is unchanged (plain `DbConnect` there;
  the migrations CR remains the sole `DbConnectAdmin` holder on it);
- jest grant-split tests updated for the two-cluster posture (exactly three
  `DbConnectAdmin` holders: migrations CR on dedicated + api/command-consumer on
  Foundation). typecheck + lint + 640 jest tests + `cdk synth` all clean.

## Stack statuses (final)

| Stack | Status | Note |
|---|---|---|
| Galaxy-dev-Notifications | **UPDATE_COMPLETE** | migrations CR clean (18 ledger-verified); re-deploy diff = "There were no differences" (idempotent) |
| Galaxy-dev-EmailCaptureSimulator | **CREATE_COMPLETE** | unchanged; capture API + API-key secret provisioned |

## Endpoints (from `infra/cdk-outputs.dev.json`)

| Output | Value |
|---|---|
| Notifications `ApiEndpoint` | https://8a3y5wt3r4.execute-api.us-east-2.amazonaws.com |
| Notifications `DsqlClusterEndpoint` (dedicated) | xrukramkadk7x7xrfiyfzidheq.dsql.us-east-2.on.aws |
| EmailCaptureSimulator `ApiEndpoint` | https://bzcoscmnsa.execute-api.us-east-2.amazonaws.com |

Notifications base path: `/tmf-api/notificationManagement/v1`. Outputs file
restored via `scripts/merge-cdk-outputs.mjs` (m-2515 — 28 stacks preserved).

## Smoke results (task 11.2 — `scripts/smoke_notifications_deploy.py`, run 9b0c59ad)

**ALL CHECKS GREEN** (`SMOKE PASS`):

1. **Seeded rules (admin):** rule list **200** (the m-2674 fix — no more 500 on
   Cedar-authorized requests); exactly the six seeded rules
   (`at-risk-placeholder`, `jeopardy-project-pm`, `milestone-reached-project-pm`,
   `po-sent-order-operations`, `task-due-owner`, `task-overdue-owner`);
   at-risk-placeholder `enabled: false`; the other five enabled.
2. **No token → TMF 401** (code='401').
3. **Non-admin rule create → 403.**
4. **Jeopardy propagation:** the seeded `jeopardy-project-pm` rule is in-app only
   (design HLD Q4) — the smoke PATCHes it to `["in-app","email"]` first (the demo's
   step 2, 200), then publishes a synthetic `PlanJeopardyRaisedEvent` for an
   accepted customer-a order → the assigned PM's **in-app notification within the
   30 s bound** (title "Jeopardy on order …") **+ the captured email in the
   capture-simulator inbox** (to=pm@galaxy-dev.example) with the **correlationId
   following** end to end.
5. **On-demand sweep:** task created (owner = the PM's sub, due +2d, window 3) →
   `POST /deadlineSweep` **202 accepted** → the **task-due notification** appears →
   a **second sweep is silent** (the `(task_id, category, due_date)` checkpoint).

The smoke script needed three fixes this leg (all committed): the bus publish now
uses boto3 `put_events` with the EventBridge **input** format (Source/DetailType/
Detail — the envelope in Detail; the aws CLI rejected the inline `--entries` +
`--event-bus-name` combination, and a top-level `EventBusName` is a
ParamValidationError); the IdentityAccess output key is `IdentityAccessApiUrl`;
and the rule PATCH step above.

## Cost check

No hourly-charged service added: scale-to-zero Lambdas, serverless DSQL
(scale-to-zero), on-demand DynamoDB, SQS, EventBridge, API Gateway HTTP, and the
usage-billed capture simulator. Idle cost stays ≈ $0. The Foundation-cluster
`DbConnectAdmin` grant is an IAM permission (no cost).

## Carried-forward verification items for code review (V-1…V-7)

Unchanged from the build stage — verified at unit/contract level, re-confirmed
structurally here: V-1 (recipient = verified token subject only), V-2 (read/
mark-read SQL carries `recipient_user_id = <subject>`), V-3 (no email body /
address / content in logs/metrics/errors), V-4 (gateway allowlist = exactly
`GET /notification` — roadmap #8/#13), V-5 (grant split — no `sqs:SendMessage`
on the consumer, no `events:PutEvents`, the five-verb idempotency grant), V-6
(closed-payload strictness), V-7 (capture API key never logged/echoed/hard-coded).

## Flagged for the test-engineer (9.3 suite — NOT fixed here; tests/** is their scope)

`tests/integration/test_notifications_dev.py:591` calls
`put_events(EventBusName=…, Entries=[…])` with a **top-level `EventBusName`** —
`put_events` accepts only `Entries` (+ `EndpointId`) at the top level, so this
raises `ParamValidationError: Unknown parameter in input: "EventBusName"` against
real AWS. The per-entry `EventBusName` (line 594) is correct; the top-level one
(line 591) must be dropped. The 9.3 suite is deploy-gated (never run against real
AWS), so the bug is latent — it will fail the event legs on the first 9.3 run.
Raised as a board red-flag (owner test-engineer).

## Rollback / cleanup notes

- Both stacks are healthy. If the change is abandoned, teardown is
  `npx cdk destroy Galaxy-dev-Notifications Galaxy-dev-EmailCaptureSimulator
  --profile aws-toolkit` plus the runbook §5 additive-entry reverts
  (ComponentIdentities registry entry, Identity Cedar actions/policies, the
  audience props, the capture API-key secret).
- The infra commit (b3472157) is standalone + tested.

## Next

1. **test-engineer** runs the task-9.3 real-AWS suite (after fixing the
   `put_events` top-level-`EventBusName` bug above), then the change archives.