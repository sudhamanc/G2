# Deploy report — add-project-reporting-and-appointments (dev, us-east-2)

**Date:** 2026-12-11 · **Agent:** devops-engineer · **Mode:** deploy · **Env:** dev (account 203407759531, region us-east-2, profile aws-toolkit)
**Tasks:** 9.1 (deploy) + 9.2 (smoke). Task 8.3 (real-AWS suite) deliberately NOT run — separate test stage.

**Verdict: PASS** (updated 2026-12-11 after the PM-DEFECT-3 fix) — the deploy (9.1) is live and verified; the smoke (9.2) now passes **12 of 12 legs**. The one defect found in the first smoke run (**PM-DEFECT-3**, major — the report-export presigned download URL was unfetchable on real AWS) was fixed by backend-developer (`ca97ac5`), redeployed, and the export leg re-run → **HTTP 200 `application/pdf` with `%PDF` bytes**. Task 9.2 is ticked. Details in §5/§6/§12.

---

## 1. Scope of this deploy

Additive deploy of `Galaxy-dev-ProjectManagement` for change #7 (roadmap #7): the TMF646 `appointment`
resource, the project jeopardy roll-up and the exportable `statusReport` resource (nine new operations),
plus the async SQS command entry. Per the design › Deployment view: **no new stack** — the delivered
stack gains the command queue + DLQ + ESM, the command-consumer Lambda, the documents bucket
(`project-reports/` prefix) and the router env/grant additions.

The handoff pre-approved all cdk deploys for this run (`--require-approval never`).

## 2. Preflight (task 9.1)

- `aws sts get-caller-identity --profile aws-toolkit` → **account 203407759531** (AccountFullAccessRole). (The session had expired at dispatch; the human completed the `aws login` SSO sign-in before this run resumed.)
- `npm run infra:check` → **CLEAN (exit 0, 137 workspace steps PASS)** — but only after two fixes this stage committed (see §7):
  - `d797dce` — pre-existing `packages/agent-tracing` ruff I001 import-sort failures at the merge base (tests-only auto-fix; 82 tests pass). Also repaired a corrupted local `.venv` (langfuse/httpx) — environment only.
  - `21ce4eb` — **real deploy blocker:** the bundled migration copies in `infra/lambda/project-management-migrations/` were **missing the 8 new migrations (0021–0028)**. Without the sync the deploy would NOT have created `project_appointment` / `project_status_report`. Re-synced per the parity test's documented command; 11 tests pass.
- `cdk diff Galaxy-dev-ProjectManagement` — the CDK CLI in this environment diffs/deploys the **whole dependency chain** ("AI agent detected — including dependency stacks"), so the diff covered 10 stacks. The ProjectManagement changes are **additive-only** (command queue + DLQ + queue policy, command-consumer Lambda + role + ESM, documents bucket + policy, router `s3:PutObject/GetObject` on `project-reports/*`, router env `DOCUMENTS_BUCKET_NAME`/`REPORT_DOWNLOAD_TTL_SECONDS`, migration-bundle code update, two new outputs). **No replacements, no deletions.** The other stacks' diffs were pre-existing drift (see §4) — not introduced by #7.

## 3. Deploy + migration outcome

| Stack | Action | Final status |
|---|---|---|
| Galaxy-dev-Identity | UPDATE (Cedar schema: **+readProjectData/manageProjectData + ProjectCollection/ProjectRecord** — restoring #6's entries lost to drift, §4) + 5 in-place Lambda code updates | UPDATE_COMPLETE |
| Galaxy-dev-ProjectManagement | **UPDATE (additive: command queue + DLQ + ESM, command consumer, documents bucket, router grants/env, migration bundle)** | UPDATE_COMPLETE |
| Galaxy-dev-ProductOrdering | UPDATE (audience regression fix, §4) | UPDATE_COMPLETE |
| Foundation / ComponentIdentities / EventHub / ProductCatalog / CpqSimulator / PartySimulator / PartyAccount | in-place Lambda code updates only (asset-hash churn from the merged RC fixes + uv.lock) | UPDATE_COMPLETE |

**Migration outcome:** the two new tables (`project_appointment`, `project_status_report`) + six async
indexes (migrations 0021–0028) are **applied** — the `schema_migrations` ledger carries all 28 versions
and a second migration-Lambda invocation returned `applied: 0` (idempotent, up to date).

> **Migration-CR mechanism note (minor follow-up):** the `Custom::GalaxyProjectManagementMigrations`
> resource has **static properties (`{}`)**, so CloudFormation did **not** re-invoke it on this UPDATE
> deploy (its last event is the 2026-12-09 CREATE_COMPLETE). The new migrations were applied by invoking
> the deployed `MigrationFunction` directly (idempotent via the ledger; the first invocation applied all
> 8 DDLs + ledger rows and then raised on the async-index wait, the second confirmed `applied: 0`; the
> async-index jobs complete server-side). **Design follow-up for the factory:** an additive-migration
> UPDATE on an existing stack does not auto-apply unless the CR carries a property that changes with the
> migration set (e.g. a migration-set hash). Flagged, not fixed (infra design change).

**Outputs (refreshed via `node scripts/merge-cdk-outputs.mjs`, 22 stacks; no `--outputs-file`):**

- **ApiEndpoint:** `https://qxxnzyqq9c.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/projectManagement/v5`)
- **CommandQueueUrl:** `https://sqs.us-east-2.amazonaws.com/203407759531/project-management-commands`
- **DeliveryQueueUrl:** `https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-eventhub-project-management`
- **DocumentsBucketName:** `galaxy-dev-project-management-documents`

**Re-deploy idempotency:** `npx cdk deploy Galaxy-dev-ProjectManagement` → **"Galaxy-dev-ProjectManagement (no changes)"**; a follow-up `cdk diff` over the whole graph reports **0 stacks with differences**. ✓

## 4. Drift found and repaired during the deploy (all pre-existing, none introduced by #7)

1. **Live Identity VP schema had lost #6's Cedar entries.** `Galaxy-dev-Identity` was redeployed at
   2026-12-09T13:40Z (after #6's deploy and after #6's task 8.3 passed) from a branch **without**
   #6's `buildCedarSchema()` additions — the live store was missing `readProjectData`/`manageProjectData`
   + `ProjectCollection`/`ProjectRecord`, which would have made every Cedar-gated PM operation fail
   closed (503). This branch's Identity schema is a **strict superset** of live (verified: nothing
   removed, only the two PM actions + two entity types added), so redeploying Identity from this branch
   restored them additively. **Root cause: a parallel worktree redeployed a shared stack from a branch
   that predates #6's Identity entries — factory coordination issue (see Issues).**
2. **This branch was missing `793b4d7`** (PM-DEFECT-2 fix: product-ordering `GALAXY_AUTH_AUDIENCE`
   += the project-management M2M client). The full-chain deploy therefore **regressed the live
   ProductOrdering audience** (dropped the PM client → the PM consumer's order read-back would 401).
   Fixed by cherry-picking `793b4d7` (**`e94f38e`**) + the stack-test prop/assertion (**`c59fa75`**,
   a latent test gap also present on the PM branch) + redeploying ProductOrdering. The live audience
   now carries the PM client (`68htmahb3d6dfbujf6g59b2792`). **Root cause: the #7 branch was cut from
   the PM branch before the PM-DEFECT-2 fix landed — branch-hygiene issue (see Issues).**
3. **Stale CPQ-simulator template.** The live `tpl-ott-dia-3site` template (created 2026-12-06, before
   the current seed code) carried a stale `relatedParty` customer id `party-acme` that is **not a
   registered party-account customer** — the PM consumer's D12 resolution 404'd on it (transient →
   redelivery → DLQ). Re-pointed the template's `relatedParty[0].partyOrPartyRole` to `customer-a`
   (the registered party-account customer / identity-access demo key, matching the repo's seed code)
   via the documented direct-DynamoDB-update pattern (board m-0281). **Data fix, no code change.**

## 5. Smoke results (task 9.2, design › Migration Plan step 5)

Seeded via the CPQ happy path (catalog spec seeded + activated → simulator template re-pointed →
targetUrl → product-ordering → `ProductOrderCreateEvent` → hub → delivery queue → PM consumer →
party-account resolution → DSQL projection): order `082bb41d-fccc-4ea7-9eb5-de94aa76cbd2` →
project `b9cd4af8-c8ac-4abb-8283-2919ce9d261f` (customer-a "Acme Enterprises", 3 sites site-a/b/c,
1 milestone "Order completion"). Jeopardy seeded through the **forward seam** (an EventBridge-shaped
envelope on the delivery queue carrying the pinned payload `{orderId, orderItemId:"1", jeopardy:true,
reason, at}` — the consumer branches on the payload, not the event name).

| # | Leg | Request | Expected | Observed | Result |
|---|---|---|---|---|---|
| 1 | Book appointment | `POST /appointment` (customerProjectId, siteId, category, validFor) + Idempotency-Key | 201 `initialized` | **201** `status=initialized` | ✅ PASS |
| 2 | Reschedule while `initialized` | `PATCH /appointment/{id}` (validFor) merge-patch | 200, still `initialized` | **200** `status=initialized` | ✅ PASS |
| 3 | Confirm | `PATCH /appointment/{id}` `{status:"confirmed"}` | 200 `confirmed` | **200** `status=confirmed` | ✅ PASS |
| 4 | Refused reschedule after confirm | `PATCH /appointment/{id}` (validFor) | **409** | **409** `reason=StateConflict` | ✅ PASS |
| 5 | Window unchanged after refusal | `GET /appointment/{id}` | validFor == rescheduled window | validFor.start == rescheduled window | ✅ PASS |
| 6 | Complete | `PATCH /appointment/{id}` `{status:"completed"}` | 200 `completed` | **200** `status=completed` | ✅ PASS |
| 7 | Jeopardy roll-up | `GET /customerProject/{id}/jeopardySummary` | milestone in jeopardy under each covered site + reason | **200** `bySite` = site-a/b/c, milestone "Order completion", reason "order item 1 in jeopardy"; milestone `jeopardy=true` | ✅ PASS |
| 8 | Generate status report | `POST /statusReport` `{customerProjectId}` + Idempotency-Key | 201 + snapshot | **201** id `e7f037e4-…`; snapshot sections `project, sites, milestones, jeopardySummary, openRaItems, upcomingAppointments` | ✅ PASS |
| 9 | Snapshot has jeopardy roll-up | `GET /statusReport/{id}` | snapshot mentions jeopardy | jeopardy roll-up present in snapshot | ✅ PASS |
| 10 | Export offer | `POST /statusReport/{id}/export` + Idempotency-Key | 200 + presigned `downloadUrl` (15-min TTL) | **200** `downloadUrl` + `expiresAt` (+15 min) | ✅ PASS |
| 11 | **Presigned URL fetches PDF** | `GET <downloadUrl>` | 200 `application/pdf`, `%PDF` bytes | **200** `application/pdf`, 1408 bytes, magic `%PDF` (after PM-DEFECT-3 fix `ca97ac5` + redeploy; was 400 before) | ✅ **PASS** |
| 12a | Unauthenticated GET /appointment | no token | 401 TMF | **401** `{"code":"401","reason":"MissingToken","status":401}` | ✅ PASS |
| 12b | Unauthenticated POST /statusReport | no token | 401 TMF | **401** `MissingToken` | ✅ PASS |
| 12c | Unassigned PM POST /appointment | `galaxy-pm-unassigned` (customerProjectManager, no assignment) | 403 TMF, no item data | **403** `{"code":"403","reason":"Forbidden","status":403}` — no item data | ✅ PASS |
| 12d | Unassigned PM POST /statusReport | `galaxy-pm-unassigned` | 403 TMF, no item data | **403** `Forbidden` — no item data | ✅ PASS |

**12 of 12 legs PASS** (after the PM-DEFECT-3 fix + redeploy — §12). The unassigned-PM test user
`galaxy-pm-unassigned` (group `customerProjectManager`, no `identity_customer_assignment` rows) was
created for the 403 legs; its password is stored at `galaxy/dev/identity/pm-unassigned-user-password`
(the delivered admin/pm-password pattern) for task 8.3 reuse.

## 6. Defect PM-DEFECT-3 (major, backend-developer) — report-export presigned URL unfetchable — **RESOLVED (ca97ac5)**

- **Symptom:** `POST /statusReport/{id}/export` returns a presigned `downloadUrl`, but fetching it
  fails with **HTTP 400** `AuthorizationQueryParametersError`: *"Error parsing the X-Amz-Credential
  parameter; the region 'us-east-2' is wrong; expecting 'us-east-1'"*. The PDF bytes are never retrievable.
- **Root cause:** `services/project-management/src/project_management/deps.py:171` — `get_s3()` creates
  `boto3.client("s3", region_name="us-east-2")` **without an explicit `endpoint_url`**. botocore's
  `generate_presigned_url` then emits the **global endpoint host**
  (`galaxy-dev-project-management-documents.s3.amazonaws.com`) while signing with a **us-east-2
  credential scope** — an invalid combination the S3 global endpoint (us-east-1) rejects. (The client's
  own `meta.endpoint_url` is correctly regional; only the presign path emits the global host.)
- **Evidence:** reproduced against the deployed stack (leg 11) and locally with botocore **1.35.0** and
  **1.44.23** (both emit the global host for a us-east-2 client); an explicit
  `endpoint_url="https://s3.us-east-2.amazonaws.com"` produces the correct regional host. The lockfile
  pins botocore 1.44.18 (same behavior), so a version pin alone does not fix it.
- **Fix (one line, backend-developer):** add the regional endpoint to the S3 client in `deps.py`, e.g.
  `boto3.client("s3", region_name=<region>, endpoint_url=f"https://s3.<region>.amazonaws.com")` (region
  from config/env), then redeploy `Galaxy-dev-ProjectManagement` and re-run the export leg. This is the
  m-0015 lesson again: moto/fakes cannot catch endpoint/region/presign issues — only the real-AWS smoke can.
- **Owner:** backend-developer. **Severity:** major (the export leg of the new feature is broken on real
  AWS; generate/list/get and the export *offer* work, but the document download does not).
- **Resolution (2026-12-11):** fixed by backend-developer in **`ca97ac5`** — `deps.get_s3()` now passes an
  explicit regional `endpoint_url=f"https://s3.{region}.amazonaws.com"` + `region_name` (region via the new
  `config.aws_region()`), so the presigned URL signs against the regional host. Unit 428 / security 48 /
  ruff / mypy green (backend-developer). Redeployed + export leg re-run → **HTTP 200 `application/pdf`,
  1408 bytes, `%PDF` magic** (§12). Board m-0970 verified + closed by devops (raiser-closes).

## 7. Commits this stage

| Commit | Content |
|---|---|
| `d797dce` | chore(agent-tracing): ruff I001 import-sort fix (pre-existing, unblocks the deploy gate) |
| `21ce4eb` | fix(infra): sync bundled project-management migration copies (0021–0028) — deploy blocker |
| `e94f38e` | fix(product-ordering): cherry-pick 793b4d7 — PM M2M client in GALAXY_AUTH_AUDIENCE (PM-DEFECT-2) |
| `c59fa75` | test(infra): product-ordering stack test — projectManagementM2mClientId prop + audience assertion |
| (this commit) | deploy-report + tasks 9.1 ticked + board replies |

(`d797dce` + `21ce4eb` were already pushed to origin per the resume note; `e94f38e` + `c59fa75` + this
report are pushed with the deploy-report commit.)

## 8. Cost check

**No hourly- or idle-charged service was added.** The change's inventory: 1 SQS standard command queue
+ DLQ (per-request), 1 command-consumer Lambda (scale-to-zero), 1 S3 documents bucket (per-GB/per-request,
`project-reports/` prefix), router env additions + an S3 `project-reports/*` prefix grant (free), and the
migration-bundle sync (free). **No new stack, no new secret, no VPC/NAT/EC2/MSK/Kinesis/ElastiCache.**
DSQL uses the existing Foundation cluster (no new cluster). The Identity/ProductOrdering redeployments
were in-place updates (no new resources). Free-plan compliant (AGENTS.md §5/§7).

## 9. Rollback notes

- The deploy is additive: rolling back = `cdk deploy` the previous template per stack; no existing
  component's data or behavior changed (the migration CR is ledger-idempotent and additive; the two new
  tables are insert-only / new resources).
- `Galaxy-dev-ProjectManagement` can be destroyed independently:
  `npx cdk destroy Galaxy-dev-ProjectManagement --profile aws-toolkit` (the two new DSQL tables + the
  S3 `project-reports/` prefix survive a destroy and are dropped per the runbook teardown).

## 10. Issues raised (board)

- **PM-DEFECT-3** (major, backend-developer) — report-export presigned URL unfetchable (§6). **RESOLVED**
  (`ca97ac5` + redeploy + export leg re-run → HTTP 200 PDF bytes, §12); board m-0970 verified + closed.
- **Migration-CR static-properties gap** (minor, factory/technical-designer) — additive migrations on an
  existing stack are not auto-applied (CR properties `{}`); applied manually this deploy (§3 note).
- **Shared-stack drift / branch hygiene** (minor→major, factory) — a parallel worktree redeployed
  Identity from a branch without #6's Cedar entries (§4.1), and the #7 branch was cut before the
  PM-DEFECT-2 audience fix (§4.2). Both caused live-state regressions that this deploy had to repair.
- **m-0941** (npm-audit red-flag, addressed to devops-engineer) — acknowledged in-thread; pre-existing
  dev/build-tooling findings, tracked, not actionable within this change's scope.

## 11. Next

1. ~~backend-developer fixes PM-DEFECT-3 → redeploy → re-run the export leg → tick task 9.2.~~ **DONE (§12).**
2. Then task 8.3 (real-AWS integration suite) — separate test-engineer dispatch (the seeded project
   `b9cd4af8-…` + the `galaxy-pm-unassigned` user are in place for it).
3. Factory: address the shared-stack drift / branch-hygiene issue (§10, board m-0971) so parallel
   worktrees do not redeploy shared stacks from stale branches; consider the migration-CR hash property.

## 12. PM-DEFECT-3 fix redeploy + export-leg re-run (2026-12-11)

- **Fix:** backend-developer `ca97ac5` — `deps.get_s3()` passes an explicit regional
  `endpoint_url=f"https://s3.{region}.amazonaws.com"` + `region_name` (region via the new
  `config.aws_region()`), so the presigned export URL signs against the regional host. Unit 428 /
  security 48 / ruff / mypy green. Board m-0970 answered (m-0972) + marked `fixed`.
- **Redeploy method:** `cdk diff Galaxy-dev-ProjectManagement` first — **all 9 dependency stacks
  "no differences"; only ProjectManagement changed** (exactly 3 Lambda `Code.S3Key` updates: the API
  router, the event consumer, and the command consumer — the three that bundle `services/project-management`;
  no env/IAM/other changes). A code-only `update-function-code` was considered but rejected as **not
  clean**: the service asset is built by `GalaxyPythonFunction`'s `uv` local bundling (uv export +
  manylinux wheels + src/workspace-lib copy, Docker fallback), which is error-prone to reproduce by hand
  and would leave CFN drift. With the diff verified clean (dependency stacks are no-ops), the canonical
  `cdk deploy Galaxy-dev-ProjectManagement --require-approval never --profile aws-toolkit` was used —
  the chain deploy was a no-op for all 9 dependency stacks ("(no changes)") and updated only the PM stack.
  Stack → **UPDATE_COMPLETE**; the API function's `LastModified` confirms the new code is live.
- **Export-leg re-run (smoke leg 11, the gate):** generate a fresh report for the seeded project
  `b9cd4af8-…` (customer-a, milestone in jeopardy) → `POST /statusReport` **201** (id `fedeb1d1-…`,
  snapshot sections `project, sites, milestones, jeopardySummary, openRaItems, upcomingAppointments`) →
  `POST /statusReport/{id}/export` **200** + presigned `downloadUrl` → `GET <downloadUrl>` →
  **HTTP 200, `Content-Type: application/pdf`, 1408 bytes, magic `%PDF`**. **PASS** (was 400 before the fix).
- **Other legs unaffected (re-run):** lifecycle 6/6 PASS, security 4/4 PASS (unauth 401 ×2, unassigned-PM
  403 ×2), jeopardy roll-up 200 with `bySite`. **Full smoke: 12/12 legs PASS.** Task 9.2 ticked.

## 13. PM-DEFECT-4 redeploy — **BLOCKED at the cdk-diff gate** (pre-existing py-common drift; nothing deployed)

Dispatch (m-0994): redeploy `Galaxy-dev-ProjectManagement` so the PM-DEFECT-4 fix (`1e3bbbd`, UUID
`site_id`→`str` coercion in `reports.py select_upcoming_appointments`) reaches the live stack, then
verify the report-export leg. **No deploy was run** — the mandatory `cdk diff` gate failed and the
dispatch instruction is explicit: *"If the diff shows anything else, STOP and report (do not deploy)."*

- **Gate result — FAILED:** the full-graph `cdk diff` (all 22 stacks) reports **13 stacks with
  differences**, not just ProjectManagement. Every difference is an `AWS::Lambda::Function`
  `Code.S3Key` (asset-hash) change — **no IAM, env, or other resource changes anywhere**.
- **The 13:** `ProjectManagement` (the target) + `Baseline`, `ServiceCatalog`, `OrderIntakeStub`,
  `ServiceOrdering`, `ModelRegistry`, `IntegrationHub`, `InventorySync`, `HubSeed`, `BillingBridge`,
  `IntegrationHubStub`, `InventorySimulator`, `NrmSimulator`.
- **ProjectManagement's own diff is exactly the expected change:** the 3 service-bundling Lambdas
  (`ProjectManagementApiFunction`, `ProjectManagementConsumerFunction`, `ProjectCommandConsumerFunction`)
  — one `Code.S3Key` update each (`4ec99910…` → `7642c206…`), i.e. the reports.py fix. No env/IAM/other.
- **Root cause of the other 12 — pre-existing drift, NOT introduced by this deploy:** this change's
  code-review fixes landed in shared `packages/py-common` on **12-09** (`2f79b7a` RC-1, `d6c2ef0` RC-2,
  `0265be5` RC-4). `UvLocalBundling` copies py-common into **every** service Lambda bundle, so the current
  synth re-hashes all service bundles. Those 12 stacks were last deployed **12-08** (before the py-common
  change) and are stale. The synth is **deterministic** (two consecutive `cdk synth` runs of NrmSimulator
  produced the identical hash `7d587065…`, matching the diff's `[+]` side), so this is real drift, not
  hash noise.
- **Blast-radius analysis (verified) — the PM deploy would be PM-only:** ProjectManagement's dependencies
  (`Foundation`, `Identity`, `EventHub`, `ProductOrdering`, `PartyAccount`, `ComponentIdentities`) are
  **all diff-clean** (redeployed 12-11 02:49–03:06, after the py-common change). None of the 12 stale
  stacks is a PM dependency, direct or transitive. Decisive evidence: the **log-19 chain deploy (12-11)
  updated only PM** — its 9 dependency stacks were no-ops. Had any stale stack been in PM's chain it would
  have been updated then; it was not. So `cdk deploy Galaxy-dev-ProjectManagement` would update **only**
  PM (+ its clean dependencies as no-ops) and would **not** touch the 12 stale stacks.
- **Assessment:** the gate's *intent* is satisfied — PM's change is Code.S3Key-only and PM's dependencies
  are clean no-ops — but its *literal wording* is not, because of the pre-existing drift. The deploy is
  safe; the blocker is procedural.
- **Status: BLOCKED — a factory decision is needed.** Recommendation: **proceed** with the PM deploy under
  a clarified gate ("PM's dependencies must be no-ops; unrelated stale stacks are acceptable") — the
  blast radius is PM-only. The 12 stale stacks are benign pre-existing drift (they do not use the new
  py-common functions) and can be refreshed in a separate change; refreshing them here would violate the
  "do NOT touch any other stack" constraint.
- **Not done (pending the decision):** the deploy, the `cdk-outputs.dev.json` merge, the export-leg
  verification, and the test-engineer review-request. Task 8.3 remains unticked; PM-DEFECT-4 (m-0980)
  stays `fixed`-awaiting-redeploy.

## 14. PM-DEFECT-4 resolution — redeploy executed and gate leg verified (12-11)

**Factory decision (board m-1034):** PROCEED with the PM-only deploy under a clarified gate —
`cdk diff` must show PM's change as Code.S3Key-only on its 3 service-bundling Lambdas AND PM's direct
dependencies diff-clean; the 12 stale-stack diffs are pre-existing drift (deploy-2), recorded but
non-blocking, not touched here.

### 14.1 Clarified diff gate — PASS

Re-ran the full-graph `cdk diff` (22 stacks):

- **ProjectManagement:** exactly 3 changes, all `Code.S3Key` on the service-bundling Lambdas
  (`ProjectManagementApiFunctionADF205C2`, `ProjectManagementConsumerFunction8CFDA278`,
  `ProjectCommandConsumerFunction08C0AA81`), `4ec99910…` → `7642c206…` — the reports.py fix. No
  env/IAM/other.
- **PM direct dependencies:** `Foundation`, `Identity`, `EventHub`, `ProductOrdering`, `PartyAccount`,
  `ComponentIdentities` — **all CLEAN**.
- 13 stacks with differences total (PM + the 12 stale ones from §13); the stale count is recorded,
  non-blocking, untouched per the decision.

### 14.2 Deploy — SUCCESS

- `cdk deploy Galaxy-dev-ProjectManagement --require-approval never` (AWS_PROFILE=aws-toolkit,
  us-east-2), human-approved prompt.
- **`Galaxy-dev-ProjectManagement`: `UPDATE_COMPLETE` at 2026-12-11T07:15:48Z** (~23 s).
- **Chain no-op verified:** all dependency stacks retain their pre-deploy timestamps
  (Foundation 12-04, Identity 12-11T02:49, EventHub 02:52, ProductOrdering 03:06, PartyAccount 02:53,
  ComponentIdentities 02:50). Only PM was updated. No other stack touched; no destroy.
- `infra/cdk-outputs.dev.json` refreshed via `node scripts/merge-cdk-outputs.mjs
  Galaxy-dev-ProjectManagement` (4 PM outputs, 22 stacks total) — never `--outputs-file`.

### 14.3 Gate-leg verification — 4/4 PASS

The task-8.3 suite's teardown had deleted the seeded projects (project list empty; `b9cd4af8…` 404),
so a fresh project was seeded first via the smoke tooling's `seed-order` stage (CPQ submission →
product-ordering → PM projection): project `1932fb32-ef8e-405d-b413-0f0f7e001e12` (customer-a,
active, projected in ~10 s).

Gate-leg probe (`/tmp/pm-smoke/gate-probe.py`, galaxy-pm user) against the live API:

| # | Leg | Expected | Observed | Result |
|---|---|---|---|---|
| 1 | Book upcoming appointment (site `35427740…`, +120 d) | 201, status=initialized | HTTP 201, status=initialized | PASS |
| 2 | **POST /statusReport (the PM-DEFECT-4 gate — was a bare 400 before the fix)** | 201 with snapshot incl `upcomingAppointments` | HTTP 201, id=`1dbb872b…`, sections include `upcomingAppointments` | PASS |
| 3 | POST /statusReport/{id}/export | 200 + presigned downloadUrl | HTTP 200, url=yes | PASS |
| 4 | GET presigned URL | 200 application/pdf, `%PDF` magic | HTTP 200, ctype=application/pdf, 1374 bytes, magic=`%PDF` | PASS |

**The PM-DEFECT-4 fix (commit `1e3bbbd`, `reports.py select_upcoming_appointments` siteId→str
coercion) is live and the report-export leg works end to end.** The full 8.3 suite was NOT re-run
here — test-engineer owns that next (review-request posted).

### 14.4 Idle-cost assessment and rollback

- No new resources created; the deploy replaced 3 Lambda code bundles in place. No hourly/idle cost
  added. The seeded project + probe appointment/report rows are dev data in DSQL (negligible).
- **Rollback:** redeploy the previous bundle is not needed — the fix is a one-line coercion with no
  schema change; if ever required, `git revert 1e3bbbd` + redeploy PM. Cleanup (if ever requested):
  `npx cdk destroy Galaxy-dev-ProjectManagement --profile aws-toolkit` — **not** run, per dispatch.