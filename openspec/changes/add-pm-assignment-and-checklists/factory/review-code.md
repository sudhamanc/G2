# Code review — add-pm-assignment-and-checklists (cycle 4, DEPLOY-02/03 re-review)

- Stage: review-code · Agent: code-reviewer · Date: 2026-12-29
- Checkout: `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/add-pm-assignment-and-checklists`, branch `change/add-pm-assignment-and-checklists`, HEAD `a995150d` (`f9a27229` DEPLOY-02/03 fix + cycle-7 test-report commit; tree clean except board records and the sibling's `review-security.md`)
- Implementation digest reviewed: `c0dafac4449d17ffc34dde89dee291dba7763d6edb0ab7bf6c28b33980636b79` (recomputed before and after review — matches the director's digest)
- testRun echoed from the assignment: `9f35ab9c-84c6-4cac-9801-ed165a5a77b2:1`
- Scope: cycle-4 re-review after the DEPLOY-02/03 fixes — the diff since the cycle-3 PASS (`git diff 36846ae5..HEAD`): product delta is only `scripts/smoke_pm_assignment_and_checklists.py` (+156) and the two runbook notes (`docs/runbooks/deploy-dev.md` §3u, `docs/runbooks/pm-assignment-and-checklists.md` §7, +13 each); the rest is factory records (new `factory/deploy-report.md`, log entries 72-78, test report cycle 7, reviews) and board messages. Cross-checked against `factory/deploy-report.md`, `factory/test-report.md` (cycle 7), the CPQ simulator config contract/router (`contracts/openapi/simulators/cpq.yaml`), `scripts/smoke-test.mjs:610-705` and threads m-4595/m-4601/m-4605.
- Verdict: **PASS** — no blocker or major defect remains. DEPLOY-02 and DEPLOY-03 are correctly fixed and verified; the cycle-3 PASS evidence and its advisory findings stand unchanged.

## Summary

**DEPLOY-02 (blocker, m-4595 → verified fixed):** the dev release smoke left the CPQ simulator `targetUrl` on OrderIntakeStub, so leg 1's accepted order never reached ProductOrdering. The script now repoints and restores it:

- `SmokeApi` protocol adds `begin_order_intake(token) -> str | None` and `restore_order_intake(token, prior_target_url)`; implemented in both `LiveSmokeApi` and `FakeSmokeApi`.
- `LiveSmokeApi` resolves `Galaxy-dev-ProductOrdering.ApiEndpoint` from the outputs file (https + hostname check; `ConfigError` if absent/malformed), `GET /_sim/cpq/config` (admin token; returns the current `targetUrl` as the prior value), `PUT /_sim/cpq/config {"targetUrl": <ProductOrdering endpoint>}`, and returns the exact prior value.
- `run_smoke` calls `begin_order_intake(admin)` once before leg 1 and restores the **exact prior** `targetUrl` in a `finally` block guarded by `intake_open`, so restore runs on the normal path, on every caught failure (`return 1` inside `except`) and on any other exit path after the repoint. The restore itself is a `PASS`/`FAIL` check that appends to `failures`, so a failed restore yields exit 1 (no false PASS). If the repoint itself fails before applying, no restore is attempted (config unchanged).
- `FakeSmokeApi` mirrors GET/PUT config (`cpq_config`, `cpq_config_puts`), `accept_order` refuses unless `targetUrl == product_ordering_url` and counts submissions; `--self-check` adds 3 CPQ-config assertions (repoint before submission, restore after, run-smoke finally restore check).

Evidence:

- `--self-check` exits 0, `smoke checks PASS`, with the three new assertions passing (`CPQ simulator targetUrl restored to its prior value — targetUrl=https://order-intake-stub.example.test`, `self-check: ... set to ProductOrdering before the submission ...`, `self-check: ... restored to the prior value afterwards ...`).
- Independent in-process probe on the landed script (no repo edits): (a) simulated `SmokeError` in the order leg → `finally` restored the exact prior URL, two config PUTs recorded, exit 1; (b) simulated restore failure → FAIL recorded and exit 1; (c) normal run → exact prior restored, one submission, two PUTs; (d) prior `targetUrl` unset (`None`) → restore PUTs `null`, which the simulator contract accepts as the fail-safe default.
- Simulator semantics checked: `GET /_sim/cpq/config` and `PUT /_sim/cpq/config` exist and require the admin role (`router.py:484-488, 563-663`), the same admin token the script already uses for `PUT /scenario`; `PUT /config` is a validated merge (`store.put_config(updates)`, all-or-nothing), so PUTting only `targetUrl` preserves every other config field — no unintended mutation on success; `targetUrl: null` is explicitly valid.
- Shared release smoke confirmed to restore to the OrderIntakeStub at `scripts/smoke-test.mjs:697-705`, which is the condition the script now compensates for without a hard-coded stub on restore.

**DEPLOY-03 (minor, docs → verified):** `docs/runbooks/deploy-dev.md` §3u and `docs/runbooks/pm-assignment-and-checklists.md` §7 both state the CPQ `targetUrl` requirement, that the shared release smoke leaves it on `OrderIntakeStub`, that the PM smoke script resolves `Galaxy-dev-ProductOrdering.ApiEndpoint` from the outputs file, performs `PUT /_sim/cpq/config {"targetUrl": <ProductOrdering endpoint>}` for the run and restores the previous `targetUrl` afterwards even when a leg fails, and that no manual repointing is needed. This matches the landed script exactly (including the before-leg-1 timing and the `finally` restore).

**Nothing else moved since the cycle-3 PASS (digest 35da17e3):** the only product files changed in `36846ae5..HEAD` are the smoke script and the two runbook notes; no service, contract, handler, generated client, UI, infra, test-code or design change. The remaining entries are factory records and board messages. All earlier verifications (CR-1..CR-4, CR-7/8/9, SEC-01..03, DEP-01 route parity) remain valid; the open advisories remain CR-12, CR-5, CR-6, CR-10, CR-11.

Remaining risk is the operational gate, not a code defect: live dev smoke legs 2-10 and the release-stage re-run remain the operator gate.

## Findings (all advisory — unchanged / non-blocking)

No blocker or major defect was found in the DEPLOY-02/03 fixes. The open items remain advisory:

### CR-13 — minor (advisory) — `--self-check` does not pin restore-on-failure (new, DEPLOY-02 follow-up)
- **Owner:** `devops-engineer`
- **Location:** `scripts/smoke_pm_assignment_and_checklists.py:2916-2958` (`self_check`)
- **Problem:** the `--self-check` assertions cover the success path only (repoint before submission, restore after). The restore-on-leg-failure path is implemented by the `finally` block (`:2888-2902`) and was independently verified by an in-process probe (simulated order-leg failure → exact prior restored, exit 1; simulated restore failure → FAIL recorded, exit 1), but no automated self-check assertion exercises it, so a future refactor that drops the `finally` would not be caught.
- **Suggested fix:** add a small failure-injection case to `--self-check` (e.g., a `FakeSmokeApi` subclass whose `accept_order` raises `SmokeError`) and assert restore was called, prior restored, and exit code 1. Advisory only.

### Carried advisories (unchanged)
- **CR-12** (minor, `backend-developer`, m-4564): malformed UUID query filter (`customerProjectId`/`projectChecklistId`) reaches a `uuid` column → TMF 500 instead of 4xx (fail-closed, no disclosure).
- **CR-5** (minor, `backend-developer`, m-4519): template resource omits declared `priority` and template-item `itemKey`.
- **CR-6** (minor, `backend-developer`, m-4520): empty template `items`/label/itemKey/PATCH name/evidenceReference accepted (contract minItems/minLength 1).
- **CR-10** (nit, `backend-developer`, m-4524): `PROGRAM_MANAGER_ROLE = "customerProjectManager"` beside `_PROGRAM_MANAGER_ROLE = "programManager"` in `directory.py`.
- **CR-11** (nit, `backend-developer` / `tech-writer`, m-4525): migration comments claim "Append-only by grant" while task 11.3 is not applicable.
- **DEPLOY-04** (minor operational note, m-4595): the shared agreement-path order for `cust-1` triggers a party-account 404 and DLQ redelivery noise in ProjectManagement's consumer; operational noise, not a gate failure.

## What was done well

- The restore uses the **exact prior** `targetUrl` read from `GET /_sim/cpq/config` (not a hard-coded OrderIntakeStub), and `PUT /config` is a validated merge, so only `targetUrl` changes and is returned to its original value; `null` is restored correctly when the prior value was unset.
- `run_smoke` restores in a `finally` guarded by `intake_open`, so restore runs after any failure once the repoint has applied; a failed restore is recorded as a FAIL check and forces exit 1 (no silent success when the simulator is left pointed at ProductOrdering).
- The fake mirrors GET/PUT config and `accept_order` refuses unless `targetUrl` is ProductOrdering, so the self-check fails if the repoint is removed or reordered; the three new assertions check the first PUT, the submission count, and the final restored value.
- The change is minimal and exactly scoped (one script + two runbook notes); the runbook notes match the landed script and the shared smoke behavior (`scripts/smoke-test.mjs:697-705`), and no manual repointing is claimed.
- TDD red → green observed by the developer (accept_order refuses without the repoint); ruff check/format and `py_compile` clean; no secrets/tokens logged (only the restored targetUrl value).

## Verification performed (this review)

| Check | Command / inspection | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-pm-assignment-and-checklists` | `c0dafac4449d17ffc34dde89dee291dba7763d6edb0ab7bf6c28b33980636b79` (matches assignment) |
| Evidence digest after review | same command after report/board writes | `c0dafac4449d17ffc34dde89dee291dba7763d6edb0ab7bf6c28b33980636b79` (unchanged) |
| Diff scope since cycle-3 PASS | `git diff --name-status 36846ae5..HEAD` and `git log --oneline 36846ae5..HEAD -- scripts docs services packages contracts tests infra apps` | product delta is only `scripts/smoke_pm_assignment_and_checklists.py` and the two runbook notes; rest is factory records and board messages |
| Smoke self-check | `uv run python scripts/smoke_pm_assignment_and_checklists.py --self-check` | exit 0; `smoke checks PASS`; 3 new CPQ-config assertions PASS (repoint before submission, restored to prior, finally restore check) |
| Seed self-check | `uv run python scripts/seed_pm_assignment_and_checklists.py --self-check` | exit 0 (`seed self-check PASS`) |
| Ruff check + format, compile | `uv run ruff check scripts/smoke_pm_assignment_and_checklists.py scripts/seed_pm_assignment_and_checklists.py`; `uv run ruff format --check ...`; `uv run python -m py_compile scripts/smoke_pm_assignment_and_checklists.py` | clean; 2 files formatted; py_compile exit 0 |
| Restore-on-failure probe | in-process import of the script; `FakeSmokeApi` (a) `accept_order` raises `SmokeError` → finally restores exact prior, two PUTs, exit 1; (b) `restore_order_intake` raises → FAIL recorded, exit 1; (c) normal run → exact prior restored, one submission; (d) prior `None` → restored `None` | PASS — restore runs on failure and failed restore yields exit 1 |
| Simulator config semantics | read `simulators/cpq/src/cpq_simulator/router.py:484-488,563-663`; `contracts/openapi/simulators/cpq.yaml` targetUrl/`null` documentation | PASS — GET/PUT `/config` require admin; PUT is a validated merge (only `targetUrl` updated); `null` accepted as fail-safe default |
| Shared smoke restore behavior | read `scripts/smoke-test.mjs:610-705` | PASS — restores simulator to OrderIntakeStub at end of release smoke (the condition DEPLOY-02 compensates for) |
| Runbook text vs script | read `docs/runbooks/deploy-dev.md:2783-2795` and `docs/runbooks/pm-assignment-and-checklists.md:549-561` alongside the script diff and `infra/cdk-outputs.dev.json` resolution | PASS — notes state resolve `Galaxy-dev-ProductOrdering.ApiEndpoint` from outputs, PUT `/_sim/cpq/config` before the order leg, restore prior afterwards even on failure; matches script; no manual repointing |
| OpenSpec strict validation | `npx openspec validate add-pm-assignment-and-checklists --strict` | valid (exit 0) |
| Cycle-7 receipt cross-check (carried forward, not re-run here) | `factory/test-report.md` cycle 7 (testRun 9f35ab9c:1), `factory/log.md` entries 72-78 | infra 36 suites/770, contract pair 345/0 xfail, security 53, integration 26, portal 198, ui-kit 122, api-clients 8, route parity 25=25, seed/smoke self-checks green |
| Board threads | `board show m-4605`, `m-4601`, `m-4595`; ack/reply | m-4605 acked and answered; m-4601 acked and answered; m-4595 fix confirmed in-thread |

Test-output notes: the smoke self-check output contains only PASS/FAIL check lines (all PASS, exit 0); the seed self-check and ruff/format runs are clean. Cycle-7 report notes the same pre-existing out-of-scope suite noise (Powertools idempotency warnings) and the known full combined-process `tests/security` failures (14 m-0200 cross-harness + 2 MAIN-SEC-01/m-4503).

## Accepted residuals (unchanged)

- DEF-PM-07 pre-existing `pillow 13.0.0` CVE-2026-137940 pip-audit advisory; MAIN-SEC-01 two pre-existing merged-main archetype timeout assertions (m-4503, out of scope).
- Task 11.3 closed as not applicable (no table-level DSQL grant; shared cluster admin posture ICA-12; append-only/immutability by absent UPDATE/DELETE SQL + static source scan).
- Unscoped PGM rule reads and template maintenance; m-3409/O-1 standalone bypass acked without publish with the ≤30 s fallback poll; m-4418 Studio transport pre-existing/out of scope.
- DEPLOY-04 minor operational noise: shared agreement-path order for `cust-1` triggers a party-account 404 and DLQ redelivery noise in the ProjectManagement consumer; not a gate failure.
- Live dev-environment Playwright e2e remains gated (no deployed dev env); live dev smoke legs 2-10 and the release-stage re-run remain the operator gate after this fix.
- Cycle-2/3 advisories CR-12, CR-5, CR-6, CR-10, CR-11 plus new advisory CR-13 remain open and non-blocking.
