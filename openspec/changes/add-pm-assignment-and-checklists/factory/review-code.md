# Code review — add-pm-assignment-and-checklists (cycle 2, re-review)

- Stage: review-code · Agent: code-reviewer · Date: 2026-12-29
- Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/add-pm-assignment-and-checklists`, branch `change/add-pm-assignment-and-checklists`, HEAD `eac1f710` (`a00b6dba` generated-client regeneration + test-report commit; tree clean except board records and the sibling's `review-security.md`)
- Implementation digest reviewed: `bba5963ad6f6268c5a8736e22f4b5de115873d6bbf363cf922969439b31e04e3` (recomputed before and after review — matches the director's digest)
- testRun echoed from the assignment: `385f9a4c-b1a2-4bae-9f1f-05af553214c9:1`
- Scope: cycle-2 re-review of the full change at the current digest — the diff since the cycle-1 review (`git diff ed46ff8f..HEAD`: backend fix commit `c599b870`, the 13 API-level tests in `30d3a8dc`, the regenerated client in `a00b6dba`, report/log/board records), cross-checked against the cycle-1 report, `factory/review-security.md`, `factory/test-report.md` (cycle 5), `factory/log.md` entries 54-61, specs, `design.md`, contracts (project-management 1.5.0, identity-access 1.2.0, asyncapi 1.3.0 — unchanged since cycle 1). Light re-read of the unchanged feature surface it depends on (`services/project-management`, `packages/py-common`, `infra`, `apps/project-portal`).
- Verdict: **PASS** — no blocker or major defect remains. CR-1..CR-4, CR-7, CR-8 and SEC-01..03 are fixed in code and proven at the API level; CR-9 tests and TS-CLIENT-01 are resolved. Only advisory minor/nit findings remain (CR-5, CR-6, CR-10, CR-11 carried from cycle 1; new advisory CR-12).

## Summary

The review fix round is sound and complete. Each cycle-1 blocker/major is fixed at the root, not papered over, and is exercised by a real API-level test (contract WSGI harness and/or real Cedar `cedarpy` router test):

- **CR-1 (blocker, m-4515 → verified/closed):** `patch_project_assignment_rule` merges first, rejects empty/whitespace merged customer/target with 400 `InvalidInput`, and authorizes the **resulting** values via `_authorize_rule_values(merged_customer, merged_target, rule_id=rule_id)` before `update_rule` (`assignment.py:344-361`, `:499-511`). The pre-patch row is still authorized first, so an out-of-scope rule cannot be edited into scope. Real-Cedar test `test_router__assignment_rule_patch_reauthorizes_merged_scope_with_real_cedar` proves c-2 retarget / unsupervised target → 403, row unchanged, no `rule.update` audit; in-scope PATCH → 200 with one audit; empty → 400; PM → 403. Contract test `test_assignment_rule_patch_rejects_empty_merged_values_400_unchanged` covers 400 and unchanged row/audit.
- **SEC-01/CR-2 (major, m-4511/m-4516 → verified/closed):** both checklist collections are customer-scoped through the checklist's project. `list_project_checklist` uses `reads._subresource_project_ids` + `list_checklists(customer_project_ids=...)`; `list_project_checklist_item` resolves the item scope through `_checklist_item_scope` (`checklists.py:432-460`) and `checklists_domain.checklist_ids_for_projects` (`domain/checklists.py:593-610`). Foreign/unknown `customerProjectId`/`projectChecklistId` → 403 with no data; PM unfiltered returns only c-1 rows; PGM supervised union; admin unfiltered. Proven by contract (`test_checklist_collections_are_pm_customer_scoped_filtered_and_unfiltered`, `test_pgm_checklist_collections_read_the_supervised_union`) and real-Cedar (`test_router__checklist_collections_are_pm_and_pgm_scoped_with_real_cedar`) tests.
- **SEC-03/CR-3 (major, m-4512/m-4517 → verified/closed):** `galaxy_common.directory.customer_scope` is now the single decision-time scope resolution used by both `policy.authorize` (`policy.py:298`) and the collection row-filter (`reads.assigned_customers`, `reads.py:309-323`); `row_filter_applies` returns false for `internalReadOnly` so the read-any role sees all collections; `_acceptance_project_scope` delegates to the same `_subresource_project_ids`. Proven across `/customerProject`, `/projectSite`, `/projectTask`, `/projectChecklist`, `/projectAcceptance` (in-scope visible, out-of-scope filter 403, wider union shows both, unassignment revokes on the next request) for PGM, plus `internalReadOnly` read-all, in contract (`test_pgm_collection_reads_use_the_supervised_union`, `test_internal_read_only_collection_reads_return_all_customers`) and real-Cedar (`test_router__pgm_and_read_only_collections_resolve_the_supervised_union_with_real_cedar`) tests; `py-common` directory tests assert no supervision query for non-PGM callers.
- **CR-4 (major, m-4518 → verified/closed):** `list_overdue_task` threads the parsed `customerProjectId` (`workspace.py:262`) into `list_overdue_tasks`, which composes it with the role scope (out-of-scope PM/PGM filter → 403, `domain/workspace.py:489-495`) and executes `COUNT(*)` plus `LIMIT %s OFFSET %s` in SQL using the shared `count_from`/`select_from` composers (`:496-516`). Contract (`test_overdue_task_customer_project_filter_and_sql_paging_headers`) and real-Cedar (`test_router__overdue_task_filter_and_role_scope_with_real_cedar`) tests assert filtered rows, honest `X-Total-Count`/`X-Result-Count`, and role scoping; domain tests assert the SQL contains `COUNT(*)` and `LIMIT %s OFFSET %s`.
- **SEC-02/CR-7 (minor, m-4513/m-4521 → verified):** `get_project_checklist_item` raises 404 `NotFound` when the parent checklist row is absent (`checklists.py:505-509`) before any return; proven for read-any and PM callers at contract and real-Cedar level.
- **CR-8 (advisory minor, m-4522 → fixed):** one shared `_is_overdue(due_date, now)` (`domain/workspace.py:464-468`, `due_date < now`) is used by `get_my_follow_ups` (`:589`); the contract test `test_my_follow_ups_overdue_flag_is_true_within_the_first_day_past_due` proves a task 2 h past due is `overdue: true` while `/overdueTask` reports `daysPastDue: 0`, and a future task is `false`.
- **CR-9 (advisory, m-4523 → verified, answered):** all 13 API-level tests exist and assert observable behavior (row ids/payloads, 403 with no leaked data, paging headers, audit-row presence/absence, 404), not implementation or mock calls; no tautologies found. Traceability rows updated in the cycle-4/5 test report.
- **TS-CLIENT-01 (m-4547 → verified/fixed):** `npm run codegen -w @galaxy/api-clients` leaves the tree clean (generated output byte-identical); the `a00b6dba` delta is limited to the acceptance PATCH/DELETE 400/401/403/500/503 response declarations and refreshed descriptions; api-clients lint/typecheck and 8 tests pass, portal 198 tests pass.

The fixes preserve the standards already verified at cycle 1: parameterized SQL only, no new secrets/logging, thin handlers, shared helpers instead of duplication (policy/row-filter now share `customer_scope`; acceptance/checklist scoping share `_subresource_project_ids`). All re-run suites are green at the current digest; no product file changed during this review.

## Findings (all advisory — do not block PASS)

### CR-12 — minor (advisory) — malformed UUID query filter (`customerProjectId` / `projectChecklistId`) reaches a `uuid` column and returns 500
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/reads.py:389-418` (`_subresource_project_ids` → `_project_customer`), `checklists.py:432-460` (`_checklist_item_scope` → `get_checklist`), `domain/workspace.py:471-516` (`list_overdue_tasks` `customer_project_id = %s`); contract parameters `CustomerProjectIdFilter` / `ProjectChecklistIdFilter` are `type: string, minLength: 1` with no `format: uuid`.
- **Problem:** a non-empty, non-UUID filter value is accepted by `parse_filter` and bound directly to a `uuid` column. Probed on local PostgreSQL 16 with psycopg: the statement raises `psycopg.errors.InvalidTextRepresentation` (SQLSTATE 22P02) and `galaxy_common.tmf.map_exception` returns `None`, so the handler factory returns a TMF 500 `InternalServerError`. `GET /overdueTask?customerProjectId=garbage` previously ignored the value (the CR-4 bug) and now 500s; `/projectChecklist`, `/projectChecklistItem` and the pre-existing `/projectSite`/`/projectTask` filters share the same path (the helper is pre-existing on main). Fails closed — no disclosure or data change.
- **Why it matters:** a client error returns a server error, contrary to the TMF `Error` model and the contract-first convention; the fake DSQL harness hides the type mismatch, so the contract tests do not catch it.
- **Suggested fix:** validate `uuid.UUID` for these filters (e.g. in `_subresource_project_ids`/`_checklist_item_scope`/`list_overdue_tasks` or a parsing helper) and return 400 `InvalidInput` (or the collection 403/404 convention) before querying; add one handler/contract test per filter with a malformed value.

### CR-5 — minor (advisory, carried from cycle 1, m-4519)
- **Owner:** `backend-developer` · `checklists.py:157-174` `_template_resource` still omits the declared `ProjectChecklistTemplate.priority` and template-item `itemKey`.

### CR-6 — minor (advisory, carried from cycle 1, m-4520)
- **Owner:** `backend-developer` · `checklists.py` still accepts an empty template `items` list (`:98`), empty item `label`/`itemKey`, empty PATCH `name` and empty `evidenceReference` (contract `minItems: 1`/`minLength: 1`).

### CR-10 — nit (advisory, carried from cycle 1, m-4524)
- **Owner:** `backend-developer` · `packages/py-common/src/galaxy_common/directory.py:46` `PROGRAM_MANAGER_ROLE = "customerProjectManager"` now sits beside `_PROGRAM_MANAGER_ROLE = "programManager"` (`:52`): two near-identical names with opposite meanings in one module. Rename `PROGRAM_MANAGER_ROLE` → `PROJECT_MANAGER_ROLE`. (Held code is correct; mypy/ruff clean.)

### CR-11 — nit (advisory, carried from cycle 1, m-4525)
- **Owner:** `backend-developer` / `tech-writer` · migrations `0032_project_assignment_history.sql:3` and `0034_project_task_action.sql:3` still say "Append-only by grant" while task 11.3 is closed as not applicable (no table-level grant; code-level control + static source scan; README states it correctly). Parity-pinned SQL — leave the bytes and add a README/design note if desired.

Advisory items CR-5, CR-6, CR-10, CR-11, CR-12 are non-blocking; their board records exist (messages m-4519, m-4520, m-4524, m-4525, m-4564).

## What was done well

- Fixes are minimal, root-cause and reuse existing shared helpers: `galaxy_common.directory.customer_scope` now feeds both Cedar (`policy.authorize`) and the collection row-filter so the two decisions cannot drift; acceptance and checklist collections share `reads._subresource_project_ids`; overdue paging uses the platform `count_from`/`select_from` composers; the overdue predicate is one `_is_overdue` helper.
- The new API-level tests assert observable behavior at the HTTP/decision boundary: concrete returned ids, absence of the foreign customer's data in the response body, honest paging headers, audit-row counts, 403/400/404 TMF reasons. They are deterministic (no sleeps; ±2 h / day offsets) and derive expectations independently of the handlers.
- Deny-first ordering is preserved on PATCH rule (existing row authorized before parse, merged values authorized before write), and every refusal is BEFORE any write (row and audit unchanged asserted).
- `internalReadOnly` is handled by both the permit (read-any) and the row-filter (`row_filter_applies` false), consistent across all five collections; PGM union revocation is decision-time (no cached scope).
- CR-4 removes an unbounded scan from a growing table with index-friendly predicates and SQL paging; the pane report's `daysPastDue` and the follow-up `overdue` flag now agree.
- Generated client regeneration is a clean, additive diff; codegen freshness is now part of the re-run checks.

## Verification performed (this review)

| Check | Command | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `bba5963ad6f6268c5a8736e22f4b5de115873d6bbf363cf922969439b31e04e3` (matches assignment) |
| Evidence digest after review | same command after report/board writes | `bba5963ad6f6268c5a8736e22f4b5de115873d6bbf363cf922969439b31e04e3` (unchanged) |
| project-management tests | `cd services/project-management && uv run pytest tests -q` | 1188 passed (275 pre-existing Powertools/idempotency warnings) |
| py-common tests | `cd packages/py-common && uv run pytest tests -q` | 620 passed |
| identity-access tests | `cd services/identity-access && uv run pytest tests -q` | 138 passed |
| Targeted security (real Cedar) | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py -q` | 53 passed (policy 20 incl. 5 new router tests, appsync 9, gates 24) |
| Vertical-slice security (clean tree) | `uv run --with cedarpy pytest tests/security/test_vertical_slice_ui_security.py -q` | 9 passed |
| Contract suites (Schemathesis) | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py tests/contract/test_identity_access_contract.py -q` | 345 passed, 0 xfailed, 0 xpassed |
| Integration suites | `uv run pytest tests/integration/test_pm_assignment_{local,target_coverage,bridge_routing}.py -q` | 26 passed |
| Portal tests | `npm run test -w apps/project-portal` | 198 passed (17 files) |
| ui-kit tests | `npm run test -w @galaxy/ui-kit` | 122 passed (13 files) |
| api-clients tests / typecheck / lint | `npm run test -w @galaxy/api-clients`; `typecheck`; `lint` | 8 passed; exit 0; exit 0 |
| Generated client freshness | `npm run codegen -w @galaxy/api-clients && git status --short` | no product diff (byte-identical regenerate); TS-CLIENT-01 clean |
| Infra tests (cdk-nag synth, 36 suites, 30 stacks, config discipline) | `npm run test -w @galaxy/infra` | 36 suites / 770 passed |
| Authorizer Lambda tests | `PYTHONPATH=infra/lambda/portal-events-authorizer/src:packages/py-common/src uv run pytest infra/lambda/portal-events-authorizer/tests -q` | 30 passed |
| Bridge Lambda tests | `PYTHONPATH=infra/lambda/portal-events-bridge/src uv run pytest infra/lambda/portal-events-bridge/tests -q` | 21 passed |
| OpenSpec strict validation | `npx openspec validate add-pm-assignment-and-checklists --strict` | valid (exit 0) |
| Ruff check + format on changed Python | `cd services/project-management && uv run ruff check src tests && uv run ruff format --check src tests`; same in `packages/py-common`; root `uv run ruff check tests/contract/test_project_management_contract.py tests/security/test_pm_assignment_policy.py` | clean (89 + 42 files formatted; both test files clean) |
| mypy strict on changed packages | `cd services/project-management && uv run mypy src`; `cd packages/py-common && uv run mypy src` | 36 files / 19 files: no issues |
| Invalid-UUID filter probe (CR-12 evidence) | throwaway PostgreSQL 16 cluster in temp dir; `SELECT id FROM t WHERE id = %s` with `"garbage"`; `galaxy_common.tmf.map_exception(exc)` | `psycopg.errors.InvalidTextRepresentation` (22P02), mapped `None` → handler 500 (advisory) |
| CR-1 code trace + tests | `assignment.py:344-361,471-511`; unit tests `test_assignment_handlers.py:478-576`; contract/real-Cedar tests | PASS — merged-scope authorization before update, 400 empty, 403 out-of-scope, audit unchanged |
| CR-2/SEC-01 code trace + tests | `checklists.py:386-460`, `domain/checklists.py:593-610,612-699`, `reads.py:389-418`; contract + real-Cedar + handler tests | PASS — scoped through checklist project, 403 on foreign/unknown, no data |
| CR-3/SEC-03 code trace + tests | `reads.py:297-333,389-418`, `directory.py:132-176`, `policy.py:298`; directory/policy/reads tests + contract + real-Cedar | PASS — shared union, internalReadOnly read-all, revocation on next request |
| CR-4 code trace + tests | `workspace.py:255-273`, `domain/workspace.py:471-548`; domain/handler/contract/real-Cedar tests | PASS — filter composes with role scope, COUNT + LIMIT/OFFSET in SQL, honest headers |
| CR-7/SEC-02 code trace + tests | `checklists.py:505-509`; handler/contract/real-Cedar tests | PASS — 404 before any authorization/return |
| CR-8 code trace + tests | `domain/workspace.py:464-468,589`; contract/handler/domain tests | PASS — shared `due_date < now` predicate agrees with /overdueTask |
| CR-9 test substance read | all 13 new tests in `tests/contract/test_project_management_contract.py` and `tests/security/test_pm_assignment_policy.py` | PASS — behavior assertions, no tautology |
| Board threads | `board show` on m-4515..m-4518, m-4523, m-4548, m-4559, m-4519/4520/4524/4525; `board verify/close` m-4515..m-4518; `board ack/reply` m-4548/m-4559 | m-4515..m-4518 verified and closed, m-4523 closed (message kind; answered), review-requests answered, CR-12 advisory posted (m-4564) |

Test-output notes: the only warnings are pre-existing suite-level noise (Powertools `Dimension ... has already been added` warnings in existing tests, idempotency `register_lambda_context` user warnings, a test-fixture JWT short-key warning); none originate from the new code or tests and none fail. The full combined-process `tests/security` run has 14 pre-existing m-0200 cross-harness failures and 2 pre-existing merged-main `test_archetype_registry_security.py` timeout-assertion failures (MAIN-SEC-01/m-4503); the change's files pass in isolation and in the targeted run above (as recorded in the test report).

## Accepted residuals (unchanged)

- DEF-PM-07 pre-existing `pillow 13.0.0` CVE-2026-137940 pip-audit advisory; MAIN-SEC-01 two pre-existing merged-main archetype timeout assertions (m-4503, out of scope).
- Task 11.3 closed as not applicable (no table-level DSQL grant; shared cluster admin posture ICA-12; append-only/immutability by absent UPDATE/DELETE SQL + static source scan). CR-11 comment nit remains advisory.
- Unscoped PGM rule reads and template maintenance; m-3409 standalone bypass state event acked without publish with the ≤30 s fallback poll (`FALLBACK_POLL_MS = 30_000` unchanged); m-4418 Studio transport pre-existing/out of scope.
- Live dev-environment Playwright e2e remains gated on the 13.4 operator gate (no deployed dev env); no load/latency benchmark exists for the new endpoints (test report).
- The cycle-1 findings CR-5, CR-6, CR-10, CR-11 remain open advisory items (not re-raised as blockers).
