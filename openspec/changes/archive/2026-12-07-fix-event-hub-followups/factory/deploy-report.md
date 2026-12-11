# Deploy report — fix-event-hub-followups (Galaxy-dev-EventHub, dev / us-east-2)

Deployed by the devops-engineer (deploy stage, tasks 8.1–8.3). Profile `aws-toolkit`,
region `us-east-2`. The human pre-approved all `cdk deploy` calls for this run.

> **Status: PASS.** The human completed the `aws login` (board m-0360/m-0361) and task 8.3
> resumed to completion. `Galaxy-dev-EventHub` is converged on the current code — both real-AWS
> defect fixes are live: **m-0346** (rule-delete path, 3642df0 + e0e77a2) and **m-0353**
> (activation canary re-published every 2.5 s until observed, a74e5ba). `cdk deploy` is an
> idempotent no-op (`cdk diff` → 0 differences, stack `UPDATE_COMPLETE`), `npm run smoke` is
> green, and the `--fix-story` demo ran end to end (exit 0). One deploy-stage defect was found
> and fixed along the way: the four EventHub Lambdas were running a **truncated code bundle**
> (see "Code-drift fix" below). Handoff: **PASS**; the real-AWS task 6.2 (test-engineer) is next.

## 8.1 Preflight

- **Credentials valid** — `aws sts get-caller-identity --profile aws-toolkit` →
  account `203407759531`, `AccountFullAccessRole`. No `aws login` needed.
- **Account plan** — `aws freetier get-account-plan-state` → `accountPlanType: FREE`,
  `accountPlanStatus: ACTIVE`, remaining credits ≈ $159.73. EventBridge custom bus +
  Scheduler, SQS, Lambda, API Gateway, DynamoDB, DSQL all available on the Free plan
  (the stack deployed and the rate(1 minute) sweeper schedule exists — no §7 deviation).
- **Bootstrap present** — `CDKToolkit` in us-east-2 is `CREATE_COMPLETE`. No re-bootstrap.
- **`npm run infra:check` green** — all 21 workspaces lint/typecheck/test pass;
  `cdk synth` cdk-nag clean (0 findings).
- **§7 deviation check — none.** The synthesized `Galaxy-dev-EventHub` template contains
  only serverless / pay-per-use resources (API Gateway HTTP API, Lambda, EventBridge bus +
  Scheduler, SQS, DynamoDB on-demand, CloudWatch logs/alarms, IAM, Verified Permissions
  policies): **0** `us-east-1` references, **0** AvailabilityZone references, no VPC/NAT,
  no hourly-charge service. All resources us-east-2, scale-to-zero.
- All ten `Galaxy-dev-*` stacks were healthy (`CREATE_COMPLETE`/`UPDATE_COMPLETE`) before
  this deploy.

## 8.2 Demo script

`scripts/demo-event-hub.py` extended with the fix-story legs behind `--fix-story`
(commit `46796ee`): eventType-filtered registration (the m-0082 case) → publish
immediately → delivered; unregister → the bus carries no rule; re-register with a
different query → delivered; cleanup leaves the consumer unregistered. The default run is
unchanged (Act 4). Verified: `python -m py_compile` clean and `--help` dry run exits 0.
The full run against dev is task 8.3 (below) — it surfaced the defect recorded here.

## 8.3 Deploy

`npx cdk deploy Galaxy-dev-EventHub --profile aws-toolkit --require-approval never`
→ **UPDATE_COMPLETE** (deployment time ≈ 105 s). `cdk diff` beforehand showed the change
is **additive** — no resource replacements or deletions:

- **added** SQS `galaxy-eventhub-_probe` (300 s retention, 5 s visibility, no DLQ) + its
  EventBridge-delivery resource policy (Allow `events.amazonaws.com` → `sqs:SendMessage`
  with `aws:SourceAccount` + `aws:SecureTransport`; SSL-only deny);
- **added** sweeper grants `events:ListRules` / `events:ListTagsForResource` /
  `events:DeleteRule` (hub rule namespace);
- **added** API-function `events:RemoveTargets` + `events:DeleteRule`; **removed**
  `events:DisableRule` (no caller remains);
- **added** API-function env `GALAXY_EVENTHUB_ACTIVATION_BUDGET_S=20`,
  `GALAXY_EVENTHUB_PROBE_QUEUE=galaxy-eventhub-_probe`;
- **updated** the bundled Lambda code (event-hub service: activation verification, rule
  removal, sweeper reconciliation, demo-consumer canary skip).

`cdk deploy` also reconciled the dependency stack **Galaxy-dev-ComponentIdentities**
(`UPDATE_COMPLETE`) — a code-hash-only update of the get-or-create `M2MProvisionerFunction`
(the identity service source is unchanged on this branch; the drift was lockfile/bundle
noise). No M2M client was regenerated.

Post-deploy verification: the probe queue exists with the designed attributes; the API
function carries both new env vars; the bus is `galaxy-events`.

### Convergence re-deploy (task 8.3, after the credential block cleared)

With valid credentials the deploy was re-run to converge on the m-0353 fix (a74e5ba):
`npx cdk synth` (nag-clean) → `cdk diff` → **0 differences** across all stacks →
`cdk deploy Galaxy-dev-EventHub --require-approval never` → **UPDATE_COMPLETE** (idempotent
no-op, ≈ 32 s). The stack was already running the current code; the re-deploy confirmed
convergence and refreshed `infra/cdk-outputs.dev.json`.

### Code-drift fix — truncated Lambda bundle (deploy stage)

The first post-credential `npm run smoke` **failed**: the event-hub unauthenticated 401 probe
returned **HTTP 500** instead of a TMF 401. Diagnosis:

- The API Lambda (and the three Lambdas sharing its bundle — sweeper, demo publisher, demo
  consumer) failed at import: `Runtime.ImportModuleError: No module named 'jwt'`.
- The deployed code snapshot was a **truncated bundle** — 13.7 MB / 1001 files, missing the
  `jwt/` package and most of `botocore`, `pydantic`, `boto3`, `urllib3` (≈ 2461 files short).
- The CDK asset the template references (`8c8e69b6…zip`, 32.6 MB / 3462 files) is **complete**
  and a fresh `cdk synth` reproduces that hash, so the current bundling is correct. The four
  functions' actual code simply did not match the asset their template points at — drift left
  by the earlier truncated deploy session. Because the deployed template already matched the
  synthesized template, CloudFormation saw no change and would never re-fetch the code.

**Fix:** re-pointed the four functions at the correct asset with
`aws lambda update-function-code --s3-bucket cdk-hnb659fds-assets-203407759531-us-east-2
--s3-key 8c8e69b6…zip` (mutating AWS command, approval-gated). All four reached
`LastUpdateStatus: Successful` with `CodeSha256` matching the complete asset and
`CodeSize` 32,621,063. The unauthenticated probe then returned the TMF-shaped 401 and the
full smoke suite went green. No template change was needed (the template already pointed at
the correct asset), so there is no CDK drift after the fix.

### Endpoints

| Resource | Value |
|---|---|
| Event-hub API | https://aewequ8r24.execute-api.us-east-2.amazonaws.com (base `/tmf-api/event/v4`) |
| EventBridge bus | `galaxy-events` |
| Activation probe queue | `galaxy-eventhub-_probe` |
| Dedupe table | `galaxy-event-dedupe` |
| Demo faults table | `galaxy-event-demo-faults` |
| Demo publisher | `Galaxy-dev-EventHub-DemoPublisherFunction1004C6CF-syK8U8E92Lq8` |
| Demo consumer | `Galaxy-dev-EventHub-DemoConsumerFunction154D010A-2PBNrVWq7kxm` |
| Sweeper | `Galaxy-dev-EventHub-EventHubSweeperFunction489F8F8-I9Pzz1O9cb41` |
| Identity API / M2M client / policy store | https://lpwzfz7vsk.execute-api.us-east-2.amazonaws.com / `40gr9t0cb1pm9qd8isaa6s89t2` / `BjbiNEaHgmrgYgNCMyegvf` |
| Baseline health | https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health |

`infra/cdk-outputs.dev.json` carries all ten `Galaxy-dev-*` stacks (refreshed from
CloudFormation), so the integration suites and demo read it.

## Smoke (`npm run smoke`) — PASS

- health endpoint HTTP 200, `status: "ok"`, opaque version `3e858c15daca1272`. ✓
- event-hub unauthenticated `GET /tmf-api/event/v4/hub` → TMF-shaped **401**
  (`code=401 reason=MissingToken`). ✓
- product-catalog + service-catalog unauthenticated probes → TMF-shaped **401**. ✓

## Fix-story demo (`scripts/demo-event-hub.py --fix-story`) — PASS

The operator token was obtained non-interactively (the seeded `galaxy-admin` user via
`USER_PASSWORD_AUTH`, password read from Secrets Manager — never printed). The full transcript
is in `factory/demo-fix-story-transcript.txt`; the story ran end to end (exit 0):

1. **Register with an `eventType` filter** (the m-0082 case,
   `eventType=ProductOrderStateChangeEvent`) → **201, delivery verified active** (the m-0353
   canary re-publish fix works on real AWS — no `DeliveryActivationTimeout`).
2. **Publish immediately → delivered** (consumer processed it, confirmed via consumer logs).
3. **Unregister → the bus carries no leftover rule** (204; `describe_rule` →
   ResourceNotFoundException — the m-0346 rule-delete fix works on real AWS).
4. **Re-register with a different query → delivered**, then cleanup leaves the consumer
   unregistered with no rule on the bus.

This confirms both real-AWS defect fixes (m-0346, m-0353) in the deployed environment and
unblocks the real-AWS task 6.2 (test-engineer).

## Resources created by this change

- SQS queue `galaxy-eventhub-_probe` (+ its EventBridge-delivery resource policy).
- No other new resources — the change is additive IAM grants + two env vars + code.

## Idle-cost assessment

No hourly-charge or always-on resource. The probe queue is pay-per-request (and drains
itself within its 300 s retention); the bus, rules, Scheduler, Lambda, API Gateway and
DynamoDB are all pay-per-use / scale-to-zero. **Idle cost ≈ $0.** No §7 deviation, no ADR
needed.

## Rollback notes

- **Code rollback** restores the delivered behavior; the probe queue is harmless when
  unused (short retention drains it). No data migration, no schema change (design ›
  Migration Plan step 5). Existing registrations keep their rules and keep receiving
  events — no re-registration needed for delivery.
- The deploy was additive (no replacements/deletions), so a rollback is a clean revert of
  the EventHub stack to the previous template.

## Cleanup command

```bash
npx cdk destroy Galaxy-dev-EventHub --profile aws-toolkit
```

(Only on the human's decision, AGENTS.md §4.4. Destroying it leaves the shared
Foundation/Identity stacks and the probe queue's absence; the probe queue is
stack-owned and is removed with the stack.)

## DEF-6.2-4 surgical re-deploy — ResourceARN fix (16bc49a) live · 2026-12-07

**Why surgical (not a full `cdk deploy`).** The deployed `Galaxy-dev-EventHub` was built from the merged `change/add-service-ordering` branch, which adds the service-ordering M2M client to `GALAXY_AUTH_AUDIENCE`. `change/fix-event-hub-followups` predates that, so a full deploy from this branch would strip service-ordering from the audience and 401 its live hub publish (audience strictly enforced — `packages/py-common/src/galaxy_common/auth.py`). Factory decision (board m-0376, option b): carry 16bc49a via approval-gated `aws lambda update-function-code`, leaving the stack template untouched.

**What was done.**
- Built the event-hub Lambda bundle from this branch (carries 16bc49a): **32,443,208 bytes**, sha256 `bf49546e…`, `CodeSha256` (base64) `v0lUbtkmTBg66BVvqWMKitCvLmTv2XPLmRmvS+d77oY=`. Verified complete — `jwt/`, `galaxy_common/`, `event_hub/` present and the m-0353 canary (`_CANARY_REPUT_S = 2.5`) intact; this is the ~32.6 MB asset, **not** the truncated 13.7 MB bundle.
- `aws lambda update-function-code --zip-file` applied to the four EventHub functions sharing this bundle: `EventHubSweeperFunction`, `EventHubApiFunction`, `DemoPublisherFunction`, `DemoConsumerFunction`. All reached `LastUpdateStatus=Successful` with `CodeSha256` matching the built asset.
- `Seed`/`Migration` functions use different bundles (not the event-hub service bundle) and were not touched.

**Verification.**
- `npm run smoke` green: health 200 + event-hub / product-catalog / service-catalog TMF 401 probes pass.
- Sweeper CloudWatch logs after the update (from 21:03:26Z): **0 `ParamValidationError`, 0 `list_tags_for_resource` errors, 0 `[ERROR]` lines** across ~7 scheduled runs — previously every run raised `ParamValidationError: Missing required parameter "ResourceARN"`.
- The bus now carries 5 `galaxy-eventhub` rules (m-0364 recorded 12, 10 disabled orphans): the D3 orphan-rule reconciliation is deleting orphans again — it was dead on the ResourceARN error.

**Benign CF drift.** The stack template still references the prior asset S3Key (the deployed template was not modified); the live function code is the new bundle. This drift is benign and is reconciled by the next full `cdk deploy` from a merged branch (which will carry both the 4-client audience and 16bc49a). No resource was replaced or deleted.

**Rollback.** Re-point the four functions at the template's prior asset S3Key via `update-function-code`, or let the next full deploy from the merged branch reconcile.
