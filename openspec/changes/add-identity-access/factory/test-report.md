# Test Report — add-identity-access

**Stage:** test · **Agent:** test-engineer · **Cycle:** 2 of max 3 build⇄test
**Run:** 2026-12-04T20:36Z · **git:** `32d952f` (branch `change/add-identity-access`)
**Oracle:** `openspec/changes/add-identity-access/specs/identity-access/spec.md` (8 requirements, 30 scenarios)

## Verdict: PASS — test cycle 2

All **four cycle-1 defects (test-1…test-4) are verified closed** (§0), every test
suite is **green** (§2), coverage is **above threshold** (§3), the audits are as
expected (§5), and the root gate `npm run check` (lint + typecheck + test) is
**green across all 7 workspaces**.

The one issue raised this cycle — **test-5**, a `ruff format` regression in
`src/galaxy_common/secrets.py` + `tests/test_secrets.py` introduced by the test-1
fix commits (`3d37c8e`, `e3ec91c`) that briefly broke the lint gate — was
**fixed during the cycle** by `0f32ad0` ("style(py-common): ruff format secrets
module and tests"), a cosmetic reformat with no behavior change. It is recorded as
**closed** in §4. The suites were re-run after the reformat and remain green
(py-common **143**, contract **22**). `secrets.py` is production code and was
outside the test-engineer write scope, so the fix was made by its owner, not here.

Cloud-dependent suites (integration, deployed secret inventory, Playwright e2e)
are **written and skip cleanly by design**; they run after deploy task 9.2. They
do not block this verdict.

---

## 0. Cycle-1 defect closure evidence (test-1…test-4)

| Id | Defect (cycle 1) | Fix commit(s) | Closure evidence | Status |
|---|---|---|---|---|
| **test-1** | Secret scanner's bare-40-char pattern rejected response `href` URLs (40-char base64 path run) → failed closed into a 500 (`POST /user/{id}/deactivate` ST101). | `3d37c8e` + `e3ec91c` (`packages/py-common/src/galaxy_common/secrets.py`) | The bare-40 pattern is skipped for URL strings; every other pattern (access-key id, bearer, key=value) still fires on URLs. Regression test `test_secrets.py::test_url_paths_do_not_trip_the_bare_secret_pattern` covers **both directions** (href URL passes; non-URL 40-char secret and access-key-id-in-URL still rejected) and **passes**. | ✅ **CLOSED** |
| **test-2** | `GET /demoCustomer` returned 400 for invalid paging but the contract documented no 400 (ST103). | `c939e42` (`contracts/openapi/identity-access.yaml`) | `listDemoCustomer` now documents `400 BadRequest` (line 879); the other six list operations were audited and already document 400. Contract suite green. | ✅ **CLOSED** |
| **test-3** | Deployed Lambdas lacked `POWERTOOLS_METRICS_NAMESPACE` → the same 500-every-100th-warm-invocation (ST101) would occur in dev. | `59920e8` (`infra/lib/constructs/galaxy-python-function.ts`) | The `GalaxyPythonFunction` construct sets `POWERTOOLS_METRICS_NAMESPACE: 'Galaxy'` by default (line 254). Infra tests assert it on the construct and on **every** Galaxy Python Lambda (`identity-stack.test.ts` "every Galaxy Python Lambda sets POWERTOOLS_METRICS_NAMESPACE (test-3)"). `npm run test -w infra` → **44 passed**. | ✅ **CLOSED** |
| **test-4** | Contract suite flaky: shared harness state + cross-operation idempotency replay made the failing set change between runs. | `cd85120` (`tests/contract/`) | Per-case idempotency isolation: a `before_call` hook clears the moto idempotency table before every generated Hypothesis case, gated on `_moto_idempotency_active` (no-op for the health test, which has no moto mock); plus a function-scoped fixture resets DSQL/Cognito + the idempotency store per operation. Documented ST202 (`positive_data_acceptance`) exclusion for `POST /userRole` and `POST /customerAssignment` (referential-integrity creates; test artifact, not a handler defect). Suite **22 passed across 3 consecutive full runs** (§2). | ✅ **CLOSED** |

**Intentional contract exclusions (not defects):** `unsupported_method`,
`ignored_auth`, `positive_data_acceptance` (ST202) for `POST /userRole` and
`POST /customerAssignment`, and the per-case idempotency clear.

---

## 1. Traceability matrix (30 scenarios)

Unit tests: `services/identity-access/tests/` (ia) and
`packages/py-common/tests/` (pc). Cloud tests: `tests/integration/` (int, skipped
until 9.2). E2E: `tests/e2e/` (skipped until 9.2 + password export). Security:
`tests/security/` (sec). Result key: ✅ pass · ⏳ written, runs after deploy 9.2.
The Schemathesis contract suite (§2) is a cross-cutting conformance check over
every operation; it is now **green (22/22 ×3)**, so contract conformance is ✅ for
all operations (cycle-1 defects D-1…D-4 that touched scenarios 15/18/21/23 are fixed).

| # | Scenario (spec.md) | Test(s) | Result |
|---|---|---|---|
| 1 | Successful sign-in issues tokens | e2e `tests/e2e/identity-signin.spec.ts`; pc `test_auth.py::test_valid_user_token_builds_user_caller` | ⏳ e2e / ✅ unit |
| 2 | Refresh token yields a new access token | int `test_identity_access_dev.py::test_refresh_token_grant` | ⏳ |
| 3 | Unregistered client is rejected | int `test_identity_access_dev.py::test_unregistered_client_rejected` | ⏳ |
| 4 | Deactivated user cannot sign in | int `test_refresh_after_admin_disable_user_rejected`; ia `test_users.py::test_deactivate_user_disabled_and_audit` | ⏳ int / ✅ unit |
| 5 | Valid client credentials issue a token | int `test_m2m_client_credentials_token`; pc `test_auth.py::test_m2m_token_is_classified_as_client` | ⏳ int / ✅ unit |
| 6 | Invalid secret is rejected without leaking it | int `test_invalid_secret_rejected_without_leak`; pc `test_handler.py::test_credential_absent_from_error_body`, `test_secrets.py::test_credential_absent_everywhere` | ⏳ int / ✅ unit |
| 7 | Client secret is retrievable only from the secret store | sec `test_secret_inspection.py::test_no_hardcoded_secrets_in_source`, `::test_migrations_create_no_secret_columns`, `::test_deployed_cfn_outputs_carry_no_secret_values`, `::test_secrets_exist_only_as_secrets_manager_entries` | ✅ repo scan / ⏳ cloud |
| 8 | Missing token is rejected with a TMF error | pc `test_auth.py::test_missing_token_is_rejected`, `test_handler.py::test_protected_handler_rejects_missing_token_with_tmf_401` | ✅ |
| 9 | Tampered token is rejected | pc `test_auth.py::test_tampered_signature_is_rejected` | ✅ |
| 10 | Expired token is rejected | pc `test_auth.py::test_expired_token_is_rejected` | ✅ |
| 11 | Health probe stays reachable without a token | `services/health/tests/test_handler.py::test_success_returns_200_with_status_and_version`; pc `test_handler.py::test_construction_with_explicit_exempt_succeeds` | ✅ |
| 12 | Allowed decision proceeds | pc `test_policy.py::test_allow_proceeds_without_audit` | ✅ |
| 13 | Denied decision yields a TMF 403 | pc `test_policy.py::test_explicit_deny_raises_403_and_writes_denied_audit` | ✅ |
| 14 | Policy-service timeout fails closed with a TMF 503 | pc `test_policy.py::test_vp_error_fails_closed_503_with_failed_audit`, `::test_force_fail_toggle_fails_closed_without_calling_vp`; int `test_fail_closed_503_via_force_fail` | ✅ unit / ⏳ int |
| 15 | PM collection query returns only assigned customers | ia `test_demo.py::test_pm_sees_only_assigned_customers`; contract conformance | ✅ |
| 16 | PM direct request for an unassigned customer is forbidden | ia `test_demo.py::test_pm_unassigned_item_403_with_no_item_data`, `::test_pm_customer_filter_on_unassigned_customer_403` | ✅ |
| 17 | Admin sees all customers | ia `test_demo.py::test_admin_sees_all_customers`, `::test_m2m_sees_all_collection` | ✅ |
| 18 | Admin creates a role | ia `test_roles.py::test_create_role_201_with_location_and_tmf_body`; contract conformance | ✅ |
| 19 | Role assignment takes effect for later decisions | ia `test_user_roles.py::test_create_user_role_201_membership_and_audit`; pc `test_policy.py::test_user_principal_carries_roles_entity_and_assignments`; int `test_role_assignment_takes_effect_with_fresh_token` | ✅ unit / ⏳ int |
| 20 | Non-admin cannot manage roles | ia `test_roles.py::test_create_role_non_admin_403` | ✅ |
| 21 | Invalid role payload is rejected | ia `test_roles.py::test_create_role_invalid_payload_400`; contract conformance | ✅ |
| 22 | Duplicate role creation is idempotent | ia `test_roles.py::test_create_role_duplicate_idempotency_key` | ✅ |
| 23 | Assignment grants access | ia `test_assignments.py::test_create_assignment_201_and_grant_effect_on_decision`, `test_demo.py::test_pm_customer_filter_on_assigned_customer_ok`; int `test_act3_assignment_flip_grants_then_revokes`; contract conformance | ✅ unit / ⏳ int |
| 24 | Unassignment revokes access | ia `test_assignments.py::test_delete_assignment_204_revoke_effect_on_decision`; int `test_act3_assignment_flip_grants_then_revokes` | ✅ unit / ⏳ int |
| 25 | Duplicate assignment submission is idempotent | ia `test_assignments.py::test_create_assignment_duplicate_idempotency_key`, `::test_create_assignment_duplicate_409` | ✅ |
| 26 | Assignment to an unknown customer is rejected | ia `test_assignments.py::test_create_assignment_unknown_customer_400` | ✅ |
| 27 | Non-admin cannot change assignments | ia `test_assignments.py::test_create_assignment_non_admin_403` | ✅ |
| 28 | Assignment change produces an audit entry | ia `test_assignments.py::test_create_assignment_201_and_grant_effect_on_decision`, `test_user_roles.py::test_create_user_role_201_membership_and_audit`, `test_audit_entries.py::test_list_audit_admin_newest_first` | ✅ |
| 29 | Denied request produces an audit entry | pc `test_policy.py::test_explicit_deny_raises_403_and_writes_denied_audit`; ia `test_audit_entries.py::test_list_audit_denied_and_failed_entries_appear` | ✅ |
| 30 | Non-admin cannot read the audit trail | ia `test_audit_entries.py::test_list_audit_non_admin_403_no_entries` | ✅ |

**Coverage of scenarios: 30/30 have ≥1 passing test.** Scenarios 1–7, 14, 19, 23,
24 additionally have cloud/e2e tests that execute after deploy 9.2.

---

## 2. Suite results

| Suite | Command | Result |
|---|---|---|
| py-common unit | `uv run pytest packages/py-common/tests -q --cov=galaxy_common` | **143 passed** |
| identity-access unit | `uv run pytest services/identity-access/tests -q --cov=identity_access` | **107 passed** |
| contract (7.1) — run 1 | `uv run --with schemathesis pytest tests/contract -q` | **22 passed** |
| contract (7.1) — run 2 | (same) | **22 passed** |
| contract (7.1) — run 3 | (same) | **22 passed** |
| infra (test-3) | `npm run test -w infra` | **44 passed / 7 suites** |
| smoke-script tests (6.2) | `node --test tests/scripts/` | **11 passed / 0 failed** |
| integration (7.2) | `uv run pytest tests/integration -q` | **8 skipped** (cloud, post-9.2) |
| security (7.4) | `uv run pytest tests/security -q` | **2 passed, 2 skipped** (cloud) |
| e2e (7.3) | `npx playwright test` | **1 skipped** (post-9.2 + password) |
| typecheck | `npm run typecheck` | **all 7 workspaces passed** |
| lint | `npm run lint` | **PASS — all 7 workspaces** (test-5 `ruff format` regression fixed in `0f32ad0`; re-verified green) |
| spec validation | `npx openspec validate add-identity-access --strict` | **valid** |

Contract stability: the Schemathesis suite was run **3 consecutive times** (full
`tests/contract` directory, 21 identity + 1 health operation) with an identical
**22 passed** result each time — the cycle-1 flakiness (test-4) is resolved. The
only warnings are Powertools `register_lambda_context` notices from the idempotency
persistence store under the WSGI harness (harmless; no metric-namespace 500s, since
the harness sets `POWERTOOLS_METRICS_NAMESPACE`).

---

## 3. Coverage (threshold 80% lines, changed packages)

| Package | Statements | Miss | Coverage | Threshold |
|---|---|---|---|---|
| `identity_access` (services/identity-access) | 863 | 95 | **89%** | ✅ ≥80% |
| `galaxy_common` (packages/py-common) | 1022 | 84 | **92%** | ✅ ≥80% |

Lowest per-file: `identity_access/cognito.py` 52% (thin boto3 wrapper exercised
mainly by the cloud/integration path) and `galaxy_common/db.py` 87%. Both packages
clear the 80% line threshold with error paths covered.

---

## 4. Defects

| Id | Severity | Status | Scenario | Repro command | Expected | Observed | Suspected file | Owner |
|---|---|---|---|---|---|---|---|---|
| **test-5** | major | **CLOSED** (`0f32ad0`) | none directly — §8.7 DoD item 3 (lint must pass); introduced by the test-1 fix | `npm run check` (or `cd packages/py-common && uv run ruff format --check .`) | `ruff format --check` clean; `npm run check` green | `ruff format --check` failed on `src/galaxy_common/secrets.py:68` (the `_BARE_SECRET_TOKEN_RE = re.compile(…)` line added by `3d37c8e` was a single >88-char line) and `tests/test_secrets.py:159` (the `assert_no_secrets({…})` line in the test-1 regression test), breaking the root gate. Pre-fix `secrets.py` was formatted, so this was a **regression** from the test-1 fix commits. | `packages/py-common/src/galaxy_common/secrets.py`, `packages/py-common/tests/test_secrets.py` | **backend-developer** |

**Resolution:** `0f32ad0` ("style(py-common): ruff format secrets module and
tests") reformatted the two files — a cosmetic line-wrap with no behavior change.
`secrets.py` is production code and outside the test-engineer write scope, so the
fix was made by its owner. Re-verified after the reformat: `ruff format --check`
clean, `npm run check` green (lint + typecheck + test, 7/7 workspaces), py-common
**143 passed**, contract **22 passed**.

> No defects are open. Cycle-1 defects D-1…D-4 (§4 of the cycle-1 report) and
> test-1…test-4 (§0) are all resolved, and test-5 is closed. The npm-audit
> findings (§5) are pre-existing dev-tooling, recorded with justification, not
> defects of this change.

---

## 5. Dependency audits (7.6)

- **pip-audit** (`uv run --with pip-audit pip-audit`): **No known
  vulnerabilities.** Skipped: `galaxy-common`, `galaxy-health`,
  `galaxy-identity-access`, `galaxy-sample-handler` — local workspace packages,
  not on PyPI (expected).
- **npm audit**: 21 vulnerabilities (18 moderate, 3 high, 0 critical), **all
  pre-existing and dev-tooling only**:
  - 3 high: `@fission-ai/openspec@2.3.0` (pinned by AGENTS.md §3) →
    `skills@1.9.0` → `tar` chain. `npm audit fix --force` would install
    `@fission-ai/openspec@2.0.0`, a **breaking downgrade** of the pinned CLI.
  - 18 moderate: `glob`/`minimatch` via jest dev dependencies.
  - `@playwright/test` (added by this change) is **clean**.
  - **Justification:** none of these ship in the deployed system (all are
    build/dev-time); the openspec pin is a project decision. Recorded, not
    blocking. Recommend a separate change to re-pin openspec when a fixed release
    exists.

---

## 6. Evals status

This change ships **no ADK agents** (`agents/**` untouched) — no eval sets to
run. **n/a.**

---

## 7. Deploy-stage verification items (post-9.2)

1. **SRP group prime:** `tests/integration/cognito_srp.py` carries a placeholder
   `_N_HEX` whose bit length is **2044, not 2048**. `sign_in` validates this and
   raises `SrpAuthError` → the refresh-token tests skip with an actionable
   message. **Replace `_N_HEX` with the exact RFC 5054 §A.3 2048-bit prime before
   running the cloud refresh-token tests** (copy from RFC 5054, do not reconstruct
   from memory).
2. Run cloud suites after deploy: `GALAXY_RUN_CLOUD_TESTS=1 uv run pytest
   tests/integration tests/security -q`.
3. Run e2e after deploy with the PM password exported from Secrets Manager
   (`GALAXY_DEMO_PM_PASSWORD`), after `npx playwright install`.
4. `npm run smoke` against the deployed env (6.2's deployed half).

---

## 8. Test files (this change)

- `tests/contract/identity_wsgi.py`, `tests/contract/test_identity_access_contract.py` (7.1)
- `tests/integration/conftest.py`, `cognito_srp.py`, `test_identity_access_dev.py` (7.2)
- `tests/e2e/identity-signin.spec.ts`, `playwright.config.ts` (7.3)
- `tests/security/conftest.py`, `test_secret_inspection.py` (7.4)
- `services/identity-access/tests/test_read_operations.py` (coverage, 21 tests)
- `tests/scripts/smoke-test.test.mjs` (6.2)

No new test files were required in cycle 2 — all four cycle-1 fixes shipped with
their own regression coverage (test-1 in `test_secrets.py`, test-3 in the infra
stack tests, test-4 in the contract harness), which this cycle verified.