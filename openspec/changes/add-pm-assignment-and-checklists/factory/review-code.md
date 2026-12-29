# Code review — add-pm-assignment-and-checklists (cycle 3, DEP-01 fix re-review)

- Stage: review-code · Agent: code-reviewer · Date: 2026-12-29
- Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/add-pm-assignment-and-checklists`, branch `change/add-pm-assignment-and-checklists`, HEAD `36846ae5` (`bc5e9ba2` DEP-01 infra fix + cycle-6 test-report commit; tree clean except board records and the sibling's `review-security.md`)
- Implementation digest reviewed: `35da17e37b21fd69382b88d6f354d3e606b21644fb391e00cebdb821feb772de` (recomputed before and after review — matches the director's digest)
- testRun echoed from the assignment: `b99fa042-1c06-4334-acfb-9da187cdb41c:1`
- Scope: cycle-3 re-review after the dev-release blocker DEP-01 — the diff since the cycle-2 PASS (`git diff eac1f710..HEAD`): the product delta is only `infra/lib/identity-access-stack.ts` (+2) and `infra/test/identity-access-stack.test.ts` (+4); the rest is board messages, factory records and the change-scoped agent-permission sync (`c08dbfc0`). Cross-checked against the cycle-2 report, `factory/test-report.md` (cycle 6), `factory/log.md` entries 63-70, `contracts/openapi/identity-access.yaml`, `services/identity-access/src/identity_access/router.py` and threads m-4574/m-4583.
- Verdict: **PASS** — no blocker or major defect remains. DEP-01 is correctly fixed and pinned by an exact-set route test; the cycle-2 PASS evidence and its advisory findings stand unchanged.

## Summary

**DEP-01 (blocker, m-4574 → verified fixed):** the deployed IdentityAccess HTTP API omitted the `/programAssignment` routes (API Gateway 404 before the Lambda; seed failed). The fix adds two route entries to the stack's route list (`infra/lib/identity-access-stack.ts:200-201`):

- `GET` + `POST` `${base}/programAssignment`
- `GET` + `DELETE` `${base}/programAssignment/{id}`

wired in contract order after `customerAssignment` and before `auditEntry`. Verified against the contract and the synthesized shape:

- Contract `contracts/openapi/identity-access.yaml`: 17 paths = **25 path+method pairs**; the four `/programAssignment` operations (`listProgramAssignment`, `createProgramAssignment`, `getProgramAssignment`, `deleteProgramAssignment`) are present.
- Stack source route list: **25 unique route keys** (17 route entries, methods expanded); an independent parity script matched all **25** contract pairs — **missing 0, extra 0**.
- `infra/test/identity-access-stack.test.ts` route test synthesizes the stack, collects every `AWS::ApiGatewayV2::Route` RouteKey, asserts each of the 25 expected keys is present and asserts `routeKeys.size === expected.length` — it is an exact-set pin: a route omitted from the stack OR an extra route added fails the test. The test's expected list now includes the four programAssignment keys.
- The handler and router dispatch already existed (`services/identity-access/src/identity_access/program_assignments.py`; 4 operations in `contracts/openapi/identity-access.yaml`), and the contract tests for those operations pass (identity-access contract file 31 passed).

**Nothing else moved since the cycle-2 PASS (digest bba5963a):** `git diff --name-status eac1f710..HEAD` shows the only product files changed are the two infra files above; no service, contract, handler, generated client, UI, test-code or docs change. The remaining entries are board messages, factory records, and the change-scoped permission sync (`c08dbfc0`: review-code/deploy-report write allows), which does not alter product behavior. All cycle-2 findings (CR-1..CR-4, CR-7, CR-8, CR-9, TS-CLIENT-01, SEC-01..03) remain verified fixed; the cycle-2 advisory findings remain the only open items (CR-12 m-4564, CR-5 m-4519, CR-6 m-4520, CR-10 m-4524, CR-11 m-4525) and are unchanged.

Remaining risk is the operational gate the review cannot run: the dev re-release, second seed and 10-leg smoke run (13.4 operator gate) still pending after this infra fix.

## Findings (all advisory — unchanged; do not block PASS)

No new defect was found in the DEP-01 fix. The open items remain the cycle-2 advisories:

### CR-12 — minor (advisory, m-4564)
- **Owner:** `backend-developer` · Malformed UUID query filter (`customerProjectId`/`projectChecklistId`) is bound to a `uuid` column without validation; on PostgreSQL/DSQL psycopg raises `InvalidTextRepresentation` (22P02), `map_exception` returns `None` → TMF 500 instead of a 4xx (fail-closed, no disclosure). `reads.py:389-418`, `checklists.py:432-460`, `domain/workspace.py:471-516`.

### CR-5 — minor (advisory, m-4519)
- **Owner:** `backend-developer` · `checklists.py:157-174` `_template_resource` omits the declared `ProjectChecklistTemplate.priority` and template-item `itemKey`.

### CR-6 — minor (advisory, m-4520)
- **Owner:** `backend-developer` · `checklists.py` accepts an empty template `items` list (`:98`), empty item `label`/`itemKey`, empty PATCH `name` and empty `evidenceReference` (contract `minItems: 1`/`minLength: 1`).

### CR-10 — nit (advisory, m-4524)
- **Owner:** `backend-developer` · `packages/py-common/src/galaxy_common/directory.py:46` `PROGRAM_MANAGER_ROLE = "customerProjectManager"` beside `_PROGRAM_MANAGER_ROLE = "programManager"` (`:52`); rename `PROJECT_MANAGER_ROLE`.

### CR-11 — nit (advisory, m-4525)
- **Owner:** `backend-developer` / `tech-writer` · migration comments `0032_project_assignment_history.sql:3` and `0034_project_task_action.sql:3` still say "Append-only by grant" while task 11.3 is not applicable; add a README/design note rather than editing parity-pinned SQL.

## What was done well

- DEP-01 fix is minimal and exactly scoped: two route entries in the stack and four expected keys plus the existing exact-size assertion in the stack test; contract order preserved; no handler or contract change needed because the dispatch already existed.
- The stack test is a genuine regression pin: it synthesizes the template and compares the full `AWS::ApiGatewayV2::Route` RouteKey set against 25 expected keys with `routeKeys.size === expected.length`, so both an omitted route (the DEP-01 failure mode) and an extra/unintended route fail the test.
- Route parity was independently checked against the contract (17 paths → 25 path+method pairs; 25 wired; missing 0; extra 0), closing the plan gap DEP-02 for this route group at the test level.
- TDD red → green on the route set; infra lint/typecheck clean; board and report records updated for the new digest.

## Verification performed (this review)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `35da17e37b21fd69382b88d6f354d3e606b21644fb391e00cebdb821feb772de` (matches assignment) |
| Evidence digest after review | same command after report/board writes | `35da17e37b21fd69382b88d6f354d3e606b21644fb391e00cebdb821feb772de` (unchanged) |
| Diff scope since cycle-2 PASS | `git diff --name-status eac1f710..HEAD` and `git log --oneline eac1f710..HEAD -- infra services packages contracts tests apps scripts docs` | only `infra/lib/identity-access-stack.ts` and `infra/test/identity-access-stack.test.ts` are product changes (1 commit `bc5e9ba2`, +6 lines); no service/contract/handler/UI/generated-client/test-code/docs change; rest is board, factory records, change-scoped permission sync |
| Contract vs stack route parity | Python (pyyaml) parse of `contracts/openapi/identity-access.yaml` paths+methods vs regex parse of the routes array in `infra/lib/identity-access-stack.ts` | contract 17 paths = 25 path+method pairs; source routes 25 unique keys; matched 25, missing 0, extra 0; 4 `/programAssignment` keys present (`GET/POST /programAssignment`, `GET/DELETE /programAssignment/{id}`) |
| Stack test inspection | read `infra/test/identity-access-stack.test.ts:131-166` | synthesizes template, asserts each of 25 expected RouteKeys and `routeKeys.size === expected.length` (exact-set pin) |
| Infra jest suite | `npm run test -w @galaxy/infra` | 36 suites / 770 passed |
| Infra lint | `npm run lint -w @galaxy/infra` | exit 0 |
| Infra typecheck | `npm run typecheck -w @galaxy/infra` | exit 0 |
| Identity-access contract suite | `uv run --with schemathesis pytest tests/contract/test_identity_access_contract.py -q` | 31 passed (0 failed) |
| OpenSpec strict validation | `npx openspec validate add-pm-assignment-and-checklists --strict` | valid (exit 0) |
| Cycle-6 receipt cross-check (carried forward, not re-run here) | `factory/test-report.md` cycle 6 (testRun b99fa042:1), `factory/log.md` entries 63-70 | contract pair 345/0 xfailed-xpassed, security 53, integration 26, portal 198, ui-kit 122, api-clients 8, PM 1188, py-common 620, identity 138, synth 30 stacks nag-clean; DEP-01 row RESOLVED/verified |
| Board threads | `board show m-4574`, `board show m-4583`, `board threads --open --to code-reviewer` | m-4574 fixed (verification reply posted); m-4583 acked and answered; no open thread addressed to code-reviewer |

Test-output notes: the infra jest run emits bundling progress lines only; no failures or warnings from the two changed files. The identity-access contract run's warnings are the pre-existing Powertools idempotency `register_lambda_context` user warnings. Cycle-6 report notes the same pre-existing suite noise and the known out-of-scope combined-process `tests/security` failures (m-0200 cross-harness, MAIN-SEC-01/m-4503).

## Accepted residuals (unchanged)

- DEF-PM-07 pre-existing `pillow 13.0.0` CVE-2026-137940 pip-audit advisory; MAIN-SEC-01 two pre-existing merged-main archetype timeout assertions (m-4503, out of scope).
- Task 11.3 closed as not applicable (no table-level DSQL grant; shared cluster admin posture ICA-12; append-only/immutability by absent UPDATE/DELETE SQL + static source scan).
- Unscoped PGM rule reads and template maintenance; m-3409/O-1 standalone bypass acked without publish with the ≤30 s fallback poll; m-4418 Studio transport pre-existing/out of scope.
- Live dev-environment Playwright e2e remains gated on the 13.4 operator gate (no deployed dev env); the dev re-release, seed and smoke after DEP-01 remain the operator gate step.
- Cycle-2 advisories CR-5, CR-6, CR-10, CR-11 and CR-12 remain open advisory items (not re-raised as blockers).
