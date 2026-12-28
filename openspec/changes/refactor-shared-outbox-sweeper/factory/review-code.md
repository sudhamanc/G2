# Code review: refactor-shared-outbox-sweeper

**Verdict: PASS** (rework cycle 1 of 2 — R-1 resolved; AD-1 resolved; only the
advisory nit AD-2 remains open, non-blocking by director decision)

- Stage: `review-code` · Reviewer: code-reviewer · Run: `95d6aa9d-a9f7-4ba4-8a1c-41f8aa4fbd26` · Attempt: 1
- Implementation digest: `2ca9a81f66693eedfbccace34d6aacf93d0a452c16a3205c6aa5fe0f5fdf8d5d` (verified identical before and after review)
- Test run: `6bd5aaa6-d8d5-4c93-9cef-a10359aa0d6a:1` · Validation run: `d96a55ef-f9a1-4dca-ac01-7d2b8c55c3e6:1`
- Scope reviewed: the whole change (Phase A–D, section 8 residuals, tests, docs) at the new digest, plus the R-1 remediation and AD-1 docs fix since the previous review.

## Summary

Re-review after the R-1 remediation and the AD-1 docs fix. The implementation
is unchanged and remains sound: shared publish tail (`galaxy_common/outbox.py`),
validated SQL composers (`db.py`), ten emitter shims, the 12 Phase C + section 8
SQL migrations with byte-identical goldens, the guard with exactly two
allow-listed entries (zero tree violations), the convergence deltas, and the
untouched integration-hub ingress. No production or test `.py` file changed
since the AD-1 docs edit (mtime check; digest delta is docs-only).

- **R-1 (previous major, `m-3684`) is RESOLVED.** The Phase A build tasks
  1.1–1.4 now carry retro-verified, observed red→green evidence against the
  pre-Phase-A baseline `2b922140` (`6be65d8c~1`), recorded in `m-3714`, log
  entry 52, and the corrected `factory/test-report.md` § Build TDD evidence
  summary. I independently reproduced the red: baseline `test_sql_composition.py`
  fails collection with `ImportError: cannot import name 'SQL_IDENTIFIER_RE' from
  'galaxy_common.db'` (1.1/1.2) and baseline `test_common_outbox.py` fails with
  `ImportError: cannot import name 'outbox' from 'galaxy_common'` (1.4); the
  current tree is green (test_sql_composition 116, trailing-newline 1,
  test_common_outbox 35, py-common 475). For 1.3 the byte-identity golden is
  green on both trees by design (I confirmed: baseline selected 5 passed, current
  golden 1 passed); the distinguishing red is the documented temporary
  composition probe asserting `OutboxWriter`'s INSERT delegates to `insert_into`
  (baseline `events.py:300` is the f-string, current `events.py:327` calls
  `insert_into` — structurally verified). The "test-first exemption" framing is
  removed from the test report; the only recorded exemption is the evidence-only
  R-1 remediation (`changed=[]`, no code or behavior change). Thread `m-3684`
  verified and closed by the raiser.
- **AD-1 (previous advisory minor, `m-3683`) is RESOLVED.** `README.md` and
  `docs/demo/refactor-shared-outbox-sweeper.md` now describe
  `tests/repo/test_no_fstring_sql.py` (8 tests, tasks 4.1–4.3) and
  `tests/integration/test_shared_outbox_tail_contract.py` (7 tests, task 5.3) as
  delivered, with exact commands/counts; no stale "pending / not yet present /
  once the guard lands" wording remains. README's three Python blocks and the
  demo's two offline snippets execute; referenced paths/ADRs resolve.
- **AD-2 (nit, advisory, `m-3682`) remains open** by director decision
  (follow-up, non-blocking): `outbox.publish` docstring/README say "never raises"
  while a raising publisher factory propagates (design §5.3; matches the
  pre-migration canonical tails and satisfies the spec — publish or marking
  failures never raise). Wording precision only; no code change.

No new findings were introduced by the R-1 or AD-1 changes. All fresh checks at
digest `2ca9a81f…` are green.

## Findings status

| Id | Severity | Owner | Status |
|---|---|---|---|
| R-1 | major (previous cycle) | `backend-developer` | **Resolved** — retro red→green evidence reproduced and recorded; `m-3684` verified and closed |
| AD-1 | minor (advisory, previous cycle) | `tech-writer` | **Resolved** — docs updated (entry 51); `m-3683` closed |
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
- **Behavior preservation:** ten signature-identical emitter shims; repository mark copies/constants deleted from all ten; no leftover local publish tail (grep verified); production `mark_outbox_published` only in `galaxy_common/outbox.py` plus integration-hub importing the shared function; golden SQL assertions across the 12 repository groups and residuals; project-management `order_by` rejects hostile terms at composition time; integration-hub notification ingress untouched (`notifications.py` diff empty).
- **Convergence deltas match design §G:** orchestration emits `PublishFailures`; service-catalog's `OutboxSink` owns its binding from injected seams; model-registry keeps env-resolved `OUTBOX_TABLE`; product-catalog's single-row shim delegates `[row]`.
- **Guard (`tests/repo/test_no_fstring_sql.py`):** pure `find_violations` detector with synthetic positive/negative tests, SEC-TM-2 dynamic-`.join` refinement, documented accepted residual, exactly two commented allow-list entries, tree test green.
- **Tests:** canonical error-matrix suite + verbatim-relocated conditional-mark scenarios (10 registry tables, `EVIL`/`hostile` bound as params); deterministic cross-component integration suite (frozen sweeper clock, in-process fakes, no cloud calls/sleeps); tests assert observable behavior and derive expected values independently (captured-SQL goldens, fixed markers).
- **TDD evidence:** the Phase A retro verification was concrete, reproducible, and honestly documented (including the 1.3 nuance that the preservation golden is green on both trees and the red was established by a temporary composition probe).

## Verification performed (fresh, this assignment, at digest `2ca9a81f…`)

| Check | Result |
|---|---|
| `evidence digest refactor-shared-outbox-sweeper` before and after review | PASS — `2ca9a81f66693eedfbccace34d6aacf93d0a452c16a3205c6aa5fe0f5fdf8d5d` both times (matches assignment) |
| Baseline `2b922140` exists (`git rev-parse 6be65d8c~1`) and lacks `SQL_IDENTIFIER_RE` / `outbox.py`; baseline `events.py:300` f-string vs current `insert_into` at `:327` | PASS — confirmed |
| Independent reproduction of Phase A retro red in a temp copy (baseline src + current tests) | PASS — 1.1/1.2 `ImportError: cannot import name 'SQL_IDENTIFIER_RE' from 'galaxy_common.db'`; 1.4 `ImportError: cannot import name 'outbox' from 'galaxy_common'` |
| 1.3 byte-identity golden on baseline vs current (green on both by design) | PASS — baseline selected 5 passed; current golden 1 passed |
| `uv run pytest tests/repo tests/integration/test_shared_outbox_tail_contract.py -q` | PASS — 15 passed (8 + 7) |
| `uv run pytest packages/py-common/tests -q` | PASS — 475 passed |
| `uv run pytest services/<13 touched>/tests -q` | PASS — product-ordering 637, service-ordering 396, orchestration 568, inventory-sync 324, party-account 175, billing-bridge 204, product-catalog 360, model-registry 210, service-catalog 710, identity-access 138, integration-hub 374, notifications 260, project-management 817 (0 failed) |
| `uv run mypy --strict src` on all 14 touched packages | PASS — 14/14 clean |
| `uv run ruff check .` on touched workspaces | PASS — py-common + 12 services clean; `services/identity-access` 11 pre-existing `I001` (verified identical at HEAD; not introduced) |
| `cd packages/py-common && uv run ruff format --check .` | PASS — 39 files already formatted |
| `npx openspec validate refactor-shared-outbox-sweeper --strict` | PASS — valid |
| Documented example commands (README/demo) | PASS — `test_common_outbox.py` + `test_sql_composition.py` 151 passed; product-ordering repository + project-management repository 69 passed |
| README 3 Python blocks + demo 2 offline snippets execute | PASS — all run clean; demo outputs match documented expectations |
| AD-1 docs stale-wording grep (`pending / not yet present / once the guard lands / docs-stage checkout`) | PASS — none found; referenced paths/ADRs exist |
| No production/test `.py` newer than `packages/py-common/README.md` (AD-1 docs-only delta) | PASS — none |
| `factory/test-report.md` consistency: records current digest `2ca9a81f…`, R-1 retro evidence, exemption framing removed | PASS — verified |

Not re-run in this review (recorded in `factory/test-report.md` § Pre-existing findings, outside this change's scope): combined `tests/security` / root `tests` trees, dependency audits (`pip-audit` pillow CVE, `npm audit`), agent evals, Playwright, durable workflows, contract lint, and live AWS/deploy checks (`stages.deploy: false`, operator gate).
