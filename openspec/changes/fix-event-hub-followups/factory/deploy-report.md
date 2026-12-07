# Deploy report — fix-event-hub-followups (Galaxy-dev-EventHub, dev / us-east-2)

Deployed by the devops-engineer (deploy stage, tasks 8.1–8.3). Profile `aws-toolkit`,
region `us-east-2`. The human pre-approved all `cdk deploy` calls for this run.

> **Status: both real-AWS defects are FIXED in code — m-0346 (deployed, 3642df0 + e0e77a2)
> and m-0353 (the activation canary raced the EventBridge rule propagation; fixed by
> re-publishing the canary every 2.5 s until observed, commit a74e5ba, backend-developer).
> The re-deploy of `Galaxy-dev-EventHub` with the m-0353 fix is STAGED and verified
> (`npm run infra:check` green — all workspaces lint/typecheck/test pass, synth nag-clean
> with the fix bundled), but is currently **BLOCKED on expired `aws-toolkit` credentials**:
> `aws sts get-caller-identity` returns "Your session has expired", and two
> `aws login --profile aws-toolkit` attempts expired before the browser sign-in was
> completed (board m-0357/m-0358). The human must run `aws login --profile aws-toolkit`
> and complete the sign-in; task 8.3 (re-deploy → `npm run smoke` → `--fix-story` demo →
> this report to PASS) then resumes, followed by the real-AWS task 6.2 (test-engineer).
> Handoff: **BLOCKED**.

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
CloudFormation via `scripts/merge-cdk-outputs.mjs`), so the integration suites and demo
read it.

## Smoke (`npm run smoke`) — PASS

- health endpoint HTTP 200, `status: "ok"`, opaque version `3e858c15daca1272`. ✓
- event-hub unauthenticated `GET /tmf-api/event/v4/hub` → TMF-shaped **401**
  (`code=401 reason=MissingToken`). ✓
- product-catalog + service-catalog unauthenticated probes → TMF-shaped **401**. ✓

## Fix-story demo (`scripts/demo-event-hub.py --fix-story`) — BLOCKED (app defect)

The operator token was obtained non-interactively (the seeded `galaxy-admin` user via
`USER_PASSWORD_AUTH`, password read from Secrets Manager — never printed).

**First attempt (before the m-0346 fix):** failed at the first unregister (the idempotency
leg) with **HTTP 500** — `provisioning.delete_delivery_rule` called EventBridge `DeleteRule`
on a rule that still had its `delivery` target → `ValidationException: Rule can't be deleted
since it has targets.` Raised as red-flag **m-0346** (backend-developer). **Fixed in 3642df0**
(the delete path is now ListTargetsByRule → RemoveTargets → DeleteRule) + the IAM grant fix
**e0e77a2** (`events:ListTargetsByRule` on the API function, `+ RemoveTargets` on the sweeper).

**Second attempt (after the m-0346 fix + re-deploy):** legs 1–3 now pass — register with the
`eventType` filter → **201 (delivery verified active)**; publish immediately → **delivered**;
unregister → **204** and the rule is **GONE** (`describe_rule` → ResourceNotFoundException).
But **leg 4 (re-register with a different query) fails**: the registration 503s
`DeliveryActivationTimeout` after burning the full 20 s activation budget (API log
`Duration: 20368 ms`).

**Root cause (real AWS, the m-0015 adapter↔real-API class):** `verify_activation` publishes
the activation canary **once** (`put_events`), immediately after stage A confirms the rule
`ENABLED`. But an EventBridge rule takes a moment to propagate after creation — it reports
`ENABLED` before it actually starts matching events and delivering to its target. If the
canary is published in that window it is delivered **nowhere**; stage B then long-polls the
probe queue for the full 20 s budget and the registration fails `DeliveryActivationTimeout`.

**Evidence it is a race, not the event type:** a controlled diagnostic (fresh throwaway
registrations, back-to-back) gave `eventType=ProductSpecificationStateChangeEvent` → **201**
and `eventType=ProductOrderStateChangeEvent` → **503** — the *opposite* of the demo's leg
pattern. After a failure the probe queue (`galaxy-eventhub-_probe`) is empty (the canary was
never delivered) and `put_events` returned `FailedEntryCount=0` (accepted, just not delivered).
The canary DetailType / rule-suffix matching is correct field-for-field — the rule simply was
not matching yet when the single canary was published. Raised as red-flag **m-0353**
(backend-developer). Suggested fix: retry the canary publish during the activation window
(re-`put_events` every 2–3 s until observed or the deadline).

This blocked task 8.3's end-to-end demo and the real-AWS task 6.2. **The fix has landed**
(a74e5ba — stage B re-publishes the canary every 2.5 s until it is observed on the probe
queue or the deadline expires; the CR-1 fail-fast on a rejected entry is preserved per
publish; unit tests cover retry-until-observed and deadline expiry with re-publishes).
**Next:** re-deploy `Galaxy-dev-EventHub` (the service code is bundled into the API
Lambda), then re-run `npm run smoke` + the `--fix-story` demo + task 6.2, and update this
report. The re-deploy is staged and currently blocked on expired credentials (see status
above).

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

---

*This report will be updated once the re-deploy with the m-0353 fix (a74e5ba) runs:
`cdk deploy Galaxy-dev-EventHub`, `npm run smoke`, the `--fix-story` demo end to end, and
the passing demo transcript — currently blocked on expired `aws-toolkit` credentials.*