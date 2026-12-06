# Deploy report — add-cpq-simulator (stage: deploy)

**Date:** 2026-12-06 · **Profile:** `aws-toolkit` · **Region:** `us-east-2` · **Env:** `dev`
**Verdict:** stacks deployed and nag-clean; **9.2 smoke BLOCKED by an app defect** (board m-0239). See "Blocker" below.

## Stacks

| Stack | Status | Notes |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | UPDATE_COMPLETE | additive `SIMULATOR_REGISTRY` entry; re-deploy reports no changes |
| `Galaxy-dev-CpqSimulator` | UPDATE_COMPLETE | IAM grant + M2M endpoint host fixes applied; re-deploy reports no changes |
| `Galaxy-dev-OrderIntakeStub` | CREATE_COMPLETE | no changes on re-deploy |

`cdk diff` across all three (plus dependency stacks Foundation/Identity): **0 stacks with differences** after the final deploy. Seed custom resource ran at deploy (get-or-create config + 7 scenarios + 3 templates); re-deploy is a no-op, so reseeding creates no duplicates.

## Endpoints (from `infra/cdk-outputs.dev.json`)

- CPQ simulator control API: `https://tqwg6ahlk2.execute-api.us-east-2.amazonaws.com` (`/_sim/cpq/...`)
- CPQ simulator state table: `cpq-simulator-state`
- CPQ simulator API function role: `arn:aws:iam::203407759531:role/Galaxy-dev-CpqSimulator-CpqSimulatorApiFunctionExec-qxEN3AaPravs`
- Order-intake stub API: `https://fc5n3l2qu0.execute-api.us-east-2.amazonaws.com` (`/tmf-api/productOrderingManagement/v5/...`)
- Order-intake stub queue: `https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-order-intake-stub`

## Infra fixes committed during this deploy

1. `9fc40ed` — **fix(infra):** grant the CPQ simulator's `IdempotencyGateway` the shared `galaxy-idempotency` table (all five Powertools verbs; the m-0015 lesson). Verified working: submissions reached the target, so the control `Idempotency-Key` gateway persisted without AccessDenied.
2. `d57843d` — **fix(infra):** use the `amazoncognito.com` host for the simulator's M2M token endpoint (`bin/galaxy.ts`). The previous `amazonaws.com` host does not resolve (NXDOMAIN); every other component stack already uses `amazoncognito.com`.
3. `56fdb63` — **test(deploy):** the deploy smoke script `scripts/demo-cpq-simulator.py` and board answer m-0238.

## Smoke results (Migration Plan step 4 / runbook §3h)

Run via `scripts/demo-cpq-simulator.py` against the deployed dev environment:

| # | Check | Result |
|---|---|---|
| 1 | Unauthenticated `GET /config` → TMF 401 | ✅ pass (`401 MissingToken`, TMF-shaped) |
| 2 | Non-admin (PM) `PUT /scenario` → 403, scenario unchanged | ✅ pass (`403 Forbidden`; scenario still `happy`) |
| 3 | Admin `happy` submission → 201 recorded with order id | ❌ **blocked** — recorded `rejected`/`401 InvalidToken` from the stub (app defect, below) |
| 4–9 | idempotent re-submit / invalid-payload / downstream-error / async / invalid-config / reset / targetUrl repoint | ⏸ not reached (script halts on the first failed check) |

Independent confirmation: a correct M2M token (client-credentials grant at the `amazoncognito.com` endpoint, same client `b3mvjfo0per8tkug354ivjl05` and secret) returns **201 + an order** at the stub — the stub's auth and acceptance path are sound.

## Blocker (app defect — owner: backend-developer; board m-0239)

`simulators/cpq/src/cpq_simulator/deps.py` line 70 wires the target client as
`TargetClient(token_provider=get_token_provider)`. `get_token_provider()` **returns** `m2m.get_token` (a callable), but `TargetClient._post` calls `self._token_provider()` and uses the result as the bearer **string**. The simulator therefore sends `Authorization: Bearer <function get_token at 0x...>`, which the stub rejects as a malformed token (`InvalidToken`, ~2 ms, no JWKS fetch). `m2m.get_token()` is never invoked (zero "obtained M2M access token" log lines).

Unit tests miss it: `conftest.py` injects `FakeTargetClient` via `set_target_client` (bypassing `get_target_client`), and `test_m2m_target.py` builds `TargetClient(token_provider=lambda: SENTINEL_TOKEN)` directly. No test drives the production `get_target_client()` wiring.

**Required fix (backend-developer):** pass the resolved provider (e.g. `TargetClient(token_provider=get_token_provider())` or a request-time-resolving wrapper) and add a regression test that exercises the submission path through `deps.get_target_client()`. This is outside the devops write scope, so it is returned as CHANGES_REQUESTED rather than patched here.

## Cost check

No hourly- or idle-charged service added. All resources are serverless / scale-to-zero: Lambda, API Gateway HTTP API, DynamoDB (on-demand), SQS, EventBridge, Cognito, Secrets Manager, CloudWatch. Consistent with AGENTS.md §5/§7.

## Rollback notes

- The two infra fixes are additive and safe to keep; reverting them would re-break the M2M exchange and the idempotency grant.
- If the stacks must be removed, use the cleanup command below. CloudFormation rolls back failed deploys automatically; no stack was deleted to work around a failure.

## Cleanup command

```
npx cdk destroy Galaxy-dev-CpqSimulator Galaxy-dev-OrderIntakeStub Galaxy-dev-ComponentIdentities --profile aws-toolkit
```

(Then, per the runbook, explicitly remove the `galaxy-dev-cpq-simulator-m2m` Cognito client and its Secrets Manager secret — the provisioner Delete is a no-op, ADR-0004 / T-15.)

## Next

backend-developer fixes `deps.py` + adds the regression test → re-run `scripts/demo-cpq-simulator.py` (checks 3–9) → then task 7.5 real-AWS suite.