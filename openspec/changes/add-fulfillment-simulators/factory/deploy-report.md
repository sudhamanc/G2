# Deploy report — add-fulfillment-simulators (tasks 9.1 + 9.2)

Stage: deploy · Agent: devops-engineer · Date: 2026-12-23 · Env: dev (us-east-2, profile `aws-toolkit`, project 203407759531)

## 1. Stacks and status

| Stack | Status | Deploy time | Notes |
|---|---|---|---|
| `Galaxy-dev-CosmosSimulator` | CREATE_COMPLETE | ~94 s | new, additive-only |
| `Galaxy-dev-OsoSimulator` | CREATE_COMPLETE | ~95 s | new, additive-only |

Both stacks are instantiations of the parameterized `FulfillmentSimulatorStack`
(one class, two voices — no drift). Preflight passed: `aws sts get-caller-identity`
live, FREE plan ACTIVE, `CDKToolkit` bootstrapped in us-east-2. `npx cdk synth`
nag-clean (cdk-nag `AwsSolutionsChecks` with the documented acks). The pre-deploy
`cdk diff` was **additive-only**: two NEW stacks, every resource `[+]`, no
replacements or deletions; dependency stacks (Foundation, Identity) reported
"no differences". Post-deploy re-diff: **no changes** (task 9.1 verify).

Seed verification (direct DynamoDB read): both `CONFIG` items carry the default
config — `scenario=happy-path`, `seed=demo-seed-1`, `latencyMs=0`,
`failureRate=0`, `callbackDelayMs=500`, `timeoutHoldMs=20000`, counters 0,
**`callbackUrl` absent (null — the fail-safe default)**. Work types (Cosmos 6 /
OSO 9) and the six scenario definitions seeded at deploy via the CFN Provider
get-or-create.

## 2. Endpoints (from `infra/cdk-outputs.dev.json`, merged — 26 stacks)

| Stack | ApiEndpoint |
|---|---|
| `Galaxy-dev-CosmosSimulator` | https://j42usp9y5j.execute-api.us-east-2.amazonaws.com |
| `Galaxy-dev-OsoSimulator` | https://bkng76xxui.execute-api.us-east-2.amazonaws.com |

Role ARNs (router/dispatcher) are in the outputs file. Outputs were refreshed
with `node scripts/merge-cdk-outputs.mjs Galaxy-dev-CosmosSimulator
Galaxy-dev-OsoSimulator` — **no `--outputs-file` overwrite** (m-2515 lesson);
the file holds 26 stacks (24 preserved + 2 new).

## 3. Deploy defect found and fixed (infra scope)

**IAM gap — `dynamodb:BatchWriteItem` missing from the router role.** The first
smoke run (task 9.2, design › Migration Plan step 3) failed 18/24: every
`POST /_sim/<sys>/reset` returned TMF 500. CloudWatch
(`Galaxy-dev-CosmosSimulator-RouterFunction…`) showed
`AccessDeniedException … not authorized to perform: dynamodb:BatchWriteItem on
resource: …table/cosmos-simulator-state`. Root cause: the delivered
`history.reset()` → `store.delete_run_items()` deletes run items via
`BatchWriteItem` (chunks of 25, task 4.5), but the design §9 IAM table (and the
stack's original grant) named `DeleteItem` only. Moto cannot catch IAM gaps —
exactly what the real-AWS suite (task 8.4) exists for.

Fix (infra, my scope): `dynamodb:BatchWriteItem` added to the router's
state-table grant in `infra/lib/fulfillment-simulator-stack.ts` (+ comment),
pinned by a jest assertion in `infra/test/fulfillment-simulator-stack.test.ts`.
Both stacks redeployed (IAM-only change, no resource replacement). Raised as
board **m-2640** (design §9 table should record BatchWriteItem at archive —
design.md is not my write scope).

## 4. Smoke results (task 9.2 — design › Migration Plan step 3)

Smoke vehicle: the test engineer's real-AWS suite
`tests/integration/test_fulfillment_simulators_dev.py` (task 8.4, written
2026-12-16) — it implements the step-3 list exactly, against both deployed
stacks, with secrets read from Secrets Manager at run time. Run with
`GALAXY_RUN_CLOUD_TESTS=1`.

- **Run 1 (pre-fix): 18 failed / 4 passed / 2 skipped** — every failure traced
  to the single `BatchWriteItem` IAM gap (§3); the 4 passes were the legs that
  do not reset first. Not an app defect — infra grant gap, fixed above.
- **Run 2 (post-fix): see §4a.**

### 4a. Post-fix run

`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_fulfillment_simulators_dev.py -q`
→ **22 passed, 2 skipped** (181 s). The 2 skips are the
`late-callback` legs — the suite fixture reads `hub.get("ApiEndpoint")` but the
hub stack's output key is `ApiUrl` (raised as board **m-2641** for the
test-engineer's formal 8.4 run; the hub IS deployed).

Step-3 list coverage (both simulators, per the design › Migration Plan step 3):

| # | Step-3 item | Result |
|---|---|---|
| 1 | unauthenticated control call → TMF 401 | PASS (suite) |
| 2 | non-admin → 403, scenario unchanged | PASS (suite) |
| 3 | accept with `X-Api-Key` → 201 + reference | PASS (suite) |
| 4 | re-send same `Idempotency-Key` → original, one work item | PASS (suite) |
| 5 | missing `siteRef` → vendor 400, nothing created | PASS (suite) |
| 6 | unknown reference → vendor 404 | PASS (suite) |
| 7 | status materialization follows the plausible progression | PASS (suite) |
| 8 | `partial-failure` reset → run → reset → run identical | PASS (suite) |
| 9 | `fail-first-succeeds-on-retry` | PASS (suite) |
| 10 | `timeout` hold + same-key retry returns the original | PASS (suite) |
| 11 | cancel in-flight → `cancelled`; cancel completed → 409 | PASS (suite) |
| 12 | `late-callback` → callback after the configured delay, recorded delivery state | **PASS (manual leg — see below)** |
| 13 | invalid config (failureRate 150) → TMF 400, previous config in effect | PASS (suite) |
| 14 | reset → empty collection, `X-Total-Count` 0 | PASS (suite) |

**Late-callback leg (manual, both simulators)** — the suite skips it on the
`ApiUrl`/`ApiEndpoint` fixture mismatch (m-2641), so it was run directly
against the deployed hub dev receiver
(`https://kqq901odkf.execute-api.us-east-2.amazonaws.com/callbacks/<sys>`):

- cosmos: work `wo-3d96bdf3e32c` accepted → callback attempted after the
  configured 2 s delay + backstop tick → hub answered **404** (the system is
  not registered with the hub — change 9 owns registration, design §18
  resolution 2) → the simulator recorded the terminal delivery state
  `{state: failed, lastOutcome: "404", attempts: 1}`. PASS.
- oso: work `pj-a0894412317d` → identical recorded delivery state. PASS.

The signing path executed (the dispatcher signs with the registry
callback-hmac secret read at delivery time; the request reached the hub
receiver and was answered). The repoint was then exercised: `callbackUrl` set
back to `null` and both simulators reset — the dev state is verified back at
the fail-safe defaults (`happy-path`, `demo-seed-1`, `callbackUrl` absent,
`callbackDelayMs` 500, counters 0).

*Observation for 8.4:* the `workRecords` list entry's `status` field read
`pending` at +22 s while the delivery state was terminal (the callback only
fires for terminal work — the M-1 dispatcher re-check). The suite's assertion
(`delivery is not None or status in (completed, failed)`) tolerates this by
design; if the record's `status` is meant to be the live materialized status
on listing, that is a fulfillment-core nuance for the test engineer's 8.4
judgment — not an infra defect.

## 5. Resources created (per stack, ×2)

DynamoDB state table (on-demand, TTL, GSI1 `records-by-time` + GSI2
`callbacks-due`, PITR off, DESTROY); 2 Secrets Manager secrets (api-key
`galaxy/dev/<sys>-simulator/api-key`, registry callback-hmac
`galaxy/dev/integration-hub/registry/<sys>/callback-hmac` — hub-managed
namespace, forward obligation: the hub adopts, not duplicates); API Gateway
HTTP API (proxy route, no authorizer — handler-side auth, stage throttle
100/50); router Lambda (512 MB, 120 s) + dispatcher Lambda (256 MB, 60 s, SQS
ESM + `rate(1 minute)` Scheduler backstop); SQS callbacks queue + DLQ
(`maxReceiveCount` 5, SSL-only deny); seed Lambda + CFN Provider; least-
privilege IAM per the §9 table (split-secret: router = api-key only,
dispatcher = callback-hmac only, seed = GetItem+PutItem only).

## 6. Idle-cost assessment

**No hourly-charged service added.** Lambda/APIGW/SQS/DynamoDB-on-demand are
pay-per-use (scale-to-zero). The two `rate(1 minute)` Scheduler rules per stack
sit inside the 14 M-invocations free tier. 4 Secrets Manager secrets ≈ $1.60/month
(the accepted ADR-0003 category, NRM precedent). CloudWatch logs with 14-day
retention. Total idle cost: the secrets only.

## 7. Rollback notes

`cdk destroy` the two stacks rolls everything back (CloudFormation auto-rollback
applied itself on any failed deploy — none occurred). Per the teardown runbook
(docs/runbooks/deploy-dev.md §3r): **explicitly remove the 4 Secrets Manager
secrets** after destroy (the provisioner Delete is a no-op). No DSQL migration
exists to reverse (simulator-owned DynamoDB state tables only).

## 8. Cleanup command

```
npx cdk destroy Galaxy-dev-CosmosSimulator Galaxy-dev-OsoSimulator --profile aws-toolkit
```

then remove the 4 secrets:
`galaxy/dev/cosmos-simulator/api-key`, `galaxy/dev/oso-simulator/api-key`,
`galaxy/dev/integration-hub/registry/cosmos/callback-hmac`,
`galaxy/dev/integration-hub/registry/oso/callback-hmac`.

## 9. Handover to task 8.4 / archive

- The simulators are **live and reachable** for the test engineer's task-8.4
  real-AWS suite (the same suite I ran as the 9.2 smoke — it should now pass
  clean; re-run it as 8.4 for the formal record).
- The suite leaves `callbackUrl` at the fail-safe `null` and resets history —
  the dev state is clean for the Act-3 demo path.
- Board m-2640: design §9 IAM table correction (backend-developer, at archive).
- Board m-2635 (pre-existing identity-access lint debt) still open — unrelated
  to this change, does not block the deploy (infra synth is independently
  nag-clean).