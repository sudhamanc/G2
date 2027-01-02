# Security review: assign-projects-through-user-groups

- **Change:** `assign-projects-through-user-groups` (roadmap row 33, initiative `consolidate-requirements-and-close-stakeholder-gaps`)
- **Stage:** `review-security` (mode `code`) — **cycle 4: docs-only main merge re-confirmation** (HEAD `87695195` on top of the reviewed merged tree `6851193a`)
- **Author:** `security-reviewer`
- **Date:** 2027-01-02
- **Checkout:** `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/assign-projects-through-user-groups`, branch `change/assign-projects-through-user-groups`, HEAD `876951958d01a3bf1e2aaa52f07baa1bc0de0ee1` (merge of `origin/main` `c4c716df`; prior reviewed HEAD `6851193a`; merge base with `origin/main` `11353c24`)
- **Validation receipt:** `0d1e1b97-2242-48bf-8040-3c7df2758404:1`
- **Test run (echoed):** `240ab21f-c018-445f-9710-28d4866dc9a1:1`
- **Implementation digest before review:** `bba2b8b2913dfcb9d5d4c2270a3ec711ddaf5fd53566d298f5095a7aaaf5d1e9`
- **Implementation digest after review:** `bba2b8b2913dfcb9d5d4c2270a3ec711ddaf5fd53566d298f5095a7aaaf5d1e9` — unchanged, equals the assigned digest
- **Verdict:** **PASS** — the merge of `origin/main` `c4c716df` into `87695195` is **docs-only and additive**: `git diff 6851193a..87695195 --name-status` lists only `docs/roadmap/full-platform.md` (one roadmap line adding the ADR-0057 reservation to row 9), factory records and board messages — **no product, test, contract, script or infra file changed**, so the cycle-3 merged-tree PASS, threat-model hooks 1–15, the reconciliation audit and **every live security check** still hold. **No live security check was lost; the merge is additive.** **F-1** remains fixed and verified (`m-6066` closed); advisories **A-1** (`devops-engineer`, `m-6067`) and **A-2** (`backend-developer`, `m-6068`) stand as recorded, non-blocking follow-ups; pre-existing D-6 (`frontend-developer`, `m-6050`) is out of this change's scope; no new CSS or e2e-secret finding.

---

## 1. Docs-only merge to `87695195` (cycle 4)

**Diff since the reviewed merged tree (`6851193a` → `87695195`):**

```
M  docs/roadmap/full-platform.md
A  openspec/changes/assign-projects-through-user-groups/factory/deploy-report.md
M  openspec/changes/assign-projects-through-user-groups/factory/log.md
M  openspec/changes/assign-projects-through-user-groups/factory/review-code.md
M  openspec/changes/assign-projects-through-user-groups/factory/review-security.md
A  .opencode/board/messages/m-6324.json, m-6325.json, m-6346.json, m-6360.json,
   m-6363.json, m-6366.json, m-6370.json
```

- `git diff 6851193a..87695195 --name-status -- infra services packages apps contracts scripts tests` is **empty**: no product code, migration, contract, generated client, infra, Portal/Studio app, script or test differs from the tree reviewed in cycle 3.
- `docs/roadmap/full-platform.md` is the only non-factory file: one row-9 line gains `docs/adr/0057-per-agent-tool-configuration.md` in its `Writes` list (the coordinator's ADR-0057 reservation from `origin/main` `c4c716df`). Documentation only; no security boundary.
- The factory records (`deploy-report.md` added; `log.md`, `review-code.md`, `review-security.md` updated by the director's record commits `c0d9b692` / `4790a03f`) and board messages are records only.
- The test report's re-run records (working tree, uncommitted at review time) carry the new receipt `240ab21f-c018-445f-9710-28d4866dc9a1:1`, the new digest `bba2b8b2…d1e9` and the run line `87695195`; they state the same finding — no product, test, contract or infra file differs from `6851193a` — and list the fresh counts on this tree.

**Consequence:** the cycle-3 verdict stands unchanged. Because the product/infra/contract/test tree is byte-identical to `6851193a`, the merged-tree evidence in §§2–4 (merge resolution in `infra/lib/web-hosting-stack.ts`, synthesis inspection, reconciliation audit M-1/M-2/M-3, hooks 1–15, digest-matched checks) applies to `87695195` verbatim. This cycle re-ran the security-relevant suites fresh on `87695195` (§5).

**No live security check was lost; the merge is additive.** No file that carries a security assertion, a Cedar policy, an IAM statement, a CSP host, a runtime-config key or a secret reference changed in this range.

---

## 2. Merge resolution, reconciliation audit and hook status (carried from cycles 1–3, re-confirmed)

### 2.1 Threat-model verification hooks 1–15 — **Verified** on the merged tree (unchanged on `87695195`)

| Hook | Result | Evidence |
|---|---|---|
| 1 — Cedar texts and policy set | **Verified** | `infra/lib/identity-stack.ts:1049-1064, 1084-1094, 1476-1478`; `infra/lib/project-management-stack.ts:401-408, 436-443, 522-579, 644-649`; `ProjectManagementGroupQueueClaim` guard at 537-543; `GroupTarget` in no permit; policy count 20 and real-Cedar matrix `tests/security/test_assign_through_groups.py:410-1121` (fresh: 54 passed with the policy and user-group suites) |
| 2 — Claim authorization (ISS-1) | **Verified** | `domain/assignment.py:312-337, 471-542`; `assignment.py:466-499`; `repository.py:3143-3148`; tests `1122-1210`; F-1 orders 33/33 fresh |
| 3 — Row-derived decisions | **Verified** | `domain/assignment.py:340-385`; `assignment.py:502-557, 298-394`; tests `1211-1428` (m-5834 plain-member assign/transfer 403; group-admin matrix; removed authority) |
| 4 — Group queue read | **Verified** | `assignment.py:1037-1108`; `domain/assignment.py:1313-1370`; `repository.py:3406-3458`; tests `1429-1532` |
| 5 — Eligible-target read | **Verified** | `assignment.py:1116-1153, 1195-1353`; `domain/assignment.py:1378-1498`; `repository.py:3466-3632`; shared `escape_like` `directory.py:432-439`; tests `1533-1630`; SQL guard 8 passed (cycle 3; files unchanged) |
| 6 — Deletion guard | **Verified** | `project_management_client.py:103-105, 211-297, 552-616`; `groups.py:702-790`; `infra/lib/identity-access-stack.ts:101, 148, 206-207`; synthesized policy one exact-ARN `ssm:GetParameter`; tests `1856-1984`; contract 50 passed fresh |
| 7 — Display names | **Verified** | shared `DISPLAY_NAME_SQL`, batched `display_names`/`group_names`/`group_names_for_users`; `reads.py:159-226`; `domain/assignment.py:433-463`; logs ids/reasons only; `OversightView.tsx:39-40`; user-group suites 20/33/41/54 passed across cycles |
| 8 — Hosting and live channel | **Verified** | `infra/lib/web-hosting-stack.ts:19, 87-93, 102-133, 227-249, 262-271`; `infra/bin/galaxy.ts` kept props; cycle-3 synthesis: Studio behaviors incl. `/tmf-api/event/*` and `/tmf-api/modelRegistryManagement/*`, Portal three behaviors (no event hub), Studio CSP unchanged (no `wss://`), Portal CSP one `wss://` host via `Fn::Select`/`Fn::Split`, event-hub behavior `CACHING_DISABLED` + `ALL_VIEWER_EXCEPT_HOST_HEADER` + `https-only`, unchanged WebHosting resource set; M-2 15 passed fresh |
| 9 — Rule path | **Verified** | `assignment.py:809-1014`; `domain/assignment.py:939-1107, 1115-1197`; migrations 0167–0169; tests `1631-1731` |
| 10 — Events | **Verified** | `events.py:project_assignment_change_spec` (ids + mode only, four nullable owner slots); same-transaction history/outbox; refusals publish nothing `1732-1855`; bridge untouched |
| 11 — Input handling and SQL | **Verified** | closed models `assignment.py:133-182`; xor target 610-635; UUID parse 628-634, 1022-1035, 1156-1179; `fields=` allow-lists `domain/__init__.py:542-569`; shared `escape_like`; SQL guard 8 passed |
| 12 — IAM and infra | **Verified** | `infra/lib/identity-access-stack.ts:99-101, 148, 196-207`; project-management no new IAM; cdk-nag clean (`npm --prefix infra run synth` exit 0 on the identical infra, cycle 3); WebHosting synthesized resource set unchanged |
| 13 — Dependencies and secrets | **Verified with advisory A-1** | `npm audit --omit=dev` 0; `pip-audit` 1 advisory (pillow, no fix, pre-existing, `uv.lock` unchanged); secret grep clean; no secret in runtime configs/bundles/logs; no e2e-secret finding |
| 14 — Frontend | **Verified** | tokens in memory only; no `dangerouslySetInnerHTML` in new views; `EligibleTargetDialog` `SearchablePicker`; `RefusalNotice` text nodes; `GroupQueueView` `readOnlyHidden`; `OversightView` owner labels; M-2 live source checks 15 passed fresh |
| 15 — Threat-model control re-check | **Verified** | all "Yes" STRIDE controls located in the unchanged tree; ISS-1/ADV-1/2/3/4/5/7 implemented; RR-1..RR-11 recorded (`docs/demo/assign-projects-through-user-groups.md:597-612`, `docs/runbooks/pm-assignment-and-checklists.md:1371-1388`); merged-tree guards M-1 (10 passed fresh) / M-2 (15 passed fresh) / M-3 (70 passed + 1 skipped both orders, cycle 3) pass with no live security check lost |

### 2.2 No live security check was lost — reconciliation audit (cycle 3, unchanged)

Audited from the removed lines of `6851193a` and re-confirmed by fresh runs on `87695195`:

- **M-2 — `tests/security/test_studio_shell_and_admin.py` (15 passed fresh).** Removed lines were docstring/comment text and stale literal forms only; each is replaced by a stronger live current-tree assertion: exact `` `connect-src 'self' ${props.connect.join(' ')}` ``; one literal connect array (`connect: [signIn]`); `connect: [signIn, modelRegistry]` absent; Portal `connect: portalConnect` from `const portalConnect = [signIn, documents];` with exactly one guarded `portalConnect.push(\`wss://${Fn.select(2, Fn.split('/', liveChannelUrl))}\`)` and no `'*'`; exact `modelRegistry`/`eventHub` prefixes; exact Studio/Portal pick lists; exact Studio runtime-config keys (`VITE_EVENT_HUB_API_BASE_URL`, `VITE_IDENTITY_ACCESS_API_BASE_URL`, `VITE_MODEL_REGISTRY_API_BASE_URL`, no live-socket key) and Portal `VITE_APPSYNC_EVENTS_URL` guarded; `apiKey`, `APPSYNC_API_KEY`, `events-api-key`, `SecretValue` absent; no `iam.Role`/`iam.User`/`secretsmanager`/`ssm`/`sqs`/`lambda` construct; one each of `s3.Bucket`, `cloudfront.Distribution`, `cloudfront.ResponseHeadersPolicy`, `cloudfront.Function`. The Studio-admin-only proof still compares the **fixed pinned** range `896ec001..9ee9e47d` (not a widened allow-list; `STUDIO_CHANGE_BASE`/`STUDIO_CHANGE_HEAD` are full SHAs resolved by `rev-parse --verify` with an assertion, `tests/security/test_studio_shell_and_admin.py:415-431`).
- **M-1 — `tests/contract/test_studio_shell_and_admin.py` (10 passed fresh).** Current-tree contract digests pinned (`identity-access` `d3189f03…`, `model-registry` `2bde49cd…`, `asyncapi/model-registry` `7a0abe10…`, independently shasum-matched in cycle 3); the no-contract-delta proof compares the same fixed range (`896ec001..9ee9e47d`, both resolve as commits; `contracts/` diff in range empty); `CONTRACT_FILE_COUNT == 36`, untracked-contract check and generated-clients sync retained.
- **M-3 — `tests/integration/test_plan_item_sites.py` (cycle 3: pair 70 passed / 1 skipped both orders).** Env snapshot restored immediately after harness setup, re-applied only inside the module-scoped `_harness_environment` fixture and restored afterwards; only comments, the import-time AWS credential pop (replaced by the moto fixture's save/set/restore) and a fixture signature changed; no assertion removed. **Authentication is not disabled:** `tests/integration/test_agent_runtime_and_mcp_gateway.py` is untouched by `6851193a` and keeps its own `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`/`GALAXY_AUTH_AUDIENCE`/`GALAXY_AUTH_TOKEN_ENDPOINT` fixture (401/403 tests run).
- **Merge resolution — `infra/lib/web-hosting-stack.ts`.** Cycle-3 evidence: additive `modelRegistry` lines beside this change's `eventHub`/live-channel wiring; `connect: [signIn]`; Portal guarded `wss://` host; no CORS; synthesis showed Studio + Portal behaviors and exactly one Portal `wss://` host; unchanged WebHosting resource set. The file is unchanged on `87695195`.

---

## 3. Findings

### F-1 — RESOLVED (was MAJOR) — owner `test-engineer` — files `tests/security/test_assign_through_groups.py`, `tests/security/test_user_groups.py`

Fixed in cycle 2 (`IDENTITY_IDEMPOTENCY_TABLE = "galaxy-idempotency-contract"` and `_identity_idempotency_env()` around the deletion-guard identity-access leg; `tests/security/test_user_groups.py` untouched); verified in cycles 2 and 3 and re-verified fresh on `87695195` (both module orders 33 passed); thread `m-6066` verified and closed by `security-reviewer` (reply `m-6084`). Residual risk: none.

### A-1 — MINOR (advisory, non-blocking, open follow-up) — owner `devops-engineer` — file `uv.lock`

`uvx pip-audit` over the exported locked requirements reports one known vulnerability: `pillow 13.0.0`, `CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`), `fix_versions: []`, pulled via `fpdf2 2.9.0`; pre-existing and untouched by this change (`uv.lock` unchanged). No fixed release exists; track upstream. Root `npm audit --omit=dev` 0. Board message `m-6067`.

### A-2 — NIT (advisory, non-blocking, open follow-up) — owner `backend-developer` — file `services/identity-access/src/identity_access/groups.py`

`_current_correlation_id` (`groups.py:702-707`) falls back to the raw request header `x-correlation-id` when `get_correlation()` is `None`; unreachable in production (`tmf_handler` binds the resolved id via `use_correlation`, `packages/py-common/src/galaxy_common/handler.py:245-254`), and outbound headers reject control characters (`project_management_client.py:317-339`). Optional hardening: run the fallback through `resolve_correlation_id`. Board message `m-6068`.

**No blocker or major finding.** No new CSS finding and no e2e-secret finding (D-6, the pre-existing out-of-scope Studio styling defect, remains `frontend-developer`'s advisory `m-6050`).

---

## 4. Checks performed in this checkout (fresh evidence on `87695195`)

| Check | Command (from the checkout root) | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest assign-projects-through-user-groups` | `bba2b8b2…d1e9` — matches assigned |
| Evidence digest after review | same command after all checks | `bba2b8b2…d1e9` — unchanged |
| Diff to the reviewed merged tree | `git diff 6851193a..87695195 --name-status` | only `docs/roadmap/full-platform.md`, factory records (`deploy-report.md` added, `log.md`, `review-code.md`, `review-security.md`) and board messages |
| Product/test/contract/infra diff | `git diff 6851193a..87695195 --name-status -- infra services packages apps contracts scripts tests` | **empty** |
| Docs merge | `git diff 6851193a..87695195 -- docs/roadmap/full-platform.md` | one row-9 line adds `docs/adr/0057-per-agent-tool-configuration.md` to `Writes`; documentation only |
| Working tree | `git status --short` (ignoring factory-generated `.opencode/agents`) | only `factory/log.md` and `factory/test-report.md` (test-engineer's run record) plus untracked board files; no code change |
| This change's security suites | `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_pm_assignment_policy.py tests/security/test_user_groups.py -q` | **54 passed** |
| F-1 orders | `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_user_groups.py -q` and reverse | **33 passed / 33 passed** |
| M-2 Studio security guard | `uv run --with cedarpy pytest tests/security/test_studio_shell_and_admin.py -q` | **15 passed** |
| M-1 Studio contract guard | `uv run pytest tests/contract/test_studio_shell_and_admin.py -q` | **10 passed** |
| This change's contract suites | `uv run pytest tests/contract/test_assign_through_groups.py tests/contract/test_user_groups.py -q` | **50 passed** |
| OpenSpec validation | `npx openspec validate assign-projects-through-user-groups --strict` | valid |
| Board | `board threads --open --to security-reviewer --change assign-projects-through-user-groups --run a1eef669-…` | no threads; `m-6066` closed; `m-6067`/`m-6068` recorded advisories |
| Test receipt check | `openspec/changes/assign-projects-through-user-groups/factory/test-report.md` | digest `bba2b8b2…d1e9`, run `87695195`, validation receipt `0d1e1b97-…:1`, statement that no product/test/contract/infra file differs from `6851193a` |

Carried from cycle 3 on the **identical** tree (re-run there, files unchanged since): merged infra stack suites 310 passed (8 suites), `npm --prefix infra run synth` exit 0 (cdk-nag clean), synthesized-template inspection (Studio behaviors, Portal CSP one `wss://` host, event-hub behavior `CACHING_DISABLED` + `ALL_VIEWER_EXCEPT_HOST_HEADER` + `https-only`, one exact-ARN `ssm:GetParameter`), M-3 integration pair 70 passed / 1 skipped both orders, SQL guard 8 passed, `shasum` contract-digest match, `896ec001`/`9ee9e47d` resolve as commits with empty `contracts/` diff. Carried from earlier cycles on unchanged files: `npm audit --omit=dev` (0), `uvx pip-audit` (1 advisory pillow), secret grep.

Not run in this stage (deploy stage / environment limits): `tests/security/secret_scan_gate.py` (SKIP — needs an AWS session), real Verified Permissions smoke and live hosted checks (`tasks 13.2`), Postgres-backed integration files, the full `tests/security` directory in one process (collection fails in this env on `No module named 'inventory_sync'`).

---

## 5. Residuals, deploy-stage items and notes

- **Accepted residuals RR-1..RR-11** recorded in the demo and runbook; no item is a missing control.
- **Deploy-stage items** (not PASS conditions): real Verified Permissions `.isEmpty()`/`containsAny` result, DSQL two-column `CHECK`/`DROP INDEX` outcome, live deletion-guard probe, live hosted-live-updates run, `secret_scan_gate.py`, and the dev release (`tasks 13.1–13.2`; `factory/deploy-report.md` records the preflight and the exit-3 stop).
- **Advisory follow-ups (open, non-blocking):** A-1 `m-6067` (`devops-engineer`), A-2 `m-6068` (`backend-developer`); D-6 `m-6050` (pre-existing Studio CSS, `frontend-developer`, out of this change's scope).
- **Working tree note (not a finding):** untracked board files from other sessions and the stray `openspec/changes/assign-projects-through-user-groups/factory/.dispatch-check.tmp` remain for the director; this review changed only this report.

---

## 6. Verdict

**PASS (re-confirmed on `87695195`).** The merge of `origin/main` `c4c716df` into `87695195` is **docs-only and additive**: the only non-factory file changed since the reviewed merged tree `6851193a` is `docs/roadmap/full-platform.md` (one roadmap `Writes` line for ADR-0057); there is **no product, test, contract, script or infra change**. The product/infra/contract/test tree is byte-identical to `6851193a`, so the cycle-3 merged-tree verification (hooks 1–15, additive merge resolution in `infra/lib/web-hosting-stack.ts`, synthesis inspection, reconciliation audit M-1/M-2/M-3, no new CSP origin/IAM/secret/resource) applies unchanged, and fresh runs on `87695195` confirm it: this change's security suites 54 passed, F-1 orders 33/33, M-2 15 passed, M-1 10 passed, contract 50 passed, OpenSpec valid. **No live security check was lost; the merge is additive.** No blocker or major finding; only the recorded advisories A-1 and A-2 remain. Remaining risk: RR-1..RR-11 and the deploy-stage verification items.
