# Code review: add-four-date-model

| Item | Value |
|---|---|
| Change | `add-four-date-model` |
| Stage | `review-code` (re-review on merged tree) |
| Author | `code-reviewer` |
| Run | `bd0ae5a9-1401-4567-b98e-ba554cebe073` (attempt 1; prior review runs `5b9e5031-7d50-4470-bb31-b62a79c11a18`, `44122b10-f82d-4970-842f-ccf697f15f6b`) |
| Date | 2026-12-28 |
| Base / HEAD | branch `change/add-four-date-model`, HEAD `77481982` (merge of main: perf `3d768a93`, roadmap merge `04985684`); change commit `ad2a34a7` on base `a56c4409` |
| Implementation digest | `fb0bd1138c493c263101adf2f9e59939ed00a342467cdf003b59ae2400fc70b5` (before = after = assigned digest) |
| Test receipt | `0b1b2188-26a3-4051-8f7a-891bc8614aa8:1` |
| Verdict | **PASS** |

## Summary

Whole-change re-review on the merged tree (`main` merged into `change/add-four-date-model`). The merge brought in main's perf commit (`3d768a93`: CDK function bundling, DynamoDB/moto test-harness speedups, parallel catalog version reads in `product-ordering/accept.py`, M2M token lock) and roadmap/board changes (`04985684`/`77481982`). I inspected every file both sides touched for this change and the merge diff itself: no feature source or contract file was altered by main, no conflict resolution dropped or weakened any four-date behaviour or test, and the CR-1/CR-2/CR-3 fixes and their regression tests remain intact on the merged tree. Fresh runs of every affected suite on the merged tree are green and match the receipt: py-common 573, product-ordering 658, orchestration 686, project-management 932, four-date contract + integration + security 93 passed / 2 expected Schemathesis skips (plus `secret_scan_gate` 13 per the report), infra stacks 149. Advisories CR-4, CR-5, CR-7, CR-8 (backend-developer) and CR-9 (technical-designer) remain open and unchanged (none regressed); they are non-blocking owner follow-ups. No blocker or major finding is open.

## Merge review (main → change branch)

| Area | Files both sides touched / merge effect | Assessment |
|---|---|---|
| Orchestration workflow tests | `services/orchestration/tests/workflows/test_item_execution.py` — main adds `poll_interval=0.01` to the durable test runner; our CR-2/CR-3 completion tests (e.g. `test_completion_records_actual_date_forecast_and_complete_status`, `:1536`) are preserved verbatim | PASS — no conflict loss, suite 686 passed |
| Orchestration test harness | `services/orchestration/tests/conftest.py` — main makes moto session-scoped and recreates the idempotency table per test | PASS — command/handler tests 686 passed, including amendment/four-date tests |
| Product-ordering source | `accept.py` (parallel catalog version fetch), `m2m.py` (token lock) — not files this change modifies; `orders.py`/`events.py`/`repository.py` untouched by main | PASS — product-ordering suite 658 passed; PATCH/attribute-change contract tests passed |
| Product-ordering / PM tests | `services/product-ordering/tests/conftest.py`, `services/project-management/tests/conftest.py`, `test_document_storage.py` — harness/cleanup only | PASS — suites passed |
| Infra construct | `infra/lib/constructs/galaxy-python-function.ts` (bundling/perf) — used by all stacks including `orchestration-stack.ts`'s new seed function and router wiring | PASS — infra jest 149 passed (includes CR-1 sync-trigger wiring test and seed/SSM assertions) |
| Security tests | `tests/security/test_orchestration_security.py` — durable runner `poll_interval` only | PASS — four-date security suite passed; no behavioural change |
| Contracts / migrations / docs | No changes from main to `contracts/**`, migrations/mirrors, ADRs, demo/runbook | PASS — feature artefacts unchanged; mirror parity unchanged |
| Roadmap/board/AGENTS | `04985684`/`77481982` roadmap Writes, AGENTS §8.8/factory docs, board messages | Out of feature scope; no code effect |

## Previous findings status

| Id | Severity | Owner | Status |
|---|---|---|---|
| CR-1 | blocker | `devops-engineer` | Fixed & verified (thread m-3836 closed). Router Lambda carries `GALAXY_PRODUCT_ORDERING_API_URL`, `SCHEDULING_DEFAULTS_*` env and exact-ARN read-only `ssm:GetParameter` (`infra/lib/orchestration-stack.ts:399,405-406,472`); stack test pins env, role, route and source names (`infra/test/orchestration-stack.test.ts:297-341,866,892-934`). |
| CR-2 | major | `backend-developer` | Fixed & verified (thread m-3834 closed). Amendment seeds revision-added items from the product order like the plan builder (`commands.py:625,1010-1090,1160-1190`), with logged fallback to stored plan dates and the sweeper as repair; added At-Risk items publish one raise in-transaction (`:1258-1272`); command + integration regressions pass. |
| CR-3 | major | `backend-developer` | Fixed & verified (thread m-3835 closed). Plan build emits one `PlanItemAtRiskRaisedEvent` per initially At-Risk item in-transaction (`plan_builder.py:307,560-580`), publishes all committed rows, no duplicate on first advance/sweep; plan-builder + integration regressions pass. |
| CR-6 | minor | `test-engineer` | Confirmed addressed in `factory/test-report.md:144`; fresh merged-tree runs match recorded warning totals: orchestration 66, product-ordering 136, project-management 195, py-common 1, four-date contract/integration/security subset 23 (base contract module 1, local integration 5, end-to-end 1, new security 15). The report's per-file note says 4 warnings in `test_four_date_evaluation.py`; the merged-tree run shows 5 (test added in the fix round) — cosmetic. |

## Remaining findings (advisory, non-blocking — unchanged on merged tree)

| Id | Severity | Owner | Location |
|---|---|---|---|
| CR-4 | minor | `backend-developer` | `services/project-management/src/project_management/evaluator.py:312-357` |
| CR-5 | minor | `backend-developer` | `services/project-management/src/project_management/projection.py:403-406,1431-1436` |
| CR-7 | minor | `backend-developer` | `services/orchestration/src/orchestration/coordinator.py:449-467` |
| CR-8 | nit | `backend-developer` | `services/project-management/src/project_management/reads.py:951-1099` |
| CR-9 | nit | `technical-designer` | `openspec/changes/add-four-date-model/design.md:107,778`; `services/orchestration/src/orchestration/sweeper.py:882-916` |

- **CR-4 (minor, advisory, backend-developer)** — `evaluator.handler` walks every non-final order with keyset pages and no elapsed-time budget while the Lambda timeout is 60 s; the sweeper has `_PASS_BUDGET_SECONDS = 60`. Still unchanged (`evaluator.py:314` `while True:`). Add a pass budget and deferred-order metric.
- **CR-5 (minor, advisory, backend-developer)** — `projection._compute_services` sets `actual = now` for `state == "completed"` with no stored actual (`projection.py:406`), and `record_actual_date` only moves `actual_date` forward, so a later precise earlier `actualDate` cannot replace the fabricated value. Still unchanged.
- **CR-7 (minor, advisory, backend-developer)** — `coordinator._at_risk_clear_reason` returns `committed-date-extended` in both guarded and fallback branches (`coordinator.py:466-467`), mislabelling a window-reset clear; the sweeper uses `window-reconfigured`.
- **CR-8 (nit, advisory, backend-developer)** — `reads.list_milestones`/`list_project_sites` do per-row DSQL reads (N+1) beyond the pre-existing pattern (`reads.py:951-1099`); bounded by paging, batch per page.
- **CR-9 (nit, advisory, technical-designer)** — `design.md:778` still omits the orchestration API/router Lambda from the scheduling-defaults env list (the delivered runbook `docs/runbooks/scheduling-defaults.md:11-14,105,191-193` is already correct), and `design.md:107` still records that post-build order relationships are not reflected until rebuild while `sweeper._reconcile_plan` (`sweeper.py:882-916`) rewrites `product_dependencies` from live reads. None regressed in the merge; the design text is simply still stale.

## Checks performed (this re-review, merged tree HEAD `77481982`)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before re-review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-four-date-model` | PASS — `fb0bd1138c493c263101adf2f9e59939ed00a342467cdf003b59ae2400fc70b5` (matches assigned) |
| Evidence digest after re-review | same command | PASS — unchanged (`fb0bd113…`) |
| Working-tree scope | `git status --porcelain`, `git diff --stat` | PASS — only factory records (`factory/log.md`, `factory/test-report.md`), board messages and section-8 agent permission files are uncommitted; no code/test file changed after the test receipt |
| Merge inspection | `git diff ad2a34a7 HEAD` for source/contracts/infra/tests plus `git diff ad2a34a7 HEAD --stat` | PASS — main touched only `product_ordering/{accept,m2m}.py`, the function construct, test harnesses and unrelated services; no feature source/contract altered; CR-2/CR-3 workflow tests preserved at `tests/workflows/test_item_execution.py:1536` |
| py-common suite | `uv run pytest packages/py-common/tests -q` | PASS — 573 passed, 1 warning (PyJWT short HMAC test key) |
| Product-ordering suite | `uv run pytest services/product-ordering/tests -q` | PASS — 658 passed, 136 warnings (Powertools dimension harness) |
| Orchestration suite | `uv run pytest services/orchestration/tests -q` | PASS — 686 passed, 66 warnings |
| Project-management suite | `uv run pytest services/project-management/tests -q` | PASS — 932 passed, 195 warnings |
| Four-date contract + integration + security | `uv run pytest tests/contract/test_four_date_model_contract.py tests/integration/test_four_date_model_local.py tests/integration/test_four_date_model_end_to_end_local.py tests/security/test_four_date_model_security.py -q` | PASS — 93 passed, 2 skipped (Schemathesis not installed), 23 warnings |
| Infra CDK stacks | `npm test --workspace infra -- identity-stack orchestration-stack project-management-stack` | PASS — 3 suites, 149 tests passed (jest prints a non-failing worker-exit warning from the CDK bundling harness) |
| Advisory regression check | grep/read of `evaluator.py`, `projection.py`, `coordinator.py`, `reads.py`, `design.md` | PASS — every advisory unchanged; none fixed or regressed in the merge |
| Repo-root combined pytest note | `uv run pytest packages/py-common/tests services/product-ordering/tests services/orchestration/tests services/project-management/tests -q` | Collection fails on duplicate test-module basenames across packages (`test_audit`, `test_reports`, `test_accept`, `test_consumer`) — pre-existing repo convention (each package suite runs with its own root); each suite passes individually above |
| Live dev deploy/smoke | operator-gated, not run | SKIP |

## Claims verified

- **Test receipt / digest:** `factory/test-report.md` and `factory/log.md` record implementation digest `fb0bd113…` and validation receipt `ce759496-784e-4eac-8b20-47a4fe518f76:1` on HEAD `77481982`; the evidence digest before and after this review is identical (`fb0bd113…`), so the implementation is unchanged since the test receipt. The suites I re-ran produce the same passed counts as the report (573 / 658 / 686 / 932 / 93 + 2 skips / 149).
- **Merged-tree retention of CR-1/CR-2/CR-3:** confirmed by diff inspection (no feature source or regression test altered by main) and by the green runs, including the CR-1 sync-trigger wiring test in the infra suite and the CR-2/CR-3 command, plan-builder and integration regressions.
- **Advisory status:** CR-4, CR-5, CR-7, CR-8 and CR-9 are unchanged in the merged tree (same code/doc lines); none became a regression. CR-6 remains addressed in the report (warning totals match; per-file count note is cosmetically stale).

## What was done well

- The shared pure module (`galaxy_common/scheduling.py`, ADR-0035) remains the single implementation of SLA basis, lead-time fallback, dependency-driven forecasts, site lead time, At-Risk/Overdue and the two derived-status precedences used by both orchestration and project-management.
- Configuration handling is careful and now wired end to end (closed Pydantic model, strict bounds, TTL ≤ 30 s cache, last-known-good vs shipped fallback, warning log + metric, snapshot-vs-live semantics, router SSM grant/env from CR-1).
- Events are written in the same DSQL transaction as the change through the outbox, emitted only on transitions (including the CR-2/CR-3 build/amendment-time raises), pass `assert_no_secrets` and the AsyncAPI body schemas, and publish post-commit with absorbed failure.
- Product-ordering PATCH maintains the ADR-0036 check order and date normalisation; the PM override command is fail-closed, idempotent and audited with exactly one transition event; main's concurrent-catalog-read change in `accept.py` does not disturb the order-date or event paths.
- Migrations remain DSQL-conforming and mirrored byte-identically into the deploy bundles; orchestration's runner waits on `ALTER TABLE ASYNC … VALIDATE` jobs.
- Regression coverage for CR-1/CR-2/CR-3 is behaviour-level (real handlers, in-memory DSQL, fixed clocks) and survived the merge without weakening.
