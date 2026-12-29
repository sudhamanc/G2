# Code review — add-pm-assignment-and-checklists

- Stage: review-code · Agent: code-reviewer · Date: 2026-12-29
- Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/add-pm-assignment-and-checklists`, branch `change/add-pm-assignment-and-checklists`, HEAD `83552673` (the handoff named `ed46ff8f`; `ed46ff8f..83552673` changes only `.opencode/board/messages/`, `factory/log.md` and `factory/test-report.md` — no product code, contracts, specs or tasks changed)
- Implementation digest reviewed: `ee9ee423208d8b7649bbe1f105a4460d5f738dc06f1fc08e5863a0e68205372a` (recomputed before and after review — matches the director's digest)
- testRun echoed from the assignment: `ae96cbd0-014d-4abc-a89a-a2dee7ff4e67:1`
- Scope: the feature diff `git diff origin/main..HEAD` (non-board files) plus the delivered feature behaviour it depends on in `services/project-management/`, `apps/project-portal/`, `infra/`, `packages/py-common/`, `contracts/`, specs, design (`design.md`), `factory/threat-model.md`, `factory/test-report.md`, `factory/log.md` (entries 1–53) and the review-request threads m-3427, m-3560, m-4455, m-4507. The sibling security review (`factory/review-security.md`, SEC-01/SEC-02/SEC-03) was read and cross-checked.
- Verdict: **CHANGES_REQUESTED** — 1 blocker and 3 major defects, all in `services/project-management` and all reproducible (three were reproduced on the contract WSGI harness; the PATCH rule defect is proven by the handler control flow). The resolved test-stage defects (DEF-PM-01..06, DEF-PM-08, m-4469, m-3425, m-3426b, m-3562, m-4427/m-4489, task 11.3 closure) hold in the code and the suites listed below are green.

## Summary

The change is broad and mostly well engineered: contract-first OpenAPI/AsyncAPI bumps (1.5.0/1.2.0/1.3.0) with regenerated clients, parameterized DSQL with OCC-conditional ownership, same-transaction outbox/audit rows, fail-safe post-commit rule evaluation (publishes after commit, m-4469), in-transaction gates, immutable acceptance archive, deny-by-absence `internalReadOnly`, the AppSync Lambda authorizer with `sub`/coverage checks and TTL 0, the bridge secret handling, the per-user Bearer transport fix, and the 30-stack/config-discipline tests. The review found four authorization/scoping/correctness gaps that the delivered tests do not cover:

1. A `programManager` can bypass TM-3 rule scoping through `PATCH /projectAssignmentRule/{id}`: the handler authorizes the pre-patch row and then writes the merged customer/target without re-authorizing.
2. `GET /projectChecklist` and `GET /projectChecklistItem` have no PM row-filter and disclose another customer's checklist metadata/items (same defect as security review SEC-01).
3. The collection row-filter does not union a PGM's supervised PMs' customers (oversight view/collections empty; security review SEC-03) and returns empty for `internalReadOnly` despite the read-any permit.
4. `GET /overdueTask` silently ignores its contract-declared `customerProjectId` filter and paginates an unbounded query in memory.

Findings CR-1 and CR-4 are new (not in the security review); CR-2 and CR-3 overlap SEC-01 and SEC-03 and should be fixed together. Advisory minors (CR-5..CR-11) do not block on their own.

## Findings

### CR-1 — blocker — PATCH rule authorization uses only the pre-patch row, so a programManager can retarget a rule out of scope
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/assignment.py:457-506` (`patch_project_assignment_rule`); `_authorize_rule` at `:344-366` (called once at `:466` with `existing`); `domain/assignment.py:689-709` (`update_rule` has no check)
- **Problem:** `patch_project_assignment_rule` loads the existing rule, calls `_authorize_rule(existing, ...)` with the existing row's `customer_external_id`/`target_user_id`, then validates the merge-patch and writes the merged `customerExternalId`/`targetUserId`/`priority`/`active` with **no second authorization**. The Cedar write permit (`ProjectAssignmentRuleScope`, `project-management-stack.ts:429-434`) therefore sees the old values only.
  - Repro (real Cedar path): `pgm-1` supervises `pm-1`, who covers `c-1`. `pgm-1` creates rule `c-1 → pm-1` (allowed). `pgm-1` sends `PATCH /projectAssignmentRule/{id}` with `{"customerExternalId": "c-2", "targetUserId": "pm-2"}`: `_authorize_rule(existing)` matches the write permit (c-1 is covered, pm-1 is supervised) and the update commits `c-2 → pm-2` — a customer and a PM outside `pgm-1`'s oversight scope. The next project created for `c-2` is assigned to `pm-2` by the rule. A dual-roled PGM can likewise retarget to itself.
  - Related validation gap in the same handler: the merged `customerExternalId`/`targetUserId` are not checked for non-empty values (contract `ProjectAssignmentRulePatch` declares `minLength: 1`; create rejects empty via `.strip()`, patch does not).
- **Why it matters:** violates the spec requirement "Rules are maintained by `admin`, or by `programManager` within its oversight scope; out-of-scope changes MUST be refused with 403" and its scenario "Program manager rule maintenance outside the oversight scope is refused" (which names create/update/delete), and the contract for `patchProjectAssignmentRule` ("a program manager may update only rules within its supervised-coverage customers toward its supervised PMs (out-of-scope → TMF 403 before any write)"). It is a privilege escalation across customers: rule maintenance can steer every future project's owner. The real-Cedar router test (`tests/security/test_pm_assignment_policy.py::test_router__template_maintenance_and_rule_scope_with_real_cedar`, lines 1464-1515) only exercises `POST`; no PATCH/DELETE out-of-scope case exists.
- **Suggested fix:** compute the merged values first, then authorize with the **resulting** rule's `customerExternalId` and `targetUserId` (and, if desired, keep the existing-row check as well) before calling `update_rule`; reject empty merged strings with 400 `InvalidInput`; add a real-Cedar router test that PATCH retargets an in-scope rule to an out-of-scope customer and to an unsupervised target → 403, row unchanged, no `rule.update` audit row, and a positive in-scope PATCH → 200.

### CR-2 — major — checklist collections are not customer-scoped (cross-customer read)
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/checklists.py:414-440` (`list_project_checklist`), `:453-479` (`list_project_checklist_item`); `domain/checklists.py:587-619` (`list_checklists`), `:634-666` (`list_checklist_items`). Contract: `contracts/openapi/project-management.yaml:4954-4963` and `:5054-5062` ("PM customer-scoping applies via each checklist's / item's checklist project"). README claims the same at `services/project-management/README.md:239,241`.
- **Problem:** both handlers make only the collection-level Cedar decision (`readProjectData` on `ProjectCollection` — permitted for any `customerProjectManager` with no customer condition) and then list every row with no row-filter and no check that a supplied `customerProjectId` / `projectChecklistId` belongs to a customer the caller covers. This is the same defect as security review SEC-01.
- **Evidence (contract WSGI harness, `PM_CALLER` assigned to `c-1` only, checklists and items seeded for `c-1` and `c-2` projects):**
  - `GET /projectChecklist` → 200 with both `cl-a` (c-1) and `cl-b` (c-2)
  - `GET /projectChecklist?customerProjectId=<c-2 project>` → 200 `cl-b`
  - `GET /projectChecklistItem` → 200 with `["A label", "Globex secret label"]` (c-2 item label, mandatory flag, state, `completedByUserId`/`completedAt`)
  - `GET /projectChecklistItem?projectChecklistId=cl-b` → 200 `["Globex secret label"]`
  - Contrast: `GET /projectAcceptance` is correctly scoped by `_acceptance_project_scope` (`checklists.py:275-294`).
- **Why it matters:** breaks the MODIFIED requirement "Project data is scoped to assigned customers … the unassigned queue read is its sole exception", the scenario "Unassigned queue entry does not grant project access … its … checklists", and the contract text; discloses another customer's project id, checklist kind/template, free-text item labels and completing actor. The log entry 23 note "other checklist collections unchanged as out of task 4.9 scope" does not change the severity.
- **Suggested fix:** use the delivered sub-resource row-filter pattern (`reads._subresource_project_ids` / `_assigned_project_ids`): for a non-admin user reject an unknown or unassigned-customer `customerProjectId` filter with 403, narrow the checklist query to the caller's scoped project ids, and resolve the item collection through its checklist's `customer_project_id` (also reject/limit a `projectChecklistId` outside the scope with 403/empty); admin/M2M unchanged; internalReadOnly read-all (see CR-3) and PGM supervised union. Add contract and real-Cedar tests for PM scoping (filtered, unfiltered, foreign `projectChecklistId` → 403) and a PGM case.

### CR-3 — major — collection row-filter lacks the PGM supervised union and empties `internalReadOnly` collections
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/reads.py:296-331` (`row_filter_applies`, `assigned_customers`, `_collection_row_filter`), consumed by `list_customer_projects` (`:1109`), `_subresource_project_ids` (`:386`), `_acceptance_project_scope` (`checklists.py:275-294`); portal consumer `apps/project-portal/src/hooks/queries.ts:140` (`useOversightProjects`), `apps/project-portal/src/routes/OversightView.tsx`. Overlaps security review SEC-03; the `internalReadOnly` facet is additional.
- **Problem:**
  - PGM: this change adds `programManager` to the `ProjectCollection` read permit and builds the portal oversight view on `GET /customerProject`, but `_collection_row_filter()` returns only the caller's own `identity_customer_assignment` rows. A PGM has no own rows in the seed (`scripts/seed_pm_assignment_and_checklists.py:200-212` seeds only PM assignments and `pgm-1 → pm-1/pm-2` supervision), so the row filter becomes `customer_external_id = ANY('{}')`. Cedar allows the item read (policy unions the supervised customers), but collection reads are empty.
  - `internalReadOnly`: `row_filter_applies()` is true for any non-admin user, so the read-only role is row-filtered to `assigned_customers(ro_sub) = []` even though its read-any permit (`ProjectManagementInternalReadOnlyRead`) covers `ProjectCollection` and the design states the role reads "across the project collection and record for ANY customer".
- **Evidence (contract WSGI harness):**
  - PGM supervising `pm-contract-sub` (covers c-1): `GET /customerProject` → 200 `[]` while `GET /customerProject/{PROJ_A_ID}` → 200 (the oversight view is empty and the scenario "Oversight view lists supervised projects" is not met by the real API).
  - `internalReadOnly`: `GET /customerProject` → 200 `[]` while `GET /customerProject/{PROJ_B_ID}` → 200.
  - The security tests cover only the per-item PGM read (`test_router__pgm_oversight_in_scope_vs_out_of_scope_and_revocation`) and the read-only item read + overdue list (`test_router__internal_read_only_reads_all_and_every_mutation_is_403`); the portal oversight/overdue tests are mocked client tests.
- **Why it matters:** the PGM oversight view/transfer flow and PGM collection reads of sites/tasks/checklists/acceptance (over-restrictive, no disclosure) do not work, and the read-only collection visibility promised by the role requirement/design is absent. Also blocks CR-2's fix: the same row-filter helper must supply the PGM union and the read-only pass-through.
- **Suggested fix:** in the collection row-filter, mirror `galaxy_common.policy.authorize`'s decision-time context: for `programManager` callers union the customers of `supervised_pm_ids(caller.subject)` with the caller's own assignments (`galaxy_common.directory` already has the helpers); return `None` (no row filter) for a caller holding `internalReadOnly`; keep admin/M2M unfiltered and PM unchanged. Reuse the same helper in `_acceptance_project_scope` and in the CR-2 checklist scoping. Add API-level (contract + real-Cedar) tests for PGM collection visibility (in-scope visible, out-of-scope hidden/403, revocation on the next decision) and `internalReadOnly` collection read-all.

### CR-4 — major — `GET /overdueTask` ignores the contract `customerProjectId` filter and paginates an unbounded scan in memory
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/workspace.py:255-281` (line 262: `parse_filter(request, "customerProjectId")` result is discarded); `domain/workspace.py:469-522` (`list_overdue_tasks` has no customer filter; `_SELECT_OVERDUE_ALL` at `:90-94` selects every overdue task, `page = tasks[offset:offset+limit]` at `:504`; `total = len(tasks)` at `:503`). Contract: `contracts/openapi/project-management.yaml:5450-5471` declares `$ref: CustomerProjectIdFilter` ("Filter by the owning customer project's id").
- **Problem:** the handler validates the `customerProjectId` parameter (empty → 400) but never passes it to the domain, so a filtered request returns every overdue task in the caller's scope. The domain also loads all overdue rows and paginates in memory rather than `LIMIT/OFFSET` + a count query.
- **Evidence (contract WSGI harness, admin caller, both seeded tasks made overdue):** `GET /overdueTask?customerProjectId=<PROJ_B_ID>` → 200 with both PROJ_A and PROJ_B tasks.
- **Why it matters:** contract-first violation (AGENTS.md §8.1; a declared filter silently ignored) and an unbounded scan on a growing table (review check "no unbounded scans"), even though the M13 index (`status, due_date`) can serve a bounded query.
- **Suggested fix:** thread `customer_project_id` into `list_overdue_tasks` as an additional predicate composed with the role scope (refuse/403 or empty for a PM/PGM filtering a project outside the scope, following the collection row-filter convention), push `LIMIT/OFFSET` and the total count into SQL (`SELECT count(*)` + paged select), and add contract tests for filtered/unfiltered overdue reads and paging headers.

### CR-5 — minor (advisory) — checklist template resource omits `priority` and template item `itemKey`
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/checklists.py:158-175` (`_template_resource`)
- **Problem:** `ProjectChecklistTemplate.priority` is a declared contract attribute and part of `ProjectChecklistTemplateFields` (`contracts/openapi/project-management.yaml` 9300-9366, 6789-6806), but the resource never emits it (list ordering is by priority, `fields=priority` returns nothing, and the 201 from create does not echo the priority the caller set). Template items omit `itemKey` (contract `ProjectChecklistTemplateItem.itemKey`), so a management UI cannot see which item carries the reserved `customerAcceptance` key.
- **Suggested fix:** add `"priority": row["priority"]` to the template resource and include `itemKey` (and the stored `defaultOwnerUserId` only if the deprecated field is intentionally exposed) in the template item mapping.

### CR-6 — minor (advisory) — contract `minLength`/`minItems` validation gaps on template and completion bodies
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/checklists.py:100` (`items: list[...] = []`, no `minItems: 1`), `:344-347` / `:80-89` (empty `label`, empty `itemKey` accepted), `:371-394` (patch `name: ""` accepted), `:113-120` / `:501-512` (empty `evidenceReference` accepted and stored)
- **Problem:** the contract declares `ProjectChecklistTemplateCreate.items` `minItems: 1`, item `label`/`itemKey` `minLength: 1`, `ProjectChecklistTemplatePatch.name` `minLength: 1`, and `ProjectChecklistItemCompleteCommand.evidenceReference` `minLength: 1`; the handlers accept the empty forms (a handoff template with zero items is created 201; a template can be patched to an empty name; an empty evidence string is stored on the acceptance row).
- **Suggested fix:** reject empty strings and an empty items list with 400 `InvalidInput` (mirroring the create handler's `.strip()` checks), and add handler tests for each.

### CR-7 — minor (advisory) — `getProjectChecklistItem` omits authorization when the parent checklist is missing
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/checklists.py:482-493`
- **Problem:** `_authorize_read(...)` is called only `if checklist is not None`; if the parent checklist row were absent (dangling data — no delete path exists today), the item is returned to any caller holding the collection read. Same defect as security review SEC-02.
- **Suggested fix:** raise 404 (or refuse) when the parent checklist is not found before returning the item.

### CR-8 — minor (advisory) — follow-ups `overdue` flag uses whole days while `/overdueTask` uses `due_date < now`
- **Owner:** `backend-developer`
- **Location:** `services/project-management/src/project_management/workspace.py:565` (`"overdue": _days_past_due(row[7], now) > 0`), `domain/workspace.py:462-466` (`_days_past_due` returns `max(0, delta.days)`), versus `domain/workspace.py:90-94` (`due_date < %s`)
- **Problem:** a task due less than 24 hours ago is listed by `GET /overdueTask` (with `daysPastDue: 0`) but has `overdue: false` in `GET /myFollowUps`; the spec says follow-ups carry "the same derivation as overdueTask".
- **Suggested fix:** set `overdue` from `due_date < now` (or delegate to one shared predicate) so both reads agree.

### CR-9 — minor (advisory) — test traceability masks the four gaps (missing API-level tests)
- **Owner:** `test-engineer`
- **Location:** `openspec/changes/add-pm-assignment-and-checklists/factory/test-report.md` (project-portal scenario rows 18 "Oversight view lists supervised projects", 5/6 checklist scoping; project-management overdue scenarios); `tests/contract/test_project_management_contract.py`, `tests/security/test_pm_assignment_policy.py`
- **Problem:** scenario 18 maps to a mocked client unit test (`prt:oversightOverdue.test.tsx`) plus the item-level router test, with no API collection test; no test calls `listProjectChecklist`/`listProjectChecklistItem` beyond query-parameter validation; the overdue tests never assert the `customerProjectId` filter; the rule-scope test covers only `POST`; the follow-up overdue flag test uses dates whose day difference hides the CR-8 predicate mismatch.
- **Suggested fix:** add the API-level contract/real-Cedar tests listed in CR-1..CR-4 and CR-8 and extend the traceability rows to cite them.

### CR-10 — nit (advisory) — misleading constant name `PROGRAM_MANAGER_ROLE = "customerProjectManager"`
- **Owner:** `backend-developer`
- **Location:** `packages/py-common/src/galaxy_common/directory.py:31,42,82,91`
- **Problem:** the constant is named for the program manager but holds the project-manager role name; the docstring repeats the misnomer. A future caller reading the name can easily use it for the wrong role.
- **Suggested fix:** rename to `PROJECT_MANAGER_ROLE` (and its references); behaviour unchanged.

### CR-11 — nit (advisory) — migration comments claim "Append-only by grant" although task 11.3 was closed as not applicable
- **Owner:** `backend-developer` / `tech-writer` (documentation)
- **Location:** `services/project-management/migrations/0032_project_assignment_history.sql:3`, `services/project-management/migrations/0034_project_task_action.sql:3`
- **Problem:** the SQL comments say "Append-only by grant (no DELETE)" while the 2026-12-29 owner decision (m-4484/m-3540) keeps the shared `admin` DSQL login and delivers no table-level grant; the control is code-level plus the static source scan. The service README already states this correctly (`:1345,1788`). Applied migration files are pinned byte-identical by the parity test, so avoid editing the SQL; add a short note in the README/design or leave a clarifying comment only if the bundle can be regenerated and re-pinned.
- **Suggested fix:** do not claim a grant anywhere; add a README note next to the append-only table descriptions if the migration comments cannot be changed safely.

## What was done well

- Ownership commands are one small conditional-update transaction with the WHERE clause as the invariant, history + outbox in the same transaction, and OCC race resolution (history/race tests pass).
- Rule evaluation is genuinely fail-safe and post-commit with distinct metric reasons; the m-4469 publish-after-commit fix is in place and the rule-path tests pass.
- Gates count inside the transaction (the PostgreSQL interleave test exercises the concurrent completion window); acceptance is a single-INSERT immutable archive with no UPDATE/DELETE SQL and always-409 PATCH/DELETE.
- AppSync subscription auth is a real Lambda authorizer (Cognito access token only, `sub == path` on `/users`, assigned-customer coverage with PGM union on `/projects`, admin pass, TTL 0, fail closed); the publish API key stays in Secrets Manager and only the bridge reads it; the portal sends only the in-memory user JWT as `Bearer`.
- Cedar changes are additive, with the `has`-guards on the rule read permit, deny-by-absence enforced by the DENY-BY-ABSENCE infra test (verified: it iterates every `permit(` statement and requires `internalReadOnly` to appear only on the read-any permit), and the schema declares the new actions/types and `User.sub`; `py-common` sends `sub` in the inline User entity (m-3425 verified by `test_policy.py` and the real-Cedar owning-PM test).
- Contracts are lint-clean, generated clients are byte-consistent with codegen (codegen-output tests 8/8), the conftest conformance pins are lifted (337 passed, 0 xfailed/xpassed), and the docs/runbook/seed/smoke artifacts are complete (self-checks exit 0).
- The config-discipline test pins the handler/env/queue/secret surface and the 30 stacks.

## Verification performed (this review)

| Check | Command | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `ee9ee423208d8b7649bbe1f105a4460d5f738dc06f1fc08e5863a0e68205372a` (matches assignment) |
| project-management tests | `cd services/project-management && uv run pytest tests -q` | 1173 passed |
| identity-access tests | `cd services/identity-access && uv run pytest tests -q` | 138 passed |
| py-common tests | `cd packages/py-common && uv run pytest tests -q` | 616 passed |
| New security suites (real Cedar) | `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_pm_assignment_appsync_auth.py tests/security/test_pm_assignment_gates.py -q` | 48 passed |
| New integration suites | `uv run pytest tests/integration/test_pm_assignment_{local,target_coverage,bridge_routing}.py -q` | 26 passed |
| Contract suites | `uv run --with schemathesis pytest tests/contract/test_project_management_contract.py tests/contract/test_identity_access_contract.py -q` | 337 passed, 0 xfailed/xpassed |
| Portal tests | `npm run test -w apps/project-portal` | 198 passed (17 files) |
| ui-kit tests | `npm run test -w @galaxy/ui-kit` | 122 passed (13 files) |
| api-clients codegen tests | `npm run test -w packages/api-clients` | 8 passed |
| Infra tests (incl. cdk-nag synth, 30 stacks, pm-assignment-config) | `npm run test -w @galaxy/infra` | 36 suites / 770 passed |
| Authorizer Lambda tests | `PYTHONPATH=…/py-common/src:src uv run pytest infra/lambda/portal-events-authorizer/tests -q` | 30 passed |
| Bridge Lambda tests | `PYTHONPATH=src uv run pytest infra/lambda/portal-events-bridge/tests -q` | 21 passed |
| Ruff on changed Python sources | `uv run ruff check src/project_management/…` (PM) and `src/galaxy_common/{policy,directory}.py` | clean |
| OpenSpec strict validation | `npx openspec validate add-pm-assignment-and-checklists --strict` | valid (exit 0) |
| CR-1 code trace | `assignment.py:457-506` + `_authorize_rule` + `ProjectAssignmentRuleScope` permit | **FAIL** — merged values never re-authorized (no test exercises PATCH scope) |
| CR-2 probe | Contract WSGI harness, `PM_CALLER` (c-1 only), checklists/items seeded on c-1 and c-2 projects; `GET /projectChecklist`, `/projectChecklistItem` filtered and unfiltered | **FAIL** — returns c-2 rows/labels |
| CR-3 probe | Contract WSGI harness, `PGM_CALLER` supervising `pm-contract-sub`; `GET /customerProject`; `internalReadOnly` `GET /customerProject` | **FAIL** — PGM and internalReadOnly collections return `[]` while item reads return 200 |
| CR-4 probe | Contract WSGI harness, overdue tasks seeded for both projects, `GET /overdueTask?customerProjectId=<PROJ_B_ID>` | **FAIL** — returns both projects' tasks |
| CR-8 probe | Contract WSGI harness, task due 2 h ago owned by the PM; `GET /myFollowUps` + `/overdueTask` | **FAIL** — follow-up flag `false` for a task within 24 h past due |

## Accepted residuals (not re-raised)

- DEF-PM-07 pre-existing `pillow 13.0.0` CVE-2026-137940 advisory; MAIN-SEC-01 two pre-existing merged-main archetype timeout assertions (m-4503).
- Task 11.3 closed as not applicable (no deployed table-level DSQL grant; append-only by code + static source scan) — only the stale SQL comment is noted as CR-11.
- m-3409 standalone bypass state event acked without publish (fallback-poll liveness); O-1 queue viewers' third-party liveness via the ≤30 s fallback poll; unscoped PGM rule reads and unscoped PGM template maintenance.
- Real-environment Playwright e2e is gated on the deploy/operator step (8 skipped, no dev env) — not run in tests.
- `tests/security` combined-process pre-existing cross-harness failures (m-0200) are out of scope; the three new security files pass in the combined directory run per the test report and in isolation here.
