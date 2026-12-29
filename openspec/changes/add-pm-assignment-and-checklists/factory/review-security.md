# Security review — add-pm-assignment-and-checklists

- Stage: review-security (post-PASS re-verification, cycle 7) · Agent: security-reviewer · Date: 2026-12-29
- Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/add-pm-assignment-and-checklists`, branch `change/add-pm-assignment-and-checklists`, HEAD `c8aece0a` (deploy-run-4 fixes: DEPLOY-09 `2217cfef`, DEPLOY-07/08/10+docs+LLD `46fb0e0f`, smoke fake `50d4f308`, cycle-10 test refresh `c8aece0a`; earlier cycle-6 tree `846a4fa3`)
- Implementation digest reviewed: `1ad352589047575fb3f48143067e9c6f9c8470863fa8882bc9cce2e56e4f081a` (recomputed before and after review — unchanged; matches the assignment). Earlier PASSes: cycle 2 `bba5963a…`, cycle 3 (DEP-01) `35da17e3…`, cycle 4 (DEPLOY-02/03) `c0dafac4…`, cycle 5 (DEPLOY-05/06) `2c5e2916…`, cycle 6 (CR-14/15/16/13) `8647d17d…`.
- testRun echoed from the assignment: `0e0683ae-9a86-43bd-aa58-e4fe02b5575a:1` (cycle-6 testRun was `6f3830e7-5249-4d1d-84e7-e0cab0949f97:1`)
- Cycle-7 findings: SEC-04 (minor advisory, closed-state bit reachable by queue-role callers on the claim guard order) and SEC-05 (nit advisory, array recursion not depth-capped in the ui-kit normalizer) — both non-blocking, recorded in §10 and posted to the board; verdict PASS.
- Scope: the cycles-1→2 delta `git diff ed46ff8f..HEAD -- packages services contracts tests infra apps` (8 product files: `directory.py`, `policy.py`, `assignment.py`, `checklists.py`, `domain/checklists.py`, `domain/workspace.py`, `reads.py`, `workspace.py`; plus tests and the additive regenerated client) reviewed against the cycle-1 report and the threat model of record `factory/threat-model.md` (final state §8/§9). No contract, infra, UI or route change since cycle 1.

## Verdict: PASS

All cycle-1 findings are genuinely fixed in the delivered code and proven by real-Cedar and contract tests that this review re-ran and independently reproduced:

| Cycle-1 finding | Severity | Owner | Board | Status this cycle |
|---|---|---|---|---|
| SEC-01 — cross-customer read on `GET /projectChecklist` / `GET /projectChecklistItem` | major | backend-developer | m-4511 | **FIXED — verified** |
| SEC-03 — PGM collection row-filter misses the supervised union (and `internalReadOnly` collections empty) | major | backend-developer | m-4512 | **FIXED — verified** |
| SEC-02 — `getProjectChecklistItem` skipped authorization when the parent checklist was missing | minor (advisory) | backend-developer | m-4513 | **FIXED — verified** |
| CR-1 — `PATCH /projectAssignmentRule` re-authorized only the pre-patch row (TM-3 bypass) | blocker (security-relevant) | backend-developer | m-4515 | **FIXED — verified** |

No blocker or major security defect remains. No new security defect was introduced by the fixes; the new shared helpers, row-filter logic and SQL changes are sound (details below). Dependency audit is clean except the pre-existing accepted `pillow` advisory; no secret, token, unsafe-rendering or fail-open issue found.

## 1. Re-verification of the cycle-1 findings

### SEC-01 (major, m-4511) — checklist collections are now customer-scoped — FIXED
- **Location:** `services/project-management/src/project_management/checklists.py:386` (`list_project_checklist`, scope at `:403`), `:432` (`_checklist_item_scope`), `:462` (`list_project_checklist_item`, scope at `:479`); `services/project-management/src/project_management/domain/checklists.py:593` (`checklist_ids_for_projects`), `:612` (`list_checklists` `customer_project_ids` predicate), `:663` (`list_checklist_items` `project_checklist_ids` predicate).
- **What changed:** both collection handlers now route through the delivered PM sub-resource row-filter (`reads._subresource_project_ids`): a filter naming an unassigned customer's project or an unknown project/checklist is 403 with no data; an unfiltered read is narrowed to the caller's scoped project ids (items resolved through each checklist's `customer_project_id`); admins and M2M stay unfiltered. The item filter resolves the checklist → project → caller scope before returning any row.
- **Independent reproduction (contract WSGI harness, `PM_CALLER` assigned to c-1 only, checklists/items seeded on a c-1 and a c-2 project):** `GET /projectChecklist` → 200 only the c-1 checklist (no c-2 id/label); `?customerProjectId=<c-1 project>` → 200 only c-1; `?customerProjectId=<c-2 project>` → **403**; `?customerProjectId=<unknown>` → **403**; `GET /projectChecklistItem` → 200 only the c-1 item ("Globex secret label" absent); `?projectChecklistId=<c-1 checklist>` → 200 only c-1; `?projectChecklistId=<c-2 checklist>` → **403**; `?projectChecklistId=<unknown>` → **403**. The earlier exploit now fails closed. The same probe checked `/customerProject`, `/projectSite`, `/milestone`, `/raItem`, `/projectTask`, `/appointment`, `/statusReport`, `/projectAcceptance` filtered/unfiltered: only the caller's rows, every foreign filter 403, no foreign data in any body.
- **Real-Cedar evidence:** `test_router__checklist_collections_are_pm_and_pgm_scoped_with_real_cedar` (PM filtered/unfiltered, foreign filter 403, PGM union, admin unfiltered) and `test_checklist_collections_are_pm_customer_scoped_filtered_and_unfiltered` / `test_pgm_checklist_collections_read_the_supervised_union` (contract) pass. Independent real-Cedar probe of the per-item reads (`GET /projectChecklistItem/{id}`, `GET /projectChecklist/{id}`): PM c-1 own 200, foreign **403**; PGM supervised 200, unsupervised 403; widened union 200; `internalReadOnly` foreign read 200.

### SEC-03 (major, m-4512) — collection row-filter resolves the PGM supervised union — FIXED
- **Location:** `packages/py-common/src/galaxy_common/directory.py:147-170` (`customer_scope` = own assignments + supervised PMs' customers, deduplicated, zero extra queries for non-PGM); `packages/py-common/src/galaxy_common/policy.py:298-300` (Cedar context now uses the same helper); `services/project-management/src/project_management/reads.py:309-323` (`assigned_customers` via `customer_scope`), `:326-333` (`_collection_row_filter`), `:297-306` (`row_filter_applies` now excludes `internalReadOnly` — read-any permit).
- **What changed:** one shared resolution for the Cedar decision-time union and the project-management row-filter; no second implementation. `internalReadOnly` collections return all customers (matching its read-any `internalReadOnlyReadStatement`), admins/M2M unfiltered, PM unchanged.
- **Independent reproduction (contract WSGI harness):** PGM supervising pm-second (c-1, c-2) with no own assignments gets `GET /customerProject` → both projects, `/projectSite`, `/projectTask`, `/projectChecklist`, `/projectChecklistItem`, `/projectAcceptance` → the supervised union, filtered c-2 reads 200. Narrow supervision (c-1 only PM): only c-1 rows, c-2 filters **403** (customerProject customer filter, checklist project filter). Removing supervision: `GET /customerProject` → `[]`, filtered acceptance **403**, checklist → `[]` (revokes on the next decision). `internalReadOnly` → all customers on `/customerProject`, `/projectChecklist`, `/projectChecklistItem`, `/projectAcceptance`, filtered site read 200.
- **Real-Cedar evidence:** `test_router__pgm_and_read_only_collections_resolve_the_supervised_union_with_real_cedar` (in-scope visible, out-of-scope 403, wider union, unassignment revokes, read-only read-all across the five collections) and `test_pgm_collection_reads_use_the_supervised_union` / `test_internal_read_only_collection_reads_return_all_customers` (contract) pass; `packages/py-common/tests/test_directory.py` and `test_policy.py` (44 passed together) cover `customer_scope` and the unchanged Cedar context (own-PM allow, PGM union, zero-extra-query guard).

### SEC-02 (minor advisory, m-4513) — dangling checklist item fails closed — FIXED
- **Location:** `services/project-management/src/project_management/checklists.py:505-508` — `get_project_checklist_item` raises `404 NotFound` when the parent checklist row is absent instead of skipping `_authorize_read`.
- **Evidence:** contract WSGI probe (PM, `internalReadOnly`, admin) all return **404** for an item whose parent checklist id does not exist; real-Cedar `test_router__dangling_checklist_item_is_404_with_real_cedar` (read-only + PM) passes; unit test `test_checklist_item_read_with_missing_parent_checklist_is_404` passes in the project-management suite.

### CR-1 (blocker, m-4515 — security-relevant TM-3 bypass) — merged rule values are re-authorized — FIXED
- **Location:** `services/project-management/src/project_management/assignment.py:344-359` (`_authorize_rule_values`), `:362-380` (`_authorize_rule`), `:471-529` (`patch_project_assignment_rule`: empty merged customer/target → 400 `InvalidInput` at `:507-510`; re-authorize the **merged** `customerExternalId`/`targetUserId` at `:511` before `update_rule`, so a 403 precedes any write and any `rule.update` audit row).
- **Evidence:** `test_router__assignment_rule_patch_reauthorizes_merged_scope_with_real_cedar` passes (PGM retarget c-1→c-2 and supervised→unsupervised PM → 403, row unchanged, no `rule.update` audit; empty merged → 400; in-scope patch → 200 with one audit row; PM denied 403) and `test_assignment_rule_patch_rejects_empty_merged_values_400_unchanged` (contract) passes. Code trace: create (`:428-462`) builds the decision from the validated body, delete (`:532-540`) from the existing row; claim/assign/transfer (`:222-276`) authorize the loaded row, then the TM-2 coverage guard validates the caller (claim) or `targetOwner` (assign/transfer) against the project's customer, failing closed 503 when the directory is unreachable. No other write path bypasses the oversight scope.

## 2. New-risk review of the fixes

| Risk checked | Finding |
|---|---|
| Shared `directory.customer_scope` helper | Sound: parameterized reads only; PGM branch unions supervised PMs' assignments; non-PGM returns own assignments with no extra query. `policy.authorize` context is byte-compatible (own-PM `sub` entity, PGM `supervisedPMs` key still set for every PGM, `assignedCustomers` unchanged for other roles). No fail-open path. |
| `reads.row_filter_applies` / role branches | Sound: `internalReadOnly` excluded from row-filtering matches the read-any Cedar permit; every collection handler calls `_authorize_collection()` before the row-filter; unfiltered empty-scope callers get `ANY('{}')` (no rows), never all rows; filter on an unassigned/unknown target is 403; per-item reads still use the Cedar `ProjectRecord` decision. |
| SQL in checklist collections and overdue filter/pagination | Parameterized only (`= ANY(%s)`, `LIMIT %s OFFSET %s` via `select_from`/`count_from`); bound parameters in the correct order (where params then limit, offset); identifiers constant/validated; empty-scope guards return `[]`/`0, []`. No SQL injection or unbounded scan. |
| New fail-open paths | None observed: dangling parent → 404; unknown checklist/project filter → 403; empty merged rule values → 400 before write; directory outage → 503; PGM/PM collections narrow to `[]` when unscoped; Cedar deny-by-absence unchanged (`internalReadOnly` still absent from every mutation permit — static/infra DENY-BY-ABSENCE test passes). |
| Logs / events / step results | No change since cycle 1; payloads carry ids/actors/correlation ids only; no tokens, secrets or credentials in logs or events. |
| Generated client (TS-CLIENT-01, m-4547) | Regenerated file `packages/api-clients/src/generated/project-management.ts` contains only acceptance PATCH/DELETE response-type declarations and descriptions — no secret, no runtime change; `npm run codegen -w @galaxy/api-clients` leaves no diff (freshness clean). |
| m-4418 Studio transport | Out of scope (pre-existing on main, closed); no Studio transport change in this change. |
| Unchanged surfaces | No contract, infra, IAM, UI or route change since cycle 1; TM-1 authorizer/bridge, TM-2 target guard, TM-3 create/delete, TM-5 audit, queue-only exception, acceptance immutability and O-1 fallback poll remain as verified in cycle 1. |

## 3. Threat-model mitigations verified (final state)

| Mitigation | Verified? | Evidence (this cycle unless noted) |
|---|---|---|
| TM-1 AppSync subscription-side auth + publish key Secrets Manager only | **Yes** | Unchanged since cycle 1; authorizer suite 30 passed, bridge suite 21 passed, `tests/security/test_pm_assignment_appsync_auth.py` passes in the 53-test security run |
| TM-2 target-coverage guard (claim caller / assign+transfer target; 400 `InvalidTarget`; manual 503 fail-closed; rule fail-safe skip) | **Yes** | `assignment.py:222-276`, `domain/assignment.py:427-456`; integration suites 26 passed |
| TM-3 PGM rule-maintenance scope (create + delete + **PATCH merged values**; read permit has-guarded) | **Yes** | `assignment.py:344-380,471-529`; real-Cedar rule PATCH test passes (53-test run) |
| TM-5 config-CRUD audit in the same transaction | **Yes** | Gates suite in the 53-test run; no audit on 403/400 verified by rule PATCH test |
| `internalReadOnly` deny-by-absence | **Yes** | Real-Cedar matrix + router test in the 53-test run; infra DENY-BY-ABSENCE test (36 suites / 770 passed) |
| Unassigned queue summary-only sole exception | **Yes** | Unchanged; policy/router tests pass |
| Acceptance immutability (single INSERT, 409 `ImmutableRecord`, unique per project) | **Yes** | Unchanged; gates suite static source scan passes |
| Checklist collections customer-scoped (SEC-01) | **Yes** | Independent probe + real-Cedar tests above |
| PGM collection union + `internalReadOnly` read-all (SEC-03) | **Yes** | Independent probe + real-Cedar/contract tests above |
| Dangling checklist item fails closed (SEC-02) | **Yes** | Independent probe + real-Cedar/unit tests above |
| PATCH rule merged-value re-authorization (CR-1) | **Yes** | Code trace + real-Cedar test above |
| Task 11.3 DSQL table grants | **No — accepted residual (ICA-12)** | Shared-cluster admin login kept (owner decision m-4484/m-3540); code-level append-only + 12.7 static source scan passes; no DB-level grant enforcement |
| m-3409 recall routing + ≤30 s fallback poll (O-1) | **Yes (residual accepted)** | Unchanged; `FALLBACK_POLL_MS = 30_000`; bridge 21 passed |
| m-3425 / m-3426b / m-3562 / m-4489 config discipline | **Yes** | Unchanged; py-common 44 passed; portal/UI suites green (test report cycle 4/5); infra 36 suites / 770 passed |
| Secrets in logs/events/step results | **Yes** | Secret scan gates 15 passed / 2 skipped (cloud); pattern grep over `apps/ services/ packages/ infra/ scripts/` shows only name/ARN references and pre-existing harness fake tokens (seed script `admin-token`, smoke `not-a-valid-jwt`); no literal credential |
| Frontend token handling / unsafe HTML | **Yes** | grep of `apps/project-portal/src`, `packages/ui-kit/src`: no token in browser storage (sessionStorage holds PKCE verifier/state only), no `dangerouslySetInnerHTML` in product code, no AppSync API key in bundles |
| SSRF / callbacks / replay | **N/A (checked)** | No outbound user-controlled fetch and no inbound callback endpoint introduced |
| Dependency audits | **Yes (advisory residual)** | `npm audit --omit=dev`: 0 vulnerabilities; `pip-audit`: 1 pre-existing `pillow 13.0.0` CVE-2026-137940 (DEF-PM-07, no fix version) |

## 4. Checks performed in this review (fresh at the reviewed tree)

| Check | Command / method | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `bba5963ad6f6268c5a8736e22f4b5de115873d6bbf363cf922969439b31e04e3` — matches assignment (re-run after report write: unchanged) |
| Assignment security suites | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py -q` | **53 passed** (incl. 5 new real-Cedar router tests for SEC-01/SEC-02/SEC-03/CR-1/CR-4) |
| Contract suites | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py tests/contract/test_identity_access_contract.py -q` | **345 passed**, 0 xfailed/xpassed |
| Project-management service suite | `cd services/project-management && uv run pytest tests -q` | **1188 passed** |
| py-common policy + directory suites | `uv run pytest packages/py-common/tests/test_policy.py packages/py-common/tests/test_directory.py -q` | **44 passed** |
| Authorizer Lambda suite | `PYTHONPATH=infra/lambda/portal-events-authorizer/src:packs/py-common/src uv run pytest infra/lambda/portal-events-authorizer/tests -q` | **30 passed** |
| Bridge Lambda suite | `PYTHONPATH=infra/lambda/portal-events-bridge/src:packs/py-common/src uv run pytest infra/lambda/portal-events-bridge/tests -q` | **21 passed** |
| Integration suites | `uv run pytest tests/integration/test_pm_assignment_target_coverage.py tests/integration/test_pm_assignment_local.py tests/integration/test_pm_assignment_bridge_routing.py -q` | **26 passed** |
| Secret scan / inspection gates | `uv run --with cedarpy pytest tests/security/test_secret_scan_gate.py tests/security/test_secret_inspection.py -q` | **15 passed, 2 skipped (cloud)** |
| Infra stacks (cdk-nag synth, 30 stacks, config discipline) | `npm run test -w @galaxy/infra` | **36 suites / 770 tests passed** |
| Dependencies (npm) | `npm audit --omit=dev` | **0 vulnerabilities** |
| Dependencies (Python) | `uv run --with pip-audit pip-audit` | **1 known**: `pillow 13.0.0` CVE-2026-137940 (pre-existing, DEF-PM-07 accepted residual) |
| Generated client freshness | `npm run codegen -w @galaxy/api-clients` then `git status --porcelain packages/api-clients` | exit 0, **no diff** (TS-CLIENT-01 closed) |
| Secret pattern scan | git grep for api-key / secret / token assignments over `apps/ services/ packages/ infra/ scripts/` (excluding tests/docs) | only references and pre-existing seed/smoke fake tokens; no credential |
| Frontend unsafe patterns | grep for browser storage, unsafe HTML injection and dynamic code evaluation, plus AppSync API key, in `apps/project-portal/src`, `packages/ui-kit/src` | none in product code (comments/tests only) |
| Independent WSGI probe (contract harness) | Temp-dir script: PM c-1 only vs seeded c-1/c-2 checklists, items and acceptances; all collection endpoints filtered/unfiltered; PGM narrow/wide/revoked; `internalReadOnly`; admin; dangling item | **all collection scoping and 404 legs PASS**; per-item checklist/item reads return 200 only because the contract harness policy fake is scripted ALLOW — foreign 403 proven with real Cedar (next row) |
| Independent real-Cedar probe | Temp-dir script with the real Cedar policy set: per-item checklist/item reads (PM/PGM/read-only), PGM narrow/widen union | **15/15 PASS** (foreign item reads 403) |
| Diff review `ed46ff8f..HEAD` | `git diff` of the 8 product files + generated client | fixes are scoped to the reported defects; no contract/infra/UI/route change |

Probe scripts were written outside the repository (temporary directory) and no product code, tests, specs, contracts, design or tasks were edited.

## 5. Residuals and notes (unchanged, accepted, non-blocking)
- **DEF-PM-07** — pre-existing `pillow 13.0.0` CVE-2026-137940 pip-audit advisory (no fix version; `uv.lock` unchanged by this change).
- **ICA-12** — shared DSQL `admin` login retained (task 11.3 closed as not applicable by owner decision); append-only/immutability rest on the code-level control and the 12.7 static source scan.
- **MAIN-SEC-01** — two pre-existing merged-main archetype timeout assertions (m-4503), out of scope.
- **m-3409 / O-1** — standalone state-event ack-without-publish and queue-viewer third-party liveness ride the ≤ 30 s fallback poll.
- **Template maintenance** — admin + `programManager` unscoped (accepted residual); PGM rule reads unscoped configuration metadata (accepted residual).
- **Advisory nit CR-10** (constant name `PROGRAM_MANAGER_ROLE` holds the PM role) remains a code-review advisory owned by `backend-developer`; no security effect.
- **Playwright dev-env e2e** remains gated (8 skipped; no deployed dev env) per the test report.

## Re-review requirement for the next cycle (none needed for PASS)
No blocker or major finding remains. Cycle 2 of 2 closes this stage; any future change to the checklist collections, the collection row-filter, `directory.customer_scope`, the rule PATCH path or the overdue SQL must re-run the four real-Cedar router tests named above plus the independent probes.

## 6. Re-verification after DEP-01 fix (cycle 3, post-PASS) — PASS

- **Reviewed:** HEAD `36846ae5` (DEP-01 infra fix `bc5e9ba2` + cycle-6 test refresh), digest `35da17e37b21fd69382b88d6f354d3e606b21644fb391e00cebdb821feb772de` (recomputed before and after review — unchanged), testRun `b99fa042-1c06-4334-acfb-9da187cdb41c:1`.
- **What changed since the cycle-2 PASS (`bba5963a` / `eac1f710`):** exactly two product files — `infra/lib/identity-access-stack.ts` (adds `GET`/`POST /programAssignment` and `GET`/`DELETE /programAssignment/{id}` to the IdentityAccess route list, in contract order after `customerAssignment`) and `infra/test/identity-access-stack.test.ts` (expected route list gains those four keys, exact-size assertion stays at 25). `git diff eac1f710..HEAD -- services packages contracts tests apps scripts` is **empty**: no service, contract, handler, UI, generated client or test-code change. Other commits since `eac1f710` are the committed cycle-2 reports/board messages, the change-scoped agent-permission sync (`c08dbfc0`, factory config only) and the cycle-6 test report.
- **DEP-01 (blocker, m-4574):** the deployed IdentityAccess HTTP API omitted the `/programAssignment` routes that `contracts/openapi/identity-access.yaml` declares, so the dev seed's `GET /programAssignment` returned 404 at API Gateway before reaching the Lambda. The handlers and router dispatch already existed in the delivered code; the fix is exposure-to-contract, not new surface.

### Security assessment of the DEP-01 route wiring

| Check | Finding |
|---|---|
| Route parity vs contract (independent script over `identity-access.yaml` + stack source) | 17 contract paths → **25 path+method pairs** = **25 wired route keys**; missing 0, extra 0; the 4 `/programAssignment` keys present (GET/POST collection, GET/DELETE item) matching `listProgramAssignment`, `createProgramAssignment`, `getProgramAssignment`, `deleteProgramAssignment`. No route or method added beyond the contract. |
| Wiring and shared resources | All 25 routes go through the single existing `HttpLambdaIntegration` (`IdentityAccessIntegration`) to the existing `identityAccessFunction` via the same route loop; no new Lambda, integration, IAM statement, Cognito action or authorizer change. Stack test pins 25 expected `RouteKey`s with `routeKeys.size === expected.length`, and the no-gateway-authorizer test still asserts zero `AWS::ApiGatewayV2::Authorizer` resources (handler-side auth by design, APIG4 acknowledged with written reason). |
| Authentication | Every per-resource handler is a `tmf_handler(..., auth=auth_config())` (required-by-default Cognito JWT) — `program_assignments.handler` is wired identically to the delivered `assignments.handler`; unauthenticated requests reach the Lambda and get a TMF 401. The router never authenticates or authorizes on its own and returns only a TMF 404 for unknown paths. |
| Authorization | All four operations call `_authorize()` → `manageIdentity` on `IdentityResource` **before any work**. Cedar permits for `manageIdentity` are unchanged: `adminFullAccess` (`principal is User && roles.contains("admin")`) and the pre-existing `NotificationsIdentityRead` named-M2M-client permit (delivered before this change; unchanged by DEP-01). Non-admin callers get a TMF 403 and no change; no new permit or principal was introduced. |
| Command safety (create/delete) | `POST`/`DELETE` require `Idempotency-Key` (400 `MissingIdempotencyKey` via `require_idempotency_key`, same pattern as `/customerAssignment`); duplicate `(pgm, pm)` pair → 409; invalid sides → 400 through the shared directory helper (both users active, PM side holds the PM role); unknown id → 404; `identity_audit_entry` (`programAssignment.create` / `programAssignment.delete`) written in the same transaction; all SQL is parameterized (`%s` / `= %s`). No SQL injection or mass-assignment path (closed Pydantic body `ProgramAssignmentCreate`). |
| Data exposure | A supervision row is admin-managed config metadata (two user ids + timestamp); listing is admin-only and filters by `programManager`/`projectManager` with bound parameters. No secret, token or credential in handler code, responses, logs or audit rows. |
| Blast radius of the 404 | The route omission was a functional deploy blocker (seed failed, no writes occurred), not a security gap: the handlers already had admin-only authorization and the same idempotency/audit controls; the missing route meant the endpoints were unreachable, never over-permissive. |
| Residuals | Unchanged: ICA-12 (shared DSQL admin login, no DB-level grants), DEF-PM-07 (`pillow` 13.0.0 pip-audit advisory), MAIN-SEC-01 (m-4503, pre-existing main-branch timeout assertions), m-3409/O-1 fallback poll, unscoped PGM rule reads / template maintenance, m-4418 Studio out of scope, CR-12 advisory (malformed UUID filter 500, fail-closed), dev-env Playwright e2e gated. |

### Fresh checks at digest 35da17e3 (this review)

| Check | Command / method | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `35da17e37b21fd69382b88d6f354d3e606b21644fb391e00cebdb821feb772de` — matches assignment (re-run after report write: unchanged) |
| Targeted security suites (real Cedar) | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py -q` | **53 passed** |
| Identity-access service suite | `uv run pytest services/identity-access/tests -q` | **138 passed** |
| Contract pair | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py tests/contract/test_identity_access_contract.py -q` | **345 passed**, 0 xfailed/xpassed |
| Infra suite (routes, no-authorizer, cdk-nag synth, config discipline) | `npm run test -w @galaxy/infra` | **36 suites / 770 tests passed** |
| Secret scan / inspection gates | `uv run --with cedarpy pytest tests/security/test_secret_scan_gate.py tests/security/test_secret_inspection.py -q` | **15 passed, 2 skipped (cloud)** |
| Dependencies (npm) | `npm audit --omit=dev` | **0 vulnerabilities** |
| Route parity (independent) | Temp-dir Python script: `identity-access.yaml` paths+methods vs the stack routes array | **25 = 25, missing 0, extra 0** |
| Product delta since cycle-2 PASS | `git diff eac1f710..HEAD --stat -- services packages contracts tests apps scripts` | **empty** (only the two infra files changed) |
| DEP-01 fix diff | `git diff eac1f710..HEAD -- infra` | route list +4 keys, stack test +4 expected keys and exact-size 25; nothing else |

**Verdict (cycle 3): PASS** — DEP-01 is a correct, in-contract route exposure with unchanged handler-side authentication, admin-only authorization, idempotency and same-transaction audit. Nothing else changed since the cycle-2 PASS; all cycle-1 fixes remain verified in the unchanged product tree. No blocker or major security defect remains.

## 7. Re-verification after DEPLOY-02 smoke-script fix and DEPLOY-03 runbook notes (cycle 4, post-PASS) — PASS

- **Reviewed:** HEAD `a995150d` (DEPLOY-02/03 commit `f9a27229`, deploy attempt-2 report `e81c1bc3`, cycle-7 test refresh), digest `c0dafac4449d17ffc34dde89dee291dba7763d6edb0ab7bf6c28b33980636b79` (recomputed before and after review — unchanged), testRun `9f35ab9c-84c6-4cac-9801-ed165a5a77b2:1`.
- **What changed since the cycle-3 PASS (`35da17e3` / `36846ae5`):** `scripts/smoke_pm_assignment_and_checklists.py` (+153/-3 lines, smoke/test tooling only) and two runbook notes (`docs/runbooks/deploy-dev.md` §3u, `docs/runbooks/pm-assignment-and-checklists.md` §7). `git diff 36846ae5..HEAD -- services packages contracts tests apps infra scripts` contains **only the smoke script**: no service, contract, handler, UI, generated client, infra or test-code change. Other commits since `36846ae5` are the deploy attempt-2 report, board messages, the committed cycle-3 reports and the cycle-7 test report.

### DEPLOY-02 (blocker, m-4595) — CPQ simulator targetUrl repoint/restore

**What changed:** the shared release smoke (`scripts/smoke-test.mjs`) restores the CPQ simulator `targetUrl` to `OrderIntakeStub` at the end of every `release.mjs apply`, so the PM smoke's happy order never reached ProductOrdering. The fix adds `begin_order_intake`/`restore_order_intake` to the `SmokeApi` protocol and both implementations; `run_smoke` calls `begin_order_intake(admin)` before the order leg and `restore_order_intake(admin, prior_target_url)` in a `finally` guarded by `intake_open`, and `--self-check` asserts repoint-before-submit and restore-after.

| Security check | Finding |
|---|---|
| Token handling | The two new live calls reuse the existing `_cpq_request` helper: the token goes only in the request auth header, exactly as every existing CPQ call does; the admin token is the one already used by `accept_order` in the same script. No token is printed, logged or embedded in a URL; the only new printed detail is the targetUrl value (an infra endpoint). Error bodies come from the CPQ simulator config response, never the token. |
| SSRF / redirect | `product_ordering_url` is resolved from the local `infra/cdk-outputs.dev.json` `Galaxy-dev-ProductOrdering.ApiEndpoint` (trusted infra output, not user input) and validated as `https` with a hostname before being used; no user-supplied URL is fetched and no redirect surface is added. The CPQ config PUT only carries `{"targetUrl": <ProductOrdering endpoint>}`. |
| Config mutation / restore | The repoint happens once before the order leg; restore runs in a `finally` whenever `intake_open` was set (even on failure or exception) and PUTs back the exact prior `targetUrl` read from GET config (or `null` if it was unset), so no leave-behind mutation on either path. A failed restore is reported as a FAIL check. The fake mirrors GET/PUT config; `accept_order` refuses unless `targetUrl` is ProductOrdering. |
| Destructive calls / injection | The script only GETs/PUTs the simulator config and makes the existing smoke calls; no deploy, destroy, delete, process spawning or code evaluation was added. All values are JSON-serialized with fixed headers. |
| Docs (DEPLOY-03) | The two runbook notes describe the CPQ targetUrl dependency and the script's automatic repoint/restore; no credential, token or private value beyond the already-documented dev stack names. Diff grep clean. |
| Pipeline / CI exposure | Unchanged: the script remains the operator-run dev smoke gate with tokens passed explicitly or via env; no CI/pipeline change. |

### Fresh checks at digest c0dafac4 (this review)

| Check | Command / method | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `c0dafac4449d17ffc34dde89dee291dba7763d6edb0ab7bf6c28b33980636b79` — matches assignment (re-run after report write: unchanged) |
| Smoke script self-check (incl. 3 CPQ repoint/restore assertions) | `.venv/bin/python scripts/smoke_pm_assignment_and_checklists.py --self-check` | **exit 0**, all checks PASS, CPQ targetUrl set to ProductOrdering before submission and restored afterwards |
| Targeted security suites + secret gates | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py tests/security/test_secret_scan_gate.py tests/security/test_secret_inspection.py -q` | **68 passed, 2 skipped (cloud)** |
| Contract pair | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py tests/contract/test_identity_access_contract.py -q` | **345 passed**, 0 xfailed/xpassed |
| Infra suite | `npm run test -w @galaxy/infra` | **36 suites / 770 tests passed** |
| Script lint / format | `uv run ruff check scripts/smoke_pm_assignment_and_checklists.py && uv run ruff format --check ...` | clean, already formatted |
| Diff secret scan (scripts/docs) | grep of the `36846ae5..HEAD` scripts+docs diff for credentials and literal bearer values | no matches |
| Product delta since cycle-3 PASS | `git diff 36846ae5..HEAD --stat -- services packages contracts tests apps infra scripts` | only `scripts/smoke_pm_assignment_and_checklists.py` (+153/-3); no runtime/contract/infra/test change |

**Verdict (cycle 4): PASS** — DEPLOY-02 is a test-tooling-only fix that repoints the CPQ simulator through the existing authenticated config endpoint with a trusted, https-validated infra URL and restores the exact prior value in a `finally`; DEPLOY-03 adds secret-free runbook notes. Nothing else changed since the cycle-3 PASS; all prior fixes (DEP-01, SEC-01/02/03, CR-1) remain verified in the unchanged product tree. Accepted residuals unchanged (ICA-12, DEF-PM-07, MAIN-SEC-01/m-4503, m-3409/O-1, unscoped PGM rule reads/template maintenance, m-4418, CR-12 advisory, gated dev-env Playwright e2e). No blocker or major security defect remains.

## 8. Re-verification after DEPLOY-05/06 smoke-script fixes (cycle 5, post-PASS) — PASS

- **Reviewed:** HEAD `207c6c50` (DEPLOY-05 `43a73834` + DEPLOY-06 `11817413`, deploy attempt-3 report `66845e42`, cycle-8 test refresh), digest `2c5e29160d3e349645cb5000625c78fc7b2fc7d5d09311edbb11f6a8967d8f26` (recomputed before and after review — unchanged), testRun `173f5c02-d5f1-493d-9f5b-6d9a7c06cac9:1`.
- **What changed since the cycle-4 PASS (`c0dafac4` / `a995150d`):** `scripts/smoke_pm_assignment_and_checklists.py` only (+331/-47, dev smoke tooling). `git diff f9a27229..HEAD -- services packages contracts tests apps infra docs` is **empty**: no service, contract, handler, UI, generated client, infra or runbook change. No new imports (only constants `PRODUCT_ORDERING_BASE_PATH`, `CHECKLIST_PROJECT_NAME`, method signatures and helpers).

### DEPLOY-05 — order leg reuses an existing orderFeed project and proves ProductOrdering acceptance

**What changed:** `_accept_order` now (a) snapshots the unassigned queue and any pre-existing active unassigned customer-a `orderFeed` project, (b) validates the CPQ sync submission response (`status == completed`, integer 2xx `responseStatus`, non-empty `orderId`), (c) reads the order back from ProductOrdering (`GET productOrder/{orderId}` → 200) as acceptance proof, and (d) accepts either a new customer-a queue entry or the existing active unassigned `orderFeed` project (the projection's find-or-create target); the fake mirrors find-or-create.

| Security check | Finding |
|---|---|
| ProductOrdering read auth / URL / injection | `LiveSmokeApi.read_product_order` calls `{product_ordering_url}{PRODUCT_ORDERING_BASE_PATH}/productOrder/{quote(orderId, safe='')}` where `product_ordering_url` comes from the trusted local infra output and is validated `https` + hostname (DEPLOY-02 guard), and `orderId` is the CPQ submission's `orderId` (service response, not user input) path-quoted with `safe=''` (no path traversal or query injection). The call carries the caller's `Authorization: Bearer` admin header exactly as the existing `_cpq_request`/`request` helpers, uses a fixed host (no SSRF), and goes through ProductOrdering's normal JWT-authenticated API (no auth bypass, no unauthenticated endpoint). No token printed, logged or embedded in a URL; error text carries only the URL and HTTP status/body. |
| Fresh project POST / claim (legs 5-7) | `POST /customerProject` (admin token, closed body `{customerExternalId: "customer-a", name: <constant>}`, `Idempotency-Key`) and `POST /customerProject/{id}/claim` (race-winner token, `Idempotency-Key`) use the existing authenticated `api.request` helper — same credential handling and same class of dev smoke data as existing leg 6/8/9 smoke projects. No customer, owner or arbitrary project id is supplied by a caller; the id used for readiness/acceptance/closure comes from the 201 response and the claim is asserted to return 200 with the winner as owner. |
| Queue/orderFeed discovery | `_existing_orderfeed_project_in_queue` only reads the admin-visible unassigned queue and `GET /customerProject/{id}` (admin token) to confirm `source == orderFeed`, `state == active`, `ownerUserId == null` before reusing a project; it never mutates a project, and the reused id must still appear as an active customer-a queue entry. Ids come from the API (UUIDs), same pattern as the existing script; fixed host (no SSRF). |
| Fake mirrors production auth | `FakeSmokeApi.submit_cpq_order` requires the admin actor and `targetUrl == ProductOrdering`; `read_product_order` returns 401 for no actor and 404 for an unknown order; `accept_order` requires admin and a pointed simulator; the legacy zero-checklist reuse and fresh-project legs run through the same fake handlers as the real endpoints and are asserted by `--self-check`. |
| Scope of mutation / destructive calls | Only the existing dev smoke mutations plus one new smoke project (`POST /customerProject` + claim) on customer-a via the public API; no deploy, destroy, delete, process-spawn or code-evaluation call added, no new SQL, no shell. No secrets or PII introduced in the script or responses printed (only ids, statuses, URLs and counts). |
| Nothing else changed | Docs/runbooks, infra, contracts, services, tests, UI and generated client are unchanged since `f9a27229`; the cycle-4 assessment of DEPLOY-02/03 and all earlier fixes (DEP-01, SEC-01/02/03, CR-1) remain valid. |

### Fresh checks at digest 2c5e2916 (this review)

| Check | Command / method | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `2c5e29160d3e349645cb5000625c78fc7b2fc7d5d09311edbb11f6a8967d8f26` — matches assignment (re-run after report write: unchanged) |
| Smoke script self-check (incl. 3 new DEPLOY-05/06 assertions) | `.venv/bin/python scripts/smoke_pm_assignment_and_checklists.py --self-check` | **exit 0**, 87 PASS / 0 FAIL: reuse of existing active orderFeed project, ProductOrdering acceptance proof, legacy zero-checklist reuse with legs 5-7 on the fresh claimed project |
| Targeted security suites + secret gates | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py tests/security/test_secret_scan_gate.py tests/security/test_secret_inspection.py -q` | **68 passed, 2 skipped (cloud)** |
| Contract pair | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py tests/contract/test_identity_access_contract.py -q` | **345 passed**, 0 xfailed/xpassed |
| Infra suite | `npm run test -w @galaxy/infra` | **36 suites / 770 tests passed** |
| Script lint / format | `uv run ruff check scripts/smoke_pm_assignment_and_checklists.py && uv run ruff format --check ...` | clean, already formatted |
| Delta scope | `git diff f9a27229..HEAD --stat -- services packages contracts tests apps infra docs` | **empty** — only `scripts/smoke_pm_assignment_and_checklists.py` (+331/-47) changed |
| Diff review | `git diff f9a27229..HEAD -- scripts/smoke_pm_assignment_and_checklists.py` (imports, new helpers, auth headers, URL construction, fake behavior) | no new imports; no new credential/file/env handling; no destructive or command-execution call |

**Verdict (cycle 5): PASS** — DEPLOY-05 and DEPLOY-06 are smoke-tooling-only fixes: the order leg validates the CPQ submission, proves ProductOrdering acceptance through the normal JWT-authenticated read on a trusted https-validated endpoint with a quoted order id, and accepts the projection's find-or-create reuse; legs 5-7 create and claim a fresh customer-a project through existing authenticated helpers. No runtime, contract, handler, UI, client, infra, docs or test-code change since the cycle-4 PASS. All prior fixes remain verified. Accepted residuals unchanged (ICA-12, DEF-PM-07, MAIN-SEC-01/m-4503, m-3409/O-1, unscoped PGM rule reads/template maintenance, m-4418, CR-12/CR-13 advisories, DEPLOY-04 note, gated dev-env Playwright e2e). No blocker or major security defect remains.

## 9. Re-verification after CR-14/15/16/13 smoke-script fixes (cycle 6, post-PASS) — PASS

- **Reviewed:** HEAD `846a4fa3` (fix `f981468f`, cycle-9 test refresh), digest `8647d17d3c55ddbd3f022405e08dd2b904ffb4f50a47dcfdae2abbfa4c0216e5` (recomputed before and after review — unchanged), testRun `6f3830e7-5249-4d1d-84e7-e0cab0949f97:1`.
- **What changed since the cycle-5 PASS (`2c5e2916` / `207c6c50`):** `scripts/smoke_pm_assignment_and_checklists.py` only (+193/-87, dev smoke tooling). `git diff 11817413..HEAD -- stat -- services packages contracts tests apps infra docs` shows only the script: no service, contract, handler, UI, generated client, infra, runbook or test-code change. No new imports (one constant renamed `FRESH_PROJECT_NAME`).

### CR-14 — smoke legs 2-7 on a fresh claimed project; reusable orderFeed project kept unassigned

**What changed:** leg 1 keeps the order-leg `orderFeed` project unclaimed (`order_project_id`); leg 2 creates a fresh customer-a project via admin `POST /customerProject` (closed body, `Idempotency-Key`) and races the pm1/pm2 claims on it; legs 3-7 run on that fresh claimed `checklist_project_id` with the winner token; a new check asserts the reusable `orderFeed` project is still in the queue after the race. The old legs 5-7 project creation and claim block is removed (moved to leg 2).

| Security check | Finding |
|---|---|
| Fresh project create / claim / race | `POST /customerProject` (admin token, closed body `{customerExternalId: "customer-a", name: <constant>}`, `Idempotency-Key`) and `POST /customerProject/{id}/claim` (pm1/pm2 tokens, `Idempotency-Key`) use the existing authenticated `api.request` helper — no new credential handling, token only in the `Authorization` header, never printed, logged or in a URL. The id raced and claimed comes from the 201 response; the claim asserts 200 + winner owner, and the removed flow's project/claim ids are still API-controlled. Same class of dev smoke data as existing smoke projects; no arbitrary customer or owner supplied. |
| Read-only validation of the queue entry (`_is_orderfeed_queue_project`, CR-15) | `GET /customerProject/{entry_id}` uses the existing helper with the caller's admin token, fixed host, id from the API queue response (UUID path segment, same pattern as existing script); verifies `customerExternalId == customer-a`, `source == orderFeed`, `state == active`, `ownerUserId is None`. Read-only; it only tightens acceptance so a manual customer-a project cannot be mistaken for the projection's orderFeed target (new-entry branch); it does not mutate or relax any state. |
| No unintended state change | The reusable `orderFeed` project is only read (queue list + detail GET) and is asserted unassigned after the race and across two consecutive runs; legs 3-7 mutate only the fresh claimed project; legs 8-10 unchanged. No new destructive call, deploy, destroy, delete, process-spawn or code-evaluation action added; no new SQL. |
| Self-check additions and fake auth (CR-16/CR-13) | The new assertions run against `FakeSmokeApi` only: `submit_cpq_order` still requires the admin actor and pointed simulator; `read_product_order` returns 401 without actor and 404 for unknown orders; injected negative submissions, the manual-project queue injection, the failing-order fake (`_FailingOrderSmokeApi`, exit 1 with prior `targetUrl` restored) and the two-run legacy reuse all exercise the same fake handlers as production and assert 136 PASS lines with `smoke checks PASS` (the single printed `FAIL` line is the expected injected order-leg failure). |
| Secrets / PII / injection | No token, credential or PII printed; diff grep matches only the pre-existing SSM parameter-name constants (`ADMIN_SECRET`, `FIXTURE_SECRET`). No new query parameters or user-controlled URL; ids are API UUIDs used in the existing relative-path helper on a fixed host. |
| Nothing else changed | Runbooks, infra, contracts, services, tests, UI and generated client are unchanged since `11817413`; the cycle-5 DEPLOY-05/06 assessment and all earlier fixes (DEPLOY-01/02/03, SEC-01/02/03, CR-1) remain valid. |

### Fresh checks at digest 8647d17d (this review)

| Check | Command / method | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `8647d17d3c55ddbd3f022405e08dd2b904ffb4f50a47dcfdae2abbfa4c0216e5` — matches assignment (re-run after report write: unchanged) |
| Smoke script self-check (incl. CR-13/14/15/16 assertions) | `.venv/bin/python scripts/smoke_pm_assignment_and_checklists.py --self-check` | **exit 0**, `smoke checks PASS`, 136 PASS lines (two-run repeatability run1=0 run2=0, owner null, fresh=2 with handoff+closure checklists; manual-new-entry refusal; 4 negative acceptance-proof refusals; restore-on-failure exit=1 with prior targetUrl restored) |
| Targeted security suites + secret gates | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py tests/security/test_secret_scan_gate.py tests/security/test_secret_inspection.py -q` | **68 passed, 2 skipped (cloud)** |
| Contract pair | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py tests/contract/test_identity_access_contract.py -q` | **345 passed**, 0 xfailed/xpassed |
| Infra suite | `npm run test -w @galaxy/infra` | **36 suites / 770 tests passed** |
| Script lint / format | `uv run ruff check scripts/smoke_pm_assignment_and_checklists.py && uv run ruff format --check ...` | clean, already formatted |
| Delta scope | `git diff 11817413..HEAD --stat -- services packages contracts tests apps infra docs scripts` | only `scripts/smoke_pm_assignment_and_checklists.py` (+193/-87); no runtime/contract/infra/doc/test change |
| Diff review | `git diff 11817413..HEAD -- scripts/smoke_pm_assignment_and_checklists.py` | no new imports; no new credential/file/env handling; read-only detail check; no destructive or command-execution call; secret grep only pre-existing SSM parameter-name constants |

**Verdict (cycle 6): PASS** — CR-14/15/16/13 are smoke-tooling-only fixes: leg 1 keeps the reusable orderFeed project unclaimed, leg 2 creates and races a fresh customer-a project through existing authenticated helpers with Idempotency-Key, legs 3-7 run on that fresh claimed project, and new queue entries are validated read-only as active unassigned customer-a orderFeed projects. Self-check adds negative acceptance-proof, manual-entry-refusal, restore-on-failure and two-run repeatability assertions (exit 0). No runtime, contract, handler, UI, client, infra, docs or test-code change since the cycle-5 PASS. All prior fixes remain verified. Accepted residuals unchanged (ICA-12, DEF-PM-07, MAIN-SEC-01/m-4503, m-3409/O-1, unscoped PGM rule reads/template maintenance, m-4418, CR-12/CR-15/CR-16 advisories addressed, DEPLOY-04 note, gated dev-env Playwright e2e). No blocker or major security defect remains.

## 10. Re-verification of deploy-run-4 fixes (cycle 7, post-PASS) — PASS

- **Reviewed:** HEAD `c8aece0a` (DEPLOY-09 `2217cfef`, DEPLOY-07/08/10 + docs + LLD adjudication `46fb0e0f`, smoke fake `50d4f308`, cycle-10 test refresh), digest `1ad352589047575fb3f48143067e9c6f9c8470863fa8882bc9cce2e56e4f081a` (recomputed before and after review — unchanged), testRun `0e0683ae-9a86-43bd-aa58-e4fe02b5575a:1`.
- **What changed since the cycle-6 PASS (`8647d17d` / `846a4fa3`):** the only product-code files are `services/project-management/src/project_management/assignment.py` and `packages/ui-kit/src/live/transport.ts`; plus `scripts/smoke_pm_assignment_and_checklists.py`, `docs/runbooks/{deploy-dev,pm-assignment-and-checklists}.md`, `design.md` (LLD adjudication), and tests (`tests/security/test_pm_assignment_policy.py`, `tests/contract/test_project_management_contract.py`, `services/project-management/tests/test_assignment_handlers.py`, `packages/ui-kit/src/__tests__/liveTransport.test.tsx`). `git diff 846a4fa3..HEAD -- infra contracts packages/py-common apps` is **empty**: no Cedar permit, schema, contract, IAM, Lambda or portal-app change.

### DEPLOY-09 (m-4662 / adjudication m-4666) — claim on an owned row authorizes on the role-only UnassignedQueue permit

**Code change:** `assignment.py:_authorize_assignment(row, mode=mode)` — for `mode == "claim"` it calls `authorize(action=manageProjectAssignment, resource=UnassignedQueue, resource_id=project.id, target_customer=project.customer_external_id)` **with no `targetOwner` context**, whatever the loaded row's owner; for assign/transfer it keeps the owner-based pick (`UnassignedQueue` when unassigned, `ProjectRecord` + current owner as `targetOwner` when owned). Guard order in `_run_assignment` is unchanged: authenticate 401 → idempotency → load 404 → Cedar on `UnassignedQueue` (deny 403, no decision 503) → closed guard 409 `ProjectClosed` → caller coverage `validate_assignment_target` (active `customerProjectManager` covering the customer; 400 `InvalidTarget` / directory outage 503) → conditional claim transaction (`UPDATE … WHERE owner_user_id IS NULL`; 0 rows → 409 `AlreadyClaimed`; history + outbox only on the winner).

| Security check (DEPLOY-09) | Finding |
|---|---|
| Does the role-only permit widen who can claim? | No. The `UnassignedQueue` permit is unchanged (infra diff empty): `principal is User && resource is UnassignedQueue && roles in {customerProjectManager, programManager, admin}`, covering `readProjectData` and `manageProjectAssignment`. `internalReadOnly`, `orderOperations`, `integrationEngineer`, role-less users and every M2M `Client` are still 403 at Cedar (asserted by the new real-Cedar router test). The claim still succeeds only when the conditional `UPDATE … WHERE owner_user_id IS NULL` matches — an owned row cannot be claimed by anyone; the loser (OCC or staggered) gets 409 `AlreadyClaimed` with owner, history and events unchanged (contract + real-Cedar tests assert no history row, no event, owner unchanged). |
| Coverage guard / privilege | Claim now reaches the TM-2 caller-coverage guard for owned rows too; only an active `customerProjectManager` covering the project's customer passes (PGM/admin not also an active covering PM → 400 `InvalidTarget`; inactive or non-covering PM → 400; directory outage → 503 fail-closed). No path lets a non-covering caller mutate ownership. Claim authorizes with `target_customer` and no `targetOwner`; the new real-Cedar test asserts the decision resource is `UnassignedQueue`, `entityId == project id`, `targetOwner` absent, `targetCustomer == c-1`. |
| Assign/transfer not relaxed | Assign/transfer keep the owner-based `ProjectRecord` pick with `targetOwner = current owner`; a non-owner covering PM's transfer on an owned row is still 403 and the Cedar call carries `ProjectRecord` + `targetOwner` (asserted in the new test). Existing assign/transfer tests unchanged and green. |
| TM-4 (404-before-403 existence oracle) | Holds: no named guard state precedes Cedar. Unknown id → 404 (pre-Cedar, accepted oracle); non-queue role / M2M → 403; a queue-role caller must pass Cedar before seeing `ProjectClosed` / `InvalidTarget` / `AlreadyClaimed`. `409 AlreadyClaimed` sits behind the Cedar allow, the closed guard and the coverage guard — only a covering PM reaches it; the 409 message names only the project id ("Project {id} is already owned"), never the owner. |
| 400 vs previous 403 for a non-covering queue holder on an owned row | On an **active** project, a non-covering PM now gets 400 `InvalidTarget` on an owned row as on an unassigned row — uniform, so it does not disclose ownership (it cannot distinguish owned from unassigned). The response is behind the Cedar allow and only applies to queue roles. See SEC-04 advisory for the closed-state bit. |
| Refusals do not mutate | Contract + real-Cedar tests assert `project_assignment_history` and published events unchanged after every refusal, and that the owner stays the first claimant. `_run_mode` still calls `ensure_project_open` inside the transaction. |

### DEPLOY-10 — ui-kit live transport event normalizer (`packages/ui-kit/src/live/transport.ts`)

- **Change:** `collectEventEnvelopes(value, depth, out)` accepts a single JSON string, the documented array of JSON strings, and defensively objects/arrays of objects; JSON-string decode depth is capped at `MAX_EVENT_STRING_DECODE_DEPTH = 4`; non-JSON strings, primitives and the empty array yield no candidates; `mapEnvelope` stays type-checked (object/string checks, no coercion); the `data` case no longer rejects non-array `event`, keeps the unknown-id ignore and the try/catch handler isolation; nothing else in the transport (auth/token in memory, `wss://`-only check, publish key never in the browser, frame JSON.parse try/catch) changed.
- **Security assessment:** no `eval`, no `Function`, no HTML injection, no browser storage, no token/credential handling change; malformed frames and handler throws are swallowed; no new network surface. The decode-depth cap bounds nested JSON-string payloads; array nesting itself is not depth-capped (SEC-05 nit, non-blocking — frame content is produced by the trusted AppSync service from bridge-published events, and browsers cannot publish to channels).
- **Tests:** `liveTransport.test.tsx` +4 tests (single JSON string, JSON string of array, objects/arrays of objects, non-envelope primitives ignored) — ui-kit 126 passed, portal 198 passed, ui-kit typecheck and eslint clean.

### DEPLOY-07/08 — smoke AppSync parser and recall leg; runbook notes

- **Change:** `_events_from_data_frame` normalizes a data frame's `event` (JSON string of object/array, array of JSON strings, list of objects) and ignores malformed items; `LiveSubscription.wait_until` uses it; leg 3 now requires the recall `ProjectTaskAssignmentChangeEvent` (owner null, status open) and accepts the paired `ProjectTaskStateChangeEvent` best-effort, matching the accepted m-3409 residual and the updated runbook wording; the fake emits a real string/list/object frame and its `_claim_project` guard order now mirrors the delivered rule (role → closed → coverage → owned); self-check adds parser, recall and claim-guard assertions.
- **Security assessment:** smoke tooling only; token handling unchanged (tokens passed to the existing authenticated `api.request` helper, never printed/logged/in URL); `json.loads` only (no eval, no recursion beyond one level); malformed frames ignored; no destructive call; no secrets/PII in the script or runbook diff. Relaxing leg 3 to require only the assignment event aligns the smoke with the accepted m-3409 residual (state event is a best-effort same-batch hint; live liveness rides the ≤30 s fallback poll) — it does not weaken a security control.

### Findings (advisory, non-blocking)

- **SEC-04 — minor (advisory) — closed/active state bit reachable by any queue-role caller on a known project id.**
  - **Owner:** `technical-designer` (design TM-4 statement / guard order); **Board:** m-4699 (posted as advisory message).
  - **Location:** `services/project-management/src/project_management/assignment.py:194-197` (`_closed_guard`) before the coverage guard in `_run_assignment` (`:259-266`); `design.md` TM-4 row and claim status matrix.
  - **Explanation:** after DEPLOY-09 claim authorizes on the role-only `UnassignedQueue` permit for any row, the closed guard (step 5) runs before the caller-coverage guard (step 6). A non-covering PM, or a PGM out of its oversight, who knows a project id therefore gets 409 `ProjectClosed` for a closed project and 400 `InvalidTarget` for an active one (covering PM: 409 `AlreadyClaimed`/200), so it learns the closed/active bit of an owned project outside its scope. Pre-DEPLOY-09 that caller got 403 at `ProjectRecord` before the closed guard; the bit was already observable for unassigned rows via `UnassignedQueue`.
  - **Why advisory:** L/L — needs an unguessable UUID; reveals one lifecycle bit, no owner/customer/name/children, no mutation; same class as the accepted TM-4 existence oracle; the design status matrix explicitly records `closed → 409 ProjectClosed` for non-covering PM/PGM/admin. The design's TM-4 wording ("does not widen it") should mention this bit.
  - **Suggested fix (optional):** record the closed-state bit in TM-4/design as an accepted low residual, or run the coverage guard before the closed guard on claim so a non-covering caller gets 400 uniformly (covering PM on a closed project still gets 409 `ProjectClosed`).
- **SEC-05 — nit (advisory) — array nesting not depth-capped in the ui-kit normalizer.**
  - **Owner:** `frontend-developer`; **Board:** m-4700 (posted as advisory message).
  - **Location:** `packages/ui-kit/src/live/transport.ts:76-95` (`collectEventEnvelopes`).
  - **Explanation:** `MAX_EVENT_STRING_DECODE_DEPTH = 4` caps nested JSON-string decode, but the `Array.isArray` branch recurses with the same `depth`, so deeply nested array frames are not depth-bounded and could raise a stack error inside the data-frame handler.
  - **Why advisory:** today frames are produced only by the trusted AppSync Events service from bridge-published events (browsers cannot publish; the webhook/API key never leaves Secrets Manager), so it is not attacker-reachable; impact even if reached is a single dropped frame (message listeners are per-event). Defense-in-depth: increment `depth` on array descent (or cap total candidate nodes).

### Fresh checks at digest 1ad35258 (this review)

| Check | Command / method | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `1ad352589047575fb3f48143067e9c6f9c8470863fa8882bc9cce2e56e4f081a` — matches assignment (re-run after report write: unchanged) |
| Targeted security suites + secret gates (real Cedar, incl. the new DEPLOY-09 test) | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py tests/security/test_secret_scan_gate.py tests/security/test_secret_inspection.py -q` | **69 passed, 2 skipped (cloud)**; policy suite 21 tests incl. `test_router__claim_on_owned_row_authorizes_unassigned_queue_with_real_cedar` (passed in isolation) |
| Project-management service suite | `cd services/project-management && uv run pytest tests -q` | **1198 passed** |
| Contract pair | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py tests/contract/test_identity_access_contract.py -q` | **347 passed**, 0 xfailed/xpassed (incl. the two new claim-on-owned tests) |
| Integration suites | `uv run pytest tests/integration/test_pm_assignment_target_coverage.py tests/integration/test_pm_assignment_local.py tests/integration/test_pm_assignment_bridge_routing.py -q` | **26 passed** |
| ui-kit / portal | `npm run test -w @galaxy/ui-kit`, `npm run test -w apps/project-portal` | **126 passed**, **198 passed** |
| ui-kit typecheck / lint | `npm run typecheck -w @galaxy/ui-kit`, `npm run lint -w @galaxy/ui-kit` | exit 0 both |
| Infra suite | `npm run test -w @galaxy/infra` | **36 suites / 770 tests passed** |
| Smoke self-check (DEPLOY-07/08/09 assertions) | `.venv/bin/python scripts/smoke_pm_assignment_and_checklists.py --self-check` | **exit 0**, `smoke checks PASS`, 190 PASS lines (single printed FAIL line is the expected injected order-leg failure) |
| Lint / format / compile | `uv run ruff check` + `ruff format --check` on `assignment.py` and the smoke script; `py_compile` | clean |
| OpenSpec strict | `npx openspec validate add-pm-assignment-and-checklists --strict` | valid |
| Delta scope | `git diff 846a4fa3..HEAD --stat -- infra contracts packages/py-common apps` | **empty**; product code changed only in `assignment.py` and `ui-kit/src/live/transport.ts` (plus tests, smoke, docs, design) |
| Secret scan (diff) | grep over the services/ui-kit/scripts/docs/design diff for credential assignments | only pre-existing self-check fake token names (`tok-admin`/`tok-pm1`/…) in the smoke self-check; no credential |

**Verdict (cycle 7): PASS** — DEPLOY-09 is sound: claim authorizes `manageProjectAssignment` on the unchanged role-only `UnassignedQueue` permit for owned rows too, with no `targetOwner` context; the closed guard, the caller-coverage guard and the conditional claim `UPDATE` ensure only a covering active PM can mutate an unassigned row, a covering non-owner gets 409 `AlreadyClaimed` with nothing written, non-covering PM/PGM/admin get 400 `InvalidTarget`, and non-queue roles/M2M get 403 at Cedar; assign/transfer stay on owner-based `ProjectRecord`. TM-4 still holds (no named guard state before Cedar); the two advisory minors (SEC-04 closed-state bit, SEC-05 array-depth nit) are non-blocking. DEPLOY-10 and DEPLOY-07/08 are safe client/smoke-tooling changes; docs contain no secrets. All prior fixes (DEPLOY-01/02/03/05/06/07/08/10, CR-14/15/16/13, SEC-01/02/03, CR-1) remain verified. Accepted residuals unchanged (ICA-12, DEF-PM-07, MAIN-SEC-01/m-4503, m-3409/O-1, unscoped PGM rule reads/template maintenance, m-4418, CR-17/CR-12 advisories, DEPLOY-04 note, gated dev-env Playwright e2e).
