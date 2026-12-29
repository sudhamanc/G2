# Code review: add-vertical-slice-ui (round 2 — re-review after F-1 fix)

**Verdict: PASS** — F-1 verified fixed and closed; no blocker or major findings; F-2..F-9 remain minor/nit advisory (carried from round 1).

- **Stage:** review-code · **Run:** 07766807-19e2-421b-a529-130898808521 · **Attempt:** 1
- **Change:** add-vertical-slice-ui (branch `change/add-vertical-slice-ui`, base `a56c4409`, implementation uncommitted in the working tree)
- **Implementation digest:** `de38c716de2803b901600c78da73e77fe1a1ad42c874508eca98c66fc5f78c7a` (matches the assignment; verified before and after this review)
- **Test receipt:** `0db9d821-688d-4c0f-b9e1-72db555e2daa:1` (echoed from the assignment; `factory/test-report.md` refreshed against this digest)
- **Validation receipt:** `68c09475-fa19-4ee1-aa1f-abea750a6e30:1`
- **Round 1 record:** run `d9a9613b-aebd-4f32-8c45-b240bd2140cf`, digest `21cc14d58a1de3d9728908747dbe514b824ced1182ed566b942b1d305dbab9e1`, verdict **CHANGES_REQUESTED** on F-1 (major, `frontend-developer`, board thread m-3801).
- **Files changed since round 1 (fix round):** exactly `apps/studio/src/features/order-operations/FalloutQueue.tsx`, `apps/studio/src/features/order-operations/FalloutQueueScreen.tsx`, `apps/studio/src/test/falloutQueueScreen.test.tsx`. Re-review covered these in full plus the whole change against the refreshed test receipt.

## Summary

F-1 is resolved correctly and completely. `FalloutQueue.tsx` now exports `useFalloutActions()` (action command + `actionError`/`actionStatus` state) and `FalloutActionBanner`, and `FalloutQueue` accepts an optional controlled `actions` prop: when supplied, the caller renders the banner and `FalloutQueue` omits its inline banner; when omitted (the order-scoped panel in `OrderDetailScreen`), `FalloutQueue` keeps its own state and inline banner unchanged. `FalloutQueueScreen` owns `useFalloutActions()` and renders `FalloutActionBanner` above the state content, so the refusal/status banner stays mounted alongside `fallout-empty` when a refresh empties the global queue. The Studio R4 requirement (`specs/studio/spec.md:111`) and the "A refused action shows the error and refreshes the queue" scenario (`:145-149`) are now satisfied for the single-open-task case: a 409 on the last task shows `fallout-action-error` (`role="alert"`, reason `Conflict`, message, correlation id `corr-4`) alongside `fallout-empty`, with the row gone and `POST {action:"retry"}` + `Idempotency-Key` intact; a 200 keeps `fallout-action-status` alongside `fallout-empty`. Two new screen-level regression tests pin both cases and are meaningful (stateful fake client returning `[]` on the second `/falloutTask` read, assertions on reason/message/correlation id, empty state, row removal, POST body/header).

The whole change re-confirms green against the fresh receipt: ui-kit 122/122 (98.49 % lines), Studio 258/258 (90.99 % lines, `FalloutQueueScreen.tsx` 100 % lines/branches), Portal 167/167 at `--maxWorkers=1` (84.99 % lines), security pytest 9/9, typecheck and lint on the three changed workspaces, openspec `--strict`, app builds (Studio 472.35 kB JS, matching the report), gated Playwright 6 skipped, protected paths empty, and all 49 scenario describe names in the refreshed report exist in test files. In one default-worker Portal full run a pre-existing untouched test (`projectDetail.test.tsx:142`) flaked; the file and `oversightOverdue.test.tsx` are unchanged vs base, pass alone and at `--maxWorkers=1`, and the full suite rerun passed 167/167 — recorded under advisory F-2 / DEF-3, not a defect of this change.

No new findings were introduced by the fix. F-2..F-9 remain minor/nit advisory as recorded in round 1 (owners: `frontend-developer`, `tech-writer`, `technical-designer`). The fix calls `useFalloutActions()` unconditionally inside `FalloutQueue` even when controlled `actions` are supplied (hooks-rule compliance); the unused local mutation/state is harmless and the controlled instance drives the screen — non-blocking implementation note, not a finding.

Residual risk is the accepted/deferred scope: AppSync Events provisioning, bridge fan-out and the channel authorizer are pinned in ADR-0034 and owned by `wire-walking-skeleton-demo` (row 9) / a dedicated live-channel change; milestone jeopardy is display-only over the seeded forward-seam signal; live Playwright legs are gated and skip cleanly with `VITE_APPSYNC_EVENTS_URL` unset. Open design thread m-3703 (test-hooks wording about the `['falloutTasks']` prefix) remains a design-doc clarification, not a code defect.

## Findings

| ID | Severity | Disposition | Owner | Status | File:line | Summary |
|---|---|---|---|---|---|---|
| F-1 | major | resolved | frontend-developer | **Fixed, verified and closed** (m-3801, m-3820, m-3827) | `FalloutQueue.tsx:74-174,186-193,272-357`, `FalloutQueueScreen.tsx:49,102-105,121-134`, `falloutQueueScreen.test.tsx:628-735` | Refusal/status banner no longer unmounts when the refreshed global queue empties |
| F-2 | minor | advisory | frontend-developer | carried; broadened | `apps/project-portal/src/test/oversightOverdue.test.tsx:46-48`, `apps/project-portal/src/test/projectDetail.test.tsx:142` (also `queue.test.tsx:50`) | Pre-existing Portal full-suite timing flakiness in untouched tests under default parallel workers; green alone, on rerun and at `--maxWorkers=1` |
| F-3 | minor | advisory | frontend-developer | carried | `apps/studio/src/test/*`, `apps/project-portal/src/test/projectStatus*.tsx` | React `act(...)` warnings in new test output; jsdom canvas axe noise is pre-existing |
| F-4 | nit | advisory | frontend-developer | carried | `OrdersScreen.tsx:34-46`, `OrderDetailScreen.tsx:62-70,114-116` | Stale `AnyRouter` workarounds and untyped `useParams` cast after routes landed |
| F-5 | nit | advisory | frontend-developer | carried | `FalloutQueue.tsx:230-255` | Dismissed confirmation reuses its Idempotency-Key on the next confirmation |
| F-6 | nit | advisory | frontend-developer | carried | `packages/ui-kit/src/live/cache.ts:66-76`, `src/index.ts:21` | `applyLiveEvent` unused by both apps (dead public API) |
| F-7 | minor | advisory | tech-writer | carried | `docs/demo/add-vertical-slice-ui.md:22-42,559,736` | Demo status note still labels the two delivered Playwright specs as pending |
| F-8 | minor | advisory | frontend-developer | carried | `apps/studio/src/routes/RootLayout.tsx:22-29` | `useLiveEvents` inside `try/catch` hides a missing provider instead of failing visibly |
| F-9 | minor | advisory | technical-designer | carried | `packages/ui-kit/src/live/LiveEvents.tsx:121-131`, ADR-0034 | Pin one-channel-per-event or context-aware dedupe in the provisioning contract (no defect in this change) |

No new blocker, major, minor or nit findings this round beyond F-2's broadened observation (same pre-existing advisory class).

### F-1 verification (resolved)

- **Design of the fix:** `useFalloutActions()` owns the action mutation call plus `actionError`/`actionStatus` (`FalloutQueue.tsx:74-117`); `FalloutActionBanner` renders the `fallout-action-error` alert (reason/message/correlation id) and `fallout-action-status` status message (`:125-174`). `FalloutQueue` accepts `actions?: FalloutActions` (`:186-193`), uses `queueActions = actions ?? ownActions` for triggers (`:272-276,313-342`), and renders its inline `FalloutActionBanner` only when `actions` is absent (`:352-357`). `FalloutQueueScreen` creates `actions = useFalloutActions()` (`FalloutQueueScreen.tsx:49`), renders `<FalloutActionBanner>` above the state content (`:102-105`), and passes `actions={actions}` to `FalloutQueue` in the non-empty branch (`:129-134`). `OrderDetailScreen.tsx:322` still renders `FalloutQueue` without `actions`, so the order-scoped inline banner is unchanged.
- **Spec conformance:** fulfils Studio requirement "Fallout queue applies confirmed retry, skip and compensate actions" (`a refusal SHALL show its reason and correlation id and refresh the queue`, `specs/studio/spec.md:111`) and the scenario "A refused action shows the error and refreshes the queue" (`:145-149`) in the single-open-task GIVEN: 409 → `fallout-action-error` with `fallout-action-error-reason` = `Conflict`, `fallout-action-error-message` = `The task is already resolved.`, `fallout-action-error-correlation-id` = `corr-4`, `role="alert"`, alongside `fallout-empty`, with `ft-2` removed and `POST /falloutTask/{id}/actions` body `{action:"retry"}` + `Idempotency-Key` UUID. The 200 counterpart keeps `fallout-action-status` (`role="status"`, "Action applied — the projection is refreshing.") alongside `fallout-empty`.
- **Regression tests:** `apps/studio/src/test/falloutQueueScreen.test.tsx:628-690` (`studio__fallout_queue_screen__refusal_banner_kept_when_queue_empties`) and `:692-735` (`studio__fallout_queue_screen__status_banner_kept_when_queue_empties`). They render the real `FalloutQueueScreen` with a stateful fake client that returns `[FT2]` then `[]` on refresh and assert the second read occurred (`taskGets >= 2`), `fallout-empty` is visible, the row is gone, the banner content/attributes are exact, and the POST body/header are correct. They would fail on the round-1 code (no `FalloutActionBanner` at screen level and `FalloutQueue` unmounted on the empty branch); the red→green claim in m-3820 is consistent with the code change. Focused run: 23/23 passed; `falloutQueue.test.tsx` 19/19; `orderDetail.test.tsx` 27/27 (order-scoped panel unchanged); full Studio 258/258.
- **Thread:** m-3801 was fixed by `frontend-developer` (m-3820), verified independently by `test-engineer` (m-3827) and by this review; verified and closed in-thread by `code-reviewer`.

### F-2 (minor, advisory, pre-existing) — Portal default-worker suite timing flakiness

- **Where:** `apps/project-portal/src/test/oversightOverdue.test.tsx:46-48` (observed round 1) and `apps/project-portal/src/test/projectDetail.test.tsx:142` (observed this round; `vi.waitFor` around `gate-open-items` but a synchronous assertion elsewhere in the flow against the async mutation/refetch). Both files are unchanged vs base `a56c4409`.
- **Observed this round:** first `npm run test -w apps/project-portal -- --run` = 166 passed / 1 failed at `projectDetail.test.tsx:142`; the file alone passed 6/6; full-suite rerun passed 167/167; `--maxWorkers=1 --coverage` passed 167/167. Round 1 observed the same class at `oversightOverdue.test.tsx:48` (recorded as DEF-3 in the refreshed `factory/test-report.md`).
- **Why it matters:** the configured Portal suite is not deterministic under default parallel load; a false red can mask or be mistaken for a change regression.
- **Suggested fix:** await the async query/mutation with `findByTestId`/`waitFor` in the pre-existing affected tests and add `projectDetail.test.tsx` to DEF-3 in the test report. Not introduced by this change; outside its write scope.
- **Owner:** `frontend-developer` (pre-existing).

### F-3..F-9 (minor/nit, advisory, carried — unchanged from round 1)

- **F-3 (minor, `frontend-developer`):** React `act(...)` warnings from the new Studio/Portal tests remain in test output; jsdom canvas warning from axe is pre-existing.
- **F-4 (nit, `frontend-developer`):** stale "until task 2.8" `AnyRouter` comments/typings and the `useParams({ strict: false }) as unknown` cast remain in `OrdersScreen.tsx` / `OrderDetailScreen.tsx`.
- **F-5 (nit, `frontend-developer`):** dismissed confirmation reuses its key; no server consequence (no POST sent).
- **F-6 (nit, `frontend-developer`):** `applyLiveEvent` exported and tested but unused by the apps.
- **F-7 (minor, `tech-writer`):** demo doc status note still says the two Playwright specs are pending and cites 10 skipped (current count 17 skipped, 6 for the two specs).
- **F-8 (minor, `frontend-developer`):** `RootLayout` try/catch probe around `useSharedLiveEvents`.
- **F-9 (minor, `technical-designer`):** pin single-channel event-id delivery or context-aware dedupe in the provisioning contract (provider dedupe is as designed; current fan-out is single-channel so safe).
- All remain recorded in `factory/test-report.md` ("Code-review findings status") and as non-actionable board messages m-3803..m-3810. They do not block PASS.

## What was done well

- The F-1 fix addresses the root cause rather than patching the symptom: banner state moved to the screen that outlives the queue rows, the reusable queue stays standalone-compatible, and the order-scoped panel needs no change. Test coverage pins both refusal and success paths at the screen level.
- Spec and design fidelity remains high across the whole slice: projections-only reads through generated clients (no execution-history path), `limit: 100` + `X-Total-Count` footers, 404-as-absent only for `retrieveOrderStatus`/`retrieveProcessFlow`, Portal `useProject` rethrowing 404 with downstream reads disabled, 403 precedence, `order-status-unavailable`, plan selector only for >1 plan, `PlanGraph` dependency order/cycles, unknown status raw label + `pending` tone, UTC due dates, `—` for missing optional fields.
- Shared live module is single-source and protocol-correct (AppSync Events Event API subprotocol/JWT, `connection_init` without payload, `subscribe`/`subscribe_error`/`data.event[]`, `subscribe_error` subscription-scoped per LLD-D8, keep-alive/ack watchdogs, jittered backoff capped at 30 s, bounded 500-id FIFO dedupe, injectable transport/WebSocket in tests), with Portal shims re-exporting it and no duplicate codec.
- Security invariants hold: caller JWT only, never an AppSync API key in frontend source/env/bundle, `wss://` only, no socket without token, no token/header logging, tokens in memory only, no `dangerouslySetInnerHTML`, validated order ids/channel segments, `{action}` only + `Idempotency-Key`; the Python and vitest security assertions are substantive (positive controls + targeted assertions + protected-path check).
- Tests assert behavior and error paths, are deterministic apart from the recorded pre-existing Portal flakes, and trace all 37 spec scenarios, 5 review-focus items and 13 threat-model §6 items (verified all 49 referenced describe names exist; suites green). Coverage claims reproduce: ui-kit 98.49 %, Studio 90.99 % (`FalloutQueueScreen` 100 % lines/branches, `FalloutQueue` 100 % lines), Portal 84.99 % lines.
- Docs/demo and READMEs match delivered routes/env/testids/commands in substance; only the recorded F-7 stale status note remains.

## Review focus items from tasks.md — confirmation (re-confirmed this round)

| Focus item | Confirmation |
|---|---|
| Malformed/hostile order identifier in the open-by-order form | **Confirmed.** `OrdersScreen.tsx:28,62-71` trims and accepts only `^[A-Za-z0-9_-]{1,128}$`, shows inline `order-open-error` (`role="alert"`) with no navigation/request on hostile input, and passes accepted ids through router `$orderId` and generated-client `params`; tests + security pytest pin the 14 rejected cases and encoded params. |
| Fallout task whose plan-item projection is loading or missing | **Confirmed.** `FalloutQueue.tsx:203-206,332-343`: "Loading step…" while `jobsPending`, "—" once settled/unknown, Retry/Skip always offered, Compensate only when `job?.pastPONR === false` (fail closed); component and screen tests pass. |
| Stale or duplicated fallout confirmation | **Confirmed, including the F-1 gap now closed.** Dialog closes on refusal, `fallout-action-error` renders reason/message/correlation id, `onSettled` invalidates `['falloutTasks']` + order/plan keys so a resolved task leaves and a forbidden one stays, one key per dialog reused on resubmission and rotated after settle; the new screen-level tests verify the refusal/status banner persists alongside `fallout-empty` when the refresh removes the last open task. |
| Identifier that cannot form a valid channel segment, or a live event for another order/project | **Confirmed.** `packages/ui-kit/src/live/channels.ts` pinned segment rule returns `null` for invalid segments and sends no subscribe frame; `projectIdFromPaths` only accepts exact `/projects/{valid}`; Studio invalidation uses the event's own `orderId`/`planId`/`subject` with no bare prefix; `po-2` events invalidate no `po-1` key. Open design thread m-3703 is a wording ambiguity, not a code defect. |
| Projection values outside the seeded vocabulary and optional date fields | **Confirmed.** Unknown statuses render raw label + `pending` tone; missing achieved date and absent count fields render `—`; due dates render UTC `YYYY-MM-DD`; nothing is fabricated. `StatusBadge`, `PlanGraph`, `OrderDetailScreen`, `ProjectStatusView` tests pass. |

## Verification performed (this review, in the assigned checkout)

| Check | Result | Evidence |
|---|---|---|
| Implementation digest before/after review | PASS | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-vertical-slice-ui` → `de38c716de2803b901600c78da73e77fe1a1ad42c874508eca98c66fc5f78c7a` both times (matches assignment and refreshed test report) |
| `npm run test -w apps/studio -- --run` | PASS | 12 files, 258/258 passed (includes the two new F-1 regression tests; stderr `act(...)`/canvas warnings remain — F-3) |
| `npm run test -w @galaxy/ui-kit -- --run` | PASS | 13 files, 122/122 passed |
| `npm run test -w apps/project-portal -- --run` | PASS (rerun after pre-existing flake) | First default-worker run 166/167 on untouched `projectDetail.test.tsx:142` (F-2); file alone 6/6; rerun 167/167 |
| `npm run test -w apps/project-portal -- --coverage --maxWorkers=1` | PASS | 167/167 passed; 84.99 % lines |
| `npm run test -w apps/studio -- --coverage --coverage.reporter=text` | PASS | 258/258 passed; 90.99 % lines; `FalloutQueue.tsx` 100 % lines, `FalloutQueueScreen.tsx` 100 % lines/branches |
| Focused `npm run test -w apps/studio -- --run src/test/falloutQueueScreen.test.tsx` / `falloutQueue.test.tsx` / `orderDetail.test.tsx` | PASS | 23/23, 19/19, 27/27 |
| `uv run pytest tests/security/test_vertical_slice_ui_security.py -q` | PASS | 9 passed |
| `npm run typecheck -w @galaxy/ui-kit` / `-w apps/studio` / `-w apps/project-portal` | PASS | all exit 0 |
| `npm run lint -w @galaxy/ui-kit` / `-w apps/studio` / `-w apps/project-portal` | PASS | all exit 0 |
| `npm run build -w apps/studio` / `-w apps/project-portal` | PASS | exit 0; Studio JS 472.35 kB (gzip 149.88 kB), CSS 13.30 kB; Portal JS 496.47 kB (gzip 152.90 kB), CSS 18.45 kB — matches refreshed report |
| `npx openspec validate add-vertical-slice-ui --strict` | PASS | `Change 'add-vertical-slice-ui' is valid` |
| `npx playwright test tests/e2e/studio-order-operations.spec.ts tests/e2e/portal-project-status.spec.ts` | PASS (gated skip) | 6 skipped, exit 0 (env unset) |
| Traceability name check (49 distinct scenario describe names in refreshed `factory/test-report.md` vs test files) | PASS | all present (47 prior + 2 new F-1 regression names); suites green |
| Protected paths untouched (`git status --porcelain -- contracts services infra packages/api-clients/src/generated`) | PASS | empty |
| Pre-existing flake files unchanged (`git diff a56c4409 --stat -- apps/project-portal/src/test/{queue,oversightOverdue,projectDetail}.test.tsx`) | PASS | empty diff — DEF-1 / DEF-3 / F-2 pre-existing |
| `npm audit --omit=dev` / `npx --yes @redocly/cli lint` | SKIP | Not rerun in this review; refreshed test report records 0 vulnerabilities each and Redocly exit 0 with 2 pre-existing `operation-2xx-response` warnings, and contracts/manifests are unchanged since round 1 |
| `uv run ruff check services/identity-access` from repo root | PASS | Verified in round 1 (`All checks passed!`); files and runner unchanged — supports DEF-2 root cause |

### Confirmation of claims in the handoff

- **Fix scope:** only the three stated files changed since round 1 (verified by reading them and by the diff vs base); no other production/spec/design/task file was touched by the fix or by the test re-test (`test-report.md` only).
- **DEF-1 / DEF-2 / DEF-3:** confirmed pre-existing advisory defects outside this change's write scope; `test-report.md` now records F-2 as DEF-3.
- **Accepted/deferred scope:** AppSync Events provisioning, bridge fan-out and the authorizer extension remain pinned in ADR-0034 for `wire-walking-skeleton-demo` (row 9) / a dedicated live-channel change; live legs are gated (verified 6 skipped) and the no-live leg (stale banner from first load + ≤30 s poll) is delivered and tested in both apps. Milestone jeopardy remains display-only over the seeded forward-seam signal.
- **Prior self-identified risks:** all carried as F-4 (AnyRouter workaround), F-7 (demo note), F-8 (RootLayout ready), F-5/F-6 (nits), F-9 (provisioning dedupe risk); the Portal footer note without a dedicated testid is not required by the design tables and is verified by text/condition. m-3703 remains an open design-doc clarification, not a code finding.

## Board

- **m-3801 (F-1 challenge, raised by code-reviewer):** fixed by `frontend-developer` (m-3820), independently verified by `test-engineer` (m-3827) and by this review against the fresh receipt; **verified and closed in-thread** by `code-reviewer`.
- **m-3826 (fresh test receipt, test-engineer → code-reviewer):** acknowledged and answered with the re-review result (F-1 closed; suites/coverage/digest/digest-after verified; one pre-existing Portal parallel-run flake noted under F-2/DEF-3; verdict PASS).
- **m-3758 (round-1 test-stage review-request):** acknowledged and answered in round 1 (m-3802).
- **Advisories F-2..F-9:** remain non-actionable board messages m-3803..m-3810 to their owners; no code fix required for PASS.
