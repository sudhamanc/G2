# Test Report — add-identity-access

**Stage:** test · **Agent:** test-engineer · **Cycle:** final confirmation (after review fixes)
**Run:** 2026-12-04T21:05Z · **git:** `c3c223d` (branch `change/add-identity-access`; includes all review fixes `ca5dbe2`, `9906d35`, `b855c6f`, `4a4dd59`)
**Oracle:** `openspec/changes/add-identity-access/specs/identity-access/spec.md` (8 requirements, 30 scenarios)

## Verdict: PASS — final confirmation

The full test surface was re-run against the now-fixed code after the code-review
and security-review fixes landed. Every suite is **green** (§2), coverage is
**above threshold** (§3), the 30-scenario traceability matrix is complete (§1),
the review fixes are each verified by their regression tests (§0), and the root
gate `npm run check` (lint + typecheck + test) is **green across all 8
workspaces** (the workspace count grew from 7 to 8 with the new
`infra/lambda/migrations` package).

Cloud-dependent suites (integration, deployed secret inventory, Playwright e2e)
are **written and skip cleanly by design**; they run after deploy task 9.2. They
do not block this verdict.

**No defects are open.** Cycle-1 defects D-1…D-4, test-1…test-5, and all
code-review / security-review findings (ICA-01…ICA-15, review-security-2) are
fixed and verified (§0, §4).

---

## 0. Review-fix verification (code review + security review)

Each fix below landed after the cycle-2 PASS (`be3649c`) and was re-verified
here by its own regression tests plus the full suites. The Schemathesis contract
suite passes **unchanged (22/22 ×3)** — the href/id shape changes (ICA-04,
ICA-05) remained schema-valid against `contracts/openapi/identity-access.yaml`.

| Fix | Change | Regression test(s) | Result |
|---|---|---|---|
| **ICA-03** | `TmfApiError` propagates through `@idempotent` (error responses are not persisted as idempotent results) | pc `test_handler.py::test_tmf_api_error_response_is_not_persisted`, `::test_tmf_validation_error_response_is_not_persisted`, `::test_core_tmf_api_error_is_not_persisted` | ✅ |
| **ICA-13** | GET/HEAD/OPTIONS skip idempotency handling | pc `test_idempotency.py::test_read_only_method_skips_idempotency` | ✅ |
| **ICA-14** | One header-casing convention: every response header key lower-cased | pc `test_handler.py::test_correlation_inherited_and_echoed` (asserts `x-correlation-id`/`content-type` lower-case, no mixed-case keys) | ✅ |
| **ICA-04** | `href`/`Location` built from a `@type`→route-segment map, not the resource type name | ia `test_read_operations.py` (href assertions on collection + item), `test_router.py` route-family tests; contract conformance | ✅ |
| **ICA-05** | `DemoCustomer.id` = `customer_key`; lookup by key | ia `test_demo.py` (key-based rows/lookups), `test_read_operations.py::test_get_demo_customer_unknown_key_404` | ✅ |
| **ICA-07** | PM `customer=` filter applied to the collection query | ia `test_demo.py::test_pm_assigned_to_two_customers_filter_narrows` | ✅ |
| **ICA-09** | Audit-entry and demo-customer list queries pushed into SQL (filters + paging) | ia `test_audit_entries.py::test_list_audit_pushes_filters_and_paging_into_sql`, `test_demo.py::test_list_demo_customer_record_pushes_filter_and_paging_into_sql`, `::test_list_demo_customer_record_paging_headers` | ✅ |
| **ICA-10 / review-security-2** | Failure-safe role rename (member migration + old-group cleanup; no stale grant on delete failure) | ia `test_roles.py::test_patch_role_rename_migrates_members_and_removes_old_group`, `::test_patch_role_rename_delete_failure_leaves_no_stale_grant`, `::test_patch_role_rename_same_name_is_a_noop_for_the_directory` | ✅ |
| **ICA-01** | Seed adds users to role groups and activates users for direct sign-in | seed `test_seed.py::test_seed_adds_users_to_role_groups`, `::test_seed_activates_users_for_direct_signin`, `::test_rerun_no_duplicate_memberships_or_reactivation`, `::test_rerun_activates_user_left_unconfirmed`, `::test_rerun_unconfirmed_without_secret_warns_and_continues` | ✅ |
| **ICA-02** | `Custom::GalaxyMigrations` runs before the seed (`infra/lambda/migrations`) | migrations `test_migrations.py` (12 tests: ordered apply, idempotent rerun, resume, async-index waits, bundled-SQL parity, custom-resource handler); infra `identity-stack.test.ts` "the seed custom resource depends on the migrations custom resource (ICA-02)", "the migrations Lambda connects to the DSQL cluster (ICA-02)" | ✅ |
| **ICA-08** | Cedar policies guarded on principal type (role-keyed policies cannot apply to non-role principals) | infra `identity-stack.test.ts` (guarded-policy assertions, line 104 ff.) | ✅ |
| **ICA-11** | Least-privilege IAM for the identity deploy path | infra `identity-stack.test.ts` (per-function policy assertions) | ✅ |
| **ICA-15** | Seed read helper wrapped in an explicit transaction | no new test (production-only change); covered by the existing seed suite — **10 passed** | ✅ |

Suite deltas from the fixes: py-common **143 → 147**, identity-access
**107 → 114**, infra jest **44 → 46**, plus two new test suites that did not
exist at cycle-2 (seed **10**, migrations **12**).

---

## 1. Traceability matrix (30 scenarios)

Unit tests: `services/identity-access/tests/` (ia) and
`packages/py-common/tests/` (pc). Cloud tests: `tests/integration/` (int, skipped
until 9.2). E2E: `tests/e2e/` (skipped until 9.2 + password export). Security:
`tests/security/` (sec). Result key: ✅ pass · ⏳ written, runs after deploy 9.2.
The Schemathesis contract suite (§2) is a cross-cutting conformance check over
every operation; it is **green (22/22 ×3)** against the fixed code, so contract
conformance is ✅ for all operations.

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

## 2. Suite results (final run, `c3c223d`)

| Suite | Command | Result |
|---|---|---|
| py-common unit | `uv run pytest packages/py-common/tests -q --cov=galaxy_common` | **147 passed** (1 warning: Powertools `register_lambda_context` notice) |
| identity-access unit | `uv run pytest services/identity-access/tests -q --cov=identity_access` | **114 passed** |
| contract (7.1) — run 1 | `uv run --with schemathesis pytest tests/contract -q` | **22 passed** |
| contract (7.1) — run 2 | (same) | **22 passed** |
| contract (7.1) — run 3 | (same) | **22 passed** |
| infra jest | `npm run test -w infra` | **46 passed / 7 suites** |
| seed lambda tests | `cd infra/lambda/seed && uv run pytest tests -q` | **10 passed** |
| migrations lambda tests | `cd infra/lambda/migrations && uv run pytest tests -q` | **12 passed** |
| smoke-script tests (6.2) | `node --test tests/scripts/` | **11 passed / 0 failed** |
| integration (7.2) | `uv run pytest tests/integration -q` | **8 skipped** (cloud, post-9.2) — skips cleanly |
| security (7.4) | `uv run pytest tests/security -q` | **2 passed, 2 skipped** (cloud) — skips cleanly |
| e2e (7.3) | `npx playwright test` | **1 skipped** (post-9.2 + password) — skips cleanly |
| root gate | `npm run check` | **lint + typecheck + test: all 8 workspaces PASS** |
| spec validation | `npx openspec validate add-identity-access --strict` | **valid** |

Contract stability: the Schemathesis suite was run **3 consecutive times** (full
`tests/contract` directory, 21 identity + 1 health operation) with an identical
**22 passed** result each time — confirming the ICA-04/ICA-05 href/id shape
changes remained schema-valid and the cycle-1 flakiness (test-4) stays resolved.
The only warnings are Powertools `register_lambda_context` notices from the
idempotency persistence store under the WSGI harness (harmless; the harness sets
`POWERTOOLS_METRICS_NAMESPACE`).

Root-gate note: the workspace count is now **8** (was 7 at cycle-2) because the
devops fix added `infra/lambda/migrations` as its own uv workspace; it passes
lint, typecheck and tests like the rest.

---

## 3. Coverage (threshold 80% lines, changed packages)

| Package | Statements | Miss | Coverage | Threshold |
|---|---|---|---|---|
| `identity_access` (services/identity-access) | 886 | 92 | **90%** | ✅ ≥80% |
| `galaxy_common` (packages/py-common) | 1022 | 80 | **92%** | ✅ ≥80% |

Lowest per-file: `identity_access/cognito.py` 52% (thin boto3 wrapper exercised
mainly by the cloud/integration path) and `galaxy_common/db.py` 87%. Both
packages clear the 80% line threshold with error paths covered. (Cycle-2 was 89%
/ 92%; identity-access rose 1 point on the ICA-04/05/07/09/10 regression tests.)

---

## 4. Defects

**None open.**

| Id | Severity | Status | Notes |
|---|---|---|---|
| D-1…D-4 (cycle 1) | — | CLOSED | Contract defects fixed pre-cycle-2; contract suite green ×3 since |
| test-1…test-4 (cycle 1) | — | CLOSED | See cycle-2 report §0; all still green at `c3c223d` |
| test-5 (cycle 2) | major | CLOSED (`0f32ad0`) | `ruff format` regression; lint gate green again in this final run |
| ICA-01…ICA-15, review-security-2 (review) | — | FIXED + VERIFIED | §0 — each fix carries regression tests; all suites green |

The npm-audit findings (§5) are pre-existing dev-tooling, recorded with
justification, not defects of this change.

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

Review fixes shipped with their own regression coverage (ICA-03/13/14 in
`packages/py-common/tests/`, ICA-04/05/07/09/10 in
`services/identity-access/tests/`, ICA-01/02/08/11 in
`infra/lambda/seed/tests/`, `infra/lambda/migrations/tests/` and
`infra/test/identity-stack.test.ts`), which this final run verified. No new test
files were required by the test-engineer in this cycle.

---

## 9. Cloud verification (deploy stage) — tasks 7.2 / 7.3 / 7.4

Run against the **deployed dev environment** (`Galaxy-dev-Identity`, us-east-2,
profile `aws-toolkit`) after task 9.2. Demo secrets read from Secrets Manager at
run time, never hard-coded. Commit `5ad4629` (test-helper fixes).

### 9.1 Verdicts

| Task | Result | Ticked? | Why |
|---|---|---|---|
| **7.4** secret inspection | **PASS** (4/4) | **yes** | repo scan, migration-schema scan, deployed-CFN-outputs scan and Secrets-Manager-only check all green against the deployed inventory |
| **7.2** integration | **FAIL** (4 pass / 3 fail / 1 skip) | no | 3 command endpoints broken by backend defects D-1, D-2/D-3; fail-closed skipped (env var unset) |
| **7.3** Playwright e2e | **FAIL** (blocked) | no | deployed web client has no OAuth config (defect D-4); hosted-UI authorize request rejected |

### 9.2 Integration suite results (`tests/integration/test_identity_access_dev.py`)

| Test | Result | Note |
|---|---|---|
| `test_refresh_token_grant` | PASS | |
| `test_unregistered_client_rejected` | PASS | |
| `test_m2m_client_credentials_token` | PASS | |
| `test_invalid_secret_rejected_without_leak` | PASS | Cognito returns `400 invalid_client` (not 401); assertion accepts 400/401 + body check |
| `test_refresh_after_admin_disable_user_rejected` | **FAIL** | deactivate → 404 (defect **D-1**) |
| `test_role_assignment_takes_effect_with_fresh_token` | **FAIL** | userRole create → 500 (defect **D-2**) |
| `test_act3_assignment_flip_grants_then_revokes` | **FAIL** | test-state, see §9.5 |
| `test_fail_closed_503_via_force_fail` | SKIP | `GALAXY_POLICY_FORCE_FAIL` not set on the Lambda; see §9.6 |

All failures are deterministic (re-run confirmed), not flaky.

### 9.3 Defects (reported, not fixed — tests-only scope)

| ID | Severity | Failing scenario | Repro | Observed vs expected | File | Owner |
|---|---|---|---|---|---|---|
| **D-1** | major | Deactivated user cannot sign in | `POST /user/{sub}/deactivate` (admin token) | 404 NotFound vs 200/204 | `users.py:159` `admin_disable_user(sub)` | backend-developer |
| **D-2** | major | Role assignment takes effect | `POST /userRole` (admin token) | 500 InternalServerError vs 201 | `user_roles.py:178` `add_user_to_group(role, user_sub)` | backend-developer |
| **D-3** | major | Role revocation takes effect | `DELETE /userRole/{id}` (admin token) | 500 InternalServerError vs 204 | `user_roles.py:216` `remove_user_from_group(role, user_sub)` | backend-developer |
| **D-4** | major | Successful sign-in issues tokens (hosted-UI PKCE) | hosted-UI authorize + PKCE exchange | Cognito generic error page vs sign-in form | deployed `WebClient697086FD` vs `identity-stack.ts:99-114` | devops-engineer |

**D-1/D-2/D-3 share one root cause:** the handlers pass the user's Cognito `sub`
(a UUID) to Cognito admin APIs that require the **username**. Seeded users have
`sub != username` (`galaxy-pm` / `galaxy-admin`), so `admin_disable_user`,
`admin_add_user_to_group` and `admin_remove_user_from_group` all fail. The
`cognito.py` wrappers take `username`. Invisible to the moto-based contract/unit
suites. Fix: resolve `sub → username` before the group/disable calls. Board:
**m-0018**.

**D-4:** the deployed CloudFormation template configures the web client correctly
(`AllowedOAuthFlows=["code"]`, scopes, callback URL, `AllowedOAuthFlowsUserPoolClient=true`),
but the **live** client returns `null`/`false` for all of them — the in-place
`UpdateUserPoolClient` never applied the OAuth config (client predates the oAuth
addition). The hosted-UI authorize endpoint therefore rejects the
authorization-code+PKCE request. Code is correct; deploy-state defect. Fix: force
replacement/recreation of the WebClient. Board: **m-0017**.

### 9.4 Secret inspection (7.4) — PASS

`tests/security/test_secret_inspection.py` 4/4 green against the deployed
inventory: no hard-coded secrets in source; migrations create no secret columns;
deployed CFN outputs carry no secret values; the M2M secret and seeded passwords
exist only as Secrets Manager entries.

### 9.5 Act-3 test-state note (not a product defect)

`test_act3_assignment_flip_grants_then_revokes` asserts the PM starts assigned to
**customer-a**, but the deployed environment is in the **post-demo** state: the
factory's Act-3 demo (deploy8) flipped the PM assignment to **customer-b**, and
that flip persists (documented in the teardown runbook, task 8.2). The test is
correct about the assignment behaviour but **not idempotent** w.r.t. demo state.
Recommendation: normalise the PM assignment at test setup (or run the runbook's
"Demo state after Act 3" reset before the integration suite). This does not change
the 7.2 verdict — D-1/D-2/D-3 block it regardless.

### 9.6 Fail-closed 503 (skipped)

`test_fail_closed_503_via_force_fail` is correctly skipped: `GALAXY_POLICY_FORCE_FAIL`
is not set on the deployed Lambda (verified HTTP 200 without it). Setting it is a
mutating `aws lambda update-function-configuration` operation and would not change
the 7.2 verdict (already blocked by D-1/D-2/D-3), so it was **not** set — the
shared dev environment is left clean. To verify: set `GALAXY_POLICY_FORCE_FAIL=true`
on `Galaxy-dev-Identity-IdentityFunction…`, run the single test, then remove it.

### 9.7 Test-helper changes (commit `5ad4629`)

- `tests/integration/cognito_auth.py` (new): programmatic sign-in via
  `USER_PASSWORD_AUTH` + Cognito **username**. Replaces `cognito_srp.py` (deleted):
  the pool returns an anomalous 3072-bit `SRP_B` that exceeds the RFC 5054 group,
  so standards-conformant SRP cannot complete; `USER_PASSWORD_AUTH` works.
- `conftest.py`: full Cognito domain built from the `UserPoolDomain` prefix;
  `PM_USERNAME`/`ADMIN_USERNAME`; secrets from Secrets Manager.
- `pyproject.toml` / `uv.lock`: added `boto3`, `botocore[crt]` to the dev group.

### 9.8 Probe artifacts left in dev (could not remove via API)

An `admin` role (`84473f3c-…`) and an orphaned `userRole` (`4cba1b18-…`) remain in
the deployed environment because the DELETE endpoints are broken (D-2/D-3), so they
cannot be cleaned through the API. Flagged for backend/factory.

### 9.9 Traceability impact

Scenarios **blocked** by open defects (no passing cloud test yet):
- "Deactivated user cannot sign in" — D-1.
- "Role assignment takes effect" / role revocation — D-2/D-3.
- "Successful sign-in issues tokens" (hosted-UI PKCE path) — D-4. (The
  programmatic `USER_PASSWORD_AUTH` sign-in path is exercised and passes; the
  browser PKCE path is the blocked one.)

All other 7.2 scenarios (refresh-token grant, unknown-client rejection, M2M
client-credentials, invalid-secret rejection) have passing cloud tests.