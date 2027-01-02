# Security review: assign-projects-through-user-groups

- **Change:** `assign-projects-through-user-groups` (roadmap row 33, initiative `consolidate-requirements-and-close-stakeholder-gaps`)
- **Stage:** `review-security` (mode `code`) — **cycle 3: merged-tree re-review** (after `origin/main` merge `2f2a4f62` and reconciliation commit `6851193a`)
- **Author:** `security-reviewer`
- **Date:** 2027-01-02
- **Checkout:** `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/assign-projects-through-user-groups`, branch `change/assign-projects-through-user-groups`, HEAD `6851193a87b3549a18cae31963defa85019b284d` (merge `2f2a4f62`; prior reviewed HEAD `6905e3f4`; merge base with `origin/main` `11353c24`)
- **Validation receipt:** `0d1e1b97-2242-48bf-8040-3c7df2758404:1`
- **Test run (echoed):** `c0efe8e3-fd6e-478a-a738-7f1434dd5935:1`
- **Implementation digest before review:** `d38eb0a34f033bd28b1c30dbc12184ec6261f5d6d47ce9492dd1559fa5eaa802`
- **Implementation digest after review:** `d38eb0a34f033bd28b1c30dbc12184ec6261f5d6d47ce9492dd1559fa5eaa802` — unchanged, equals the assigned digest
- **Verdict:** **PASS** — the merged tree's controls hold, threat-model hooks 1–15 re-verified, **no live security check was lost in the merge reconciliation**, no blocker or major finding. **F-1** (cycle 1, `test-engineer`) remains fixed and verified; thread `m-6066` verified and closed by `security-reviewer`. Advisories **A-1** (`devops-engineer`, `m-6067`) and **A-2** (`backend-developer`, `m-6068`) remain recorded, non-blocking follow-ups. Pre-existing Studio CSS defect D-6 (`frontend-developer`, `m-6050`) is out of this change's scope; no new CSS finding and no e2e-secret finding was raised by this review.

---

## 1. Merged-tree re-review (cycle 3)

**What changed since cycle 2 (HEAD `6905e3f4` → HEAD `6851193a`):**

- `2f2a4f62` merged `origin/main` into the branch. The merge brought main's Studio-admin, model-registry and agent-runtime work and resolved the conflict in `infra/lib/web-hosting-stack.ts` / `infra/test/web-hosting-stack.test.ts` and the auto-merged `infra/bin/galaxy.ts`. The resolution keeps **both** features' additive lines: main's `modelRegistry` prefix/pick/runtime key (`infra/lib/web-hosting-stack.ts:41, 112`) beside this change's `eventHub` prefix/pick and Portal live-channel wiring (`:111, 130-131, 136, 139`); `connect: [signIn]` for Studio (`:115`); Portal `connect: portalConnect` built from `[signIn, documents]` plus at most one guarded `wss://` host (`:130-131, 139`); no CORS; `infra/bin/galaxy.ts` keeps `eventHubApiEndpoint: eventHub.apiEndpoint`, `portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint` and main's `modelRegistry: modelRegistry.apiEndpoint` and `AgentRuntimeStack`.
- `6851193a` reconciled the three main-merged test guards (M-1 `tests/contract/test_studio_shell_and_admin.py`, M-2 `tests/security/test_studio_shell_and_admin.py`, M-3 `tests/integration/test_plan_item_sites.py`) plus factory records and board messages. No production file is touched by the reconciliation commit.
- **This change's own security files are byte-identical to cycle 2:** `git diff 6905e3f4..HEAD -- infra/lib/identity-stack.ts infra/lib/project-management-stack.ts infra/lib/identity-access-stack.ts infra/lib/portal-events-stack.ts services/identity-access/src services/project-management/src packages/py-common/src` is empty; `tests/security/test_assign_through_groups.py`, `tests/security/test_user_groups.py`, `tests/security/test_pm_assignment_policy.py`, `tests/contract/test_assign_through_groups.py`, `tests/contract/test_user_groups.py` are unchanged; the contract files (`identity-access.yaml` 1.4.0, `project-management.yaml` 1.6.0, `asyncapi/project-management.yaml` 1.4.0) are unchanged.

**Re-verified on the merged tree (fresh runs, §4):** Cedar policy count 20 and the real-Cedar matrix (54 passed for this change's security suites; both module orders 33/33); the row-derived claim/assign decisions and m-5834 claim guard; group queue, eligible targets, deletion guard and display names; contract suites (50 passed); SQL guard (8 passed); changed infra stacks including the merged web-hosting suite (310 passed, 8 suites); `cdk synth` exit 0 (cdk-nag clean on the merged app, including the new agent-runtime and model-registry stacks); `npx openspec validate … --strict` valid. **M-1, M-2 and M-3 guards pass (10 / 15 / integration pair 70+1 skipped, both orders).**

### 1.1 No live security check was lost — reconciliation audit

The coordinator constraint was checked line by line against the removed lines of `6851193a` (`git show 6851193a -- <file> | grep '^-'`).

- **M-2 — `tests/security/test_studio_shell_and_admin.py` (15/15 pass, fresh).** The removed lines are docstring/comment text and stale literal forms only: `"connect: [signIn, documents]" in hosting` (replaced by `const portalConnect = [signIn, documents];` + `connect: portalConnect` in the Portal block), the two stale single-line `apis: pick(...)` literals (replaced by exact named-list equality for Studio and Portal: Studio = identityAccess, orchestration, productOrdering, productCatalog, serviceCatalog, eventHub, modelRegistry; Portal = projectManagement, identityAccess, productOrdering) and `"runtimeConfig(baseConfig), webAclArn"` (replaced by `...baseConfig,` + the guarded `VITE_APPSYNC_EVENTS_URL` line + exact `VITE_` key sets). Every live current-tree security assertion is present and stronger:
  - exact connect-src construction `` `connect-src 'self' ${props.connect.join(' ')}` ``;
  - only one literal connect array (`connect: [signIn]`); `connect: [signIn, modelRegistry]` absent;
  - Portal `portalConnect` exactly `[signIn, documents]`, exactly one `portalConnect.push(`, exact guarded push `if (liveChannelUrl !== undefined) portalConnect.push(\`wss://${Fn.select(2, Fn.split('/', liveChannelUrl))}\`);` (one `wss://` host, derived, guarded), and no `'*'` in the Portal connect construction;
  - exact `modelRegistry` and `eventHub` prefixes; exact Studio/Portal pick lists (no other API origin forwarded);
  - exact Studio runtime-config keys `VITE_EVENT_HUB_API_BASE_URL`, `VITE_IDENTITY_ACCESS_API_BASE_URL`, `VITE_MODEL_REGISTRY_API_BASE_URL` and no live-socket key; exact Portal `VITE_APPSYNC_EVENTS_URL` guarded by `liveChannelUrl !== undefined`;
  - `apiKey`, `APPSYNC_API_KEY`, `events-api-key`, `SecretValue` absent from the hosting stack; no `new iam.Role`/`new iam.User`/`secretsmanager`/`ssm`/`sqs`/`lambda` construct; one each of `s3.Bucket`, `cloudfront.Distribution`, `cloudfront.ResponseHeadersPolicy`, `cloudfront.Function`; only WAF `iam.PolicyStatement` statements.
  - The Studio-admin-only proof `_added_lines(...)` still compares the **fixed** range `896ec001..9ee9e47d` (not a widened literal allow-list; `STUDIO_CHANGE_BASE`/`STUDIO_CHANGE_HEAD` are pinned full SHAs resolved by `rev-parse --verify` with an assertion; `_studio_change_range()` at `tests/security/test_studio_shell_and_admin.py:415-431`), and the forbidden-add regex (IAM/Secret/Role/Bucket/Function/addBehavior/WebAcl/waf/certificate/connect) is unchanged.
  - **Conclusion: every live security check in M-2 was preserved; none was removed or weakened.**
- **M-1 — `tests/contract/test_studio_shell_and_admin.py` (10/10 pass, fresh).** `CONTRACT_DIGESTS["openapi/identity-access.yaml"]` is now the current-tree digest `d3189f034565aedc3e8914a4074f92879a84149ae474ab50afe38eafe0e76322` (independently measured with `shasum -a 256`; model-registry `2bde49cd…` and asyncapi `7a0abe10…` unchanged and matching). `_branch_base()` moved to the fixed `STUDIO_CHANGE_BASE = 896ec0017d05ceee7f60ddf1c86564b61a8a8dd5` / `STUDIO_CHANGE_HEAD = 9ee9e47d970d2c37acf68de07376f616123b5f04` (both resolve as commits; `git diff --name-only 896ec001 9ee9e47d -- contracts` is empty), so the no-contract-delta proof compares the Studio change's own fixed range rather than a moving merge-base — a fixed-range proof, not a widened allow-list. `CONTRACT_FILE_COUNT == 36`, the untracked-contracts check and the generated-clients sync test are retained.
- **M-3 — `tests/integration/test_plan_item_sites.py`.** Removed lines are the import-time comment, the import-time AWS-credential pop loop and the old fixture signature only; the credential save/set/restore remains in the moto fixture, and no test or assertion changed. The env snapshot is restored immediately after harness setup and re-applied only inside the module-scoped autouse `_harness_environment` fixture, which restores the caller's environment afterwards. **Authentication is not disabled:** `tests/integration/test_agent_runtime_and_mcp_gateway.py` is untouched by `6851193a` (not in its file list) and keeps its own auth setup (`_patched_environment(_environment(...))` sets `GALAXY_AUTH_ISSUER`/`GALAXY_AUTH_JWKS_URL`/`GALAXY_AUTH_AUDIENCE`/`GALAXY_AUTH_TOKEN_ENDPOINT` per test, `AuthConfig` and the 401/403 refusal tests run). The pair passes in both orders (70 passed / 1 skipped each).

### 1.2 Merge resolution — hosting and synthesis inspection

- `infra/lib/web-hosting-stack.ts:87-93` (ADV-4 shape check) unchanged; `:130-131, 136, 139` (Portal guarded `wss://` host) unchanged; `:115` Studio `connect: [signIn]`; `:111-112` Studio runtime keys; `:41` model-registry prefix and `:112` runtime key are main's additive lines. No CORS.
- Synthesized `infra/cdk.out/Galaxy-dev-WebHosting.template.json` (fresh synth): Studio behaviors `/tmf-api/{identityAccessManagement,processFlowManagement,productOrderingManagement,productCatalogManagement,serviceCatalogManagement,event/*,modelRegistryManagement/*}`; Portal behaviors only `projectManagement`, `identityAccessManagement`, `productOrderingManagement` (no event-hub behavior); Studio CSP unchanged (no `wss://`); Portal CSP `connect-src` = `'self'` + sign-in + documents + exactly one `wss://` host derived by `Fn::Select(2, Fn::Split('/', …))`; `/tmf-api/event/*` behavior `CACHING_DISABLED` + `ALL_VIEWER_EXCEPT_HOST_HEADER` + `https-only`, `ALLOW_ALL` methods.
- Synthesized resource set of the WebHosting stack is unchanged from cycle 1 (2 distributions, 2 response-headers policies, 1 web-ACL custom resource, CDK-internal roles/functions only) — no new IAM/secret/SSM/SQS/Lambda construct beyond the additive lines.
- Synthesized `infra/cdk.out/Galaxy-dev-IdentityAccess.template.json`: still exactly one `ssm:GetParameter` on the exact parameter ARN `arn:aws:ssm:us-east-2:<account>:parameter/galaxy/dev/project-management/api-endpoint` (and the `GALAXY_PM_API_ENDPOINT_PARAMETER` env var).
- `npm --prefix infra run synth` exit 0 on the merged app (`AwsSolutionsChecks` applied in `infra/bin/galaxy.ts:63`; the new agent-runtime stack's `containerUriValidationSkipped` acknowledgement is its own documented annotation, not a new suppression of this change).

---

## 2. Findings

### F-1 — RESOLVED (was MAJOR) — owner `test-engineer` — files `tests/security/test_assign_through_groups.py`, `tests/security/test_user_groups.py`

Fixed in cycle 2 (`IDENTITY_IDEMPOTENCY_TABLE = "galaxy-idempotency-contract"` and `_identity_idempotency_env()` around the deletion-guard identity-access leg; `tests/security/test_user_groups.py` untouched), verified there and re-verified on the merged tree: both module orders 33 passed (fresh); thread `m-6066` verified and closed by `security-reviewer` (reply `m-6084`). Residual risk: none.

### A-1 — MINOR (advisory, non-blocking, open follow-up) — owner `devops-engineer` — file `uv.lock`

`uvx pip-audit` over the exported locked requirements reports one known vulnerability: `pillow 13.0.0`, `CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`), `fix_versions: []`, pulled via `fpdf2 2.9.0`; pre-existing and untouched by this change (no PDF/report code changed). No fixed release exists; track upstream. Root `npm audit --omit=dev` 0. Board message `m-6067`.

### A-2 — NIT (advisory, non-blocking, open follow-up) — owner `backend-developer` — file `services/identity-access/src/identity_access/groups.py`

`_current_correlation_id` (`groups.py:702-707`) falls back to the raw request header `x-correlation-id` when `get_correlation()` is `None`; unreachable in production (`tmf_handler` binds the resolved id via `use_correlation`, `packages/py-common/src/galaxy_common/handler.py:245-254`), and outbound headers reject control characters (`project_management_client.py:317-339`). Optional hardening: run the fallback through `resolve_correlation_id`. Board message `m-6068`.

**No blocker or major finding.** No new CSS finding and no e2e-secret finding from this review (D-6, the pre-existing out-of-scope Studio styling defect, remains `frontend-developer`'s advisory `m-6050`).

---

## 3. Threat-model verification hooks 1–15 — result and evidence (merged tree)

This change's product, IAM and Cedar files are unchanged since cycle 2; each hook is re-verified on the merged tree with the fresh runs in §4 and the same evidence.

| Hook | Result | Evidence |
|---|---|---|
| 1 — Cedar texts and policy set | **Verified** | `infra/lib/identity-stack.ts:1049-1064, 1084-1094, 1476-1478`; `infra/lib/project-management-stack.ts:401-408, 436-443, 522-579, 644-649`; `ProjectManagementGroupQueueClaim` guard at 537-543; `GroupTarget` in no permit; policy count 20 and real-Cedar matrix in `tests/security/test_assign_through_groups.py:410-1121` (this change's security suites 54 passed, fresh); merged cdk-nag clean; real-VP cases are deploy-stage (RR-2) |
| 2 — Claim authorization (ISS-1) | **Verified** | `domain/assignment.py:312-337, 471-542`; `assignment.py:466-499`; `repository.py:3143-3148`; tests `1122-1210` pass fresh; F-1 both orders 33/33 |
| 3 — Row-derived decisions | **Verified** | `domain/assignment.py:340-385`; `assignment.py:502-557, 298-394`; tests `1211-1428` (m-5834 plain-member assign/transfer 403; group-admin matrix; removed authority) |
| 4 — Group queue read | **Verified** | `assignment.py:1037-1108`; `domain/assignment.py:1313-1370`; `repository.py:3406-3458`; tests `1429-1532` |
| 5 — Eligible-target read | **Verified** | `assignment.py:1116-1153, 1195-1353`; `domain/assignment.py:1378-1498`; `repository.py:3466-3632`; shared `escape_like` `directory.py:432-439`; tests `1533-1630`; SQL guard 8 passed fresh |
| 6 — Deletion guard | **Verified** | `project_management_client.py:103-105, 211-297, 552-616`; `groups.py:702-790`; `infra/lib/identity-access-stack.ts:101, 148, 206-207`; synthesized policy still one exact-ARN `ssm:GetParameter`; tests `1856-1984` and contract 50 passed fresh |
| 7 — Display names | **Verified** | shared `DISPLAY_NAME_SQL`, batched `display_names`/`group_names`/`group_names_for_users`; `reads.py:159-226`; `domain/assignment.py:433-463`; logs ids/reasons only; `OversightView.tsx:39-40`; user-group suites 20/41/33/54 passed fresh |
| 8 — Hosting and live channel | **Verified** | `infra/lib/web-hosting-stack.ts:19, 87-93, 102-133, 227-249, 262-271` (merged lines as §1.2); `infra/bin/galaxy.ts` kept props; merged infra suites 310 passed; `tests/security/test_assign_through_groups.py:1985-2016` passes; synthesis: Studio event-hub + model-registry behaviors, Portal unchanged, Portal CSP one `wss://` host |
| 9 — Rule path | **Verified** | `assignment.py:809-1014`; `domain/assignment.py:939-1107, 1115-1197`; migrations 0167–0169; tests `1631-1731` |
| 10 — Events | **Verified** | `events.py:project_assignment_change_spec` (ids + mode only, four nullable owner slots); same-transaction history/outbox; refusals publish nothing `1732-1855`; bridge untouched |
| 11 — Input handling and SQL | **Verified** | closed models `assignment.py:133-182`; xor target 610-635; UUID parse 628-634, 1022-1035, 1156-1179; `fields=` allow-lists `domain/__init__.py:542-569`; shared `escape_like`; SQL guard 8 passed fresh |
| 12 — IAM and infra | **Verified** | `infra/lib/identity-access-stack.ts:99-101, 148, 196-207`; project-management has no new IAM; merged `cdk synth` exit 0 (cdk-nag clean); WebHosting synthesized resource set unchanged |
| 13 — Dependencies and secrets | **Verified with advisory A-1** | `npm audit --omit=dev` 0 (carried; lockfile unchanged for this change's scope); `pip-audit` 1 advisory (pillow, no fix, pre-existing); secret grep clean; no secret in runtime configs/bundles/logs; no e2e-secret finding |
| 14 — Frontend | **Verified** | tokens in memory only; no `dangerouslySetInnerHTML` in new views; `EligibleTargetDialog` `SearchablePicker`; `RefusalNotice` text nodes; `GroupQueueView` `readOnlyHidden`; `OversightView` owner labels; M-2 live source checks pass |
| 15 — Threat-model control re-check | **Verified** | all "Yes" STRIDE controls located; ISS-1/ADV-1/2/3/4/5/7 implemented in design, contract and code; RR-1..RR-11 recorded (`docs/demo/assign-projects-through-user-groups.md:597-612`, `docs/runbooks/pm-assignment-and-checklists.md:1371-1388`); merged-tree guards M-1/M-2/M-3 pass with no live security check lost (§1.1) |

---

## 4. Checks performed in this checkout (fresh evidence)

| Check | Command (from the checkout root) | Result |
|---|---|---|
| Evidence digest before review | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest assign-projects-through-user-groups` | `d38eb0a3…a802` — matches assigned |
| Evidence digest after review | same command after all checks | `d38eb0a3…a802` — unchanged |
| Merge scope | `git diff --stat 6905e3f4..HEAD -- infra/lib/identity-stack.ts infra/lib/project-management-stack.ts infra/lib/identity-access-stack.ts infra/lib/portal-events-stack.ts services/identity-access/src services/project-management/src packages/py-common/src` | empty (this change's security files unchanged by the merge) |
| Merge resolution — hosting | `git diff 6905e3f4..HEAD -- infra/lib/web-hosting-stack.ts` | additive `modelRegistry` only; this change's eventHub/Portal/live-channel lines and ADV-4 check intact |
| This change's security suites | `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_pm_assignment_policy.py tests/security/test_user_groups.py -q` | **54 passed** |
| F-1 orders | `uv run --with cedarpy pytest tests/security/test_assign_through_groups.py tests/security/test_user_groups.py -q` and reverse | **33 passed / 33 passed** |
| M-2 Studio security guard | `uv run --with cedarpy pytest tests/security/test_studio_shell_and_admin.py -q` | **15 passed** |
| M-1 Studio contract guard | `uv run pytest tests/contract/test_studio_shell_and_admin.py -q` | **10 passed** |
| M-3 integration pair | `uv run pytest tests/integration/test_plan_item_sites.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q` and reverse | **70 passed, 1 skipped** each order |
| This change's contract suites | `uv run pytest tests/contract/test_assign_through_groups.py tests/contract/test_user_groups.py -q` | **50 passed** |
| SQL safety guard | `uv run pytest tests/repo/test_no_fstring_sql.py -q` | **8 passed** |
| Merged infra stack suites | `npm --prefix infra test -- --runInBand test/web-hosting-stack.test.ts test/identity-access-stack.test.ts test/identity-stack.test.ts test/project-management-stack.test.ts test/portal-events-stack.test.ts test/model-registry-stack.test.ts test/agent-runtime-stack.test.ts test/pm-assignment-config.test.ts` | **310 passed** (8 suites) |
| CDK synth + cdk-nag | `npm --prefix infra run synth` | **exit 0**, "Successfully synthesized" |
| Synthesized template inspection | node reads of `infra/cdk.out/Galaxy-dev-{WebHosting,IdentityAccess}.template.json` | Studio behaviors incl. `/tmf-api/event/*` + `/tmf-api/modelRegistryManagement/*`; Portal 3 behaviors (no event hub); Portal CSP one `wss://` host; event-hub behavior uncached + `ALL_VIEWER_EXCEPT_HOST_HEADER` + `https-only`; one exact-ARN `ssm:GetParameter`; no new WebHosting constructs |
| M-1 fixed range and digests | `shasum -a 256` on the three contracts; `git cat-file -t 896ec001… 9ee9e47d…`; `git diff --name-only 896ec001 9ee9e47d -- contracts` | digests match the pinned values (`d3189f03…`, `2bde49cd…`, `7a0abe10…`); both SHAs resolve as commits; range diff for `contracts/` empty |
| M-3 untouched agent-runtime test | `git show --stat 6851193a --name-only | grep test_agent_runtime` | 0 (not touched by the reconciliation) |
| OpenSpec validation | `npx openspec validate assign-projects-through-user-groups --strict` | valid |
| Board | `board threads --open --to security-reviewer --change assign-projects-through-user-groups --run efadde0e-…` | no threads; `m-6066` closed; `m-6067`/`m-6068` recorded advisories |
| Test receipt check | `openspec/changes/assign-projects-through-user-groups/factory/test-report.md` | digest `d38eb0a3…a802`, validation receipt `0d1e1b97-…:1`, merged-tree reconciliation section lists every moved assertion; M-1/M-2/M-3 verification recorded |

Not run in this stage (deploy stage / environment limits): `tests/security/secret_scan_gate.py` (SKIP — needs an AWS session), real Verified Permissions smoke and live hosted checks (`tasks 13.2`), Postgres-backed integration files, the full `tests/security` directory in one process (collection fails in this env on `No module named 'inventory_sync'`). Carried from earlier cycles on unchanged files: `npm audit --omit=dev` (0), `uvx pip-audit` (1 advisory pillow), secret grep over changed files.

---

## 5. Residuals, deploy-stage items and notes

- **Accepted residuals RR-1..RR-11** recorded in the demo and runbook; no item is a missing control.
- **Deploy-stage items** (not PASS conditions): real Verified Permissions `.isEmpty()`/`containsAny` result, DSQL two-column `CHECK`/`DROP INDEX` outcome, live deletion-guard probe, live hosted-live-updates run, `secret_scan_gate.py`, and the dev release (`tasks 13.1–13.2`).
- **Advisory follow-ups (open, non-blocking):** A-1 `m-6067` (`devops-engineer`), A-2 `m-6068` (`backend-developer`); D-6 `m-6050` (pre-existing Studio CSS, `frontend-developer`, out of this change's scope).
- **Working tree note (not a finding):** untracked board files from other sessions and the stray `openspec/changes/assign-projects-through-user-groups/factory/.dispatch-check.tmp` remain for the director; this review changed only this report.

---

## 6. Verdict

**PASS.** Merged tree (`6851193a`) verified: this change's security files are unchanged since cycle 2 and hooks 1–15 still hold (this change's security suites 54 passed, both F-1 orders 33/33, contract 50, SQL guard 8, merged infra stacks 310, synth exit 0 with cdk-nag clean, Portal CSP one `wss://` host, one exact-ARN `ssm:GetParameter`). The merge resolution is additive (main's `modelRegistry` beside this change's `eventHub`/live-channel lines; no CORS; no new CSP origin, IAM, secret or resource). **Every live security check in the reconciled guards was preserved; none was removed or weakened** — M-2 keeps its fixed-range Studio proof and adds live current-tree assertions, M-1 pins current digests with the fixed `896ec001..9ee9e47d` range, and M-3 restores the process environment without disabling the agent-runtime authentication setup (`test_agent_runtime_and_mcp_gateway.py` untouched; pair 70 passed / 1 skipped both orders). No blocker or major finding; only the recorded advisories A-1 and A-2 remain. Remaining risk: RR-1..RR-11 and the deploy-stage verification items.
