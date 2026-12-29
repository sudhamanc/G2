# Test report: add-factory-command-center

Verdict: **PASS**
Validation receipt: `41c3ebf3-aecd-4b79-ad48-f9096b9a3601:1`
Implementation digest: `556202858b61a8d4d124348da35b1cb856905e029721b893793ac7c7b7218c5c`
Run: 2026-12-28T21:03:12Z · `8279584e` (branch `change/add-factory-command-center`)

Task 6.2 re-test after the test-1..test-4 fixes. **PASS**: the full board suite passes 16/16 (including the six-view pending-verification assertion and `security-regression.test.mjs` 3/3), `scripts/board/app.test.mjs` passes 4/4 (`rows.mjs` 100% lines), the documented ESLint and tsc commands exit 0, `npx openspec validate add-factory-command-center --strict` and Redocly approve, and Node line coverage is 93.29% (Chromium `app.mjs` 1093/1202 nonblank lines, 90.93%). All 14 scenarios and 5 review-focus items map to passing tests. `test-1`..`test-4` are verified fixed and closed (m-4184 and m-4185 verified and closed by the raiser; m-4202 answered and marked fixed; `validate-spec-1` closed after `design.md` reconciliation). Implementation digest was identical before and after the suite. Security re-review and code review are pending the next stage against this receipt (review-request m-4225).

## Traceability

| Capability | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| factory-command-center | Consistent operational state | Verification follows deployment | `tests/board/state.test.mjs` › Verification follows deployment; `tests/board/browser.test.mjs` › Desktop and mobile command center… (Overview hero `Verifying`, change detail next action / request / last report, history `deploy · devops-engineer` PASS, six-view pending assertion); `scripts/board/app.test.mjs` › thread/run row and change-link state pill | PASS — all six views (Overview, Kanban, Project Plan, Threads, Agents, Insights) show `Verifying`; 375px viewport loop and Chromium coverage assertion also execute and pass |
| factory-command-center | Consistent operational state | Reconcile scope | `tests/board/state.test.mjs` › Reconcile scope | PASS |
| factory-command-center | Safe conversations | Colliding roots | `tests/board/state.test.mjs` › Colliding roots and review lifecycle; `tests/board/server.test.mjs` › Cross-worktree writes, review permissions and conditional reads | PASS |
| factory-command-center | Safe conversations | Review lifecycle | `tests/board/state.test.mjs` › Colliding roots and review lifecycle; `tests/board/server.test.mjs` › Cross-worktree writes, review permissions and conditional reads | PASS |
| factory-command-center | Navigable stable workspace | Refresh and reconnect | `tests/board/browser.test.mjs` › Desktop and mobile command center… (offline `Stale`, draft/focus/scroll preserved, 375px); `tests/board/server.test.mjs` › Cross-worktree writes… (conditional 304) | PASS |
| factory-command-center | Evidence-based planning | Change an assumption | `tests/board/state.test.mjs` › Change an assumption; `tests/board/browser.test.mjs` › timeline, critical path and forecast journey | PASS |
| factory-command-center | Evidence-based planning | Incomplete dependency evidence | `tests/board/state.test.mjs` › Incomplete dependency evidence, alphanumeric ranges and cycles | PASS |
| factory-command-center | Live workload and observability | Investigate a run | `tests/board/server.test.mjs` › Investigate a run and incomplete telemetry; `tests/board/browser.test.mjs` › trace waterfall | PASS |
| factory-command-center | Live workload and observability | Incomplete telemetry | `tests/board/server.test.mjs` › Investigate a run and incomplete telemetry; `tests/board/activity.test.mjs` › Distinguish estimates and provider records during telemetry outages; `tests/board/browser.test.mjs` › unavailable usage | PASS |
| factory-command-center | Live workload and observability | Recover historical factory sessions | `tests/board/activity.test.mjs` › Recover historical factory sessions across pages without leaking unrelated project data; `tests/board/browser.test.mjs` › session history and model breakdown | PASS |
| factory-command-center | Live workload and observability | Distinguish estimates and provider records | `tests/board/activity.test.mjs` › Distinguish estimates and provider records during telemetry outages; `tests/board/browser.test.mjs` › `Estimated $1.2500` / `Reported $0.0000` | PASS |
| factory-command-center | Acknowledged operator controls | Pause and resume | `tests/board/server.test.mjs` › Pause and resume, retry once and reject unsupported actions; `tests/board/browser.test.mjs` › pause/resume through HTTP and CLI | PASS |
| factory-command-center | Acknowledged operator controls | Retry once | `tests/board/server.test.mjs` › Pause and resume, retry once and reject unsupported actions; `tests/board/browser.test.mjs` › retry, dispatch once, replay refused | PASS |
| factory-command-center | Acknowledged operator controls | Reject unsupported actions | `tests/board/server.test.mjs` › Pause and resume, retry once and reject unsupported actions (stale attempt, missing runner, deploy stage, exhausted budget); `tests/board/server.test.mjs` › Cross-worktree writes… (foreign origin 403, unauthorized lifecycle 403) | PASS |

### Review-focus items (tasks.md)

| Review-focus item | Test / evidence | Result |
|---|---|---|
| Verification pending in every view (validate-spec-2) | `tests/board/browser.test.mjs` six-view assertion (kept as written); `scripts/board/rows.mjs` `stateOf`/`statePill` via `threadRow`/`runRow`/`changeLink` wired into `scripts/board/app.mjs`; `scripts/board/app.test.mjs` 4/4 | PASS — Overview, Kanban, Project Plan, Threads, Agents and Insights all show `Verifying` after the deploy PASS with the final test outstanding; no narrower wording recorded |
| One entry point and one ledger (validate-spec-1) | `design.md` reconciled (log §9 hld PASS): shared project-CLI dashboard at localhost:4711 with `.factory/state/` as the single local entry point and control ledger; in-repo `board:ui`/`<gitdir>/factory-board` recorded as historical/legacy inspection-only, never both; docs-stage recorded round trip on the shared dashboard (`factory/log.md` §7, m-4152) | PASS — `test-4` closed |
| LAN peer spoofing `Host: localhost` (SEC-1) | `tests/board/security-regression.test.mjs` › SEC-1: a ::-bound board refuses a LAN peer even with a spoofed Host header; SEC-1: serve() binds loopback only — LAN peers are refused at the socket | PASS |
| Two worktrees posting at once (SEC-2) | `tests/board/security-regression.test.mjs` › SEC-2: concurrent posts from different worktrees mint distinct ids | PASS (12 concurrent posts, 12 distinct ids) |
| Missing telemetry or price | `tests/board/server.test.mjs` › Investigate a run and incomplete telemetry; `tests/board/activity.test.mjs` › Distinguish estimates and provider records during telemetry outages | PASS (secret sentinel absent; unavailable/partial shown) |

## Suites

`node --test --experimental-test-coverage tests/board/*.test.mjs` (Node v26.8.1, macOS Playwright Chromium headless shell), run 2026-12-28T21:03:12Z: **16 passed, 0 failed, 0 skipped** (24.8 s, exit 0).

| Suite | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|
| `tests/board/activity.test.mjs` | 2 | 0 | 0 | ~0.01 s |
| `tests/board/browser.test.mjs` | 1 | 0 | 0 | 24.8 s |
| `tests/board/security-regression.test.mjs` | 3 | 0 | 0 | 0.48 s |
| `tests/board/server.test.mjs` | 5 | 0 | 0 | 1.05 s |
| `tests/board/state.test.mjs` | 5 | 0 | 0 | ~0.01 s |
| **Total** | **16** | **0** | **0** | **24.8 s** |

- Corrected count: `tests/board/server.test.mjs` has **5** tests (the earlier report's row said 4; the suite total remains 16 = 2 + 1 + 3 + 5 + 5).
- `node --test --experimental-test-coverage scripts/board/app.test.mjs`: **4 passed, 0 failed** (0.08 s, exit 0); `scripts/board/rows.mjs` 100.00% lines (branches 64.71%, functions 92.31%).
- `tests/board/browser.test.mjs` runs to completion: full journey, six-view pending-verification assertion, 375px viewport loop and Chromium coverage assertion (1093/1202 nonblank lines, 90.93%) all pass. No failures and no flaky tests.
- `tests/board/security-regression.test.mjs` was landed from m-2367 as a byte-identical copy of the staged file; its only later change is the test-2 typing-only JSDoc/cast annotations. Assertion count 11 before and after; test names unchanged. The staged copy at `openspec/changes/add-factory-command-center/factory/security-regression.test.mjs` remains unedited and is reported for maintainer removal.
- Assertion integrity: `tests/board/server.test.mjs` 44 assert calls (unchanged from HEAD); `tests/board/security-regression.test.mjs` 11 (matches staged copy); `tests/board/browser.test.mjs` 17 (10 at HEAD plus the task-6.2 assertions, none removed). Test names unchanged.

### Module inventory

- **New:** `scripts/board/rows.mjs` — pure row markup shared by the browser and Node (`esc`, `title`, `date`, `pill`, `link`, `line`; `stateOf`, `statePill`, `threadRow`, `runRow`, `changeLink`); served through the board-ui assets allowlist (`scripts/board-ui.mjs:14`). `scripts/board/app.test.mjs` — 4 unit tests covering Threads/run row state pills, the session-history change link and unknown-change omission.
- **Changed since the previous receipt:** `scripts/board/app.mjs` (Threads, Agents and Insights rows render the change state via `rows.mjs`), `scripts/board-ui.mjs` (rows.mjs asset; `DualServer` typedef and `RequestListener` cast for `serve()`, binding unchanged at 127.0.0.1 + ::1), `scripts/factory-board.mjs` (unused `nextId` removed), `tests/board/{security-regression,browser,server}.test.mjs` (test-2 typing annotations only), `design.md` (entry point and ledger reconciled).

## Coverage

`node --test --experimental-test-coverage` (final run): combined **93.29%** lines (branches 74.36%, functions 86.07%) — ≥ 80% on the changed board tooling.

| Package / file | Lines % | Notes |
|---|---|---|
| `scripts/` board tooling (aggregate, Node-measured) | 93.29% | threshold 80% met |
| `scripts/board/state.mjs` | 96.80% | uncovered 58-60, 196-197, 210-212 |
| `scripts/board/plan.mjs` | 100.00% | |
| `scripts/board/metrics.mjs` | 100.00% | |
| `scripts/board/control.mjs` | 100.00% | |
| `scripts/board/activity.mjs` | 86.44% | uncovered 100-116 |
| `scripts/board/telemetry.mjs` | 81.75% | uncovered 80-90, 116-135 (credential path not mocked into coverage) |
| `scripts/board/rows.mjs` | 100.00% | measured by `scripts/board/app.test.mjs`; branches 64.71% |
| `scripts/board-ui.mjs` | 97.45% | uncovered 225-226, 236, 271-274 |
| `scripts/factory-board.mjs` | 90.46% | branches 38.73% |
| `scripts/factory-gate.mjs` | 78.95% | **pre-existing** below the 80% file threshold; uncovered 17-24 (watch lease loop), unchanged by this change |
| `scripts/board/app.mjs` (browser) | 90.93% | Chromium profiler: 1093/1202 nonblank lines; in-test assertion passes |

## Operational evidence

- **Local-only change**: no cloud infrastructure, product contracts, events or dependency manifests changed; cloud synth/deploy do not apply. Tests use disposable Git repositories, temp directories, a local HTTP server, real CLI processes and fixture telemetry; no live board messages or runs are modified.
- **Measured paths**: board suite 24.8 s including Chromium startup; SEC-2 12 concurrent posts across two worktrees in ~0.35 s minting 12 distinct ids; SEC-1 socket probes 0.06–0.08 s each; server suite 1.05 s; rows unit suite 0.08 s. Prior release evidence (2026-12-13) measured a 583,157-byte local snapshot and a conditional 304 with 0 body bytes.
- **Invalid and unauthorized requests (covered)**: missing session → 401; foreign `Origin` → 403; unauthorized lifecycle close → 403; stale reply → 409; invalid/duplicate scope run start → 400/409; control actions refused for stale attempt, missing runner (503 reason `Runner unavailable`), prohibited deploy stage and exhausted retry budget; duplicate dispatch refused after gate reopen; LAN peer with spoofed `Host` on a `::` bind → 403 `Local access only` with no session token, and `serve()` binds `127.0.0.1`/`::1` only so LAN peers are refused at the socket.
- **Duplicate delivery, retry bounds and recovery**: control receipts replay idempotently (`dispatched` retained after gate reopen); one reserved retry per attempt; no automatic deploy retry; offline → `Stale` and online → fresh data with draft, focus and scroll preserved; conditional snapshot 304 with no body.
- **Bounded telemetry**: trace reads are capped at eight pages of 500 observations, cached 60 s, filtered to `source=factory`; secret sentinel absent; unavailable pricing shows `Unavailable`, never fabricated zero.
- **Missing evidence — live integration (SKIP)**: the live Langfuse trace read through the board telemetry provider with the `aws-toolkit` profile was not re-run in this stage. The AWS login session is expired (`idToken` expired 2026-12-27T20:57:49Z; renewal with `aws login --profile aws-toolkit` is a human action). The docs stage recorded the same expiry and observed the documented 503/unavailable path (m-4152). Unit/browser tests cover the unavailable-telemetry behaviour with fixture data. No cloud deploy applies.
- **Exclusions**: invalid trace filter (400), unknown route (404) and >32 KB request body (400) guards are implemented in `scripts/board-ui.mjs` but not directly exercised by the board suite. The live 4711 dashboard operator round trip is docs-stage recorded evidence (m-4152), not repeated here.
- **Environment notes**: the tracing plugin dependencies were installed by the build fix (gitignored `.opencode/plugins/galaxy-factory-tracing/node_modules`, documented runbook setup step; resolves the `credentials.ts` TS2307). A gitignored `.venv/` remains from an earlier offline `uv` probe; it is untracked and not part of the change (maintainer may remove it).

## Defects

| Id | Severity | Scenario | Repro command | Expected | Observed | Suspected file | Root-cause hypothesis | Owner | Status |
|---|---|---|---|---|---|---|---|---|---|
| test-1 | major | Consistent operational state › Verification follows deployment — "every view shows verification pending" (validate-spec-2) | `node --test tests/board/browser.test.mjs` | With a deploy PASS and final tests outstanding, all six views show pending verification (`Verifying`) for `add-intake-routing-and-agreement` | Prior receipt: Threads, Agents and Insights showed the change without its state; Overview, Kanban and Project Plan passed | `scripts/board/app.mjs` (`threadRow`, `traceList`, `agents()`, `runRow`), `scripts/board/rows.mjs` | Only `change(c)` rendered `status(c)`; Threads/Agents/Insights row builders never rendered `status(card(change))` | devops-engineer | **Closed** — fixed by `scripts/board/rows.mjs` plus `app.mjs` wiring; six-view assertion passes (16/16); m-4184 verified and closed by raiser (m-4222) |
| test-2 | minor | Toolchain and quality — JS type check gate | `./node_modules/.bin/tsc --allowJs --checkJs --allowImportingTsExtensions --noEmit --target esnext --module nodenext --skipLibCheck scripts/board-ui.mjs scripts/factory-board.mjs scripts/factory-log.mjs scripts/factory-gate.mjs scripts/board/activity.mjs scripts/board/app.mjs scripts/board/control.mjs scripts/board/metrics.mjs scripts/board/plan.mjs scripts/board/state.mjs scripts/board/telemetry.mjs tests/board/activity.test.mjs tests/board/browser.test.mjs tests/board/security-regression.test.mjs tests/board/server.test.mjs tests/board/state.test.mjs` | Exit 0 | Prior receipt: exit 2, 22 errors (board-ui `serve()` typing, tests/board typing, tracing-plugin TS2307) | `scripts/board-ui.mjs:255-263`; `tests/board/*.test.mjs`; `.opencode/plugins/galaxy-factory-tracing/credentials.ts` | `serve()` attached the IPv6 listener as an ad-hoc `v6` property; test harness used dynamic server/socket shapes; plugin dependencies were absent | devops-engineer (scripts, plugin deps) / test-engineer (tests/board typing) | **Closed** — `DualServer` typedef + `RequestListener` cast, JSDoc casts in the board tests, plugin deps installed; documented tsc exits 0 (new modules also clean); m-4185 verified and closed by raiser (m-4223) |
| test-3 | minor | Toolchain and quality — lint gate (ESLint `no-undef` / `no-unused-vars`) | `./node_modules/.bin/eslint --no-config-lookup --rule 'no-undef:error' --rule 'no-unused-vars:error' --global … scripts/board-ui.mjs scripts/factory-board.mjs scripts/factory-log.mjs scripts/factory-gate.mjs scripts/board/{activity,app,control,metrics,plan,rows,state,telemetry}.mjs scripts/board/app.test.mjs tests/board/{activity,browser,security-regression,server,state}.test.mjs` (node and browser globals; no root config) | Exit 0 | Prior receipt: exit 1, `'nextId' is defined but never used` (`scripts/factory-board.mjs:81`) | `scripts/factory-board.mjs:81` | Unused `nextId(msgs)` helper left behind after cross-worktree allocation moved to `globalNextId()` | devops-engineer | **Closed** — `nextId` removed; ESLint exits 0 over the documented list plus `rows.mjs` and `app.test.mjs`; m-4185 verified and closed by raiser (m-4223) |
| test-4 (carried validate-spec-1) | minor | Spec validation advisory — single entry point and ledger (not a scenario failure) | `grep -n "board:ui" design.md docs/factory.md docs/runbooks/factory-command-center.md` | `design.md` matches the documented single entry point (shared project-CLI dashboard at localhost:4711, `.factory/state/` ledger) | Prior receipt: `design.md:14` named `npm run board:ui` and `<gitdir>/factory-board` as authoritative | `openspec/changes/add-factory-command-center/design.md` | Design record not reconciled with `docs/factory.md` after the shared-factory cutover | solution-architect | **Closed** — `design.md` Context, Goals, Decisions, Risks, Migration Plan, diagrams and outputs reconciled (log §9 hld PASS): shared dashboard/`.factory/state/` single entry point and ledger, legacy `board:ui` inspection-only with the shared dashboard stopped |

Board threads: `test-1` = m-4184 (verified and closed by raiser test-engineer, reply m-4222); `test-2`/`test-3` = m-4185 (verified and closed by raiser test-engineer, reply m-4223); m-4202 (build fix review-request) answered (m-4221) and marked fixed by test-engineer for devops-engineer to verify and close; m-4187 (stale FAIL receipt review-request) answered (m-4224), marked fixed and closed as superseded; fresh review-request m-4225 posted to code-reviewer and security-reviewer; m-2367 answered (m-4186) and fixed — devops-engineer verifies and closes. No open threads addressed to test-engineer for this run.

## Reviews

| Review | Report | Current status |
|---|---|---|
| review-security | `factory/review-security.md` (2026-12-19) | Prior verdict **CHANGES_REQUESTED** (SEC-1 major: board bound `::` wildcard; SEC-2 minor: cross-worktree id race). Both fixes landed (`a6377a65`, `6e725a20`) and are verified 3/3 by `tests/board/security-regression.test.mjs` (m-2355/m-2356 fixed). **Re-review pending** in the next stage against this receipt (review-request m-4225). |
| review-code | not present | **Not yet run**; pending in the next stage against this receipt (review-request m-4225). |

## Audits, lint, types and validation

| Gate | Command | Result |
|---|---|---|
| Strict change validation | `npx openspec validate add-factory-command-center --strict` | PASS — `Change 'add-factory-command-center' is valid` |
| Contract lint | `npx --yes @redocly/cli lint contracts/openapi/factory-board.yaml` | PASS — valid |
| JS type check | `tsc --allowJs --checkJs --allowImportingTsExtensions --noEmit --target esnext --module nodenext --skipLibCheck <documented 16 files>`; plus `scripts/board/rows.mjs scripts/board/app.test.mjs` | PASS — exit 0, 0 errors |
| ESLint `no-undef` / `no-unused-vars` (no root config) | ESLint 9.39.5, `--no-config-lookup --rule …` with node and browser globals; documented list plus `rows.mjs` and `app.test.mjs` | PASS — exit 0 |
| Python audit | `uv export --offline --no-emit-workspace --no-hashes --format requirements-txt -o …` then `uvx --offline pip-audit -r … --format json` | PASS — 50 dependency packages, 0 known vulnerabilities (workspace packages skipped) |
| npm audit | `npm audit --json` | 27 advisories: 2 critical (`vitest`, `tinypool`), 5 high (`@fission-ai/openspec`, `skills`, `tar`, `jsdom`, `parse5`), 19 moderate, 1 low (exit 1). No dependency manifests changed by this change; disposition remains repo-level (per the review-security note) |
| Board test suite | `node --test --experimental-test-coverage tests/board/*.test.mjs` | PASS — 16 passed, 0 failed, 0 skipped (24.8 s) |
| Rows unit suite | `node --test --experimental-test-coverage scripts/board/app.test.mjs` | PASS — 4 passed, 0 failed; `rows.mjs` 100.00% lines |

## Agent evals

Not applicable — this change contains no ADK agents or eval sets (local-only factory tooling).

## Prior release evidence (2026-12-13, historical context)

- Earlier test stage recorded PASS (2026-12-13, implementation `d036fdb3`, Node 26.8.1): 9 passed, 0 failed, 0 skipped; Node line coverage 92.42% combined; browser entry 931/1007 nonblank lines (92.45%); 375px viewport; desktop inspected at 1230 and 1366px.
- Release evidence: local snapshot 583,157 bytes; conditional response 304 with 0 body bytes; old reader verified on a spare port (68 legacy cards); live smoke on 4711 showed 69 cards, 67 roadmap changes across four tracks, two worktrees; both m-0301 roots distinct, m-1415 open; eight missing parent IDs reported, not merged.
- Live Langfuse read at that time: one `add-langfuse-observability` test trace, three spans over seven days, no billable generation costs. Telemetry follow-up (2026-12-13 05:51 UTC after AWS login): the live export returned through 4711 with the expected stage → agent → tool ancestry and Chromium rendered the tool in the waterfall.

These remain historical context; the task 6.2 tree was re-tested as recorded above, and the live checks were not repeated because the AWS login session is now expired.

## Workflow follow-up

- Maintainer: remove the staged duplicate `openspec/changes/add-factory-command-center/factory/security-regression.test.mjs`. The landed copy is `tests/board/security-regression.test.mjs` (same 3 tests and 11 assertions; differs from the staged copy only by test-2 typing annotations); the staged copy was left unedited because test-stage writes are limited to `tests/**` and `factory/test-report.md`.
- Maintainer may remove the gitignored `.venv/` left by an earlier offline `uv` probe.
- Next stage: code review and security re-review against this receipt (m-4225). `m-2367` and `m-4202` await the raiser (devops-engineer) verify/close.
- Archive after both reviews PASS; `validate-spec-1` is closed by the `design.md` reconciliation (log §9).
