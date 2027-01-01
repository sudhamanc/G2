# Code review: add-user-groups

- **Verdict:** **PASS** (F-1 fixed and verified; F-2…F-6 remain advisory/non-blocking; one new nit F-7 advisory)
- **Stage:** review-code (re-review after the F-1 fix) · **Run:** `0bfbafa2-e42b-4203-a819-c20c3522ffae` · **Attempt:** 1
- **Branch / checkout:** `change/add-user-groups` (base `bf9dee55`), reviewed against the working-tree diff
- **Implementation digest:** `2401dbe12d7925a9136a71dd2383b5c233395b37b9239484e32d3b810aa2376a` (same before and after this review; matches the assignment and the updated `factory/test-report.md`)
- **Test run:** `496b7a7f-cf08-4155-948f-99bc989d9f36:1`
- **Prior review:** digest `b3a9906bdccb30bb5d7c36511d7733fbee980777b18083bc19dadeced64bd065`, test run `d74cc033-a5b4-44ff-8a6b-0af75ac9e50b:1`, verdict CHANGES_REQUESTED for F-1.
- **Changes since the prior review:** `services/party-account/src/party_account/reads.py` and `services/party-account/tests/test_reads.py` (F-1 fix, run `1b825514-236c-49b2-afa7-266ea5e82e9e`), and `openspec/changes/add-user-groups/factory/test-report.md` (re-test, run `496b7a7f`). `factory/review-security.md` (verdict CHANGES_REQUESTED on the same F-1) is a sibling input.

## Summary

The prior F-1 finding is fixed correctly and independently verified. `services/party-account/src/party_account/reads.py` now resolves the collection scope once through `_collection_scope() -> (applies, scope)`; a non-admin coverage-read failure raises `_fail_closed()` (one `request.unavailable` / `failed` audit row targeting `PartyCollection`, TMF 503 `PolicyServiceUnavailable`, contained 500 if the audit write itself fails), and the three collection handlers (`list_customers`, `list_party_roles`, `list_accounts`) never call `repository.list_*` with `row_filter=None` for a row-filtered caller. The `None` sentinel now means only "no row filter applies" (admin / M2M). A replay of my original transient-failure probe now returns `503 PolicyServiceUnavailable` with zero collection rows, zero paging headers, zero VP calls and one audit row for all three collections. The new regression test `services/party-account/tests/test_reads.py::test_transient_collection_coverage_failure_fails_closed_503_with_audit` covers all three collections with a one-shot failure and passes.

The rest of the change is unchanged since the prior review and still matches the specs, design, contracts and standards: one shared effective-coverage implementation (`UNION ALL` + Python `dict.fromkeys`, parameterized SQL, no cache), opt-in group-authority Cedar context with reserved keys and fail-closed helper, group handlers with one auth helper and Cedar-before-load, same-transaction audit and per-group serialization, migrations 0015–0021 byte-identical and DSQL-conformant, additive Cedar with exact-text pins and the two additive `programManager` party-account permits, the seed role record, the Studio Users and groups screen/picker, TMF630 contract conventions, regenerated clients, and no undeclared scope changes (other components' product code untouched; only their listed test fakes/harnesses aligned). Scenario traceability (80/80) and coverage remain credible and reproduce on re-run. Advisory findings F-2…F-6 remain recorded for follow-up and are non-blocking; a new nit F-7 is advisory.

## F-1 verification (independent, against the current code)

- **Code shape** (`services/party-account/src/party_account/reads.py`):
  - `_collection_scope()` (`:324-349`): returns `(False, None)` only when `row_filter_applies()` is false; for a non-admin user resolves `customer_scope(...)` once and maps any exception to `_fail_closed(exc)` (audited 503) — the failure is not swallowed.
  - `_fail_closed()` (`:280-321`): writes `request.unavailable` / `outcome=failed` with `caller` and target `PartyCollection` in its own transaction; an audit-write failure raises the contained `RuntimeError` (500) while the request stays denied; returns TMF 503 `PolicyServiceUnavailable`.
  - `list_customers` (`:404-408`), `list_party_roles` (`:464-468`), `list_accounts` (`:520-524`): `applies, scope = _collection_scope()`; `_authorize_collection(directory_scope=scope)`; defensive `if applies and scope is None: raise _fail_closed()`; `assigned = scope[0] if applies and scope is not None else None`; `row_filter=None` only when `applies` is false (admin / M2M).
  - `_authorize_collection` docstring and behavior kept: one scope read per request (`directory_scope` passed, so `authorize` does not repeat `customer_scope`).
- **Original repro re-run (all three collections, PM with no direct assignment, one-shot failure on the first `identity_user_group_member` query):**
  `customers: status=503 reason=PolicyServiceUnavailable queried=False vp_calls=0 audit=[('request.unavailable','failed','PartyCollection','pm-transient')] headers=[]`
  `partyRoles: status=503 reason=PolicyServiceUnavailable queried=False vp_calls=0 audit=[('request.unavailable','failed','PartyCollection','pm-transient')] headers=[]`
  `accounts: status=503 reason=PolicyServiceUnavailable queried=False vp_calls=0 audit=[('request.unavailable','failed','PartyCollection','pm-transient')] headers=[]`
  (Pre-fix the same probe returned `200` with every customer; no collection query, no item data, no paging headers and no VP call now.)
- **Regression test:** `services/party-account/tests/test_reads.py::test_transient_collection_coverage_failure_fails_closed_503_with_audit` (`:718-769`) patches `dsql.execute` to fail once on `identity_user_group_member` and asserts, for the three handlers: 503 `PolicyServiceUnavailable`, no query against the collection table, no item data, no count headers, `vp.calls == []`, one `request.unavailable`/`failed` audit row with actor, target `PartyCollection` and `tripped`. Passes; the healthy one-read-per-request test and the persistent-failure test still pass.
- **No regression to the delivered behavior:** non-admin callers still get their row filter (one shared coverage read per request); admins and M2M clients still pass with no filter; the per-item `authorize_item` path and `resolution.py` are unchanged.

## Checks performed (this checkout, this re-review)

| Check | Command | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-user-groups` | `2401dbe12d7925a9136a71dd2383b5c233395b37b9239484e32d3b810aa2376a` (matches assignment and test report) |
| Evidence digest after review | same command after writing this report | unchanged, same value |
| party-account suite + coverage | `uv run pytest services/party-account/tests -q --cov=party_account` | PASS (188 passed; 93% lines; `reads.py` 91%) |
| party-account unit file | `uv run pytest services/party-account/tests/test_reads.py -q` | PASS (27 passed) |
| F-1 regression + related tests | `... test_reads.py::test_transient_collection_coverage_failure_fails_closed_503_with_audit ...::test_collection_directory_failure_fails_closed_503_policy_unavailable ...::test_collection_resolves_coverage_once_per_request -q` | PASS (3 passed) |
| Transient-failure repro (original probe) | in-process script driving the three handlers with a one-shot directory failure | PASS (503, no rows, no query, no VP call, one audit row each) |
| Security (user groups + party, documented order) | `uv run --with cedarpy pytest tests/security/test_user_groups.py tests/security/test_party_account_security.py -q` | PASS (46 passed) |
| Security party-account alone (cedarpy) | `uv run --with cedarpy pytest tests/security/test_party_account_security.py -q` | PASS (29 passed) |
| Security user groups + party + AppSync (documented order) | `uv run --with cedarpy pytest tests/security/test_user_groups.py tests/security/test_party_account_security.py tests/security/test_pm_assignment_appsync_auth.py -q` | PASS (57 passed) |
| Contracts (party + user groups) | `uv run --with schemathesis pytest tests/contract/test_party_account_contract.py tests/contract/test_user_groups.py -q` | PASS (84 passed) |
| Integration | `uv run pytest tests/integration/test_user_groups.py tests/integration/test_pm_assignment_local.py tests/integration/test_pm_assignment_target_coverage.py -q` | PASS (29 passed) |
| identity-access / py-common / studio | `uv run pytest services/identity-access/tests -q`; `uv run pytest packages/py-common/tests -q`; `npm --prefix apps/studio test` | PASS (294 / 714 / 338 passed) |
| Repo guards | `uv run pytest tests/repo -q` | PASS (9 passed) |
| Lint / format / types (party-account) | `uv run --directory services/party-account ruff check src tests`; `ruff format --check src tests`; `mypy --strict src` | PASS (clean) |
| Test report receipt | `grep`/read of `factory/test-report.md` | Digest `2401dbe1…`, `testRun 496b7a7f…`, F-1 re-test row and updated party-account 188 / 93% present; traceability names still present |
| `tests/security/secret_scan_gate.py` | not run | SKIP — AWS/Langfuse credentials expired (`LoginRefreshRequired`, exit 2), as recorded in the test report |

Note (not a finding): the security suites are order-sensitive when combined — `pytest tests/security/test_party_account_security.py tests/security/test_user_groups.py` fails 14 party-account tests because both WSGI harnesses replace `galaxy_common.handler.authenticate` at import time and the last-imported one wins; the documented order (`test_user_groups.py` first) passes 46/57 and each file passes alone (29 / 27). The harness files are unchanged by this change; the test report uses the passing order.

## Findings

### F-1 — major — FIXED and VERIFIED (closed in board thread m-5173)

- **Owner:** backend-developer · **Status:** resolved in the current digest (see "F-1 verification" above).
- The fail-open path is gone: the transient coverage-resolution failure now ends in the audited 503 `PolicyServiceUnavailable`, no collection query runs, no `row_filter=None` is passed for a row-filtered caller, and the regression test covers the three collections. No further action.

### F-2 — minor (advisory, non-blocking) — `demo.py` double-swallow leaves a third uncaught read

- **Owner:** backend-developer · **File:** `services/identity-access/src/identity_access/demo.py:189-231`
- Still present (unchanged by the F-1 fix). If the first resolution fails and `authorize`'s repeat succeeds, line 225 does a third `_caller_scope()` read with no error handling; a failure there ends as a contained 500 (or generic 503) without the audited `request.unavailable` row rather than the design's 503 `PolicyServiceUnavailable`. Fail-closed (no data returned). Suggest the same single-resolution/`_fail_closed` shape as `reads.py` / `resolution.py`.

### F-3 — minor (advisory, non-blocking) — Studio dialog primary Save bypasses the preserved 503 attempt

- **Owner:** frontend-developer · **Files:** `apps/studio/src/features/users-and-groups/GroupMembersDialog.tsx:200-215, 316-324` (same shape, lower risk, in `GroupEditorDialog.tsx` / `UserEditorDialog.tsx`)
- Still present. After a 503 the primary Save button remains enabled and rebuilds the attempt with fresh keys; in a multi-item add where item 1 committed and item 2 returned 503, clicking Save again would 409 instead of replaying. The ErrorState Retry path is correct. Suggest routing primary Save to `pending` when set (or disabling it until Retry/Cancel/input change) with a partial-plan 503 test.

### F-4 — minor (advisory, non-blocking) — No real-Cedar (cedarpy) coverage for the five identity-stack group permits

- **Owner:** test-engineer · **Files:** `infra/lib/identity-stack.ts:502-519`, `tests/security/test_user_groups.py`, `tests/security/test_pm_assignment_policy.py:1008-1042`
- Still present. The five permits (including `!context.administeredGroups.isEmpty()`) are verified by exact-text pins and the harness stand-in; the party-account permits have cedarpy coverage. Suggest a cedarpy drift guard + allow/deny matrix before the deploy gate.

### F-5 — nit (advisory, non-blocking) — Contract typo

- **Owner:** technical-designer · **File:** `contracts/openapi/party-account.yaml:67`
- "the callers's effective customer coverage" (double possessive); documentation only.

### F-6 — nit (advisory, non-blocking) — `casefold()` pattern vs SQL `lower()`

- **Owner:** backend-developer · **File:** `services/identity-access/src/identity_access/users.py:184`
- Pattern uses `search.casefold()` while SQL uses `lower(email)`; non-ASCII false negatives only (wildcards still escaped). Suggest `search.lower()` or the same folding on both sides.

### F-7 — nit (advisory, non-blocking, new) — `reads._fail_closed` audit-write-failure branch untested

- **Owner:** backend-developer · **File:** `services/party-account/tests/test_reads.py` (against `reads.py:304-318`)
- The new F-1 regression test asserts the audited 503, but the contained-500 branch (the `request.unavailable` audit write itself failing while the request stays denied) is not exercised for `reads._fail_closed`, whereas `identity_access.group_auth._fail_closed` has that coverage. Optional: add one test with `dsql._fail_on = "INSERT INTO identity_audit_entry"` asserting 500 and no collection data.

## What was done well (brief)

- **F-1 fix is clean and local:** one `_collection_scope()` returning `(applies, scope)` removes the sentinel overloading entirely; the three handlers share the same shape; failure maps to the audited 503 before any VP call or collection query; the regression test drives all three handlers with a one-shot failure and asserts no collection query, no headers, no VP call and one audit row.
- **Coverage stays one implementation:** `reads.py` still delegates to `galaxy_common.directory.customer_scope`, keeps one scope read per request (shared with the Cedar context via `directory_scope`), and leaves no local `identity_customer_assignment` SQL.
- **Everything else carries forward from the prior PASS-quality review:** single shared effective coverage (`UNION ALL`, Python dedupe, parameterized SQL, no cache), opt-in Cedar group context with reserved keys and fail-closed helper, Cedar-before-load group handlers with no existence oracle, same-transaction audit / per-group serialization / OCC and unique backstops, byte-identical DSQL-conformant migrations 0015–0021, additive Cedar pinned by tests (23/17/15/59; two additive `programManager` permits in `party-account`), idempotent `galaxy-pm` seed, spec-conformant Studio screen and `SearchablePicker`, TMF630 contracts, regenerated clients, no undeclared product-code changes, and credible traceability (80/80 scenarios mapped; test names verified; coverage reproduced).

## Observations / risks carried forward

- **Deploy-stage verifications still open (by design):** deployed Verified Permissions handling of `.isEmpty()` (fallback documented), DSQL `LIKE … ESCAPE '\'` and `CHECK (length(name) BETWEEN 1 AND 200)` on the dev cluster, and the live smoke (`scripts/smoke_user_groups.py`) are task 10.2 items.
- **`tests/security/secret_scan_gate.py` remains unavailable** (AWS/Langfuse credentials expired, exit 2); repository secret-scan tests pass (15 passed, 2 cloud-gated). Re-run the gate once credentials are refreshed.
- **Playwright mocked run** was not re-executed in this review (needs a running local SPA at `GALAXY_STUDIO_BASE_URL`); the test report records 23/23 passed and the clean skip was verified in the prior review (23 skipped).
- **Test-harness ordering fragility (pre-existing, not introduced here):** `tests/security/test_party_account_security.py` and `tests/security/test_user_groups.py` rely on which WSGI harness patches `galaxy_common.handler.authenticate` last; the documented order passes and each file passes alone. The per-package `conftest` name collision noted in the prior review is likewise pre-existing.
