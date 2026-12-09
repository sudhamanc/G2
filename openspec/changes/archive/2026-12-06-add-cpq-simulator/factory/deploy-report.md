# Deploy report — add-cpq-simulator (stage: deploy)

**Date:** 2026-12-06 · **Profile:** `aws-toolkit` · **Region:** `us-east-2` · **Env:** `dev`
**Verdict:** **PASS** — stacks redeployed with the token-wiring fix (`f3fbb34`); the full 9.2 smoke (Migration Plan step 4 / runbook §3h) passes end to end. Tasks 9.1 and 9.2 ticked.

## Stacks

| Stack | Status | Notes |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | UPDATE_COMPLETE | redeployed (synth differed — asset-hash artifact only, see below); re-deploy reports no changes |
| `Galaxy-dev-CpqSimulator` | UPDATE_COMPLETE | redeployed with the `f3fbb34` code fix (`deps.py` token wiring); re-deploy reports no changes |
| `Galaxy-dev-OrderIntakeStub` | unchanged | `cdk diff`: no differences — not redeployed |
| `Galaxy-dev-Identity` | UPDATE_COMPLETE | updated as a deploy dependency; code-only update, asset content **byte-identical** to the previous deployment (verified) |

After the deploy, `cdk diff` across all five stacks (Foundation, Identity, ComponentIdentities, CpqSimulator, OrderIntakeStub): **0 stacks with differences**.

### Asset-hash artifact (investigated, no action needed)

The first `cdk diff` of this redeploy showed `Code.S3Key` changes on the Identity and ComponentIdentities Lambda functions even though no commit since the last deploy touched their code. Investigation:

- The deployed asset zips (downloaded from the CDK asset bucket) are **byte-identical** to fresh local bundles of the same entries (`infra/lambda/m2m-provisioner`, `services/identity-access`) — `diff -rq` reports no differences.
- Asset hashes are deterministic across fresh synth runs (verified with a clean output directory).
- The S3Key change is therefore a bundling/packaging artifact, not a code change. The deploy updated those functions with identical content; the diff tree is now clean.

## Preflight (task 9.1)

- `aws sts get-caller-identity`: account `203407759531`, `AccountFullAccessRole` — credentials valid.
- `CDKToolkit` bootstrap in us-east-2: `CREATE_COMPLETE`.
- `npm run infra:check`: **clean** — all 19 workspace test suites pass; `cdk synth` succeeds, nag-clean.
- Deploy order per tasks 9.1: ComponentIdentities → CpqSimulator (OrderIntakeStub unchanged, skipped). The seed custom resource is get-or-create; the re-deploy ran no duplicate seeding.

## Endpoints (from `infra/cdk-outputs.dev.json`)

- CPQ simulator control API: `https://tqwg6ahlk2.execute-api.us-east-2.amazonaws.com` (`/_sim/cpq/...`)
- CPQ simulator state table: `cpq-simulator-state`
- CPQ simulator API function role: `arn:aws:iam::203407759531:role/Galaxy-dev-CpqSimulator-CpqSimulatorApiFunctionExec-qxEN3AaPravs`
- Order-intake stub API: `https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com` (`/tmf-api/productOrderingManagement/v5/...`)
- Order-intake stub queue: `https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-order-intake-stub`

## Smoke results (Migration Plan step 4 / runbook §3h) — all pass

Run via `scripts/demo-cpq-simulator.py` against the deployed dev environment (secrets read from Secrets Manager at run time; TM-03 URL guard active):

| # | Check | Result |
|---|---|---|
| 1 | Unauthenticated `GET /config` → TMF 401 | ✅ pass (`401 MissingToken`, TMF-shaped) |
| 2 | Non-admin (PM) `PUT /scenario` → 403, scenario unchanged | ✅ pass (`403 Forbidden`; scenario still `happy`) |
| 3 | Admin `happy` submission → 201 recorded with order id | ✅ pass (`201 completed`, `orderId=po-e0db7fca`, attempts=1, 3 `place` entries; exactly one order at the stub for `externalId=cpq-tpl-ott-dia-3site-5`) — **the `f3fbb34` token fix works: the stub accepted the M2M token** |
| 4 | Idempotent re-submit (same control `Idempotency-Key`) → original result, one order at the stub | ✅ pass (same submission id `bf2ca8a1-…`, same orderId; still one order at the stub) |
| 5 | `invalid-payload` → recorded 400, no retry | ✅ pass (`rejected`/`400`, attempts=1, message names the item: `productOrderItem[1].product is required`) |
| 6 | `downstream-error` at 100% failure → retries with same key | ✅ pass (`failed`, attempts=3, all `injected`, stable target-facing identity reused) |
| 7 | Async (SQS) channel marker recorded | ✅ pass (`channel=async`, SQS `AsyncAcceptance` accepted + messageId) |
| 8 | Invalid config (`failureRate: 150`) → 400, previous config still in effect | ✅ pass (`400 failureRate must be between 0 and 100 or null`; failureRate still null, targetUrl still set) |
| 9 | Reset → empty collection, `X-Total-Count: 0` | ✅ pass (`configRestored=true`, 8 submissions cleared; `X-Total-Count: 0`) |
| — | `targetUrl` pointed at the stub `ApiEndpoint` | ✅ pass (config-only seam; environment left pointed at the stub, ready for task 7.5) |

### Smoke-script fix committed during this run

`d37ccf4` — **fix(deploy):** `get_stub_order` in `scripts/demo-cpq-simulator.py` used the low-level DynamoDB client, so `orderId` came back as the raw `{'S': …}` attribute-value wrapper and the one-order comparison failed even though the submission itself succeeded. Switched to the resource API (plain Python types). App code was unaffected.

## Infra fixes committed during the original deploy (context)

1. `9fc40ed` — grant the CPQ simulator's `IdempotencyGateway` the shared `galaxy-idempotency` table (all five Powertools verbs; the m-0015 lesson).
2. `d57843d` — use the `amazoncognito.com` host for the simulator's M2M token endpoint (`bin/galaxy.ts`).
3. `56fdb63` — the deploy smoke script `scripts/demo-cpq-simulator.py`.

The 9.2 blocker from the first deploy run (board m-0239, `deps.py` token-wiring defect) was fixed by backend-developer in `f3fbb34` with two regression tests driving the production `deps.get_target_client()` wiring; this redeploy + smoke verifies the fix end to end.

## Cost check

No hourly- or idle-charged service added or changed. All resources are serverless / scale-to-zero: Lambda, API Gateway HTTP API, DynamoDB (on-demand), SQS, EventBridge, Cognito, Secrets Manager, CloudWatch. Consistent with AGENTS.md §5/§7. Nothing in this change would be replaced or deleted by the redeploy (code-only Lambda updates).

## Rollback notes

- The redeploy was code-only (Lambda asset updates); CloudFormation rolled nothing back and no stack was deleted to work around a failure.
- The infra fixes (`9fc40ed`, `d57843d`) are additive and safe to keep; reverting them would re-break the M2M exchange and the idempotency grant.
- If the stacks must be removed, use the cleanup command below.

## Cleanup command

```
npx cdk destroy Galaxy-dev-CpqSimulator Galaxy-dev-OrderIntakeStub Galaxy-dev-ComponentIdentities --profile aws-toolkit
```

(Then, per the runbook, explicitly remove the `galaxy-dev-cpq-simulator-m2m` Cognito client and its Secrets Manager secret — the provisioner Delete is a no-op, ADR-0004 / T-15.)

## Next

Task 7.5 — the real-AWS integration suite (`tests/integration/test_cpq_simulator_dev.py`, test-engineer) can now run: the environment is deployed, smoke-verified, and the simulator's `targetUrl` is pointed at the stub receiver.