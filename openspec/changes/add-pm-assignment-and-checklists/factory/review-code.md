# Code review — add-pm-assignment-and-checklists (cycle 6, CR-14 smoke repeatability re-review)

- Stage: review-code · Agent: code-reviewer · Date: 2026-12-29
- Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/add-pm-assignment-and-checklists`, branch `change/add-pm-assignment-and-checklists`, HEAD `846a4fa3` (`f981468f` CR-14/15/16/13 fix + cycle-9 test-report commit; tree clean except board records and the sibling's `review-security.md`)
- Implementation digest reviewed: `8647d17d3c55ddbd3f022405e08dd2b904ffb4f50a47dcfdae2abbfa4c0216e5` (recomputed before and after review — matches the director's digest)
- testRun echoed from the assignment: `6f3830e7-5249-4d1d-84e7-e0cab0949f97:1`
- Scope: cycle-6 re-review after the CR-14/15/16/13 smoke fixes — the diff since the cycle-5 CHANGES_REQUESTED (`git diff 11817413..HEAD`): product delta is only `scripts/smoke_pm_assignment_and_checklists.py` (+193/-87); the rest is factory records (test report cycle 9, log entries 85-91, reviews) and board messages. Cross-checked against `projection.py:1583-1607`, `repository.py:422-438`, migration `0009`, `assignment.py:239-272`, `domain/checklists.py:795-880`, `contracts/openapi/{project-management,product-ordering,simulators/cpq}.yaml`, `factory/test-report.md` (cycle 9) and threads m-4636/m-4645/m-4649.
- Verdict: **PASS** — CR-14, CR-15, CR-16 and CR-13 are verified fixed; no blocker or major defect remains. One advisory minor (CR-17, closure-template toggle not restored on a mid-leg-6 failure) and the carried advisories are non-blocking.

## Summary

**CR-14 (major) verified fixed — the smoke gate is now repeatable:**

- Leg 1 keeps `order_project_id` (the new or reused active orderFeed project) and never claims it. Leg 2 creates a **fresh customer-a project** via admin `POST /customerProject` (`FRESH_PROJECT_NAME`; 201; handoff and closure checklists instantiated in the creation transaction from the active seeded templates, `writes.py:322-380`), before leg 6 deactivates the closure template, and races `pm-1`/`pm-2` claims on that fresh unassigned project (`_race_claims(api, checklist_project_id, ...)`). Legs 3-7 (recall, follow-ups, readiness, closure refusal, acceptance/closure) run on the same fresh claimed project; leg 8-10 unchanged.
- A new check after the race asserts the reusable orderFeed project **stays in the unassigned queue** (`order → queue: reusable orderFeed project stays unassigned after the race`).
- Reproductions on the landed script (in-process, `FakeSmokeApi` models find-or-create, queue and claim):
  - two consecutive `run_smoke` calls on one default fake: `rc1=0`, `rc2=0`, orderFeed project `ownerUserId=None` after both runs, no FAIL lines;
  - legacy zero-checklist reused-orderFeed fake: `run1=0`, `run2=0`, both `order_projects["fake-order-1"] == legacy_project_id` and `["fake-order-2"] == legacy_project_id`, `owner1=None`, `owner2=None`, two fresh manual projects each with handoff+closure checklists, owned and closed;
  - partial failure (injected 503 on leg-5 handoff checklist read after legs 2-4): `rc=1`, orderFeed `ownerUserId=None`, clean retry on the same state `rc=0` with no FAIL lines.
- `_accept_order` is unchanged for leg 1: CPQ sync submission must be `completed` + 2xx `responseStatus` + `orderId`, then `GET /productOrder/{orderId}` 200 on ProductOrdering; reuse lookup validates the orderFeed detail (CR-15 below).

**CR-15 verified:** `_is_orderfeed_queue_project` (`scripts/smoke_pm_assignment_and_checklists.py:2081-2093`) fetches the project detail and requires `customerExternalId == customer-a`, `source == orderFeed`, `state == active`, `ownerUserId is None`; it is now used by `_existing_orderfeed_project_in_queue` and by the new-entry branch of `_accept_order`. The self-check injects an unrelated manual customer-a project during submission and asserts the returned id is the orderFeed project (`source == orderFeed`), proving the new-entry branch refuses the manual project.

**CR-16 verified:** `--self-check` now pins:
- manual new-entry refusal (above);
- four negative acceptance-proof cases (CPQ HTTP 400; `rejected` submission status; non-2xx `responseStatus` 503; missing `orderId`), each raising `SmokeError` with the expected message fragment;
- a two-run repeatability/ownership case on a legacy 0-checklist reused orderFeed fake (`run1=0`, `run2=0`, orderFeed owner None both runs, legacy project 0 checklists, two fresh projects each carrying handoff+closure checklists, owned and closed).

**CR-13 verified:** `_FailingOrderSmokeApi` raises in `accept_order`; `run_smoke` runs its `finally` and returns 1; the self-check asserts `exit=1`, first PUT ProductOrdering, last PUT the prior targetUrl, and the fake config restored to the initial value.

**Self-check and gates on this tree:** `uv run python scripts/smoke_pm_assignment_and_checklists.py --self-check` exits 0 with 136 PASS lines and the one deliberate FAIL line (`smoke run completed without error — injected order-leg failure` from the CR-13 case, followed by its PASS restore assertion); ruff check/format and `py_compile` clean; `openspec validate --strict` valid; seeds and the cycle-9 carried suites unchanged.

**Legs 2-7 semantics preserved:** the two-claim race still races two concurrent claims on an unassigned customer-a project (one 200, one 409 `AlreadyClaimed`); recall still emits both events on the fresh project's owner channel; follow-ups still show the owner's fresh project and task with no checklist items; readiness still counts open mandatory handoff items on the fresh project (checklists instantiated at creation); closure refusal order still uses its own no-closure/missing-acceptance/open-closure projects; acceptance capture immutability and closure still run on the fresh claimed project; leg 8-10 unchanged. Nothing in the product surface or its tests changed.

**Nothing else moved since the cycle-5 CHANGES_REQUESTED (digest 2c5e2916):** the only product file changed in `11817413..HEAD` is the smoke script; no service, contract, handler, UI, client, infra, docs or test-code change. All previous verifications (CR-1..CR-4, CR-7/8/9, SEC-01..03, DEP-01, DEPLOY-02/03/05/06 acceptance proof) stand.

## Findings (advisory only — non-blocking)

No blocker or major defect was found. CR-14, CR-15, CR-16 and CR-13 are verified fixed. One new advisory minor remains on a pre-existing failure-recovery gap in leg 6.

### CR-17 — minor (advisory) — leg-6 closure-template toggle is not restored on a mid-toggle failure, so the immediate retry fails leg 7
- **Owner:** `devops-engineer` · **Location:** `scripts/smoke_pm_assignment_and_checklists.py:2569-2663` (PATCH closure template `active: False` at `:2578-2594`, reactivate `active: True` at `:2641-2655`, no `try/finally`).
- **Problem:** leg 6 deactivates the seeded closure template, runs four operations (create no-closure project, close → 409, `prepare_missing_acceptance_project` (live: direct DSQL insert), close → 409), then reactivates it. A failure between the two PATCHes leaves the template inactive (verified by probe: inject a `SmokeError` in `prepare_missing_acceptance_project` → `run_smoke` returns 1 with the closure template `active=False`). On the immediate retry, leg 2 creates the fresh project while the template is still inactive, so that project has no closure checklist, and leg 7 fails (`acceptance captured...`, `acceptance capture immutable — patch=NotFound delete=NotFound`, `closure succeeds...`), i.e. `rc=1` (probe). The retry's own leg 6 later reactivates the template, so a further run passes; the gap is self-healing after one extra cycle but weakens the "retry after any failure" property and gives misleading closure/acceptance failures.
- **Why it matters:** a transient failure in leg 6 (e.g. the DSQL fixture call or a timeout) costs an extra failed smoke cycle and can mask the real root cause; narrow window and pre-existing (not introduced by CR-14), product unaffected.
- **Suggested fix:** capture the closure template's prior `active` value and restore it in a `try/finally` around leg 6's toggle window (or move the fresh project creation after the template is reactivated when it was inactive), and add a self-check that injects a leg-6 failure and asserts the retry passes. Advisory only.

### Carried advisories (unchanged)
- **CR-12** (minor, `backend-developer`, m-4564): malformed UUID query filter (`customerProjectId`/`projectChecklistId`) reaches a `uuid` column → TMF 500 instead of 4xx (fail-closed, no disclosure).
- **CR-5** (minor, `backend-developer`, m-4519): template resource omits declared `priority` and template-item `itemKey`.
- **CR-6** (minor, `backend-developer`, m-4520): empty template `items`/label/itemKey/PATCH name/evidenceReference accepted (contract minItems/minLength 1).
- **CR-10** (nit, `backend-developer`, m-4524): `PROGRAM_MANAGER_ROLE = "customerProjectManager"` beside `_PROGRAM_MANAGER_ROLE = "programManager"` in `directory.py`.
- **CR-11** (nit, `backend-developer` / `tech-writer`, m-4525): migration comments claim "Append-only by grant" while task 11.3 is not applicable.
- **DEPLOY-04** (minor operational note, m-4595): shared agreement-path order for `cust-1` triggers a party-account 404 and DLQ redelivery noise in ProjectManagement's consumer.

CR-13, CR-15 and CR-16 are resolved (verified above).

## What was done well

- The CR-14 fix is minimal and structurally sound: the reusable orderFeed project is now a read-only-to-the-smoke fixture (never claimed), and all mutating legs (race, recall, follow-ups, readiness, acceptance/closure) share one fresh manual project created before the closure-template toggle; the new post-race check pins the orderFeed staying in the queue.
- The self-check is now genuinely behavioral and adversarial: it injects an unrelated manual customer-a project to prove the new-entry branch filters by `source == orderFeed`, exercises four negative acceptance-proof failures, injects an order-leg failure to pin restore-on-failure, and runs the full smoke twice on a legacy 0-checklist reused-orderFeed fake asserting both pass, the orderFeed owner stays null, and the fresh projects carry handoff+closure checklists and close.
- `_is_orderfeed_queue_project` removes the inconsistency between the existing-lookup and new-entry branches in one shared helper; the reuse/acceptance proof remains contract-grounded (CPQ `completed`/2xx/`orderId` + ProductOrdering `GET /productOrder/{orderId}` 200).
- Change is confined to one script; ruff/format/py_compile and openspec strict validation are clean; no product, contract, infra, UI or test-code change.

## Verification performed (this review)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `8647d17d3c55ddbd3f022405e08dd2b904ffb4f50a47dcfdae2abbfa4c0216e5` (matches assignment) |
| Evidence digest after review | same command after report/board writes | `8647d17d3c55ddbd3f022405e08dd2b904ffb4f50a47dcfdae2abbfa4c0216e5` (unchanged) |
| Diff scope since cycle-5 CHANGES_REQUESTED | `git diff --name-status 11817413..HEAD` and `git log --oneline 11817413..HEAD -- scripts docs services packages contracts tests infra apps` | product delta is only `scripts/smoke_pm_assignment_and_checklists.py` (+193/-87); rest is factory records and board messages |
| Smoke self-check | `uv run python scripts/smoke_pm_assignment_and_checklists.py --self-check` | exit 0; 136 PASS lines; 1 deliberate FAIL line (injected order-leg failure in the CR-13 case) followed by PASS restore; `smoke checks PASS`; two-run repeatability, owner-null, negative-proof and manual-new-entry assertions PASS |
| Ruff check + format, compile | `uv run ruff check scripts/smoke_pm_assignment_and_checklists.py`; `uv run ruff format --check ...`; `uv run python -m py_compile ...` | clean; 1 file formatted; py_compile exit 0 |
| OpenSpec strict validation | `npx openspec validate add-pm-assignment-and-checklists --strict` | valid (exit 0) |
| Two-run repeatability probe | in-process import; two consecutive `run_smoke` calls on one default `FakeSmokeApi` | PASS — `rc1=0`, `rc2=0`, orderFeed `ownerUserId=None` after both runs, no FAIL lines |
| Partial-failure retry probe | in-process import; injected 503 on leg-5 handoff checklist read after legs 2-4, then clean retry on same state | PASS — partial `rc=1` with orderFeed unassigned; clean retry `rc=0` |
| CR-17 probe (advisory evidence) | in-process import; injected `SmokeError` in `prepare_missing_acceptance_project` mid leg-6 toggle, then clean retry | **advisory** — partial `rc=1`, closure template `active=False`; immediate retry `rc=1` at leg 7 (closure/acceptance failures); retry's leg 6 reactivates the template |
| Legs 1-7 semantics + CR-15 code trace | read `_accept_order`, `_is_orderfeed_queue_project`, `_race_claims`, legs 1-7 and leg 6 sections; `projection.py:1583-1607`, `repository.py:422-438`, migration 0009, `assignment.py:239-272`, `domain/checklists.py:795-880`, contracts | PASS — orderFeed never claimed; race on fresh unassigned project; fresh project claimed and reused for recall/follow-ups/readiness/closure/acceptance; orderFeed still in queue; detail validation enforces customer-a/orderFeed/active/owner-null |
| Negative acceptance-proof cases (pinned in self-check) | read `--self-check` cases (CPQ HTTP 400; rejected status; non-2xx responseStatus; missing orderId) | PASS — each raises `SmokeError` with the expected fragment |
| Cycle-9 receipt cross-check (carried forward, not re-run here) | `factory/test-report.md` cycle 9 (testRun 6f3830e7:1), `factory/log.md` entries 85-91 | seed self-check exit 0; infra 36 suites/770; contract 345/0 xfail; security 53; integration 26; portal 198; ui-kit 122; api-clients 8; route parity 25=25 |
| Board threads | `board show m-4636`, `m-4645`, `m-4649`; verify/close m-4636; ack/reply m-4645/m-4649; advisory message posted | PASS — m-4636 verified and closed as raiser; m-4645 and m-4649 acked and answered; CR-17 advisory message posted |

Test-output notes: the single FAIL line in the self-check output is the deliberate injected order-leg failure from the CR-13 restore-on-failure case, followed by its PASS restore assertion; the test report documents it. No warnings from the changed script. Cycle-9 report notes the pre-existing out-of-scope suite noise (Powertools idempotency warnings) and the known full combined-process `tests/security` failures (14 m-0200 cross-harness + 2 MAIN-SEC-01/m-4503).

## Accepted residuals (unchanged)

- DEF-PM-07 pre-existing `pillow 13.0.0` CVE-2026-137940 pip-audit advisory; MAIN-SEC-01 two pre-existing merged-main archetype timeout assertions (m-4503, out of scope).
- Task 11.3 closed as not applicable (no table-level DSQL grant; shared cluster admin posture ICA-12; append-only/immutability by absent UPDATE/DELETE SQL + static source scan).
- Unscoped PGM rule reads and template maintenance; m-3409/O-1 standalone bypass acked without publish with the ≤30 s fallback poll; m-4418 Studio transport pre-existing/out of scope.
- DEPLOY-04 minor operational noise: shared agreement-path order for `cust-1` triggers a party-account 404 and DLQ redelivery noise in the ProjectManagement consumer; not a gate failure.
- Live dev-environment Playwright e2e remains gated (no deployed dev env); live dev smoke legs 2-10 and the release-stage re-run remain the operator gate after this fix.
- Carried advisories CR-12, CR-5, CR-6, CR-10, CR-11 and DEPLOY-04, plus new advisory CR-17, remain open and non-blocking.
