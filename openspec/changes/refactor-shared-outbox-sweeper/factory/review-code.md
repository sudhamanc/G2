# Code review: refactor-shared-outbox-sweeper

**Verdict: PASS** (re-review at the merged base — R-1 and AD-1 resolved; only
the advisory nit AD-2 remains open, non-blocking by director decision)

- Stage: `review-code` · Reviewer: code-reviewer · Run: `52888541-74d3-4b8c-893a-e2faf8cf927f` · Attempt: 1
- Implementation digest: `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee` (verified identical before and after review)
- Test run: `ff285b46-fe15-4ca3-b505-ecd52c5f0920:1` · Validation run: `d96a55ef-f9a1-4dca-ac01-7d2b8c55c3e6:1`
- Base: branch `change/refactor-shared-outbox-sweeper`, head `da8bb4d4` = feature commit `1e834ea7` + main merges `3d768a93` (perf) and `04985684` (roadmap Writes).
- Scope reviewed: the whole change at the merged base (shared publish tail, validated SQL composers, ten emitter shims, Phase C + section 8 SQL migrations with goldens, the repository guard, the cross-component suite, docs, convergence deltas) plus merge-impact assessment.

## Summary

Re-review at the merged base after the coordinator committed the feature at
`1e834ea7` and merged `main` (`3d768a93`, `04985684`; head `da8bb4d4`). The
feature's delivered code and tests are unchanged at the merged base; every
fresh check at digest `ac64e04a…` is green.

- **R-1 (previous major, `m-3684`)** — resolved and closed in the prior cycle;
  the retro red→green evidence for Phase A tasks 1.1–1.4 (baseline `2b922140`)
  is intact in the refreshed `factory/test-report.md`, and I re-confirmed the
  relevant structure is unchanged at the merged base.
- **AD-1 (previous advisory minor, `m-3683`)** — resolved and closed; the
  README and demo describe the guard (8 tests) and integration suite (7 tests)
  as delivered, and all documented examples execute.
- **AD-2 (nit, advisory, `m-3682`)** — remains an open advisory nit
  (follow-up, non-blocking by director decision). No code change.
- No new findings from the base merge.

### Base-merge impact (commit `3d768a93` + `04985684`)

`git show 3d768a93 --stat` (64 files) reviewed: parallel
`scripts/workspace-tasks.mjs` / `tests/run_all_pytest.py`, session-scoped moto
`conftest.py` fixtures in several services, `infra/lib/constructs/galaxy-python-function.ts`,
and perf-internal changes in notifications (`m2m.py`, `resolution.py`,
`transport.py`, `announce.py`, `notify.py`, `sweep.py`), product-ordering
(`accept.py` concurrent catalog fetch, `m2m.py`), integration-hub
(`health.py`), simulators cpq, plus test/harness updates.

- **Feature-touched files altered by the merge:** exactly one —
  `services/identity-access/tests/test_audit_entries.py` (an import-order
  grouping fix only; no behavior or golden change). `packages/py-common/**`,
  `tests/repo/test_no_fstring_sql.py`, `tests/integration/test_shared_outbox_tail_contract.py`,
  the shared tail, `db.py` composers, the ten emitter shims, and all Phase C /
  section 8 SQL migrations are untouched by the merge (`git diff 1e834ea7..HEAD`
  over feature test paths is empty; comm of feature files vs merge files =
  that one test file).
- **Merged files outside this change's scope:** the perf changes in
  product-ordering (`accept.py`, `m2m.py`), integration-hub (`health.py`),
  notifications, simulators cpq, the session-scoped moto conftests, scripts and
  infra come from `main` and are not part of this change's delivered behavior.
  They do not touch this change's modules, and all affected suites pass on the
  merged tree. The guard tree test scans the merged production tree and reports
  zero violations; no f-string/concat SQL was introduced by the merge.
- Working tree: the only uncommitted differences are the coordinator's
  `.opencode/agents` sync, the test-stage refresh of
  `factory/log.md`/`factory/test-report.md`, new board messages, and this
  report; no source, test, contract or infra file is uncommitted (all feature
  work is in `1e834ea7`/`da8bb4d4`).

## Findings status

| Id | Severity | Owner | Status |
|---|---|---|---|
| R-1 | major (prior cycle) | `backend-developer` | **Resolved** — retro red→green evidence recorded; `m-3684` verified and closed |
| AD-1 | minor (advisory, prior cycle) | `tech-writer` | **Resolved** — docs updated; `m-3683` closed |
| AD-2 | nit (advisory) | `backend-developer` | Still open advisory — follow-up, non-blocking (`m-3682`); no code change |

No blocker, major or actionable minor findings remain.

### AD-2 (advisory nit, non-blocking) — `backend-developer` — "never raises" wording

- **File:line:** `packages/py-common/src/galaxy_common/outbox.py:120-122`; `packages/py-common/README.md:368-369,388`.
- **Problem:** `publisher = self.publisher()` (line 143) is outside the `try`, so a raising publisher factory propagates; the docstring/README say "never raises".
- **Why it matters:** Wording only; implementation matches the spec ("a publish or marking failure MUST NOT raise") and preserves the pre-migration behavior (verified against `git show HEAD` of `product-ordering/events.py`). Director decision: follow-up, non-blocking.
- **Suggested fix:** Qualify to "never raises for publish or marking failures".
- **Owner:** `backend-developer`. Advisory.

## What was done well

- **Core shared tail (`galaxy_common/outbox.py`):** faithful generalization of the canonical per-row-absorb loop — publish in write order, per-row factory resolution, `None` publisher → warn + skip (no metric), `HubPublishError` → warn (`eventId`, `status`) + `PublishFailures` + continue, any other exception → warn (`eventId`, `error_type`) + metric + continue, success → conditional mark in its own `db.transaction` per row, marking failure absorbed; no idempotency layer added; no cycle; correlation/redaction via `setup_observability()`.
- **SQL composition (`galaxy_common/db.py`):** `re.fullmatch` identifier validation (SEC-TM-1 trailing-newline covered), the composer set including `delete_from`/`insert_select_if_absent`, `;`/`--`/`/*` fragment rejection, fail-closed non-echoing `ValueError`s, byte-identical shared mark; module docstring records §8.4 rules.
- **Behavior preservation:** ten signature-identical emitter shims; repository mark copies/constants deleted from all ten; no leftover local publish tail; production `mark_outbox_published` only in `galaxy_common/outbox.py` plus integration-hub importing the shared function; golden SQL assertions across the 12 repository groups and residuals; project-management `order_by` rejects hostile terms at composition time; integration-hub notification ingress untouched (`notifications.py` diff empty).
- **Convergence deltas match design §G:** orchestration emits `PublishFailures`; service-catalog's `OutboxSink` owns its binding from injected seams; model-registry keeps env-resolved `OUTBOX_TABLE`; product-catalog's single-row shim delegates `[row]`.
- **Guard (`tests/repo/test_no_fstring_sql.py`):** pure `find_violations` detector with synthetic positive/negative tests, SEC-TM-2 dynamic-`.join` refinement, documented accepted residual, exactly two commented allow-list entries, tree test green on the merged production tree.
- **Tests:** canonical error-matrix suite + relocated conditional-mark scenarios (10 registry tables, `EVIL`/`hostile` bound as params); deterministic cross-component integration suite (frozen sweeper clock, in-process fakes, no cloud calls/sleeps); tests assert observable behavior and derive expected values independently.

## Verification performed (fresh, this assignment, at digest `ac64e04a…`)

| Check | Result |
|---|---|
| `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest refactor-shared-outbox-sweeper` before and after review | PASS — `ac64e04a31f7667bcff7ccac85b307dff41c0d4ee2b7a0190c59b2cc83adbcee` both times (matches assignment) |
| Merge impact: `git show 3d768a93 --stat`; `git diff 1e834ea7..HEAD` on feature paths; feature-file ∩ merge-file set | PASS — only `services/identity-access/tests/test_audit_entries.py` (import-order fix); feature core/test files unchanged; accepted conftest/perf changes are main's and compatible |
| `uv run pytest tests/repo tests/integration/test_shared_outbox_tail_contract.py -q` | PASS — 15 passed (guard 8 + integration 7) |
| `uv run pytest packages/py-common/tests -q` | PASS — 475 passed |
| `uv run pytest packages/py-common/tests -q --cov=packages/py-common/src/galaxy_common` | PASS — 94% (1508 statements, 94 missed) |
| `uv run pytest services/<13 touched>/tests -q` | PASS — product-ordering 637, service-ordering 396, orchestration 568, inventory-sync 324, party-account 175, billing-bridge 204, product-catalog 360, model-registry 210, service-catalog 710, identity-access 138, integration-hub 374, notifications 263, project-management 817 (total 5176, 0 failed) |
| `uv run mypy --strict src` on all 14 touched packages | PASS — 14/14 clean |
| `uv run ruff check .` on all 14 touched workspaces | PASS — 14/14 clean (identity-access `I001` pre-existing issue resolved by the base merge) |
| `cd packages/py-common && uv run ruff format --check .` | PASS — 39 files already formatted |
| `npx openspec validate refactor-shared-outbox-sweeper --strict` | PASS — valid |
| Documented example commands (README/demo) | PASS — `test_common_outbox.py` + `test_sql_composition.py` 151 passed; product-ordering repository + project-management repository 69 passed |
| README 3 Python blocks + demo 2 offline snippets execute | PASS — all run clean; demo outputs match documented expectations |
| `factory/test-report.md` refreshed at `ac64e04a…` (traceability matrix, R-1 retro evidence, suites/coverage, AD-1, PRE-2 resolved by merge) | PASS — consistent with my runs |

Not re-run in this review (recorded in `factory/test-report.md` § Suites / § Pre-existing findings, outside this change's scope): `npm run lint`/`npm run typecheck` (60/60 in the test report; no TypeScript surface in this change), combined `tests/security` + root `tests` trees (pre-existing cross-module/DB failures, PRE-4), dependency audits (PRE-6: pre-existing pillow CVE, npm dev-tooling), agent evals, Playwright, durable workflows, contract lint, and live AWS/deploy checks (`stages.deploy: false`, operator gate). The task-4.3 scratch file was moved outside the repo to the approved temp dir by the test stage (`git status` shows no scratch in the checkout; a harmless leftover in the temp dir with no repo impact).
