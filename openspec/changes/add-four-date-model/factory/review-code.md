# Code review: add-four-date-model

| Item | Value |
|---|---|
| Change | `add-four-date-model` |
| Stage | `review-code` (re-review after fix round) |
| Author | `code-reviewer` |
| Run | `44122b10-f82d-4970-842f-ccf697f15f6b` (attempt 1; previous review run `5b9e5031-7d50-4470-bb31-b62a79c11a18`) |
| Date | 2026-12-28 |
| Base | `a56c4409` (branch `change/add-four-date-model`; 76 modified + new paths across contracts, services, infra, tests, docs) |
| Implementation digest | `8ef800d30d00a9fc8aee2c790537ec231ac3d1789c2ff35cf1ab8167f8c4855d` (before = after = assigned digest) |
| Test receipt | `5a144dfe-d95c-4db8-a524-dfb1f0e981a3:1` |
| Verdict | **PASS** |

## Summary

Re-review of the whole `add-four-date-model` change after the fix round. The three blocking findings from the previous review (CR-1 blocker, CR-2 major, CR-3 major) are fixed in the implementation, verified against the code, and their fixes hold without weakening tests; the previous advisory CR-6 is addressed in `factory/test-report.md`. The implementation digest is unchanged since the test receipt (`8ef800d3…`) and matches the assigned digest; I ran the affected suites fresh: orchestration 686 passed (66 harness warnings, now recorded in the report), four-date contract + integration + security 93 passed / 2 expected Schemathesis skips (23 harness warnings recorded), infra stack tests 149 passed. The remaining open items are the five advisory findings from the previous review (CR-4, CR-5, CR-7, CR-8, CR-9) which remain owner follow-ups and do not block release. No new blocker or major defect was introduced by the fixes.

## Resolution of previous findings

| Id | Previous severity | Status | Verification |
|---|---|---|---|
| CR-1 | blocker (`devops-engineer`) | **Fixed — verified, thread m-3836 verified+closed** | `infra/lib/orchestration-stack.ts:399,405-406,472` — `RouterFunction` now carries `GALAXY_PRODUCT_ORDERING_API_URL`, `SCHEDULING_DEFAULTS_PARAMETER`, `SCHEDULING_DEFAULTS_TTL_SECONDS` and an exact-ARN `ssm:GetParameter` policy (read-only, no wildcard/Put/Delete; `schedulingDefaultsParameterArn` at `:186`). Tests updated: router env/role assertions and `ssmDocs` count 3 → 4 (`infra/test/orchestration-stack.test.ts:297-341,866`) plus a new sync-trigger wiring test (`:892-934`) that pins the env, exact-ARN grant, proxy route and the service source names (`plan_builder` product-order/defaults reads, `reads`/`commands` defaults reads, `deps.py` env var, `scheduling_config` env vars). `deps.get_product_ordering_client()` now gets a valid fixed base on the router; the sync `POST /planBuildingTrigger` path and router-side reads/commands use the configured scheduling defaults. Re-ran `npm test --workspace infra -- identity-stack orchestration-stack project-management-stack`: 3 suites, 149 passed. |
| CR-2 | major (`backend-developer`) | **Fixed — verified, thread m-3834 verified+closed** | `services/orchestration/src/orchestration/commands.py:625` (`_added_item_dates`) and the `apply_amendment` flow (`:1010-1090,1160-1190`): when `diff.added`, the amendment reads the product order once outside the transaction (fallback to the plan's stored requested/committed dates on a read failure, logged at `:1024`, sweeper reconciliation repairs drift); added items are seeded exactly like the plan builder — requested/due from `requestedCompletionDate`, committed from `expectedCompletionDate`, forecast from `plan_item_forecasts` over the plan snapshot plus existing+added item/product graph, SLA basis/source, At-Risk/Overdue/derived status via `derive_plan_item` with the live window, and `product_order_item_id`; added items seeded At-Risk publish one `PlanItemAtRiskRaisedEvent` in the amendment transaction (`:1258-1272`). Tests: four new command tests (`test_revision_added_items_are_seeded_with_the_order_four_dates`, `…at_risk_at_insertion_raise_at_risk_once`, `test_advance_after_amendment_emits_no_misleading_date_or_at_risk_events`, `test_revision_added_items_use_the_plan_dates_when_the_order_read_is_unavailable`) and the independent integration regression `tests/integration/test_four_date_model_local.py::test_revision_added_items_carry_the_order_four_dates_immediately`; the amendment fixture now seeds the product order; no existing assertions were removed (the only removals are the re-pointed hold/outbox assertion and the renamed fixture). |
| CR-3 | major (`backend-developer`) | **Fixed — verified, thread m-3835 verified+closed** | `services/orchestration/src/orchestration/plan_builder.py:307,560-580`: the plan-build transaction writes one `PlanItemAtRiskRaisedEvent` outbox row per item whose initial derived status is At-Risk (reason `forecast-past-basis` or `forecast-within-window`), committed with the plan+items, and `events.publish_rows(outbox_rows)` publishes all committed rows post-commit; duplicate plan creation still rolls back and returns the original with no events (`:585-612`). Tests: `test_build_time_at_risk_item_publishes_one_raise_event`, `test_first_advance_does_not_duplicate_the_build_time_at_risk_raise` and the on-track/window cases in `test_plan_builder.py`, plus the integration regression `tests/integration/test_four_date_model_local.py::test_build_time_at_risk_item_publishes_one_raise_event_and_no_duplicate` (one raise only, first sweep no duplicate). |
| CR-6 | minor advisory (`test-engineer`) | **Confirmed addressed** | `factory/test-report.md:144` now records the harness warning sources/counts; fresh run of the orchestration suite shows 66 warnings and the four-date contract/integration/security modules show 23, matching the report's totals. The report note says "the 4 in `test_four_date_evaluation.py`"; the fresh run shows 5 there after the added fix tests — cosmetic only. |

## Remaining findings (advisory, carried from the previous review — not blocking)

| Id | Severity | Owner | Status | Location |
|---|---|---|---|---|
| CR-4 | minor | `backend-developer` | advisory | `services/project-management/src/project_management/evaluator.py:312-357` |
| CR-5 | minor | `backend-developer` | advisory | `services/project-management/src/project_management/projection.py:403-406,1431-1436` |
| CR-7 | minor | `backend-developer` | advisory | `services/orchestration/src/orchestration/coordinator.py:449-467` |
| CR-8 | nit | `backend-developer` | advisory | `services/project-management/src/project_management/reads.py:951-1099` |
| CR-9 | nit | `technical-designer` | advisory | `openspec/changes/add-four-date-model/design.md:107,778`; `services/orchestration/src/orchestration/sweeper.py:882-916` |

- **CR-4 (minor, advisory, backend-developer)** — `evaluator.handler` (`evaluator.py:312-357`) walks every non-final order with keyset pages and no elapsed-time/pass budget while the Lambda timeout is 60 s; the orchestration sweeper has `_PASS_BUDGET_SECONDS = 60` (`sweeper.py:76,172`). Add a budget guard and deferred-order metric.
- **CR-5 (minor, advisory, backend-developer)** — `projection._compute_services` sets `actual = now` for `state == "completed"` with no stored actual (`projection.py:403-406`), and `record_actual_date` only moves `actual_date` forward (`projection.py:1431-1436`), so a later precise earlier `actualDate` from `PlanItemDateChangeEvent` cannot replace the fabricated value. Distinguish synthetic vs observed actual.
- **CR-7 (minor, advisory, backend-developer)** — `coordinator._at_risk_clear_reason` (`coordinator.py:449-467`) returns `committed-date-extended` in both the guarded branch and the fallback, mislabelling a clear caused by resetting the at-risk window; the sweeper uses `window-reconfigured`.
- **CR-8 (nit, advisory, backend-developer)** — `reads.list_milestones`/`list_project_sites` do per-row DSQL reads (N+1) beyond the pre-existing pattern (`reads.py:951-1099`); bounded by paging, batch-load per page.
- **CR-9 (nit, advisory, technical-designer)** — `design.md:778` still omits the orchestration API/router Lambda from the scheduling-defaults env list (the delivered runbook `docs/runbooks/scheduling-defaults.md:11-14,105,191-193` is already correct), and `design.md:107` records that post-build order relationships are not reflected until rebuild while `sweeper._reconcile_plan` (`sweeper.py:882-916`) rewrites `product_dependencies` from live reads.

## Checks performed (this re-review)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before re-review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-four-date-model` | PASS — `8ef800d30d00a9fc8aee2c790537ec231ac3d1789c2ff35cf1ab8167f8c4855d` (matches assigned) |
| Evidence digest after re-review | same command | PASS — unchanged (`8ef800d3…`) |
| Fix diff inspection (CR-1, CR-2, CR-3, CR-6) | `git diff` of `infra/lib/orchestration-stack.ts`, `infra/test/orchestration-stack.test.ts`, `services/orchestration/src/orchestration/{plan_builder,commands}.py`, `services/orchestration/tests/{test_plan_builder,test_commands}.py`, `factory/test-report.md`, plus the new integration regressions | PASS — fixes match their threads; no assertion weakened (only removals are the re-pointed hold outbox assertion and the renamed fixture; the router test was renamed and extended) |
| Orchestration package suite (fresh) | `uv run pytest services/orchestration/tests -q` | PASS — 686 passed, 66 harness warnings (57.27 s) |
| Four-date contract + integration + security (fresh) | `uv run pytest tests/contract/test_four_date_model_contract.py tests/integration/test_four_date_model_local.py tests/integration/test_four_date_model_end_to_end_local.py tests/security/test_four_date_model_security.py -q` | PASS — 93 passed, 2 skipped (Schemathesis not installed), 23 harness warnings (5.56 s) |
| Infra CDK stacks (fresh) | `npm test --workspace infra -- identity-stack orchestration-stack project-management-stack` | PASS — 3 suites, 149 tests passed (7.03 s) |
| Board thread lifecycle | `board verify` + `board close` on `m-3834`, `m-3835`, `m-3836` by `code-reviewer` | PASS — all three verified and closed after the fixes held |
| Whole-change invariants from the previous review | parameterized SQL/DSQL rules, migration mirror parity, contract surface/body schemas, Cedar grant, override fail-closed flow | PASS — unchanged by the fix round (only `orchestration-stack.ts`, `commands.py`, `plan_builder.py`, tests/docs touched) |
| Live dev deploy/smoke | operator-gated, not run | SKIP |

## Claims verified in this round

- **CR-1 (devops-engineer, m-3836):** verified as described above. The router role now has exactly one `ssm:GetParameter` statement on the exact parameter ARN (no wildcard, no write/delete verbs); the stack test pins env, role and route, plus source-pin checks for the env names the service code reads; `ssmDocs` count updated to 4 (seed, coordinator, sweeper, router).
- **CR-2 (backend-developer, m-3834):** verified. The amendment transaction seeds revision-added items with the order's four dates/SLA basis/derived status (product order read once, fallback to stored plan dates with a warning if unavailable), emits no misleading date-change or At-Risk event for on-track added items, emits one raise for an at-risk added item, and the coordinator advance emits no duplicate. Tests cover seeded dates, fallback read, advance silence and at-risk-at-insertion.
- **CR-3 (backend-developer, m-3835):** verified. Plan build emits one `PlanItemAtRiskRaisedEvent` per initially At-Risk item in the build transaction with the correct reason and populated `orderid`/`correlationid`, publishes all rows post-commit, emits none for on-track items, and the first advance does not duplicate.
- **CR-6 (test-engineer):** confirmed addressed in `factory/test-report.md`; fresh warning totals match the report (66 orchestration, 23 for the four-date contract/integration/security subset); per-file "4" note is now 5 after the added tests (cosmetic).

## What was done well (unchanged from the previous review, plus fixes)

- The shared pure module (`galaxy_common/scheduling.py`, ADR-0035) remains the single implementation of SLA basis, lead-time fallback, dependency-driven forecasts, site lead time, At-Risk/Overdue and the two derived-status precedences; both services use it.
- Configuration handling is careful (closed Pydantic model, strict bounds, TTL ≤ 30 s monotonic cache, last-known-good vs shipped fallback, warning log + metric, snapshot-vs-live semantics), and the router wiring now matches it end to end.
- Events are written in the same DSQL transaction as the change through the outbox, emitted only on transitions, pass `assert_no_secrets` and the AsyncAPI body schemas, and are published post-commit with absorbed failure; the CR-2/CR-3 fixes keep that discipline for amendment-added and build-time At-Risk items.
- Product-ordering PATCH maintains the ADR-0036 check order (authenticate → fields → field-scoped Cedar → load → state guard → validation → apply/audit/outbox) and date normalization; the PM override command stays fail-closed, idempotent and audited with exactly one transition event.
- Migrations remain DSQL-conforming (nullable/no DEFAULT, one DDL per file, `NOT VALID` + async `VALIDATE`, `CREATE INDEX ASYNC`, allocated ranges), mirrored byte-identically into the deploy bundles, and the orchestration runner waits on validate jobs.
- The new regression tests for CR-2/CR-3 are behavior-level (real handlers, in-memory DSQL, fixed clocks), independent of the implementation internals, and the CR-1 stack test pins both config and route wiring.
