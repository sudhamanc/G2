# Security review — add-pm-assignment-and-checklists

- Stage: review-security · Agent: security-reviewer · Date: 2026-12-29
- Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/add-pm-assignment-and-checklists`, branch `change/add-pm-assignment-and-checklists`, HEAD `ed46ff8f` (origin/main merged at `7c593275`)
- Implementation digest reviewed: `ee9ee423208d8b7649bbe1f105a4460d5f738dc06f1fc08e5863a0e68205372a` (recomputed before and after review — unchanged)
- testRun echoed from the assignment: `ae96cbd0-014d-4abc-a89a-a2dee7ff4e67:1`
- Scope: the feature diff `git diff origin/main..HEAD` (non-board files) — security-relevant files in `services/project-management/`, `packages/py-common/`, `infra/`, `apps/project-portal/`, `contracts/`, `tests/security/`, `tests/integration/`; plus the earlier threat-model findings TM-1/TM-2/TM-3/TM-5, the LLD adjudications m-3425/m-3426/m-3409/m-3470 and the main-merge/config-discipline additions (m-3562/m-4489, task 11.6).
- Threat model of record: `openspec/changes/add-pm-assignment-and-checklists/factory/threat-model.md` (§8 records the final state).

## Verdict: CHANGES_REQUESTED

Two major security defects owned by `backend-developer` (SEC-01, SEC-03) and one advisory minor (SEC-02). The earlier threat-model majors (TM-1 AppSync subscription auth, TM-2 target-coverage guard, TM-3 PGM rule scope) and the minor TM-5 are verified fixed and sound in the delivered code; the remaining controls (internalReadOnly deny-by-absence, queue-only exception, acceptance immutability, O-1 fallback poll) are verified. No secret/API-key exposure, no unsafe rendering, dependency audit clean except the pre-existing accepted pillow advisory.

## Findings

### SEC-01 — major — cross-customer read on the checklist collections
- **Owner:** `backend-developer` · **Board:** m-4511
- **Location:** `services/project-management/src/project_management/checklists.py:414` (`list_project_checklist`), `:453` (`list_project_checklist_item`); `services/project-management/src/project_management/domain/checklists.py:587` (`list_checklists`), `:634` (`list_checklist_items`)
- **Explanation:** both collection handlers call `authorize(action="readProjectData", resource="ProjectCollection")` — a role-only decision (any `customerProjectManager` is allowed with no customer condition) — and then list every row in `project_checklist` / `project_checklist_item` for the optional `customerProjectId` / `projectChecklistId` filter without checking that the filter names a project of a customer the caller covers and without a row-filter. A PM assigned to customer `c-1` therefore reads customer `c-2`'s checklists and checklist items — ids, `customerProjectId`, `templateId`, item `label` (free text), `mandatory`, `state`, `assignedToUserId`, `completedByUserId` and `completedAt`.
- **Evidence (reproduced on the contract WSGI harness with `PM_CALLER` assigned to `c-1` only, checklists seeded on a `c-1` project and a `c-2` project):**
  - `GET /tmf-api/projectManagement/v5/projectChecklist` → **200** with both `ck-a` (c-1) and `ck-b` (c-2, `customerProjectId` = the c-2 project)
  - `GET .../projectChecklist?customerProjectId=<c-2 project>` → **200** `ck-b`
  - `GET .../projectChecklistItem` → **200** with `ci-b` (label "Globex secret label", `completedByUserId`, `completedAt`)
  - `GET .../projectChecklistItem?projectChecklistId=<c-2 checklist>` → **200** `ci-b`
  - Contrast: `GET .../projectAcceptance` (unfiltered) returns only `c-1` rows and `?customerProjectId=<c-2 project>` → **403** (the acceptance collection is correctly scoped by `_acceptance_project_scope`).
- **Why it matters:** it breaks the change's own MODIFIED requirement "Project data is scoped to assigned customers" and the spec scenario "Unassigned queue entry does not grant project access … its … checklists", and diverges from the delivered sub-resource collection pattern (`reads._subresource_project_ids`, used by sites/milestones/RAI/tasks) and from the acceptance collection fix in the same file (`checklists.py:275` `_acceptance_project_scope`).
- **Fix guidance:** scope `list_project_checklist` and `list_project_checklist_item` the way `list_project_acceptance` is scoped: for a non-admin user (a PM) reject a `customerProjectId` / checklist filter whose project belongs to an unassigned customer or is unknown with 403 (no data), and narrow the query to the caller's assigned project ids (`reads._subresource_project_ids` / `_assigned_project_ids`, resolving the item collection through its checklist's `customer_project_id`); admins/M2M unchanged. Add contract + real-Cedar tests for PM scoping on both collections (filtered and unfiltered) and for a PGM.

### SEC-03 — major (functional; fail-closed, no disclosure) — PGM collection reads do not use the supervised union
- **Owner:** `backend-developer` · **Board:** m-4512
- **Location:** `services/project-management/src/project_management/reads.py:307` (`assigned_customers`), `:324` (`_collection_row_filter`); consumed by `list_customer_projects` (`reads.py:1109`), `_subresource_project_ids` (`reads.py:386`) and `_acceptance_project_scope` (`checklists.py:275`); portal consumer `apps/project-portal/src/hooks/queries.ts:140` (`useOversightProjects`)
- **Explanation:** this change adds `programManager` to the `ProjectCollection` / `ProjectRecord` read permits (task 11.2) and the portal oversight view is backed by `GET /customerProject` with the stated expectation "the API row-scopes a program manager to its decision-time customer union". The Cedar decision for a PGM does union the customers of its supervised PMs (`packages/py-common/src/galaxy_common/policy.py`), but the collection row-filter does not: `reads.assigned_customers(user_sub)` queries `identity_customer_assignment` for the caller only. A PGM with no own customer rows is therefore narrowed to `customer_external_id = ANY('{}')`.
- **Evidence (contract WSGI harness, `PGM_CALLER` supervising `pm-second-sub` who covers `c-1` and `c-2`; PGM has no own `identity_customer_assignment` rows):**
  - `GET .../customerProject` → **200 `[]`** (oversight view empty; spec scenario "Oversight view lists supervised projects" not met in the real API)
  - `GET .../projectSite?customerProjectId=<c-2 project>` → **403**
  - `GET .../projectAcceptance?customerProjectId=<c-1 project>` → **403**; unfiltered → **200 `[]`**
  - per-item `GET .../customerProject/{id}` for an overseen project is allowed (real-Cedar router test `test_router__pgm_oversight_in_scope_vs_out_of_scope_and_revocation` passes — it only exercises the per-item read).
- **Why it matters:** it is an authorization-scoping defect (over-restrictive, fail-closed — no cross-customer disclosure) introduced by granting `programManager` collection-read permits without aligning the non-Cedar row-filter with the decision-time union. The PGM oversight view cannot list the projects it is allowed to oversee and transfer; the portal unit tests mock the data and the dev-environment e2e is skipped.
- **Fix guidance:** resolve the PGM supervised union in the collection row-filter exactly as `policy.authorize` does (reuse a shared directory helper for `identity_program_assignment` + the supervised PMs' `identity_customer_assignment` rows; admin unchanged). Add real-Cedar/contract tests: PGM collection read shows in-scope projects and hides out-of-scope ones, filtered unassigned customer → 403, unassignment revokes on the next decision.

### SEC-02 — minor (advisory) — `getProjectChecklistItem` skips authorization when the parent checklist is missing
- **Owner:** `backend-developer` · **Board:** m-4513
- **Location:** `services/project-management/src/project_management/checklists.py:482` (`get_project_checklist_item`)
- **Explanation:** the handler loads the item, then loads its checklist and calls `_authorize_read(customer)` only `if checklist is not None`; if the parent checklist row were absent (dangling reference — no delete path exists today, so not reproducible with normal data), the item is returned 200 to any caller holding the `ProjectCollection` read permit. Fail-open on inconsistent data.
- **Fix guidance:** refuse (404 or 403) when the parent checklist is not found before returning the item. Advisory; no action blocks this review.

## Threat-model mitigations verified

| Mitigation | Verified? | Evidence |
|---|---|---|
| TM-1 AppSync subscription-side auth (valid Cognito user JWT only; `sub` == path userId; project coverage with PGM union + admin pass; M2M/API key refused; wildcards/publish denied; TTL 0; fail closed) | **Yes** | `infra/lambda/portal-events-authorizer/.../handler.py`; `tests/security/test_pm_assignment_appsync_auth.py` 9 passed; authorizer tests 30 passed |
| TM-1 publish key Secrets Manager only (bridge role exact-ARN `grantRead`; never in browser bundle) | **Yes** | `portal-events-stack.ts` (`eventsApiKeySecret.grantRead(bridgeFunction)` only); `transport.ts` sends only the user Bearer JWT; grep for API key material in `apps/`, `packages/ui-kit` clean; bridge tests 21 passed; infra 770 passed |
| TM-2 target-coverage guard (claim caller / assign+transfer `targetOwner`; 400 `InvalidTarget`; manual 503 fail-closed; rule fail-safe skip) | **Yes** | `domain/assignment.py` `covers_customer` + envelope; `tests/integration/test_pm_assignment_target_coverage.py` 12 passed (26 with local+bridge) |
| TM-3 PGM rule-maintenance oversight scope (supervised customer AND supervised PM target; read permit has-guarded) | **Yes** | `project-management-stack.ts` permits; `_authorize_rule`; real-Cedar matrix in `test_pm_assignment_policy.py` (48 passed) |
| TM-5 config-CRUD audit in the same transaction | **Yes** | `identity_audit_entry` rows asserted in `test_pm_assignment_gates.py`; audit-row test passes |
| `internalReadOnly` deny-by-absence (no mutation permit lists the role; queue refused) | **Yes** | real-Cedar matrix + router 403-on-every-mutation test (48 passed) |
| Unassigned queue cross-customer summary-only sole exception | **Yes** | `events.unassigned_queue_entry_to_resource` (no sites/tasks/source/owner); `UnassignedQueue` permit PM/PGM/admin only; queue-only test |
| Acceptance immutability (single INSERT, no UPDATE/DELETE SQL, PATCH/DELETE 409 `ImmutableRecord`, unique per project, 403 non-covering read) | **Yes** | `domain/checklists.py`; static source scan test passes; gates suite passes |
| Task 11.3 DSQL table grants | **No (closed as not applicable — accepted residual)** | Owner decision 2026-12-29 (m-4484 / m-3540): shared-cluster `admin` DSQL login kept (ICA-12); code-level append-only/immutability control + 12.7 static source scan; no DB-level grant enforcement — recorded residual in threat-model B3/S12/S18 |
| m-3425 inline `User` entity carries `roles` AND `sub = caller.subject` | **Yes** | `policy.py:288-296`; `packages/py-common/tests/test_policy.py` 24 passed; real-Cedar owning-PM allow/non-owner deny |
| m-3426b role-free `MyFollowUps` read permit; handler pinned to `caller.subject`; M2M `Client` excluded; residual: any signed-in user reads only own aggregate | **Yes** | `project-management-stack.ts` `ProjectManagementOwnFollowUpsRead`; `workspace.py:305`; real-Cedar MyFollowUps test passes |
| m-3409 recall routed via `ProjectTaskAssignmentChangeEvent`; paired state event best-effort hint; standalone bypass acked without publish; ≤30 s fallback poll | **Yes (residual accepted)** | `portal-events-bridge/handler.py` `_build_task_project_hints`; bridge tests 21 passed; `packages/ui-kit/src/live/cache.ts:12` `FALLBACK_POLL_MS = 30_000` |
| Template maintenance scope residual (admin + PGM unscoped; PGM rule reads unscoped) | **Accepted residual** | Design §; `checklistTemplateManageStatement` / `assignmentRuleReadStatement`; recorded in threat-model §8.2 (e) |
| m-3562 Portal Bearer credential on the AppSync WebSocket (subprotocol + subscribe `authorization`) | **Yes** | `apps/project-portal/src/lib/events/transport.ts`, `LiveEventsProvider.tsx`; appsync auth tests pass `test_bearer_prefixed_portal_credential_is_accepted` |
| m-4489/main merge + task 11.6 config discipline (30 stacks incl. `WebHosting`; exact env/handler/queue/secret surface pinned) | **Yes** | `infra/test/pm-assignment-config.test.ts` (17 tests) + `capability-routing-stack.test.ts`; infra 36 suites / 770 passed |
| Secrets in logs/events/step results (no new secrets; payloads carry ids/actors/correlation ids; no token/API key logged) | **Yes** | authorizer/bridge log outcome/type/subject only; secret scan gates 15 passed / 2 cloud-skipped; grep sweep clean |
| Frontend token handling (in-memory only; no token in localStorage; no `dangerouslySetInnerHTML`; CSP-compatible) | **Yes** | source review + grep of `apps/project-portal/src`, `packages/ui-kit/src` |
| SSRF (evidence reference inert, never fetched; bridge endpoint from stack env only) | **N/A (checked)** | no fetch of user-supplied URL in the diff |
| Callback spoofing / replay | **N/A (checked)** | no inbound callback endpoints in this change |
| DLQ replay safety / idempotency | **Yes** | integration suites 26 passed (race, replay, redelivery, double completion, acceptance 409) |
| Dependency audits | **Yes (advisory residual)** | `npm audit --omit=dev` 0; `pip-audit` 1 pre-existing pillow 13.0.0 CVE-2026-137940 (DEF-PM-07, no fix version) |
| **Checklist collection scoping (new finding)** | **No — SEC-01** | cross-customer read reproduced |
| **PGM collection row-filter union (new finding)** | **No — SEC-03** | oversight collection empty reproduced |

## Checks performed in this review

| Check | Command / method | Result |
|---|---|---|
| Evidence digest before and after review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `ee9ee423208d8b7649bbe1f105a4460d5f738dc06f1fc08e5863a0e68205372a` both times — matches assignment |
| Assignment security suites | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py -q` | 48 passed |
| Authorizer (Lambda) suite | `PYTHONPATH=infra/lambda/portal-events-authorizer/src uv run pytest infra/lambda/portal-events-authorizer/tests -q` | 30 passed |
| Bridge (Lambda) suite | `PYTHONPATH=infra/lambda/portal-events-bridge/src uv run pytest infra/lambda/portal-events-bridge/tests -q` | 21 passed |
| py-common policy suite | `uv run pytest packages/py-common/tests/test_policy.py -q` | 24 passed |
| Integration (target coverage / local / bridge routing) | `uv run pytest tests/integration/test_pm_assignment_target_coverage.py tests/integration/test_pm_assignment_local.py tests/integration/test_pm_assignment_bridge_routing.py -q` | 26 passed |
| Secret scan / inspection gates | `uv run --with cedarpy pytest tests/security/test_secret_scan_gate.py tests/security/test_secret_inspection.py -q` | 15 passed, 2 skipped (cloud) |
| Infra stacks (incl. cdk-nag synth, 30 stacks, config discipline) | `npm run test -w @galaxy/infra` | 36 suites / 770 tests passed |
| Dependencies (npm) | `npm audit --omit=dev` | 0 vulnerabilities |
| Dependencies (Python) | `uv run --with pip-audit pip-audit` | 1 known vulnerability: `pillow 13.0.0` CVE-2026-137940 (pre-existing, no fix version — DEF-PM-07 accepted residual) |
| Secret pattern scan | `git grep -nE` for api_key / secret / password / token assignments over `apps/ services/ packages/ infra/ scripts/` (excluding tests/docs) | name/ARN/env references only; no literal credential |
| Frontend unsafe patterns | grep for `localStorage`, `dangerouslySetInnerHTML`, `eval(`, events API key in `apps/project-portal/src`, `packages/ui-kit/src` | none (sessionStorage holds PKCE verifier/state only; poll 30 000 ms) |
| Checklist collection PM scoping (probe) | contract WSGI harness, `PM_CALLER` (c-1 only), seeded checklists/items on c-1 and c-2 projects, `GET /projectChecklist`, `/projectChecklistItem` filtered and unfiltered | **FAIL** — returns c-2 rows (SEC-01) |
| PGM collection row-filter (probe) | contract WSGI harness, `PGM_CALLER` supervising `pm-second-sub` (c-1, c-2), no own assignments, `GET /customerProject`, `/projectSite?...`, `/projectAcceptance` | **FAIL** — returns `[]` / 403 for overseen customers (SEC-03) |

Probe scripts were written outside the repository (temporary directory) and no product code, tests, specs, contracts or design were edited.

## Residuals and notes
- DEF-PM-07 (pre-existing `pillow` pip-audit advisory) and MAIN-SEC-01 (two pre-existing merged-main archetype timeout assertions, commit 701a7484, raised m-4503) are recorded as accepted / out-of-scope respectively.
- PGM rule reads and checklist-template maintenance remain unscoped config metadata (accepted residuals, threat-model §8.2 e).
- Task 11.3 table-level DSQL grants are closed as not applicable (owner decision 2026-12-29); no DB-level grant enforcement on the shared cluster is recorded as a residual with the 12.7 static source scan as the compensating control.
- Re-review requirements: fix SEC-01 and SEC-03 (backend-developer), re-run the security suites, integration suites, infra suite and the two probes, and confirm digest `ee9ee423…` with a fresh testRun.
