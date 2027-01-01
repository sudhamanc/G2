# Security review: assign-projects-through-user-groups

- **Change:** `assign-projects-through-user-groups` (roadmap row 33, initiative `consolidate-requirements-and-close-stakeholder-gaps`)
- **Stage:** `review-security` (mode `code`) — **re-review cycle 2** after the F-1 test-harness fix
- **Author:** `security-reviewer`
- **Date:** 2027-01-01
- **Checkout:** `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/assign-projects-through-user-groups`, branch `change/assign-projects-through-user-groups`, HEAD `6905e3f4e0c7d2e9e806439003c83fac2b479fe0`
- **Validation receipt:** `0d1e1b97-2242-48bf-8040-3c7df2758404:1`
- **Test run (echoed):** `c1bcbca3-7819-4d42-9023-4fe5e300f651:1`
- **Implementation digest before review:** `67a0344064a9ef7a4534293923ca404db038ac9dd17692d6e1efa1b847de1f33`
- **Implementation digest after review:** `67a0344064a9ef7a4534293923ca404db038ac9dd17692d6e1efa1b847de1f33` — unchanged, equals the assigned digest
- **Verdict:** **PASS** — finding **F-1 (major, `test-engineer`) is fixed and verified in both module orders**; thread `m-6066` verified and closed by `security-reviewer`. No product, infra, contract or script file changed since the first review (`git diff 898f048a..HEAD` touches only `tests/security/test_assign_through_groups.py`, `factory/test-report.md`, `factory/log.md`, `factory/review-code.md` and board records), so the first review's threat-model hooks 1–15 stand. Two advisories remain recorded, non-blocking: **A-1** (`devops-engineer`, pillow CVE, `m-6067`) and **A-2** (`backend-developer`, correlation fallback nit, `m-6068`).

---

## 1. Re-review summary

**What changed since the first review (HEAD `898f048a`):**

- `tests/security/test_assign_through_groups.py` (+46 lines) — the F-1 fix, test code only: `IDENTITY_IDEMPOTENCY_TABLE = "galaxy-idempotency-contract"`, a `_identity_idempotency_env()` context manager that pins `IDEMPOTENCY_TABLE_NAME` to the identity-access table and restores it, and the deletion-guard test now runs under `with _identity_idempotency_env(), identity_caller_injection():` so the identity-access handler's process-wide `IdempotencyGateway` binds its persistence layer to `galaxy-idempotency-contract` (the table this module's moto fixture also creates), not `galaxy-idempotency-pm-contract`. The module fixture and `_clear_idempotency_tables` use the same constant; the PM-handler tests keep the PM table env. `tests/security/test_user_groups.py` is **untouched** (`git diff 898f048a..HEAD -- tests/security/test_user_groups.py` is empty; no delivered assertion was weakened).
- `factory/test-report.md` — CR-2 accuracy corrections and the new F-1 verification rows, receipt `c1bcbca3-7819-4d42-9023-4fe5e300f651:1`, digest `67a03440…1f33`.
- `factory/log.md`, `factory/review-code.md`, `.opencode/board/messages/*` — records only.
- **No file under `infra/`, `services/`, `packages/`, `apps/`, `contracts/` or `scripts/` changed** (`git diff --stat 898f048a..HEAD -- infra services packages apps contracts scripts` is empty).

**F-1 fix verified (fresh runs, this checkout, HEAD `6905e3f4`):**

| Command | Result |
|---|---|
| `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_user_groups.py -q` | **33 passed** (was 14 failed / 19 passed before the fix) |
| `uv run --with cedarpy pytest tests/security/test_user_groups.py tests/security/test_assign_through_groups.py -q` (reverse) | **33 passed** |
| `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py -q` | **13 passed** |
| `uv run --with cedarpy pytest tests/security/test_user_groups.py -q` | **20 passed** |
| `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_pm_assignment_policy.py -q` | **34 passed** |
| `uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py tests/security/test_user_groups.py -q` | **41 passed** |
| `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_pm_assignment_policy.py tests/security/test_user_groups.py -q` | **54 passed** |
| `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_project_management_security.py tests/security/test_user_groups.py -q` | **56 passed** (no new cross-module pollution) |

F-1 is **resolved**. Board: `m-6066` verified (`board verify m-6066 --by security-reviewer`) and closed (`board close m-6066 --by security-reviewer`); reply `m-6084` from `test-engineer`.

---

## 2. Findings

### F-1 — RESOLVED (was MAJOR) — owner `test-engineer` — files `tests/security/test_assign_through_groups.py`, `tests/security/test_user_groups.py`

**Security test-order pollution: `test_user_groups.py` failed 14/20 when run after `test_assign_through_groups.py`.**

- **Root cause (cycle 1):** the new module's autouse fixture pinned `IDEMPOTENCY_TABLE_NAME` to `galaxy-idempotency-pm-contract`; its deletion-guard test drove the identity-access handler under that env, so the handler's `IdempotencyGateway._ensure_decorated` cached a persistence layer bound to the PM contract table for the rest of the pytest process (`packages/py-common/src/galaxy_common/idempotency.py:240-280`); `test_user_groups.py`'s moto mock created only `galaxy-idempotency-contract`, so its 14 idempotent calls hit a missing table (HTTP 500). The three deletion-guard security tests of `test_user_groups.py` were among the 14.
- **Fix verified (cycle 2):** `IDENTITY_IDEMPOTENCY_TABLE` and `_identity_idempotency_env()` in `tests/security/test_assign_through_groups.py` (`git diff 898f048a..HEAD`: lines 966-1016 and the deletion-guard `with` at 1904) pin the identity-access leg to `galaxy-idempotency-contract` and restore the previous env afterwards; the identity-access handler's binding now matches `test_user_groups.py`'s table. All eight F-1 commands above pass in both orders; no delivered assertion in `tests/security/test_user_groups.py` was changed.
- **Residual risk:** test-only; none for product behaviour. No new test file or dependency added.

### A-1 — MINOR (advisory, non-blocking, open follow-up) — owner `devops-engineer` — file `uv.lock`

`uvx pip-audit` over the exported locked requirements (`uv export --frozen --all-packages --no-dev --no-emit-workspace --no-hashes`) reports **one** known vulnerability: `pillow 13.0.0`, `CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`), `fix_versions: []`. Pulled transitively by `fpdf2 2.9.0`; both were in `uv.lock` before this change and no PDF/report code is touched. No fixed release exists yet; track upstream. Root `npm audit --omit=dev` reports 0 vulnerabilities. Board message `m-6067` (non-actionable).

### A-2 — NIT (advisory, non-blocking, open follow-up) — owner `backend-developer` — file `services/identity-access/src/identity_access/groups.py`

`_current_correlation_id` (`groups.py:702-707`) falls back to the raw request header `x-correlation-id` when `get_correlation()` is `None`. In production `tmf_handler` always binds the validated/substituted id via `use_correlation` (`packages/py-common/src/galaxy_common/handler.py:245-254`), so the fallback is effectively dead; the guard client also rejects control characters in outbound headers (`project_management_client.py:317-339`). No secret, PII or injection risk. Optional hardening: run the fallback through `resolve_correlation_id`. Board message `m-6068` (non-actionable).

**No blocker or major finding remains. No product code, IAM, Cedar policy, contract or secret finding in either cycle.**

---

## 3. Threat-model verification hooks 1–15 — result and evidence

Product code is byte-identical to the first review's tree (`git diff 898f048a..HEAD` has no product/infra diff); every hook below re-verified for the new tree with the fresh runs in §4 and the same file/line evidence.

| Hook | Result | Evidence (checkout) |
|---|---|---|
| 1 — Cedar texts and policy set | **Verified** | `infra/lib/identity-stack.ts:1049-1064, 1084-1094, 1476-1478`; `infra/lib/project-management-stack.ts:401-408, 436-443, 522-579, 644-649`; `ProjectManagementGroupQueueClaim` guard at 537-543; `GroupTarget` in no permit; 20-policy count and statement checks `tests/security/test_assign_through_groups.py:410-471`; real-Cedar matrix 474-1121 (13-test suite green, fresh); `npm --prefix infra test` 221 passed (fresh); cdk-nag clean (synth exit 0, unchanged infra); real-VP acceptance and deploy cases are deploy-stage items (RR-2) |
| 2 — Claim authorization (ISS-1) | **Verified** | `domain/assignment.py:312-337, 471-542`; `assignment.py:466-499`; `repository.py:3143-3148`; tests `1122-1210` (non-member PM 403 generic, group admin non-member 403, member 200, concurrent 409, unassigned/person-owned unchanged, directory failure 503) pass in the fresh runs |
| 3 — Row-derived decisions | **Verified** | `domain/assignment.py:340-385`; `assignment.py:502-557, 298-394`; group admin matrix + removed authority `1279-1428`; m-5834 plain-member assign/transfer 403 `1211-1278`; rule scope `domain/assignment.py:1154-1197` |
| 4 — Group queue read | **Verified** | `assignment.py:1037-1108`; `domain/assignment.py:1313-1370`; `repository.py:3406-3458`; tests `1429-1532` (named/collection, outsider/unknown 403 no oracle, direct 403 after queue read) |
| 5 — Eligible-target read | **Verified** | `assignment.py:1116-1153, 1195-1353`; `domain/assignment.py:1378-1498`; `repository.py:3466-3632`; shared `escape_like` `packages/py-common/src/galaxy_common/directory.py:432-439`; tests `1533-1630`; `tests/repo/test_no_fstring_sql.py` 8 passed (fresh) |
| 6 — Deletion guard | **Verified** | `project_management_client.py:103-105, 211-297, 552-616`; `groups.py:702-790`; `infra/lib/identity-access-stack.ts:101, 148, 206-207`; synthesized policy inspected in cycle 1 (one `ssm:GetParameter` on the exact ARN, env var present; infra unchanged); tests `1856-1984` pass; contract/security guard tests 50 passed (fresh) |
| 7 — Display names | **Verified** | `directory.py:DISPLAY_NAME_SQL`, `display_names`, `group_names`, `group_names_for_users`; `reads.py:159-226`; `domain/assignment.py:433-463`; `users.py:_user_items`; logs carry ids/reasons only; `OversightView.tsx:39-40`; user-group suites 20/41/33/56 passed fresh |
| 8 — Hosting and live channel | **Verified** | `infra/lib/web-hosting-stack.ts:19, 85-93, 102-132, 227-249, 262-271`; `infra/bin/galaxy.ts` two prop lines; `infra/test/web-hosting-stack.test.ts` in the fresh 221-test run; `tests/security/test_assign_through_groups.py:1985-2016` passes (cycle-1 synthesis inspection: Studio `/tmf-api/event/*`, Portal none, Portal CSP one `wss://` host) |
| 9 — Rule path | **Verified** | `assignment.py:809-1014`; `domain/assignment.py:939-1107, 1115-1197`; migrations `0167`–`0169`; tests `1631-1731` |
| 10 — Events | **Verified** | `events.py:project_assignment_change_spec` (ids + mode only, four nullable owner slots); same-transaction history/outbox; refused commands publish nothing `1732-1855`; bridge untouched |
| 11 — Input handling and SQL | **Verified** | closed models `assignment.py:133-182`; xor target 610-635; UUID parse 628-634, 1022-1035, 1156-1179; `fields=` allow-lists `domain/__init__.py:542-569`; shared `escape_like`; `tests/repo/test_no_fstring_sql.py` 8 passed (fresh) |
| 12 — IAM and infra | **Verified** | `infra/lib/identity-access-stack.ts:99-101, 148, 196-207`; other stacks add no IAM; migrations byte-identical to packaged copies; cdk-nag clean (infra unchanged since cycle 1; stack suites 221 passed fresh) |
| 13 — Dependencies and secrets | **Verified with advisory A-1** | `npm audit --omit=dev` 0 (cycle 1, no dependency change since); `pip-audit` 1 advisory (pillow, no fix, pre-existing); secret grep clean (references/placeholders/smoke fixture only); no secret in runtime configs/bundles/logs (`test_security__runtime_config_and_portal_bundle_carry_no_publishing_key` passes) |
| 14 — Frontend | **Verified** | tokens in memory only (`cognito.ts:4-5, 135-145`); no `dangerouslySetInnerHTML` in new views/components; `EligibleTargetDialog.tsx:15, 177` `SearchablePicker`; `RefusalNotice.tsx:50-62`; `GroupQueueView.tsx:123-125` `readOnlyHidden`; `OversightView.tsx:39-40`; no app file changed since cycle 1 |
| 15 — Threat-model control re-check | **Verified** | All "Yes" STRIDE controls located in code; ISS-1/ADV-1/2/3/4/5/7 implemented in design, contract and code; RR-1..RR-11 recorded in `docs/demo/assign-projects-through-user-groups.md:597-612` and `docs/runbooks/pm-assignment-and-checklists.md:1371-1388`; the security suites are green in both module orders (F-1 resolved) |

---

## 4. Checks performed in this checkout (fresh evidence)

| Check | Command (from the checkout root) | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest assign-projects-through-user-groups` | `67a03440…1f33` — matches assigned |
| Evidence digest after review | same command after all checks | `67a03440…1f33` — unchanged |
| Product/infra diff since first review | `git diff --stat 898f048a..HEAD -- infra services packages apps contracts scripts` | empty (only the security test, factory records and board files changed) |
| F-1 order 1 | `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_user_groups.py -q` | **33 passed** |
| F-1 order 2 (reverse) | `uv run --with cedarpy pytest tests/security/test_user_groups.py tests/security/test_assign_through_groups.py -q` | **33 passed** |
| F-1 standalone | `… test_assign_through_groups.py -q` / `… test_user_groups.py -q` | **13 passed / 20 passed** |
| F-1 pairs | `… test_assign_through_groups.py test_pm_assignment_policy.py -q` / `… test_pm_assignment_policy.py test_user_groups.py -q` | **34 passed / 41 passed** |
| Wider combinations | `… test_assign_through_groups.py test_pm_assignment_policy.py test_user_groups.py -q` / `… test_assign_through_groups.py test_project_management_security.py test_user_groups.py -q` | **54 passed / 56 passed** |
| Contract suites | `uv run pytest tests/contract/test_assign_through_groups.py tests/contract/test_user_groups.py -q` | **50 passed** |
| SQL safety guard | `uv run pytest tests/repo/test_no_fstring_sql.py -q` | **8 passed** |
| Changed infra stack suites | `npm --prefix infra test -- --runInBand test/web-hosting-stack.test.ts test/identity-access-stack.test.ts test/identity-stack.test.ts test/project-management-stack.test.ts test/portal-events-stack.test.ts` | **221 passed** (5 suites) |
| OpenSpec validation | `npx openspec validate assign-projects-through-user-groups --strict` | valid |
| Board inbox | `board threads --open --to security-reviewer --change assign-projects-through-user-groups --run 4b609c73-…` | no threads; `m-6066` was fixed by `test-engineer` (`m-6084`) and is now **verified and closed** |
| `tests/security/test_user_groups.py` unchanged | `git diff 898f048a..HEAD -- tests/security/test_user_groups.py` | empty |
| Test receipt check | `factory/test-report.md` head | digest `67a03440…1f33` and receipt `c1bcbca3-7819-4d42-9023-4fe5e300f651:1` match the assignment; F-1 verification rows recorded |

Carried from cycle 1 (files unchanged since, so not re-run): `npm audit --omit=dev` (0), `uvx pip-audit` (1 advisory: pillow), secret grep over changed files, `npm --prefix infra run synth` (exit 0, cdk-nag clean) and the synthesized-template inspection (exact-ARN `ssm:GetParameter`, Studio `/tmf-api/event/*`, Portal CSP one `wss://` host). Not run in this stage (deploy stage / environment): `secret_scan_gate.py` (SKIP — needs AWS session), live hosted and real-VP checks (task 13.2), Postgres-backed integration files, and the full `tests/security` directory in one process (collection fails in this env on `No module named 'inventory_sync'`).

---

## 5. Residuals, deploy-stage items and notes

- **Accepted residuals RR-1..RR-11** are recorded in `docs/demo/assign-projects-through-user-groups.md:597-612` and `docs/runbooks/pm-assignment-and-checklists.md:1371-1388`; no item is a missing control (RR-1 write skew, RR-2 `.isEmpty()`/`containsAny` at deploy, RR-3 forwarded-token guard read, RR-4 display-name exposure, RR-5 group-queue non-disclosure, RR-6 Studio event-hub front door, RR-7 public live-channel address, RR-11 membership read on every claim).
- **Deploy-stage items** (not PASS conditions here): real Verified Permissions smoke matrix (design.md:2460-2473), live hosted Portal/Studio checks, `secret_scan_gate.py`, and the dev release (task 13.x; not done at this stage).
- **Advisory follow-ups (open, non-blocking):** A-1 `m-6067` (`devops-engineer`), A-2 `m-6068` (`backend-developer`, nit).
- **Board records:** `m-6066` verified and closed by `security-reviewer` (reply `m-6084`); `m-6065` was an untagged duplicate of `m-6066` and is not forwarded.
- **Working tree note (not a finding):** untracked board files from other sessions and the stray `openspec/changes/assign-projects-through-user-groups/factory/.dispatch-check.tmp` remain for the director; no code outside this report was edited by this review.

---

## 6. Verdict

**PASS.** F-1 is fixed and verified in both module orders with fresh runs; no product, infra, contract or script file changed since the first review, so the threat-model hooks 1–15 and every critical control hold; `m-6066` is verified and closed; no blocker or major finding remains. Only the two recorded advisories (A-1, A-2) remain as non-blocking follow-ups. Remaining risk: the accepted residuals RR-1..RR-11 and the deploy-stage verification items listed in §5.
