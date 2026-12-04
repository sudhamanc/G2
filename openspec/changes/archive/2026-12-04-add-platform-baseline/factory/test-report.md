# Test report: add-platform-baseline

Verdict: **PASS**
Run: 2026-12-04T12:25Z · branch `change/add-platform-baseline` @ 5577c30 (test-stage commits follow)
Run by: test-engineer (independent of the build stage; all build verification commands re-run from scratch)

Scope: tasks 5.1 (auto-pickup verification), 5.2 (Schemathesis contract test), 5.4 (traceability matrix, checks, coverage). Audit results from task 5.3 (`factory/audit-notes.md`) folded in below.

> **Requirement-count note:** the handoff and factory log cite "12 ADDED requirements"; the spec delta actually contains **11 requirement headers and 17 scenarios** (verified by `grep -c '^### Requirement:'` and `grep -c '#### Scenario:'`). All 17 scenarios are traced below. The discrepancy is bookkeeping only — the spec validates clean under `npx openspec validate add-platform-baseline --strict`.

## Traceability

Every `#### Scenario:` in `specs/platform-baseline/spec.md` mapped to named tests. "Deploy-stage" rows are verified by tasks 7.1–7.2 (deploy stage, not yet run) and carry their local proxy evidence where one exists.

| # | Requirement | Scenario | Test(s) / verification | Result |
|---|---|---|---|---|
| 1 | Single-step deployment | First deployment succeeds | Deploy-stage task 7.1 (`cdk deploy` prints `HealthEndpointUrl`). Local proxy: `infra/test/baseline-stack.test.ts::exposes the HealthEndpointUrl output` | PASS (local proxy); deploy pending |
| 2 | Single-step deployment | Deployment is blocked when the compliance gate fails | `infra/test/aspects.test.ts::RegionConfinementCheck::throws naming the stack path and region when the stack targets another region`; `::RequiredTagsCheck::throws naming the construct path and the missing tag when component is absent` — both fail synth (non-zero exit) before any resource exists; cdk-nag errors fail synth via `bin/galaxy.ts` wiring (exercised by `npm run infra:check`) | PASS |
| 3 | Region confinement | Definition confined to the designated region | `infra/test/aspects.test.ts::passes on a stack pinned to us-east-2`; `bin/galaxy.ts` pins `us-east-2`; `npm run infra:check` exits 0 | PASS |
| 4 | Region confinement | Out-of-region resource is rejected | `infra/test/aspects.test.ts::throws naming the stack path and region when the stack targets another region`; `::throws on an environment-agnostic stack (unresolved region token)` — failure names stack path + region | PASS |
| 5 | Idempotent re-deployment | Re-deploy with no changes | Deploy-stage task 7.2 (re-run `cdk deploy`, `cdk diff` empty, identical resource set). Not testable locally (requires a deployed stack) | Deploy pending (7.2) |
| 6 | Environment tagging | Baseline resources are tagged | `infra/test/baseline-stack.test.ts::resources carry the project/env/component tags`; deploy-stage 7.2 confirms on live resources | PASS |
| 7 | Environment tagging | Missing tag fails the check | `infra/test/aspects.test.ts::throws naming the construct path and the missing tag when component is absent` — names construct + missing tag | PASS |
| 8 | Compliance scan with zero findings | Clean scan on the baseline | `npm run infra:check` (cdk synth + cdk-nag `AwsSolutionsChecks`) re-run by test-engineer: exit 0, zero findings | PASS |
| 9 | Health endpoint reports platform liveness | Successful health check | `services/health/tests/test_handler.py::test_success_returns_200_with_status_and_version`; `tests/contract/test_health_contract.py::test_health_endpoint_conforms_to_contract[health][GET /health]` (Schemathesis, 200 path); deploy-stage 7.2 smoke | PASS |
| 10 | Health endpoint reports platform liveness | Health check reports internal failure | `services/health/tests/test_handler.py::test_forced_failure_returns_500_tmf_error`, `::test_missing_build_version_returns_500`, `::test_empty_build_version_returns_500`; TM-02 guard `infra/test/baseline-stack.test.ts::TM-02: HealthFunction env never sets HEALTH_FORCE_FAIL and always sets a non-empty BUILD_VERSION` proves the toggle is unreachable in deployed config | PASS |
| 11 | Post-deploy smoke test | Smoke test passes after deployment | `tests/scripts/smoke-test.test.mjs::smoke test exits 0 against a healthy endpoint (contract satisfied)` (local stub); deploy-stage 7.2 runs `npm run smoke` against the live endpoint | PASS (local); deploy pending |
| 12 | Post-deploy smoke test | Smoke test fails on an unreachable endpoint | `tests/scripts/smoke-test.test.mjs::smoke test exits 1 on an unreachable endpoint and reports not-healthy`; also `::smoke test exits 1 on a generic 200 with a wrong body (T2 false-green guard)`; deploy-stage 7.2 | PASS (local); deploy pending |
| 13 | Cost-minimal idle footprint | Idle inventory after deployment | Deploy-stage 7.2 (idle inventory check). Local proxy: `infra/test/baseline-stack.test.ts::contains only baseline resources (no shared foundation)` — template contains only Lambda + API GW + logs (all per-request/per-event billed; no always-on or hourly-charged resource type) | PASS (local proxy); deploy pending |
| 14 | Component-group isolation | Baseline deploys only its own unit | `infra/test/baseline-stack.test.ts::contains only baseline resources (no shared foundation)` — asserts no Cognito/DynamoDB/Events/SQS/DSQL/AppSync/SecretsManager/KMS/S3/CloudFront/WAFv2/ECS/EC2/StepFunctions/SNS resources | PASS |
| 15 | One-command repository tooling | Clean checkout passes | `npm run check` re-run by test-engineer: exit 0 — lint, typecheck and test across all discovered workspaces (`services/health`, `infra`) | PASS |
| 16 | One-command repository tooling | Failing workspace is named | Test-engineer experiment (task 5.1 run): temp workspace `services/tmp-autopickup` with one failing test → `npm run test` exits 1, output names `services/tmp-autopickup` and the failing test `test_autopickup_package_is_discovered_and_tested` | PASS (verified; temp workspace removed) |
| 17 | New workspaces are picked up automatically | New service folder is included | Test-engineer experiment (task 5.1): throwaway `services/tmp-autopickup/` workspace (pyproject + src + one passing test) discovered with **zero tooling config change**; its lint, typecheck and test all executed under `npm run check` (exit 0); after removal, `npm run test` exits 0 and `uv.lock` restored to committed state | PASS |

**Coverage of the matrix:** 15/17 scenarios proven by named passing tests now; scenarios 5 (idempotent re-deployment) and the deploy-side halves of 1, 11, 12, 13 are deploy-stage verifications (tasks 7.1–7.2) with passing local proxies where one exists. No scenario is untested.

## Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| Health handler unit | `uv run pytest -q --cov=galaxy_health` (services/health) | 6 | 0 | 0 | 0.08s |
| Infra CDK (jest) | `npx jest` (infra) | 17 | 0 | 0 | ~12s |
| Contract (Schemathesis 4.35.0) | `uv run --with schemathesis pytest tests/contract -q` | 1 | 0 | 0 | 0.2–0.4s |
| Smoke script (node:test) | `node --test tests/scripts/` | 6 | 0 | 0 | ~6.3s |
| Root tooling | `npm run check` | exit 0 | — | — | — |
| Infra gate | `npm run infra:check` (check + cdk synth, zero nag findings) | exit 0 | — | — | — |
| Spec validation | `npx openspec validate add-platform-baseline --strict` | valid | — | — | — |
| Contract lint | `npx @redocly/cli lint contracts/openapi/health.yaml` | valid, exit 0 | — | — | — |

No flaky tests observed: the smoke-script suite and the contract test were each run twice with identical results.

### Contract test notes (task 5.2)

- `tests/contract/test_health_contract.py` drives the **real** Lambda handler through a WSGI adapter (`tests/contract/health_wsgi.py`, API Gateway proxy event in/out) and validates every generated request/response against `contracts/openapi/health.yaml`: status-code conformance, content type, and the `HealthStatus` response schema (`status` const `"ok"`, non-empty `version`, `additionalProperties: false`).
- **500 path:** unreachable without the test-only `HEALTH_FORCE_FAIL` toggle or a missing `BUILD_VERSION` — neither exists in a healthy deployment (stack never sets the toggle; asserted by the TM-02 guard). Documented in `tests/contract/README.md` and the test module docstring; the 500 path is covered by the three handler unit tests above.
- **Non-vacuity proven:** the same validation run against a deliberately broken app (wrong `status` value, empty `version`) fails with a response-schema violation.
- `unsupported_method` check excluded with a written reason: it enforces the RFC 405+`Allow` convention, but this platform's method gating lives at the API Gateway edge (404 for unrouted methods); GET-only routing is asserted in `infra/test/baseline-stack.test.ts` (`RouteKey: 'GET /health'`) and mirrored by the harness.
- Schemathesis is provided ephemerally (`uv run --with schemathesis`) so the committed `uv.lock` / `package-lock.json` stay untouched.

### Auto-pickup verification (task 5.1)

Recorded run: throwaway `services/tmp-autopickup/` workspace created (pyproject.toml + `src/galaxy_tmp_autopickup` + one passing test). `npm run check` discovered it with no tooling config change and executed lint (ruff check + format), typecheck (mypy --strict) and test (pytest) for it — all passed, root run exit 0. A failing-test variant made `npm run test` exit 1 naming the workspace and the failing test. The workspace was then removed; `npm run test` exits 0 again and `uv.lock` was restored to its committed state. The temp workspace was never committed.

## Coverage

| Package | Lines % | Threshold | Notes |
|---|---|---|---|
| `services/health` (`galaxy_health`) | **100%** (19/19 stmts) | ≥80% ✓ | error paths included (forced-failure, missing/empty `BUILD_VERSION`) |
| `infra/lib/aspects.ts` | 100% | ≥80% ✓ | |
| `infra/lib/baseline-stack.ts` | 100% | ≥80% ✓ | |
| `infra/lib/build-version.ts` | 83.3% | ≥80% ✓ | uncovered: git-describe fallback line (defensive) |
| `infra/lib/constructs/galaxy-http-api.ts` | 100% | ≥80% ✓ | |
| `infra/lib/constructs/galaxy-python-function.ts` | 95.8% | ≥80% ✓ | uncovered: Docker-fallback bundling line (local uv path exercised) |
| `infra/lib` (aggregate) | **97.4%** | ≥80% ✓ | |

## Dependency audits (task 5.3, folded in)

From `factory/audit-notes.md` (devops-engineer, 2026-12-04), re-confirmed current against the committed lockfiles:

| Audit | Scope | Result |
|---|---|---|
| `npm audit --omit=dev` | root workspace (lockfile-wide) | 0 vulnerabilities |
| `npm audit --omit=dev --workspace @galaxy/infra` | infra workspace | 0 vulnerabilities |
| `uvx pip-audit -r` (export of committed `uv.lock`, `--frozen --all-groups`) | 17 pinned packages incl. dev toolchain | no known vulnerabilities |

No findings → no dispositions. Re-run both audits on every change that touches `package-lock.json` or `uv.lock` (this test stage did not touch either).

## Defects

None. No blocker, major or minor defects found. All suites green, all locally-provable scenarios pass, coverage above threshold on every changed package.

### Observations (not defects)

1. **Requirement count:** handoff/log say 12 requirements; the spec delta has 11 (17 scenarios). Bookkeeping only; spec validates clean. Suggest the factory correct the count in future handoffs.
2. **Suppression count:** `bin/galaxy.ts` carries 3 acknowledged cdk-nag suppressions (APIG4, IAM4, L1) vs the design's "exactly one". Already accepted by the factory (log §10) with written reasons; the spec requirement (zero *findings*) holds — synth exits 0.
3. **Root-level test wiring:** `tests/scripts/` (node:test) and `tests/contract/` (Schemathesis) are not discovered by `scripts/workspace-tasks.mjs` (which scans component workspaces only). They are run via their documented commands (`node --test tests/scripts/`, `uv run --with schemathesis pytest tests/contract -q`). A follow-up could wire a root `test:all` script; not required by this change's tasks.

## Agent evals

N/A — this change contains no agents (`agents/**` untouched).

---

```handoff
status: PASS
change: add-platform-baseline
stage: test
agent: test-engineer
summary: Tasks 5.1, 5.2 and 5.4 complete. Auto-pickup verified with a throwaway workspace (lint/typecheck/test executed with zero config change; failing-workspace scenario also re-verified; temp workspace removed, uv.lock restored). Schemathesis contract test committed under tests/contract/ for the 200 path (non-vacuity proven; 500 path documented as unit-test-covered). Added 6 committed tests for scripts/smoke-test.mjs (error paths + TM-03 URL guard), closing a test gap. All 17 scenarios traced: 15 by named passing tests, the rest to deploy-stage tasks 7.1–7.2 with passing local proxies. npm run check and npm run infra:check exit 0; coverage 100% (services/health) and 97.4% (infra lib); audits clean; no defects.
artifacts:
  - openspec/changes/add-platform-baseline/factory/test-report.md
  - tests/contract/test_health_contract.py
  - tests/contract/health_wsgi.py
  - tests/contract/conftest.py
  - tests/contract/README.md
  - tests/scripts/smoke-test.test.mjs
issues: []
questions: []
next: factory
```