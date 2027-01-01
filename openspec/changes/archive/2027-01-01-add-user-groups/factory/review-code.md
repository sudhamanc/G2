# Code review: add-user-groups

- **Verdict:** **PASS** (smoke-script fix SMOKE-FIX-1 and docs SMOKE-DOCS verified; F-1 remains fixed; F-2…F-7 advisory/non-blocking; one new minor advisory F-8 on the test-report wording about the live smoke rerun)
- **Stage:** review-code (re-review after SMOKE-FIX-1 / SMOKE-DOCS) · **Run:** `291a0eb0-2d86-482f-9b14-10b0ad95a73f` · **Attempt:** 1
- **Branch / checkout:** `change/add-user-groups` (base `bf9dee55`), reviewed against the working-tree diff
- **Implementation digest:** `52b0a6df723ce30fc4f036ce6eb325912eb7028dfe085630475c2d11bb0c622a` (same before and after this review; matches the assignment and the updated `factory/test-report.md`)
- **Test run:** `9d9619ec-1242-4686-85ff-16341ea2eba0:1`
- **Prior reviews:** cycle 1 digest `b3a9906b…` (CHANGES_REQUESTED, F-1); cycle 2 digest `2401dbe1…` / test run `496b7a7f…` (PASS after F-1 fix, F-2…F-7 advisory).
- **Changes since the prior PASS:** `scripts/smoke_user_groups.py` (SMOKE-FIX-1, run `7f68b537`), `docs/runbooks/user-groups.md` and `docs/demo/add-user-groups.md` (SMOKE-DOCS, run `0ce8beb5`), `factory/deploy-report.md` (deploy stage facts), `factory/test-report.md` (retest receipt). Verified by file modification times (> 2027-01-01 00:00): no product code, test file, contract, UI, infra or spec/design file changed since the prior PASS (only the two docs, the smoke script, `infra/cdk-outputs.dev.json`, and the factory records changed).

## Summary

The change still meets the specs, design, contracts and standards. Since the prior PASS only the deploy-stage smoke script, its two docs and the factory records changed. The smoke script fix is correct and independently verified: `pm-3` (the seeded user with no direct assignments) carries every coverage assertion; a `pm-3` precondition fails clearly before any group is created; a temporary `pm-3`-administered group proves admin designation grants no coverage and is deleted with the authority returning to `{false,false}`; the admin adds `pm-2` for 201 with no coverage assertions on `pm-2`; deletion revokes `pm-3` coverage; both temporary groups are always deleted in `finally`, including after failed legs; `--claim-project` is opt-in and off by default; the refusal/body/count/correlation assertions are as strict as before; the AST static guards (no deploy/destroy/shell/order submission) are intact; and the script never deletes the seeded `pm-1`/`pm-2` assignments (no `customerAssignment` call exists in it). `uv run python scripts/smoke_user_groups.py --self-check` exits 0 with **56 PASS / 0 FAIL** (verified here), including the dev-shape fake (`pm-1` and `pm-2` already cover `customer-a` and `customer-b`, `pm-3` none), the negative controls and the cleanup-after-failure control. The runbook and demo match the script and the seeded data (`scripts/seed_pm_assignment_and_checklists.py` confirms `pm-1` → `customer-a`, `pm-2` → `customer-a`/`customer-b`, `pgm-1` supervises both), contain no "pm-2 has no assignment" claim, and correctly say the live smoke rerun is **pending** (they do not claim the live smoke or deploy verification passed). F-1 (party-account fail-open) remains fixed, the F-1 regression test passes, and the prior suites are green. One new advisory (F-8) notes that the test-report wording calls the deploy report a "smoke rerun" when it records the single release and the first smoke run that failed on stale data with the rerun still pending.

## What changed and how it was verified

### SMOKE-FIX-1 — `scripts/smoke_user_groups.py`

- **`pm-3` for every coverage assertion:** step 3 precondition (collection 200 empty, `customer-b` record 403 TMF Error, exact correlation echo, no data/count headers) with a clear stop message ("pm-3 precondition failed: … inspect identity_customer_assignment (this smoke never deletes assignments)") and `_SmokeStopped` before any group is created; steps 4, 5, 9 and 13 use `pm-3` for every coverage decision (pre-membership empty/403, admin-designation empty/403, covered read + only `customer-b` in collection + `customer-a` record/filter 403, post-delete 403 + empty collection).
- **Admin designation gives no coverage:** step 5 creates the temporary "Smoke PM-3 admin group" (admin `pm-3`, no members, covered `customer-b`), asserts `pm-3` probe `groupAdmin: true` and its list names only that group, asserts the `customer-b` record is 403 and the collection 200 empty, deletes the group (204) and asserts `{false,false}` + 403 list afterwards.
- **`pm-2` membership without coverage assertions:** step 7 adds `pm-2` and asserts only 201 + `Location` + `UserGroupMember` body (admin still `pm-1`, members `[pm-2, pm-3]` checked by the admin read-back in step 10).
- **Cleanup in `finally`:** `created_group_ids` collects each created group id; the `finally` calls `_cleanup_groups(admin)` for every id (204 or a well-formed 404 accepted, anything else reported as a failure) and records a cleanup check; a failed leg still reaches the `finally`. Verified by the self-check `_DeleteFailsOnceFake` control (delete legs fail, cleanup deletes both groups, exit 1).
- **`--claim-project` opt-in:** argparse `store_true` (default off), `run_live` passes `claim_project=args.claim_project`; when off the leg reports a skipped `PASS` and no project is claimed (self-check asserts `owner=None`); when on it discovers a read-only unassigned active `customer-a` project, claims it with an `Idempotency-Key`, asserts the owner and cleans up (self-check asserts `owner=sub-galaxy-pm`).
- **Strictness unchanged:** refusal verdicts require the exact status, exact TMF `reason`/`code`, TMF Error key allowlist, exact `X-Correlation-Id` echo, no `X-Total-Count`/`X-Result-Count` on refusals and forbidden values absent; collection/record verdicts require the exact allowed customer set and count headers equal to the item count; group read-backs assert exact id/name/admins/covered customers/members; authority asserts booleans-only and the key allowlist; create/member assert 201, `Location`/`href` shape and body; delete asserts 204 with no body.
- **Static guards:** AST scan rejects `subprocess`/`pty`/`shlex`, shell calls and `shell=True`, any call named `*deploy*`/`*destroy*`/`*teardown*`, order-submission calls or CPQ simulator path constants; docstring must carry the flags, dev rules and CPQ restore rule. `--self-check` runs these and they pass; the script contains no `customerAssignment` call and no seeded-assignment deletion.
- **`--self-check`:** `uv run python scripts/smoke_user_groups.py --self-check` exits 0, **56 PASS / 0 FAIL**; includes the dev-shape assertion (`pm-1`/`pm-2` cover both seeded customers, `pm-3` none), the skipped-claim default check, a second consecutive run on a fresh fake, and the negative controls (missing correlation, non-TMF body, extra key/count header, leaked record id, permissive PATCH, no-revoke delete, covered `pm-3` precondition, admin-designation-grants, delete-fails-once cleanup, wrong 503 mapping, env check, authority/list verdicts, idempotency replay, group-admin permit matrix). `ruff check` and `ruff format --check` on the script are clean.

### SMOKE-DOCS — `docs/runbooks/user-groups.md`, `docs/demo/add-user-groups.md`

- Both state the real seeded data: `pm-1` → `customer-a`; `pm-2` → `customer-a` and `customer-b`; `pm-3` no direct assignment (the no-coverage user for every group-coverage assertion); `pgm-1` supervises `pm-1` and `pm-2` — matching `scripts/seed_pm_assignment_and_checklists.py` (`PM_ASSIGNMENTS` and `DEMO_SUPERVISION`) and the deploy report's dev rows.
- Both state the live status correctly: the release ran (exit 0), the first live smoke of the original script exited 1 on six fresh-state legs, and **the fixed script's live rerun is pending** — "do not claim the live smoke passed until the deploy report records it". The deploy report itself says the live smoke ran once (20 PASS / 6 FAIL, "Not retried") and asks the director for the next step; the docs do not contradict it.
- The runbook section 7 lists the 13 live legs matching the script (including the `pm-3` precondition, the temporary admin group, no coverage assertions on `pm-2`, the opt-in claim reporting a skipped `PASS`, the `finally` cleanup accepting a 404) and section 9 records the local evidence (56 PASS / 0 FAIL, exit 0) and the dev checks recorded in the deploy report (`.isEmpty()` accepted, DSQL `LIKE … ESCAPE` and CHECK work). The demo's beats and reset section reflect the same flock: members' post-membership reads are attributed to seeded direct coverage for `pm-1`/`pm-2` plus the group, the group-only proof is `pm-3`, and the reset notes the delete revokes `pm-3` while `pm-2` stays 200 from its seeded assignments.

### Unchanged since the prior PASS

- **F-1 fix intact:** `reads.py` still resolves the collection scope once via `_collection_scope()` and fails closed to the audited 503 `PolicyServiceUnavailable`; the regression test `test_transient_collection_coverage_failure_fails_closed_503_with_audit` passes; party-account suite 188 passed / 93% lines; identity-access 294 passed.
- **Everything else** (specs, design, contracts, migrations, Cedar, handlers, Studio UI, test fakes) is unchanged since the prior PASS, whose checks stand: infra Jest 823, UI 147 + 338, contracts 60 + 64 + 84, integration 29, security 46/29/57 + 165 PM-policy, repo guards 9, openspec strict valid, redocly clean, mypy/ruff clean, coverage 95/93/93.

## Checks performed (this checkout, this re-review)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-user-groups` | `52b0a6df723ce30fc4f036ce6eb325912eb7028dfe085630475c2d11bb0c622a` (matches assignment and test report) |
| Evidence digest after review | same command after writing this report | unchanged, same value |
| Smoke self-check | `uv run python scripts/smoke_user_groups.py --self-check` | PASS (exit 0; 56 PASS / 0 FAIL) |
| Smoke static guards | self-check `static_source_checks()` output + AST inspection of `_command_call_problems` / `_order_submission_problems` | PASS (no deploy/destroy/shell/order submission; doc phrases and flags present) |
| Smoke script review | read docstring, parser, helpers, `run_smoke`, `_cleanup_groups`, `run_live`, `FakeSmokeApi`, `self_check`; `grep` for `customerAssignment`/`DELETE` | PASS (criteria in "SMOKE-FIX-1" above) |
| Smoke lint/format | `uv run --with ruff ruff check scripts/smoke_user_groups.py scripts/seed_pm_assignment_and_checklists.py`; `ruff format --check scripts/smoke_user_groups.py` | PASS (clean / already formatted) |
| Docs review | read `docs/runbooks/user-groups.md` (status, seeded data, smoke section 7, evidence section 9, residual risks) and `docs/demo/add-user-groups.md` (status, seed state, beats, reset) | PASS (no false `pm-2`-no-assignment claim, no claim of live smoke/deploy pass, seeded data matches the seed script) |
| Seed data cross-check | `grep` of `scripts/seed_pm_assignment_and_checklists.py` (assignments, supervision) vs the two docs and the deploy report's dev rows | PASS |
| F-1 markers + regression | `grep` `_collection_scope` in `reads.py`; `uv run pytest services/party-account/tests/test_reads.py::test_transient_collection_coverage_failure_fails_closed_503_with_audit -q` | PASS (1 passed) |
| Python suites | `uv run pytest services/party-account/tests -q` (188 passed); `uv run pytest services/identity-access/tests -q` (294 passed) | PASS |
| OpenSpec | `npx openspec validate add-user-groups --strict` | PASS (`Change 'add-user-groups' is valid`) |
| Change set scope | `find … -newermt "2027-01-01 00:00:00"` (excluding caches and board) | Only `scripts/smoke_user_groups.py`, `docs/runbooks/user-groups.md`, `docs/demo/add-user-groups.md`, `infra/cdk-outputs.dev.json`, and the factory records (`deploy-report.md`, `log.md`, `test-report.md`) changed; no product code, tests, contracts, UI, infra or spec/design changed since the prior PASS |
| `tests/security/secret_scan_gate.py` | not run | SKIP — human decision: not rerun; offline scan recorded FAILED WITH ACCEPTED FINDINGS in `factory/deploy-report.md` (no real secret, nothing from this change) |
| Live smoke | not run | SKIP — deploy-stage operator gate (per assignment; deploy report records the single failed first run and the rerun is pending) |

## Findings

### F-1 — major — RESOLVED and VERIFIED (cycle 1 → 2; board thread m-5173 closed)

- **Owner:** backend-developer. `services/party-account/src/party_account/reads.py` resolves the collection scope once and fails closed (audited 503 `PolicyServiceUnavailable`), never `row_filter=None` for a row-filtered caller. Still present and passing (see "F-1 markers + regression"). No action.

### F-2 — minor (advisory, non-blocking) — `demo.py` double-swallow leaves a third uncaught read

- **Owner:** backend-developer · **File:** `services/identity-access/src/identity_access/demo.py:189-231`
- Carried from the prior review (not touched by SMOKE-FIX-1). A transient failure after Cedar ALLOW can end as an unaudited contained 500 or generic 503 instead of the audited 503 `PolicyServiceUnavailable`; fail-closed (no data returned).

### F-3 — minor (advisory, non-blocking) — Studio dialog primary Save bypasses the preserved 503 attempt

- **Owner:** frontend-developer · **Files:** `apps/studio/src/features/users-and-groups/GroupMembersDialog.tsx:200-215, 316-324` (same shape in `GroupEditorDialog.tsx` / `UserEditorDialog.tsx`)
- Carried. After a 503 the primary Save button can rebuild the attempt with fresh keys instead of replaying the preserved pending keys.

### F-4 — minor (advisory, non-blocking) — No real-Cedar (cedarpy) coverage for the five identity-stack group permits

- **Owner:** test-engineer · **Files:** `infra/lib/identity-stack.ts:502-519`, `tests/security/test_user_groups.py`
- Carried. (The deploy report now records real Verified Permissions checks — `.isEmpty()` accepted, 33/33 cases — so the deploy-time risk is reduced; a local cedarpy guard would still catch drift before deploy.)

### F-5 — nit (advisory, non-blocking) — Contract typo

- **Owner:** technical-designer · **File:** `contracts/openapi/party-account.yaml:67` — "the callers's effective customer coverage".

### F-6 — nit (advisory, non-blocking) — `casefold()` pattern vs SQL `lower()`

- **Owner:** backend-developer · **File:** `services/identity-access/src/identity_access/users.py:184` — non-ASCII false negatives only.

### F-7 — nit (advisory, non-blocking) — `reads._fail_closed` audit-write-failure branch untested

- **Owner:** backend-developer · **File:** `services/party-account/tests/test_reads.py` (against `reads.py:304-318`) — optional test for the contained-500 branch.

### F-8 — minor (advisory, non-blocking, new) — Test-report wording says the smoke rerun is recorded when the rerun is pending

- **Owner:** test-engineer · **File:** `openspec/changes/add-user-groups/factory/test-report.md:7, 87, 211`
- **Problem:** line 7 says "`factory/deploy-report.md` now records the single live dev release and smoke rerun"; line 87 says "the single live smoke rerun is recorded in `factory/deploy-report.md`"; line 211 says "The live smoke rerun is recorded in `factory/deploy-report.md` as a deploy-stage operator gate (not rerun here)". The deploy report records the single release (exit 0) and the **first** live smoke run, which **failed** (20 PASS / 6 FAIL on stale `pm-1`/`pm-2` assignments, "Not retried"), and states the fixed script's rerun is still pending. The test report itself also says (line 212) that no live smoke numbers exist in this stage. The docs (runbook/demo) and deploy report are accurate; only the test-report wording implies a rerun was recorded.
- **Why it matters:** the factory records should not overstate live verification; the director and the human rely on them for the task 10.2 gate. It does not affect code or test correctness.
- **Suggested fix:** reword to "the deploy report records the single live dev release (exit 0) and the first live smoke run of the original script (20 PASS / 6 FAIL on stale dev assignments); the fixed script's live rerun is pending." No code or test change.

## What was done well (brief)

- **SMOKE-FIX-1 is a careful adaptation, not a weakening:** it switches the coverage assertions to `pm-3` (the only user without seeded coverage), establishes a clear failing precondition instead of deleting data, adds a stronger admin-designation-gives-no-coverage proof, keeps the `pm-2` membership leg to its 201 without coverage assumptions, and makes the existing project claim opt-in. All verdict helpers remain strict (exact reason/code, key allowlists, exact correlation echo, no count headers on refusals, forbidden-value checks, exact coverage sets, count-header arithmetic).
- **Cleanup is guaranteed:** both temporary groups are recorded on creation and deleted in `finally` (also after a failure), with a 404 accepted only as a well-formed TMF `NotFound`; the self-check proves cleanup after failed delete legs and a clean second run.
- **Self-check is comprehensive:** 56 PASS covering every live leg, the dev-shape seeded coverage, the skipped-claim default, both claim modes, the precondition stop, admin-designation-grants, permissive PATCH, no-revoke delete, delete-fails-once cleanup, missing correlation/non-TMF/extra-key/count-header/leak refusal controls, wrong 503 mapping, env check and static guards.
- **Docs are honest and aligned:** they explain the real seeded data (matching the seed script), attribute `pm-1`/`pm-2` reads to seeded direct coverage plus the group, use `pm-3` for the group-only proof, and explicitly say the live smoke rerun is pending and must not be claimed as passed.
- **Everything from the prior PASS stands:** F-1 fixed and regression-tested; shared coverage, Cedar, handlers, migrations, contracts, Studio UI and test suites unchanged and green.

## Observations / risks carried forward

- **Live smoke rerun still pending (task 10.2):** the deploy report records the release exit 0, a failed first smoke run on stale dev assignments, real-VP checks (`.isEmpty()` accepted, 33/33) and dev DSQL checks; the fixed script's rerun is the remaining deploy-stage gate.
- **Secret-scan gate:** per the human decision the live scan was not rerun; the offline result is FAILED WITH ACCEPTED FINDINGS (masked text, commit ids, fixture keys; no real secret, nothing from this change). Recorded in the deploy report.
- **Advisories F-2…F-8** are recorded for follow-up and non-blocking.
- **Pre-existing test-harness order sensitivity** (`tests/security/test_party_account_security.py` before `test_user_groups.py`, and the cross-package `conftest` name collision) is unchanged and not introduced by this change; the documented orders pass.
