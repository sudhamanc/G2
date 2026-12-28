# Code review: add-factory-command-center

Verdict: **PASS** (advisory findings only — no blocker or major)

Review against receipt: validationRun `41c3ebf3-aecd-4b79-ad48-f9096b9a3601:1`, testRun `d7e48a6a-1798-4077-937b-db14b2f897bd:1`, implementation digest `556202858b61a8d4d124348da35b1cb856905e029721b893793ac7c7b7218c5c` (verified identical before and after this review). Review-request m-4225 answered. Security re-review (SEC-1/SEC-2) is the parallel security-reviewer's verdict; this review confirms the fixes are present and regression-tested but does not replace that verdict.

## Summary

The delivered command center implements all six requirements and 14 scenarios of `specs/factory-command-center/spec.md` as designed. The test-1 fix (change state pill in Threads/Agents/Insights) is correct, behavior-tested and wired through a clean pure module (`scripts/board/rows.mjs`); the test-3 fix removes the dead `nextId` helper; the test-2 typing changes are casts only with assertions unchanged. The SEC-1 loopback bind and remoteAddress check, and the SEC-2 allocation lock plus exclusive-create retry, match the threat model. Gates re-verified in this checkout: board suite 16/16 (exit 0, 93.29% lines), rows unit 4/4 (rows.mjs 100% lines), documented tsc exit 0, ESLint no-undef/no-unused-vars exit 0, `npx openspec validate --strict` valid. Remaining risk is documentation accuracy (stale demo verification numbers) and contract completeness (undocumented error codes), both advisory.

## Findings

| Id | Severity | File:line | Problem | Why it matters | Suggested fix | Owner |
|---|---|---|---|---|---|---|
| rev-1 | minor (advisory) | `contracts/openapi/factory-board.yaml:57-97` | The implementation contract under-documents status codes the handlers actually return and `design.md:89` mandates. `/api/controls` lists 202/409/503 but `scripts/board-ui.mjs:164` can return `400` (`problem(e.message === 'invalid' ? 400 : 409, …)`); `/api/post` lists 200/400 but `write()` returns `409` for a changed or invalid worktree (`scripts/board-ui.mjs:26,32`); `/api/lifecycle` lists 200/403 but can return `409` (thread changed, `:38`) and `400` (message required, `:58`). | `design.md` requires routes be documented in the implementation contract before handlers; clients or contract tests derived from the file miss these error paths, and the design's stated `400 invalid` for controls is invisible in the contract. | Add the returned codes to the three paths (`400` to controls/post/lifecycle as applicable, `409` to post/lifecycle), re-lint with Redocly. | devops-engineer |
| rev-2 | minor (advisory) | `docs/demo/add-factory-command-center.md:277-279` | The demo doc's closing verification line cites the docs-stage run ("13 passed, 91.69% line coverage") instead of the final receipt (16 passed, 93.29% lines, digest `55620285…`). | The handoff and exit criteria key docs/demo accuracy to the fresh receipt; a reader following the demo today sees numbers that no longer match any runnable state. | Update the line to the final receipt numbers (or drop the counts and point at `factory/test-report.md`). | tech-writer |
| rev-3 | nit (advisory) | `docs/demo/add-factory-command-center.md:158-160` | Hard-coded live counts ("72 cards = 68 roadmap changes + 4 outside") drift as the repository evolves; the spec's Reconcile scope scenario is fixture-based (66 + 1 = 67 in `tests/board/state.test.mjs:22-28`). | Exact live counts in a permanent doc go stale silently and can be mistaken for the spec fixture. | Label as "at time of writing" or state the rule without exact counts. | tech-writer |

Tracked follow-up, not a new finding: the staged duplicate `openspec/changes/add-factory-command-center/factory/security-regression.test.mjs` remains for maintainer removal (already reported in `tasks.md` Workflow follow-up and `factory/test-report.md`); deletions are refused in-handoff, so it stays until a maintainer removes it.

## Verification performed (this checkout, this assignment)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before/after review | `software-factory.mjs evidence digest add-factory-command-center` | PASS — `55620285…` before and after, matches assigned digest |
| Board suite | `node --test --experimental-test-coverage tests/board/*.test.mjs` | PASS — 16 passed, 0 failed, 0 skipped, exit 0, 93.29% lines |
| Rows unit suite | `node --test --experimental-test-coverage scripts/board/app.test.mjs` | PASS — 4 passed, `rows.mjs` 100.00% lines |
| Strict change validation | `npx openspec validate add-factory-command-center --strict` | PASS — valid |
| JS type check | documented `tsc --allowJs --checkJs …` over the 18 files incl. `rows.mjs`, `app.test.mjs` | PASS — exit 0 |
| Lint gate | ESLint 9 `--no-config-lookup --rule no-undef/no-unused-vars` with node+browser globals over the 20 files | PASS — exit 0 |
| Spec conformance | line-by-line check of 6 requirements / 14 scenarios against `tests/board/*` and the traceability matrix; six-view assertion asserts both the change name and `Verifying` per view with an aggregated failure list (not weakened) | PASS |
| test-1 fix | `scripts/board/rows.mjs` `stateOf/statePill` precedence (Paused text override; archived green, Blocked red, issue/Verifying amber, else blue) matches the pre-refactor `status()` in `app.mjs`; `threadRow/runRow/changeLink` wired into Threads, Agents, Insights, audit and observation rows; unknown change renders no pill (unit-tested) | PASS |
| test-3 fix | `nextId` absent from `scripts/factory-board.mjs`; ESLint clean | PASS |
| SEC-1/SEC-2 fixes present | `serve()` binds `127.0.0.1` + `::1` only; handler rejects non-loopback `remoteAddress` before the Host check; `withAllocationLock` (atomic mkdir in git common dir, 10 s steal, 5 s deadline) + `saveMessageUnique` `wx` retry; residual race documented; `tests/board/security-regression.test.mjs` 3/3 | PASS (verdict remains security-reviewer's) |
| Contract conformance | `contracts/openapi/factory-board.yaml` vs handlers in `scripts/board-ui.mjs` | FAIL → finding rev-1 (minor, advisory) |
| Docs/demo accuracy | `docs/runbooks/factory-command-center.md`, `docs/demo/add-factory-command-center.md` vs receipt and code | FAIL → findings rev-2/rev-3 (minor/nit, advisory) |
| TDD red-phase claim (test-1) | not independently reproducible (historical); the landed tests are behavior-based and currently pass | noted, no finding |

## What was done well

- The test-1 fix extracts a pure, DOM-free `rows.mjs` shared by browser and Node tests, with 100% line coverage and behavior-based unit tests (state pill precedence, unknown-change omission) rather than implementation-coupled mocks.
- The six-view pending-verification assertion checks both the change name and the `Verifying` state in every view and fails with a per-view list — it pins the scenario instead of weakening it.
- SEC-1 enforces locality at the socket (`remoteAddress`) before the spoofable `Host` header, and SEC-2 serialises allocation with a best-effort lock plus exclusive-create retry while honestly documenting the residual race.
- Digest stability across the suite and this review; the test report corrects its own earlier server-suite count and records the SKIP (expired `aws-toolkit` login) instead of hiding it.