# Security review: assign-projects-through-user-groups

- **Change:** `assign-projects-through-user-groups` (roadmap row 33, initiative `consolidate-requirements-and-close-stakeholder-gaps`)
- **Stage:** `review-security` (mode `code`) — **cycle 5: post-deploy smoke-script fix (D-SMOKE-1/D-SMOKE-2)** on HEAD `30cb56bf`
- **Author:** `security-reviewer`
- **Date:** 2027-01-02
- **Checkout:** `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/assign-projects-through-user-groups`, branch `change/assign-projects-through-user-groups`, HEAD `30cb56bfed53f37afc92f32b381dc7f27becf8be` (parent `a06da478`; merge `87695195`; reviewed merged tree `6851193a`)
- **Validation receipt:** `0d1e1b97-2242-48bf-8040-3c7df2758404:1`
- **Test run (echoed):** `303321bc-7eed-4e92-aeea-1e9fe495b591:1`
- **Implementation digest before review:** `aeee478df93ad16848a72f70025c5361b961167be7675fd50c6697e000c7619c`
- **Implementation digest after review:** `aeee478df93ad16848a72f70025c5361b961167be7675fd50c6697e000c7619c` — unchanged, equals the assigned digest
- **Verdict:** **PASS** — the only code change since `a06da478` is `scripts/smoke_assign_through_groups.py` (D-SMOKE-1/D-SMOKE-2 smoke-script alignment). **No security assertion was weakened:** the non-member claim leg still asserts the ADV-7 wording that names the condition in words and never the group (`message_excludes=(TEMP_GROUP_NAME,)`, exact-message equality), the group-name-in-refusal negative control still proves a group-naming refusal fails the run, the missing-correlation-id and non-TMF-body negative controls remain, no token/secret/email is printed, and the three legs that set `require_message=False` still assert status, reason, TMF Error shape, no count headers and correlation echo. No product, contract, infra or test file changed, so threat-model hooks 1–15 and the merged-tree verification (cycles 3–4) stand; **no live security check was lost; the change is additive**. **F-1** remains resolved and `m-6066` closed; advisories **A-1** (`devops-engineer`, `m-6067`) and **A-2** (`backend-developer`, `m-6068`) stand; no blocker or major finding.

---

## 1. D-SMOKE fix review (cycle 5)

**Diff since the cycle-4 reviewed tree (`a06da478` → `30cb56bf`):**

- `scripts/smoke_assign_through_groups.py` (+37 / −12) — the only code file changed.
- `openspec/changes/assign-projects-through-user-groups/factory/{deploy-report.md,log.md}` and `tasks.md` (13.1 checkbox) — factory records.
- `git diff a06da478..30cb56bf --name-status -- infra services packages apps contracts tests` is **empty**: no product, contract, infra or test file changed. `tests/security/test_assign_through_groups.py` and the other security suites are byte-identical to cycle 3/4.
- `.opencode/board/messages/*` — records only.

**What the script change does (and why it does not weaken any security assertion):**

1. **D-SMOKE-1 — three bare 403/404 legs made message-optional, status/reason still required.** `require_message=False` is added at `scripts/smoke_assign_through_groups.py:2658` (cleanup delete 404), `:2925` (non-covering member's direct project read 403) and `:3322` (group read 404 after the deletion-guard delete), each with `expected_status` and `expected_reason` unchanged (404 `NotFound`, 403 `Forbidden`). `tmf_error_problems` (`:395-455`) still unconditionally asserts: status equals expected, body is a TMF `Error` object, no non-TMF keys, `code` equals status, `reason` present and equal to expected, `status` field, no `x-total-count`/`x-result-count` headers, and the `X-Correlation-Id` echo. Only the optional `message` expectation is relaxed (`if require_message and …` at `:433`), which matches the delivered error model (`TmfApiError(AUTHORIZATION)` / `TmfApiError(NOT_FOUND)` omit the optional message; delivered `scripts/smoke_user_groups.py` and the contract/security tests assert status/reason only). The in-process fake now returns the live bare shape (`:1664-1667, 1686-1689, 1781-1786, 1807-1813, 1951-1958`), so the self-check no longer passes on a stricter fake than the deployed API.
2. **D-SMOKE-2 — non-member claim leg asserts the ADV-7 wording without the group's identity.** At `:2961-2977` the leg now expects exactly `Caller is not a member of the user group that owns project '<project_id>'` (the documented wording, design.md:2070/2682, contract `forbiddenClaimNonMember`) **and keeps `message_excludes=(TEMP_GROUP_NAME,)`**; exact-message equality means the message can carry neither the group's name nor its id, and the exclusion is a second, explicit guard on the group's name. The fake returns the ADV-7 wording by default (`:2334-2346`). The docstring (`:17-27`) is updated to match.
3. **Negative controls kept and still effective.** The controls tuple at `:3446-3475` still includes `{"no_correlation_header": True}` ("a missing correlation id fails the run"), `{"non_tmf_error_body": True}` ("a non-TMF refusal body fails the run") and `{"group_name_in_claim_refusal": True}` ("a claim refusal that names the group fails the run"); the fake's toggle at `:2343` replaces the ADV-7 message with `Caller is not a member of user group '<name>'` (containing `TEMP_GROUP_NAME`), so the claim-leg verdict fails and `for name, flags in controls` (`:3498-3500`) asserts the run exits 1. Fresh `--self-check` output confirms all three negative controls PASS (exit=1).
4. **No secret, token or email printed.** The self-check's print-hygiene leg (`:3395-3403`) asserts `token_leaks == 0 and email_like_lines == 0` across all printed lines; the diff adds no print/emit of a token or secret. Live sign-in values come from Secrets Manager and are never printed (unchanged by this diff).
5. **No weakening elsewhere.** The other refusal legs (member not covering the customer → 400 naming the customer; group admin naming a non-member → 403; non-admin naming a group target → 403) are untouched and keep their message assertions. No assertion was removed, no leg was skipped and nothing was mocked away in the live path (the fake is the offline self-check only).

**Fresh verification on `30cb56bf`:** `uv run python scripts/smoke_assign_through_groups.py --self-check` → **exit 0, 23 PASS, 0 FAIL** ("smoke self-check PASS"), including the three named negative controls and "the run prints no secret, token or email — token_leaks=0 email_like_lines=0". This change's security suites 54 passed; M-2 Studio security guard 15 passed; M-1 Studio contract guard 10 passed (fresh, §4).

**Record note (non-security, no finding):** the handoff states the post-fix live smoke (30 PASS, exit 0 against dev `a06da478`) is recorded in `deploy-report.md`; in the committed `factory/deploy-report.md` at `30cb56bf` §13.2 still shows the pre-fix outcome (live smoke exit 1, D-SMOKE-1/2 routed) with "re-run the live smoke once after the fix", while the post-fix self-check (23 PASS) and live smoke (30 PASS, exit 0) results are recorded in `factory/log.md` (entries 86–87) and referenced in `factory/test-report.md:9, 633-634`. Both records agree that the fix was verified; only the placement in the deploy report is pending its owner's next report update (`devops-engineer`). Not a security condition for PASS.

---

## 2. Threat-model hooks 1–15 and prior cycles (product tree unchanged)

The product/contract/infra/test tree at `30cb56bf` is identical to `87695195`/`a06da478`, which is identical to the `6851193a` merged tree reviewed in cycle 3 (`git diff a06da478..30cb56bf -- infra services packages apps contracts tests` empty). Therefore:

- **Threat-model hooks 1–15 are Verified** as recorded in cycle 3 (same files, lines and tests): Cedar schema and 20 policies with the m-5834 `!(context has targetUserGroups)` claim guard and no `GroupTarget` permit (`infra/lib/project-management-stack.ts:401-408, 436-443, 522-579, 644-649`; `infra/lib/identity-stack.ts:1049-1064, 1084-1094, 1476-1478`); row-derived claim/assign decisions (`domain/assignment.py:312-385`, `assignment.py:466-557`, `repository.py:3143-3148`); group queue and eligible targets (`assignment.py:1037-1108, 1116-1353`; `domain/assignment.py:1313-1498`; `repository.py:3406-3632`); deletion guard with SSM base-URL allowlist and one exact-ARN `ssm:GetParameter` (`project_management_client.py:103-105, 211-297, 552-616`; `groups.py:702-790`; `infra/lib/identity-access-stack.ts:101, 148, 206-207`); display names; hosting and CSP (`infra/lib/web-hosting-stack.ts:19, 87-93, 102-133`); rules, events, input/SQL, IAM, dependencies/secrets, frontend.
- **Merge reconciliation M-1/M-2/M-3 remains intact** with no live security check lost: M-2 keeps the fixed-range Studio proof `896ec001..9ee9e47d` and the live current-tree assertions (exact `connect-src`, one `wss://` host, no wildcard, exact Studio/Portal pick and runtime-config keys, no `apiKey`/`APPSYNC_API_KEY`/`events-api-key`/`SecretValue`, no new IAM/secret/SSM/SQS/Lambda construct); M-1 pins current contract digests with the same fixed range; M-3 restores the process env and leaves `tests/integration/test_agent_runtime_and_mcp_gateway.py` and its auth setup untouched.
- **Deploy evidence recorded (13.2) and relevant to security:** real Verified Permissions 34/34 cases matched with `errors: []` and `.isEmpty()` accepted (fallback not needed); DSQL two-column `CHECK`s valid and `DROP INDEX` applied; deletion guard live 409/204 PASS (malformed-SSM 503 leg covered offline, not exercised live by supervisor instruction); hosted Portal runtime config carries `wss://…/event/realtime` with no publishing key and `hosted-live-updates.spec.ts` 12/12 against the deployed addresses; `GALAXY_POLICY_FORCE_FAIL` absent in all 147 functions. `secret_scan_gate.py` live exit 1 is the known project-wide scanner-defect profile (281 unaccepted hits, no real secret, nothing from this change; already recorded/human-accepted for `add-user-groups`) — recorded residual, not a finding.

---

## 3. Findings

### F-1 — RESOLVED (was MAJOR) — owner `test-engineer` — `tests/security/test_assign_through_groups.py`, `tests/security/test_user_groups.py`

Fixed in cycle 2, verified in cycles 2–5 (both module orders 33/33); thread `m-6066` verified and closed (reply `m-6084`). Residual risk: none.

### A-1 — MINOR (advisory, non-blocking, open follow-up) — owner `devops-engineer` — file `uv.lock`

`uvx pip-audit` on the exported locked requirements reports `pillow 13.0.0` `CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`), no fix version; pulled via `fpdf2 2.9.0`, pre-existing and untouched. Track upstream. Root `npm audit --omit=dev` 0. Board `m-6067`.

### A-2 — NIT (advisory, non-blocking, open follow-up) — owner `backend-developer` — file `services/identity-access/src/identity_access/groups.py`

`_current_correlation_id` (`groups.py:702-707`) raw `x-correlation-id` fallback when `get_correlation()` is `None`; unreachable in production, control characters rejected on outbound headers. Optional hardening: run the fallback through `resolve_correlation_id`. Board `m-6068`.

**No blocker or major finding.** No new CSS finding and no e2e-secret finding (D-6 pre-existing Studio CSS advisory `m-6050` remains out of scope).

---

## 4. Checks performed in this checkout (fresh evidence on `30cb56bf`)

| Check | Command (from the checkout root) | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest assign-projects-through-user-groups` | `aeee478d…619c` — matches assigned |
| Evidence digest after review | same command after all checks | `aeee478d…619c` — unchanged |
| Diff since cycle-4 tree | `git diff a06da478..30cb56bf --name-status` | `scripts/smoke_assign_through_groups.py`, `factory/{deploy-report.md,log.md}`, `tasks.md`, board messages only |
| Product/test/contract/infra diff | `git diff a06da478..30cb56bf --name-status -- infra services packages apps contracts tests` | **empty** |
| Smoke self-check | `uv run python scripts/smoke_assign_through_groups.py --self-check` | **exit 0, 23 PASS, 0 FAIL** ("smoke self-check PASS") |
| Key negative controls | same output, `grep` | "a missing correlation id fails the run — exit=1", "a non-TMF refusal body fails the run — exit=1", "a claim refusal that names the group fails the run — exit=1" — all PASS |
| Print hygiene leg | same output | "the run prints no secret, token or email — token_leaks=0 email_like_lines=0" PASS |
| This change's security suites | `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_pm_assignment_policy.py tests/security/test_user_groups.py -q` | **54 passed** |
| M-2 Studio security guard | `uv run --with cedarpy pytest tests/security/test_studio_shell_and_admin.py -q` | **15 passed** |
| M-1 Studio contract guard | `uv run pytest tests/contract/test_studio_shell_and_admin.py -q` | **10 passed** |
| Script security audit | reading the diff against `tmf_error_problems` (`scripts/smoke_assign_through_groups.py:395-455`), the claim leg (`:2961-2977`), the fake (`:2334-2346, 1664-1668, 1786-1788, 1813-1815, 1957-1960`) and the controls (`:3446-3500`) | require_message=False relaxes only the optional message; status/reason/TMF shape/no count headers/correlation echo still asserted; ADV-7 message with `message_excludes=(TEMP_GROUP_NAME,)` kept; negative controls kept; no token/secret printed |
| Board | `board threads --open --to security-reviewer --change assign-projects-through-user-groups --run 802b9568-…` | no threads; `m-6066` closed; `m-6067`/`m-6068` recorded advisories |
| Test receipt check | `openspec/changes/assign-projects-through-user-groups/factory/test-report.md` | digest `aeee478d…619c`, run `30cb56bf`, validation receipt `0d1e1b97-…:1`; self-checks 23/45 PASS; all suites green; traceability 136/136 |

Carried from cycle 3/4 on the byte-identical product tree: merged infra stack suites 310 passed, `npm --prefix infra run synth` exit 0 (cdk-nag clean), synthesized-template inspection, M-3 integration pair 70 passed / 1 skipped both orders, contract suites 50 passed, SQL guard 8 passed, OpenSpec valid, contract-digest shasum match. Carried from earlier cycles: `npm audit --omit=dev` 0, `uvx pip-audit` 1 advisory (pillow), secret grep.

Not run in this stage (environment / deploy limits): real AWS-backed live smoke (deploy-stage evidence already recorded), `tests/security/secret_scan_gate.py` live (needs AWS session; known scanner profile recorded), Postgres-backed integration files, full `tests/security` in one process (`inventory_sync` missing in this env).

---

## 5. Residuals and notes

- **Accepted residuals RR-1..RR-11** recorded in the demo and runbook; no item is a missing control.
- **Deploy-stage items:** 13.1 PASS (release exit 0, 30 stacks, smoke test passed); 13.2 evidence recorded with D-SMOKE-1/2 routed and now fixed by the smoke-script alignment (the live smoke re-run result 30 PASS / exit 0 is recorded in `factory/log.md` entries 86–87 and `factory/test-report.md:9, 633-634`; the deploy report's §13.2 header awaits its owner's update — record note above).
- **Known scanner profile:** `secret_scan_gate.py` live exit 1 = project-wide scanner defects (281 unaccepted hits, no real secret, nothing from this change); recorded residual, not a finding.
- **Advisory follow-ups (open, non-blocking):** A-1 `m-6067`, A-2 `m-6068`; D-6 `m-6050` out of scope.
- **Working tree note (not a finding):** untracked board files from other sessions and the stray `factory/.dispatch-check.tmp` remain for the director; this review changed only this report.

---

## 6. Verdict

**PASS (D-SMOKE fix re-review on `30cb56bf`).** The D-SMOKE-1/D-SMOKE-2 fix touches only `scripts/smoke_assign_through_groups.py` (plus factory records): three bare 403/404 legs set `require_message=False` while still asserting status, reason, TMF Error shape, no count headers and correlation echo; the non-member claim leg asserts the ADV-7 wording with `message_excludes=(TEMP_GROUP_NAME,)` and exact-message equality (no group name or id can appear); the group-name-in-refusal, missing-correlation-id and non-TMF-body negative controls remain and pass; no token, secret or email is printed (self-check leg `token_leaks=0 email_like_lines=0`); fresh `--self-check` is 23 PASS, 0 FAIL, exit 0. No product, contract, infra or test file changed since `a06da478`, so threat-model hooks 1–15, the merged-tree reconciliation audit and the deploy-stage security results hold, and **no live security check was lost**. No blocker or major finding; only advisories A-1 and A-2 remain. Remaining risk: RR-1..RR-11 and the recorded deploy-stage/scanner residuals.
