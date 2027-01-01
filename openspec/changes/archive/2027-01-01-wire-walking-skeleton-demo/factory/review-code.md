# Code review (re-review): wire-walking-skeleton-demo

Verdict: **PASS** — 0 blocker, 0 major; advisory minors/nits only.
Reviewer: `code-reviewer` · Stage: `review-code` · Attempt 1 (re-review)
Run: `88bb86a1-6de6-4840-a22e-3f42b708979d`
Date: 2027-01-01

This re-review repeats the code review against the fresh frozen-tree test
receipt after the previous review's BLOCKED-on-evidence verdict (run
`439b7b57-d153-4158-abcf-62eeec266e19`, content verdict PASS). The evidence
blocker is resolved: the current implementation digest equals the assigned
digest and the test receipt's digest, stable before and after this review.
The implementation code, tests (except the R-2 docstring) and docs (except the
R-3 wording) did not change; the advisory follow-up changes were re-verified.

## Evidence digest / test receipt

| Item | Value |
|---|---|
| Assigned digest = current `evidence digest wire-walking-skeleton-demo` before review | `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9` |
| `evidence digest wire-walking-skeleton-demo` after review | `cb4b43e54ef294bf623e72967d85f6b9ed2dc2aab90f6d396372309ac8aa89e9` (unchanged; this report is under `openspec/changes/**`, excluded from the digest) |
| Test receipt (testRun) | `76e2644e-b374-456b-9258-6779c76c1c71:1` — ledger row: stage `test`, status `PASS`, digest `cb4b43e5…`, parent `189c06b8-4668-460f-8fb1-4f6fec870c32:1` |
| Validation receipt | `189c06b8-4668-460f-8fb1-4f6fec870c32:1` (current) |
| Prior stale pair (superseded) | testRun `8540cd32-2893-4efc-ba01-af929b751ee4:1`, digest `6e2dca75…` — bound to the pre-merge `e0d22fb7` checkout state; superseded by the frozen-tree re-test |

The ledger also records `a4094b2f-7f2e-4308-93af-5a4199656f6e:1` (test PASS,
same digest `cb4b43e5…`); the final frozen-tree receipt is `76e2644e-…:1`
(log entry 31), which this review cites. The digest matched the assignment
before the review and stayed identical after the review.

## Changes since the previous review (verified)

- `openspec/changes/wire-walking-skeleton-demo/factory/test-report.md` (mtime
  04:21): R-1 count corrected to 139 unique documented PASS names (146 PASS
  lines, 138 default + hold); R-6 collection-effect section (1334/20 vs
  1031/26, id-set 0 lost / 303 gained, 20 pre-existing errors listed by file
  and missing module); R-8 Powertools warning note; line 5 stale hard-coded
  digest replaced by a pointer to the factory handoff receipt.
- `tests/integration/test_walking_skeleton_demo.py` (04:19): R-2 budget test
  docstring updated to the post-fix expectation; assertion body unchanged
  (`second_count <= 90`).
- `docs/demo/wire-walking-skeleton-demo.md` (04:18) and
  `docs/runbooks/walking-skeleton-demo.md` (04:18): R-3 dry-run outputs-file
  requirement, both command forms and the exit-2 case documented; runbook §10
  recorded results updated.
- **Nothing else changed:** implementation sources, tests (other than the R-2
  docstring), `scripts/demo-walking-skeleton.py`, `tests/conftest.py`, Studio
  sources/tests and the contracts are at their previous mtimes (≤ 04:10, code
  ≤ 03:50:52); HEAD is `ac0f258c`; protected paths (`contracts`, `services`,
  `packages`, `infra/lib`, `infra/bin`, `docs/adr`, `docs/architecture`,
  `CHANGELOG.md`) are unchanged. No merge of main was performed.

## Findings

No blocker or major finding. R-1, R-2, R-3, R-6 and R-8 are resolved/verified;
R-4, R-5 and R-7 remain recorded advisory nits and do not block PASS.

| Id | Severity | Owner | File:line | Problem | Status / resolution |
|---|---|---|---|---|---|
| R-1 | minor (advisory) | `test-engineer` | `openspec/changes/wire-walking-skeleton-demo/factory/test-report.md:18-26,97,267-268` | Report claimed 129 unique documented PASS names; measured 139 (146 PASS lines; 138 default + hold). | **Resolved and verified.** Report now states 139 (138 default + hold); my prior falsification measured 138 of 139 in the default run and the 139th in the hold test; entry counts 169/168 and budgets 105/87 unchanged. |
| R-2 | minor (advisory) | `test-engineer` | `tests/integration/test_walking_skeleton_demo.py:2142-2152` | Budget test docstring still described D-1 as failing at ~110 requests. | **Resolved and verified.** Docstring now states the post-fix expectation (87 re-run, 105 first, registration 30) and keeps the unchanged `<= 90` assertion; pytest re-run passes. |
| R-3 | minor (advisory) | `tech-writer` | `docs/runbooks/walking-skeleton-demo.md:72,85-109,346-349`; `docs/demo/wire-walking-skeleton-demo.md:23-26,80-83,115,124-137` | Dry-run documented as "safe anywhere"/exit 0 without explaining that it still loads the outputs file. | **Resolved and verified.** Both docs now state the outputs-file requirement, show the default-path and `--outputs <path> --dry-run` forms, and record no-outputs as exit 2 with `BLOCKED — outputs file not found`. Re-ran: no outputs → exit 2 with that message; `--outputs /tmp/cdk-outputs.test.json` → exit 0 with 18 keys / 2 integration systems / 12 mappings; summary matches. |
| R-4 | nit (advisory) | `devops-engineer` | `scripts/demo-walking-skeleton.py:732` | `wait_until` has no caller (`_poll_until` supersedes it). | Recorded advisory; no code change made. Does not block PASS. |
| R-5 | nit (advisory) | `frontend-developer` | `apps/studio/src/lib/auth/config.ts:57`, `apps/studio/src/lib/api/clients.tsx:52` | `eventHubApiBaseUrl` / `eventHub` typed optional vs design's required `StudioEnv.eventHubApiBaseUrl: string`; behaviour fails safe. | Recorded advisory; no code change made. Does not block PASS. |
| R-6 | minor (advisory) | `test-engineer` | `tests/conftest.py`; `factory/test-report.md:151-214` | Hook purges only same-basename `test_*` modules but also changes collection of pre-existing same-basename suites. | **Resolved as documented and spot-checked.** Report section records with 1334 tests / 20 errors vs without 1031 / 26, `ids(without) − ids(with) = ∅` (0 lost), 303 gained across the 6 same-basename modules (12+8+33+144+17+89), and the 20 remaining pre-existing errors (fpdf 15, jsonata 3, inventory_sync 1, durable SDK 1) as a follow-up (owner devops-engineer). I re-computed the saved collection id sets: 1334 vs 1031, lost 0, gained 303, per-module counts exactly match. The human decision to keep the general purge is recorded. |
| R-7 | nit (advisory) | `devops-engineer` | `scripts/demo-walking-skeleton.py` | `ruff format --check` would reformat the script; `ruff check` passes; no ruff-format config and pre-existing scripts are also unformatted. | Recorded advisory; consistency only, no change. Does not block PASS. |
| R-8 | nit (advisory) | `test-engineer` | `tests/integration/test_walking_skeleton_demo.py`; `factory/test-report.md:135-140` | Integration suite emits 19 Powertools `UserWarning`s from the delivered event-hub handler under the WSGI harness. | **Addressed by documentation (verified).** Report now records the 19 warnings as expected in the harness context (no Lambda context registered), not suppressed; still 19 warnings, 0 failures. |

Note (not a finding): the test-report header still reads `Run: 2027-01-01T08:54:28Z
· e0d22fb7`, which is the original D-1 re-test context (run `8540cd32`); the
accepted receipt (`76e2644e`, digest `cb4b43e5…`) is recorded by the factory
handoff and log entry 31. The stale hard-coded digest line was deliberately
replaced with a pointer to the handoff, so the report itself no longer claims a
digest.

## Scope reviewed

All changed implementation/test/doc files are inside row 9's `Writes`:
`apps/studio/**` (11 modified, 7 new files), `scripts/demo-walking-skeleton.py`,
`tests/conftest.py`, `tests/{contract,integration,security}/test_walking_skeleton_demo.py`,
`tests/e2e/walking-skeleton-demo.spec.ts`,
`docs/demo/wire-walking-skeleton-demo.md`, `docs/runbooks/walking-skeleton-demo.md`.
This re-review re-confirmed the full diff is unchanged from the previously
reviewed state except the four files listed above. `.opencode/agents/*` are
generated factory agent files (excluded from the implementation digest, not
feature code). Change records and board messages are excluded from the digest.

## What was done well

- **Studio dead-letter view:** state precedence as designed (role gate → not
  configured → loading → 403 → detail 404 → error → empty → list+detail);
  fail-closed `RoleGate` (zero reads on a miss); unconfigured path disables both
  queries and renders only the notice (no fabricated empty list); generated
  event-hub client only (no hand-written fetch); trimmed id only as
  `params.path.id`; body rendered as a React text node in `<pre>` with no
  `dangerouslySetInnerHTML` and no link derived; event type only from
  `body.detail.type` with `Unknown event type`; redrive via `ConfirmAction`
  with one `Idempotency-Key` per dialog instance (reused after refusal/network
  failure, rotated after success), no body, invalidation of both query keys on
  every settle, refusal banner not the detail not-found; `FALLBACK_POLL_MS`
  (30 000) on both queries; axe WCAG 2.2 AA coverage.
- **Vite dev proxy:** https-only execute-api us-east-2 target, no userinfo/path/
  query/hash, unset/blank = no proxy, invalid = fail fast; loopback
  `127.0.0.1:5174` with `strictPort`, `changeOrigin: true`, `secure: true`, no
  rewrite/configure; proxy env absent from `apps/studio/src` and `dist/`;
  `VITE_EVENT_HUB_API_BASE_URL` semantics (`''`/unset not configured, `/`
  same-origin, runtime-config override).
- **Demo script:** stdlib-only with lazy boto3; URL guards; in-memory-only
  secrets and redacted body summaries; callback-hmac describe-only; fresh
  `X-Correlation-Id` per request and `Idempotency-Key` on commands; two-path
  CPQ template write restored after the refusal leg and in `finally`; resilient
  `restore_all` with `RESTORE FAILED` and exit 1; D-1 fix (in-hand observation
  evaluated first, deadline-sized cadences; 87 re-run / 105 first run; 169/168
  entries, 0 FAIL).
- **Tests:** contract payloads derived from the script's dry-run document and
  schemas resolved from `contracts/` (validator rejects unknown keywords,
  non-vacuity checks); integration over the delivered event-hub WSGI handler
  with moto idempotency table and fake clock; security V-1..V-9 with planted
  samples and protected-path check; Playwright spec skips cleanly (19 skipped).
- **Docs:** match the delivered code (routes, flags, test ids, exit codes,
  budgets, D9 two legs, hosted Studio not-configured notice until row 33,
  local Studio via Vite proxy, no-live ≤ 30 s refresh, pending leg 5/perf,
  carry-forwards rows 19/33/24) and now correctly state the dry-run outputs
  requirement; no secret values.

## Claims checked (re-confirmation)

1. **TDD exemptions 2.1–2.5:** script coverage is in test-engineer 4.2–4.4 and
   covers stages, budgets, exit codes, probe, dead-letter leg, restore and
   redaction; only the live adapters remain operator-gated. **Accepted.**
2. **D-1 fix:** root cause at `scripts/demo-walking-skeleton.py:2461`; measured
   re-run 87 / first run 105; 169 default / 168 re-run check entries; covering
   test assertion unchanged (`<= 90`) and passing. **Verified.**
3. **`tests/conftest.py`:** mechanism limited to same-basename `test_*` modules;
   measured effect 1334/20 vs 1031/26, 0 ids lost, 303 gained (per-module
   counts match the report), 20 pre-existing errors documented as follow-up.
   **Verified, documented per the human decision.**
4. **Studio dead-letter view:** all listed properties verified against code and
   the 467 passing Studio tests. **Verified.**
5. **Vite proxy / env semantics:** all verified against `vite.proxy.ts`,
   `vite.config.ts`, `config.ts`, `clients.tsx`, tests and the built `dist/`.
   **Verified.**
6. **Docs:** every documented fact matches the code; R-3 corrected and
   re-verified by running the dry-run with and without an outputs file. **Verified.**
7. **Tests quality:** S1–S17 traceability to named passing tests; changed
   Studio files ≥ 83.33% lines (App 100, clients 94.2, config 100, roles 83.33,
   router 100, RootLayout 98.92, DeadLetterScreen 99.68, deadLetterFormat 100,
   deadLetterQueries 88.23, vite.proxy 100); gated Playwright 19 skipped; no
   real sleeps in the integration harness. **Verified.**
8. **Scope:** all feature files inside row 9 `Writes`; protected paths empty;
   no contract/service/infra/architecture/CHANGELOG change. **Verified.**
9. **Standards (§8.5/§8.1/§8.6):** strict TS, lint/typecheck/build clean, no
   `any`/`eslint-disable`/TODO in new modules, generated client only, no secrets
   in code/logs/tests/docs, accessibility per `galaxy-ui`. **Verified.**

## Checks performed in this re-review

| Check | Result |
|---|---|
| `evidence digest wire-walking-skeleton-demo` before review | `cb4b43e5…` — equals the assigned digest and the test receipt digest **PASS** |
| `evidence digest wire-walking-skeleton-demo` after review | `cb4b43e5…` — unchanged **PASS** |
| Latest `test` ledger rows (`76e2644e-…:1`, `a4094b2f-…:1`) | `PASS`, digest `cb4b43e5…`, parent `189c06b8-…:1` **PASS** |
| `uv run pytest tests/integration/test_walking_skeleton_demo.py tests/contract/test_walking_skeleton_demo.py tests/security/test_walking_skeleton_demo.py -q` | **PASS** — 136 passed (contract 14, integration 33, security 89), 19 warnings (R-8 documented), 0 failed |
| `npm --prefix apps/studio run test` | **PASS** — 20 files, 467 passed |
| `npm --prefix apps/studio run lint` | **PASS** (exit 0) |
| `npm --prefix apps/studio run typecheck` | **PASS** (exit 0) |
| `npm --prefix apps/studio run build` | **PASS** (exit 0) |
| `npx openspec validate wire-walking-skeleton-demo --strict` | **PASS** ("Change 'wire-walking-skeleton-demo' is valid") |
| `uv run ruff check scripts/demo-walking-skeleton.py tests/conftest.py tests/{contract,integration,security}/test_walking_skeleton_demo.py` | **PASS** ("All checks passed!") |
| `npx playwright test tests/e2e/walking-skeleton-demo.spec.ts` (gate env unset) | **PASS** — 19 skipped, exit 0 |
| Conftest collection id-set spot-check (saved `--collect-only` outputs, `-p no:cacheprovider`) | **PASS** — with 1334 / without 1031; lost 0; gained 303 (12+8+33+144+17+89), matching report |
| Dry-run without outputs file (`--dry-run --run-id demo1`) | exit `2`, `BLOCKED — outputs file not found…` — matches updated docs |
| Dry-run with `--outputs /tmp/cdk-outputs.test.json --run-id demo1` | **PASS** — exit 0, 18 keys, 2 integration systems, 12 mappings; summary matches docs |
| Advisory fixes re-read (R-1 report count, R-2 docstring, R-3 docs, R-6 report section, R-8 note, line 5 digest pointer) | **PASS** |
| Changed-files check (mtimes + `git status`) | **PASS** — only the four listed files changed since the prior review; HEAD `ac0f258c`; protected paths empty |
| Board inbox `threads --open --to code-reviewer --change wire-walking-skeleton-demo --run 88bb86a1-…` | **PASS** — none |

## Board

- Replied to `m-5357` (test-engineer review request) with the PASS outcome,
  digest `cb4b43e5…` and testRun `76e2644e-…:1`.
- Replied in-thread verifying the resolved advisories R-1 (`m-5373`), R-2
  (`m-5376`), R-3 (`m-5374`), R-6 (`m-5380`) and R-8 (`m-5378`).
- Posted the `review-code` PASS status on the board.
- R-4, R-5 and R-7 remain open advisory nits (non-blocking, non-actionable).
