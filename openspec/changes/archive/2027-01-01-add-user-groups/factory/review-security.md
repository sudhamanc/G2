# Security review: add-user-groups

- **Change:** `add-user-groups`
- **Stage:** `review-security` (mode `code`) — round 3, re-review after the smoke-script and docs updates (SMOKE-FIX-1 / SMOKE-DOCS)
- **Author:** `security-reviewer`
- **Date:** 2027-01-01
- **Verdict:** **PASS** — no product, contract, test or infra code changed since round 2's PASS; F-1 remains verified fixed (re-probed this round); the smoke-script fix and both docs are safe and accurate; the two prior advisories (F-2, F-3) are non-blocking and one new test-isolation advisory (F-5) is recorded.
- **Implementation digest:** `52b0a6df723ce30fc4f036ce6eb325912eb7028dfe085630475c2d11bb0c622a` (matched before and after this review; supersedes round-2 `2401dbe1…` and round-1 `b3a9906b…`)
- **Test run receipt:** `9d9619ec-1242-4686-85ff-16341ea2eba0:1` (round-2 `496b7a7f-cf08-4155-948f-99bc989d9f36:1`; round-1 `d74cc033-a5b4-44ff-8a6b-0af75ac9e50b:1`)
- **Inputs:** `factory/threat-model.md`, `factory/test-report.md` (updated receipt), `factory/deploy-report.md`, `factory/review-code.md`, `factory/review-security.md` (rounds 1–2), `scripts/smoke_user_groups.py` (SMOKE-FIX-1), `scripts/seed_pm_assignment_and_checklists.py` (unchanged seeded assignments), `docs/runbooks/user-groups.md`, `docs/demo/add-user-groups.md` (SMOKE-DOCS), `design.md`, `proposal.md`, `specs/**`, `contracts/**`, ADRs 0051/0052/0024, `AGENTS.md` §8.6, all changed files.
- **Board:** `m-5169` (F-1, major) remains **closed** by `security-reviewer`; `m-5170`, `m-5171` (F-2, F-3) and `m-5219` (F-5, new) are non-actionable advisory messages.

---

## 1. Round-3 scope and change control

Since the round-2 PASS only these changed: `scripts/smoke_user_groups.py` (SMOKE-FIX-1), `docs/runbooks/user-groups.md` and `docs/demo/add-user-groups.md` (SMOKE-DOCS), and factory records (`test-report.md`, `deploy-report.md`, `log.md`, `review-code.md`). Checked by mtime: no file under `services/`, `packages/`, `apps/`, `infra/`, `contracts/` or `tests/` is newer than the round-2 review file; `services/party-account/src/party_account/reads.py` and `tests/party-account` are the round-2 F-1 fix (unchanged). `scripts/seed_pm_assignment_and_checklists.py` is unchanged (mtime Dec 30). The live smoke, the live secret scan and `tests/integration/test_project_management_dev.py` were **not** run in this review (forbidden by the assignment).

---

## 2. Smoke script (SMOKE-FIX-1) — security review

| Criterion | Verified | Evidence |
|---|---|---|
| Coverage assertions use `pm-3`, seeded `pm-1`/`pm-2` assignments not deleted or modified | Yes | Every coverage leg (precondition, group-admin-no-coverage, member add/revoke) uses `pm-3`; the script calls only `/userGroupAuthority`, `/userGroup`, `/userGroupMember`, `/demoCustomerRecord`, `/role`, `/userRole`, `/customerProject` and `/customerProject/{id}/claim`. No call to `/customerAssignment`, `/programAssignment`, `/user/{id}/deactivate` or any user/assignment write; the only DELETE is `/userGroup/{id}` for group ids this run created. If the `pm-3` precondition fails (direct coverage or legacy membership), the run stops with a message naming `identity_customer_assignment` and never edits or deletes assignments. |
| Temporary groups always cleaned in `finally`, also after failed legs | Yes | `run_smoke` collects `created_group_ids` for both temporary groups and runs `_cleanup_groups` in a `finally` block (`DELETE /userGroup/{id}`, 204 or TMF 404 accepted, anything else reported as a cleanup failure); `except _SmokeStopped: pass` still reaches `finally`. Self-check negative controls `_DeleteFailsOnceFake`, `_Pm3CoveredFake`, `_AdminCoverageFake` assert `groups == {}` after failed runs and the cleanup PASS line is emitted (56 PASS / 0 FAIL in my run). |
| `--claim-project` opt-in, off by default, never claims in the default rerun | Yes | `claim_project: bool = False` in `run_smoke`; argparse `store_true` (default false); without it leg 12 emits `skipped: opt-in --claim-project is off; no project claimed`. Self-check asserts the fake project's `ownerUserId is None` after the default run and that `--claim-project` (opt-in test) claims it and cleans up. The claim leg only `GET /customerProject` and claims one discoverable unassigned active `customer-a` project; it creates no project and does not touch other data. |
| Static guards intact | Yes | `_command_call_problems` (AST): no `subprocess`/`pty`/`shlex` import, no `os.system`/`exec*`/`spawn*`, no `shell=True`, no call whose name contains `deploy`/`destroy`/`teardown`. `_order_submission_problems` (AST): no order-submission call, no CPQ simulator path constant (`/_sim/`, `/submissions`). Both run as checks in `run_smoke` and in `self_check`; `--self-check` shows both PASS. `static_source_checks` also pins the docstring rules and CLI flags. |
| No live calls in self-check | Yes | `--self-check` uses `FakeSmokeApi` (`is_live = False`); its `policy_outage_disabled()` returns without boto3; `boto3` is imported lazily only in `LiveSmokeApi.policy_outage_disabled`, `_read_secret` and `_sign_in`; `urllib.request.urlopen` exists only in `LiveSmokeApi.request`; the HTTP base URL is validated to `https` + `*.execute-api.us-east-2.amazonaws.com` unless `--allow-url`. Ran offline: exit 0. |
| No secrets, tokens or emails in self-check output | Yes | Ran `uv run python scripts/smoke_user_groups.py --self-check` → exit 0, 56 `PASS`, 0 `FAIL`; grep of the output for `tok-`, `@`, `Bearer`, `sk-`, `pk-`, `AKIA`, `secret=` → no match. Live tokens/passwords are read from Secrets Manager at run time (`ADMIN_SECRET`, `PM_SECRET`, `FIXTURE_SECRET` are secret **names**, not values) and never printed; sign-in errors report only the exception class. |
| Legs exercise the spec's security controls | Yes | Authority booleans only; caller with neither authority 403; group-admin designation grants no coverage (temporary `pm-3`-administered group with no members → 403 record and empty collection, then deleted and probe false/false); group-admin add/remove membership; group admin PATCH covered customers → 403 TMF `Error` with `X-Correlation-Id` and no data/count headers, group unchanged; delete → 204, gone (404 + absent from list), coverage revoked next request; `GALAXY_POLICY_FORCE_FAIL` absent on the identity-access Lambda (read-only CloudFormation/Lambda config check). |

## 3. Docs (SMOKE-DOCS) — security review

- **No secrets, token values, emails or sensitive identifiers.** Scanned `docs/runbooks/user-groups.md` and `docs/demo/add-user-groups.md`: no email addresses, no ARNs, no AWS account ids, no policy-store id, no credential values. Secret identifiers appear by **name** only (`galaxy/dev/identity/admin-user-password`, `pm-user-password`, `fixture-<username>-password`); the shell setup reads them into variables via `aws secretsmanager get-secret-value` and `sign_in` never echoes the password; tokens live only in the operator's own shell variables for the commands shown.
- **No destructive instructions.** Runbook SQL helper is documented as read-only; no `DELETE FROM`, `TRUNCATE`, `DROP` or bulk update instructions (only the note that the API itself supports no `TRUNCATE`). The demo reset notes are human/API-driven, not bulk SQL.
- **Accurate and honest on the live state.** Both docs state the first live smoke failed (20 PASS / 6 FAIL) because dev keeps the seeded `pm-1`/`pm-2` direct assignments, that those assignments are deliberate (`scripts/seed_pm_assignment_and_checklists.py`) and must not be edited or deleted for a smoke run, that the fixed smoke's **live rerun is pending**, and that no live smoke pass should be claimed until the deploy report records it. The smoke beat documents `pm-3`, cleanup and the opt-in `--claim-project` (which claims at most one discoverable project, creates none).
- **No exaggerated security claims.** The docs point to the real-VP checks recorded in the deploy report (`.isEmpty()` accepted, `containsAny` fallback not needed), the R-1 accepted risk, R-6 log hygiene, `GALAXY_POLICY_FORCE_FAIL` never set in dev, and the threat-model checks; they do not claim a clean live secret scan.

## 4. F-1 (previous major) and the remaining findings

### F-1 — RESOLVED (closed `m-5169`) — `services/party-account/src/party_account/reads.py`

Code unchanged since round 2: `_collection_scope()` separates `applies` from `scope`; a non-admin coverage-read exception raises `_fail_closed()` (one `request.unavailable`/`failed` audit row, target `PartyCollection`, TMF 503 `PolicyServiceUnavailable`, contained 500 if the audit write fails) before `authorize`; the three list handlers also raise `_fail_closed()` defensively if `applies and scope is None`; `row_filter=None` is passed only when `row_filter_applies()` is false (admin/M2M). Fresh in this round: `services/party-account` 188 passed (includes the regression test `test_transient_collection_coverage_failure_fails_closed_503_with_audit`); `tests/security/test_party_account_security.py` with `cedarpy` 29 passed; re-ran the independent one-shot-failure probe for customers, party roles and accounts: all `503 PolicyServiceUnavailable`, `vp_calls=0`, one `request.unavailable`/`failed` audit row (`PartyCollection`, actor `user-pm2`), no customer key in the body.

### F-2 — MINOR (advisory, non-blocking) — `services/identity-access/src/identity_access/group_members.py` (owner: `backend-developer`, `m-5170`)

Malformed `DELETE /userGroupMember/{id}` returns 404 before any Cedar decision and with no `request.denied` audit row. No data exposed; uniform for malformed ids (no existence oracle). Unchanged; recorded for follow-up.

### F-3 — MINOR (advisory, non-blocking) — `services/identity-access/src/identity_access/demo.py` (owner: `backend-developer`, `m-5171`)

Transient first coverage-read failure in the demo collection falls back to a re-read whose failure is an unaudited contained 500 (fail closed on data; no rows returned). Unchanged; recorded for follow-up.

### F-5 — MINOR (advisory, non-blocking) — `tests/security/test_party_account_security.py` / `tests/security/test_user_groups.py` (owner: `test-engineer`, `m-5219`)

The two security modules install their own WSGI harnesses at import (`tests/contract/party_account_wsgi.py`, `tests/contract/identity_wsgi.py`) plus module-scoped moto/idempotency fixtures; collected in one pytest process with `cedarpy` installed they collide: `uv run --with cedarpy pytest tests/security/test_party_account_security.py tests/security/test_user_groups.py -q` → 14 failed / 32 passed (first: `test_a_unassigned_pm_resolve_reference_403_no_item_data` gets 200 instead of 403). The documented invocations are green (verified this round): combined without cedarpy 45 passed / 1 skipped; cedarpy on the party file alone 29 passed. The party test module's docstring suggests `uv run --with cedarpy pytest tests/security`, which would hit the collision. Test-harness isolation only, no product or control defect; test files unchanged since the round-2 PASS.

---

## 5. Whole-change status

- **No product, contract, test or infra code changed** since the round-2 PASS (mtime and diff check). The round-2 threat-model control table (fail-closed decision path, effective coverage in every consumer and the live-channel authorizer, Cedar additivity/`principal is User`, reserved context keys, decide-before-load, idempotency, same-transaction audit without PII, seed least privilege, sync-only routes, Studio probe-first gating and no unsafe HTML/persistent tokens, the two additive `programManager` readPartyData permits, residual risks R-1–R10) stands unchanged.
- **Live deploy evidence read (deploy report):** release exit 0 (26 stacks, `Released 44e9bafb to dev`), shared release smoke passed; real Verified Permissions 33/33 (admin, group-admin own/other-group, empty-set and missing-context denies, M2M Client denies, party-account `programManager` permits; `.isEmpty()` accepted, fallback not needed); dev-cluster DSQL checks pass (`LIKE … ESCAPE '\'` literal `%`/`_`, `CHECK(length(name) BETWEEN 1 AND 200)`); `GALAXY_POLICY_FORCE_FAIL` absent on the identity-access Lambda; first live smoke 20 PASS / 6 FAIL was caused by pre-existing dev `identity_customer_assignment` rows for `pm-1`/`pm-2` (confirmed deliberate seeded demo data), not a product defect; the smoke created and deleted its temporary group and left the `identity_user_group*` tables empty. The per-item fail-closed 503 outage was not induced live (covered by self-check and suites).
- **Record note for the director (not a security finding):** `factory/deploy-report.md` still shows `Status: BLOCKED on live verification` with the smoke rerun pending and the routed question, while the updated `test-report.md` says the deploy report "now records … smoke rerun" and the runbook correctly says the live rerun is pending. The live smoke rerun of the fixed script remains a deploy-stage operator gate; its result needs recording there.

## 6. Secret-scan disposition (human decision, not rerun)

The live `tests/security/secret_scan_gate.py` was **not** rerun (human decision; this review did not run it). The deploy report records the gate as **FAILED WITH ACCEPTED FINDINGS**: an offline `--trace-file` scan over all 13,955 Langfuse observations (2026-12-11 to 2026-12-29) exited 1; the human accepted the findings (1,761 keyword-secret-value matches on text already masked `[REDACTED]`; 71 bare-secret-token matches that are commit ids, paths, tracked/public text and generated CDK resource names; 2 matches of the repository's own fixture AWS keys). No real secret was found and no observation comes from this change; the scanner defects (re-matching masked text, exceeding the Langfuse request limit) are to be fixed separately.

Assessment: this is no longer an "environment could not run it" gap but a **recorded human disposition with accepted (non-secret) findings**. It does not block PASS for this change: the change adds no agent, tracing hook, prompt, stream, queue, outbound call or secret; the repository secret-scan tests pass (15 passed, 2 cloud-gated skips); my literal scan of changed production code and the review of the smoke script, docs and factory records found no secret, token value or email. Residual: the gate's raw result is FAILED and the scanner needs the recorded fixes before a future clean re-scan; the deploy stage should keep this disposition recorded.

## 7. Evidence of checks

### 7.1 Round-3 runs (this checkout, after SMOKE-FIX-1 / SMOKE-DOCS)

| Check | Result |
|---|---|
| Evidence digest before review | `52b0a6df723ce30fc4f036ce6eb325912eb7028dfe085630475c2d11bb0c622a` — matches assignment |
| Evidence digest after review | `52b0a6df723ce30fc4f036ce6eb325912eb7028dfe085630475c2d11bb0c622a` — matches assignment |
| `uv run python scripts/smoke_user_groups.py --self-check` | exit 0; 56 PASS, 0 FAIL; output scan for `tok-`/`@`/`Bearer`/`sk-`/`pk-`/`AKIA`/`secret=` → no match |
| `uv run --directory services/party-account pytest tests -q` | 188 passed |
| `uv run --with cedarpy pytest tests/security/test_party_account_security.py -q` | 29 passed |
| `uv run pytest tests/security/test_user_groups.py tests/security/test_party_account_security.py -q` | 45 passed, 1 skipped |
| independent one-shot coverage-read failure probe (customers / partyRoles / accounts) | 503 `PolicyServiceUnavailable`, 0 VP calls, 1 `request.unavailable`/`failed` audit row (`PartyCollection`, `user-pm2`), no customer key in body |
| `uv run pytest tests/security/test_secret_scan_gate.py tests/security/test_secret_inspection.py -q` | 15 passed, 2 skipped (cloud-gated) |
| `npx openspec validate add-user-groups --strict` | valid, exit 0 |
| `uv run ruff check scripts/smoke_user_groups.py` | all checks passed |
| `git grep` for emails / ARNs / account ids / secret values in both docs | none found (Type/@type and secret names only) |
| mtime/diff check: no `services/`, `packages/`, `apps/`, `infra/`, `contracts/`, `tests/` file changed since round-2 review | confirmed |
| Board `m-5169` status | closed by `security-reviewer` |

### 7.2 Prior rounds (unchanged code)

- Round 2: digest `2401dbe1…` matched; party-account 188, cedarpy 29, contract `test_party_account_contract` + `test_user_groups` 84, integration 8, identity-access 294, py-common 714, repo guards 9, infra 823, openspec valid.
- Round 1: digest `b3a9906b…` matched; security suites 56 passed/1 skipped, contract 20, authorizer 39, seed 15, Studio 338, `cdk synth` nag-clean, `npm audit --omit=dev` 0, `pip-audit` no known vulnerabilities, literal secret scan clean.
- Live secret scan: not run; recorded human disposition (§6).

## 8. Verdict

**PASS.** The smoke-script fix is safe: it asserts coverage only with `pm-3`, never deletes or edits the seeded demo assignments, always cleans up its temporary groups in `finally` (including after failed legs), keeps the project claim opt-in and off by default, keeps the static deploy/destroy/shell/order guards, and makes no live call in self-check; its output carries no token or email. Both docs are accurate, honest about the pending live rerun, and contain no secret value, token, email or destructive instruction. No product, contract, test or infra code changed since the round-2 PASS; F-1 remains verified fixed by the fresh regression run and an independent probe. F-2, F-3 and the new F-5 (security-test harness isolation) are minor advisories recorded on the board and do not block. Remaining risk: the owner-accepted R-1 (group-admin self-add, audited, admin-revocable), the accepted residual risks R-2–R10, the pending deploy-stage live smoke rerun of the fixed script, and the recorded secret-scan disposition (`FAILED WITH ACCEPTED FINDINGS`, no real secret, nothing from this change).
