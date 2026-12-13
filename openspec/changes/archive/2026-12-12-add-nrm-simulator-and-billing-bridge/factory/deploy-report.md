# Deploy report — add-nrm-simulator-and-billing-bridge

**Stage:** deploy (devops-engineer) · **Env:** dev · **Region:** us-east-2 · **Account:** 203407759531
**Date:** 2026-12-08 · **Profile:** aws-toolkit (FREE plan, ACTIVE)

## 1. The fold (what was merged)

The model-registry was already deployed; its entries live in the live shared
stacks. The billing-bridge worktree's shared stacks carried the billing-bridge
entries but NOT the model-registry entries, so deploying billing-bridge as-is
would have made CFN REMOVE the model-registry entries (drift). Folded first:

- `git merge change/add-model-registry` → merge commit **87419a5**.
- Union resolutions (additive entries kept on BOTH sides):
  - `bin/galaxy.ts`: ModelRegistryStack import + instantiation alongside
    BillingBridge/NrmSimulator (21 stacks).
  - `component-identities-stack.ts`: PUBLISHER_REGISTRY carries BOTH the
    billing-bridge and model-registry entries (nine total incl. cpq-simulator);
    both client-id props + assignments.
  - `identity-stack.ts`: Cedar schema carries BOTH the two billing-instruction
    actions and the five model-registry actions, plus the BillingInstruction +
    ModelProfile/AgentModelBinding/ModelRegistryAudit entity types.
  - `event-hub-stack.ts`: GALAXY_OUTBOX_TABLES gains model_registry_outbox AND
    billing_bridge_outbox (nine tables).
  - tests: merged counts (nine registry entries, nine audience resources), both
    provisioning tests, both Cedar action tests, both teardown blocks.
  - `uv.lock`: members + package blocks unioned; `uv lock` clean (76 pkgs).
  - board messages: 25 id collisions (m-0772..m-0794, m-0816, m-0817) — kept
    ours, renumbered incoming to m-0825..m-0849 with thread refs remapped into
    the new range (the m-0552/m-0553 threads untouched).
- Verified post-merge: `tsc --noEmit` clean; `eslint` clean; jest 25 suites /
  428 tests pass; `cdk synth` clean (nag-clean, DAG) with BOTH enablers'
  entries in the synthesized shared stacks (9 registry entries, 7 Cedar
  actions, 9 outbox tables).

## 2. Stack statuses (all target stacks complete)

| Stack | Status | Note |
|---|---|---|
| Galaxy-dev-ComponentIdentities | UPDATE_COMPLETE | + billing-bridge M2M client (additive) |
| Galaxy-dev-Identity | UPDATE_COMPLETE | + 2 billing Cedar actions (additive) |
| Galaxy-dev-EventHub | UPDATE_COMPLETE | + billing_bridge_outbox (additive) |
| Galaxy-dev-NrmSimulator | CREATE_COMPLETE | new |
| Galaxy-dev-BillingBridge | CREATE_COMPLETE | new (see §6 transient first-deploy failure) |
| Galaxy-dev-ModelRegistry | CREATE_COMPLETE | unchanged (already deployed) |
| Galaxy-dev-ProductCatalog | UPDATE_COMPLETE | dependency side-effect (see §7) |

`cdk diff` on the three shared stacks before deploy: **2 `[+]`** (billing-bridge
M2M client + its export), **16 `[~]`** updates, **0 deletions/replacements** —
purely additive; the model-registry entries were preserved (no drift).

## 3. Endpoints (from infra/cdk-outputs.dev.json)

- **BillingBridge** `ApiEndpoint`: https://3bsu3u1cmb.execute-api.us-east-2.amazonaws.com
  - `IntakeQueueUrl`: https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-dev-billing-bridge-intake
  - `IntakeQueueArn`: arn:aws:sqs:us-east-2:203407759531:galaxy-dev-billing-bridge-intake
  - `SubmitterRoleArn`: arn:aws:iam::203407759531:role/galaxy-dev-billing-bridge-submitter
  - `ApiFunctionRoleArn`: arn:aws:iam::203407759531:role/Galaxy-dev-BillingBridge-BillingBridgeApiFunctionEx-EdU0kqxMTNEX
- **NrmSimulator** `ApiEndpoint`: https://b37pato3ic.execute-api.us-east-2.amazonaws.com
  - `ApiFunctionRoleArn`: arn:aws:iam::203407759531:role/Galaxy-dev-NrmSimulator-NrmSimulatorApiFunctionExec-j1a6XQRxoXjl

## 4. Registry registration (task 10.1)

`scripts/register-nrm-simulator.py` (created for this deploy — the design
referenced it but the build never added it; follows the
`register-inventory-simulator.py` precedent). Idempotent; re-running is a no-op.
It ensures, via the hub management API (the save-time validation + audit path):

1. The registry-namespace API-key secret
   `galaxy/dev/integration-hub/registry/nrm-simulator/api-key` (mirrored from
   the simulator's own `galaxy/dev/nrm-simulator/api-key` — the hub's
   GetSecretValue grant is prefix-scoped to the registry namespace).
2. The four JSONata mappings (created **active**): `startcharge-req`,
   `startcharge-resp`, `stopcharge-req`, `stopcharge-resp` (systemId
   `nrm-simulator`).
3. The registry entry `nrm-simulator` (kind `billing`, mode `simulator`), with
   `startCharge` (callback completion + `/v1/charges/{id}` poll fallback) and
   `stopCharge` (sync).

**Ordering note:** the entry is created BEFORE its mappings — a mapping POST
validates that its systemId is a live entry (`400 UnknownReference` otherwise),
while the entry's operation mapping refs are format-validated at save time and
resolved at call time.

**Verified:** `GET …/integrationSystem?kind=billing` → 200, exactly one entry
`nrm-simulator | kind=billing | mode=simulator |
baseUrl=https://b37pato3ic.execute-api.us-east-2.amazonaws.com`.

**Design deviations (raised on the board, not silently worked around):** the
design › §4.2/§4.3 mapping refs (`nrm/startCharge-req`) and expressions
(`payload.billingAccount.id`) are not valid against the DELIVERED hub — mapping
refs must be kebab-case (`^[a-z][a-z0-9-]{1,62}[a-z0-9]$`) with the
`<systemId>/` part equal to the entry id, and mapping expressions evaluate
against the payload/response ROOT (invoke.py passes `request.payload` / the
response body directly; test_invoke.py `{"state": state, …}`). The script uses
bare kebab-case mapping ids and root-form expressions; the translation intent
is unchanged.

## 5. Smoke results

- **Platform smoke** (`npm run smoke`): **PASS** — health endpoint HTTP 200
  `status:"ok"` opaque version `a77be6daffb69d0b`; event-hub, product-catalog
  and service-catalog unauthenticated probes each → TMF 401 (MissingToken).
- **Billing-bridge auth:** unauthenticated GET on
  `/tmf-api/billingBridgeManagement/v1/billingInstruction` → **401**
  `{code:"401", reason:"MissingToken"}` (deployed + authenticated).
- **Simulator seeded:** `POST /_sim/nrm/seed` → `{seeded:true,
  billingAccounts:2}`; `GET /v1/billingAccounts` (X-Api-Key) → `ba-77`, `ba-88`.
- **Deferred to task 9.3 (real-AWS integration, separate test-engineer
  dispatch):** the full charge-start flow (submit → active → exactly one
  charge; reject-charge-start → fallout; retry → active same key; cancel after
  PONR → charge-stop → stopped; unauthorized → 403; unregistered → 400
  BillingSystemNotRegistered) and the product-catalog billable/non-billable
  product-spec seeding (task 10.1's demo-data step) — these require the
  product-catalog `billable` spec + M2M tokens and are the 9.3 suite's scope.

## 6. Transient first-deploy failure (BillingBridge)

The first `cdk deploy` of the five stacks failed at the BillingBridge
`HubCallerSeed` custom resource (`Integration-hub seed failed`). Diagnosis: the
identical seed Lambda + DSQL cluster succeeded for the HubSeed (inventory-sync)
stack; the `hub_caller` schema has no constraint billing-bridge could trip; the
seed function's env + DSQL grant were correct in the synthesized template. The
failure was a **transient first-deploy propagation race** (IAM role/policy +
DSQL connection on a freshly-created stack; corroborated by a
`CreateLogStream — log group does not exist` CloudTrail entry on the provider
framework function). CloudFormation rolled BillingBridge back automatically;
the shared stacks + NrmSimulator completed. A re-deploy of
`Galaxy-dev-BillingBridge` succeeded (CREATE_COMPLETE, 100s). No stacks were
deleted to work around the failure.

## 7. ProductCatalog side-effect

`Galaxy-dev-ProductCatalog` shows UPDATE_COMPLETE: BillingBridge references
`productCatalog.apiEndpoint` (D12 billability read), so CDK deployed
ProductCatalog as a dependency. Its functions picked up the changed
shared-stack outputs (the ComponentIdentities audience list now includes the
new entries). Benign, completed successfully, and unavoidable given the
cross-stack reference. (ProductCatalog is not a project-management stack.)

## 8. Cost check (idle-cost assessment)

**No hourly-charged service added.** Everything deployed is serverless /
scale-to-zero: Lambda (NrmSimulator API, BillingBridge API + consumer +
sweeper + migration + hub_caller seed), API Gateway HTTP APIs, SQS queue + DLQ,
DSQL (shared cluster — no new cluster), DynamoDB (shared tables), EventBridge
(business bus + Scheduler), Secrets Manager, Cognito, Verified Permissions.
The only standing cost is Secrets Manager secrets (~$1.60/month for the new
secrets: billing-bridge m2m-client-secret, billing-bridge callback-hmac,
nrm-simulator api-key, the two registry-namespace secrets). No NAT, no VPC, no
always-on compute. Free plan respected (no MSK/Kinesis/Neptune/MemoryDB).

## 9. Rollback notes

The change is additive (new stacks + additive shared-stack entries). Rollback =
`cdk destroy Galaxy-dev-BillingBridge Galaxy-dev-NrmSimulator` (removes the two
new stacks) + revert the three additive shared-stack entries (ComponentIdentities
registry, Identity schema actions, EventHub outbox registry) + disable/remove the
`nrm-simulator` registry entry. The `galaxy-dev-billing-bridge-m2m` client + its
Secrets Manager secret are removed with the stack (provisioner Delete is a
no-op — ADR-0004 — so the secret may need manual cleanup). No existing behavior
changes.

## 10. Cleanup command

```bash
cd infra && npx cdk destroy Galaxy-dev-BillingBridge Galaxy-dev-NrmSimulator --profile aws-toolkit
```

## 11. BB-DEV-1 fix redeploy (board m-0857) — 2026-12-08

**Defect:** `infra/bin/galaxy.ts` set the IntegrationHub's `hubAudienceClientIds`
to the inventory-sync client only; the billing-bridge M2M client was omitted, so
its registry read (`GET …/integrationSystem?kind=billing`) was rejected
`401 InvalidAudience` and every charge-start leg 503'd.

**Fix:** appended `componentIdentities.billingBridgeClientId` to
`hubAudienceClientIds` (comma-joined, inventory-sync kept). `cdk synth` nag-clean;
`cdk diff` showed only the RouterFunction's `GALAXY_AUTH_AUDIENCE` /
`GALAXY_HUB_AUDIENCE_CLIENT_IDS` env vars — no replacements or deletions.

**Deploy:** `Galaxy-dev-IntegrationHub` only → `UPDATE_COMPLETE` (2026-12-08T12:54Z).
No other stacks redeployed.

**Verification:** billing-bridge M2M client-credentials token (client
`75iusbfge690luj5mqibeo7jfo`, secret read from Secrets Manager at run time, never
printed) → `GET https://kqq901odkf.execute-api.us-east-2.amazonaws.com/tmf-api/
integrationHubManagement/v5/integrationSystem?kind=billing` → **HTTP 200** with the
`nrm-simulator` registry entry. Full 9.3 suite re-run left to the test-engineer.

## 12. BB-DEV-2 fix redeploy (board m-0865) — 2026-12-08

**Defect:** `infra/lib/product-catalog-stack.ts` set the ProductCatalog's
`GALAXY_AUTH_AUDIENCE` to the PKCE client + the catalog's own M2M client + the
product-ordering M2M client, OMITTING the billing-bridge M2M client. The
billing-bridge's billability read (design D12) is a direct M2M GET to
product-catalog (auth-only, no Cedar), so it was rejected `401 InvalidAudience`
and every charge-start leg 503'd "Product catalog unreachable". Mirrors BB-DEV-1
(the IntegrationHub audience gate, fixed in c684ffe) but for the product-catalog
gate.

**Fix:** added a `billingBridgeM2mClientId` prop to `ProductCatalogStackProps`
and appended it to `GALAXY_AUTH_AUDIENCE`; wired
`componentIdentities.billingBridgeClientId` into the `ProductCatalogStack`
instantiation in `infra/bin/galaxy.ts` (mirroring the existing
`productOrderingM2mClientId` precedent). No Cedar change (reads are auth-only).
`cdk synth` nag-clean; `cdk diff` showed only the ProductCatalogApiFunction's
`GALAXY_AUTH_AUDIENCE` env var — no replacements or deletions.

**Deploy:** `Galaxy-dev-ProductCatalog` only → `UPDATE_COMPLETE`
(2026-12-08). No other stacks redeployed. `cdk-outputs.dev.json` refreshed via
`node scripts/merge-cdk-outputs.mjs` (21 stacks preserved; NOT clobbered by
`--outputs-file`).

**Verification:** billing-bridge M2M client-credentials token (client
`75iusbfge690luj5mqibeo7jfo`, secret read from Secrets Manager at run time, never
printed) → `GET https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com/tmf-api/
productCatalogManagement/v5/productSpecification?limit=1` → **HTTP 200**
(`X-Total-Count: 85`). Was `401 InvalidAudience`. Full 9.3 suite re-run left to
the test-engineer. Commit `d63c0a8`.

## 13. NRM-sim redeploy (callback payload fix) — 2026-12-11 — STOP at the diff gate (BLOCKED)

**Dispatch:** redeploy `Galaxy-dev-NrmSimulator` carrying the apply.py callback
payload fix (log entry 29, commit `4db1b448` — charge-start callback body is the
vendor charge resource so the hub receiver's `$.chargeId` extraction succeeds),
then verify the callback path end-to-end so the 9.3 re-run can proceed.

**Preflight: PASS.** Caller `203407759531` (AccountFullAccessRole), FREE plan
ACTIVE ($196.78 credits), `CDKToolkit` bootstrap CREATE_COMPLETE in us-east-2,
`cdk synth` nag-clean.

### 13.1 Diff gate: FAIL — STOP, nothing deployed

Full-graph `cdk diff` shows **20 stacks with differences** (all `[~]` updates;
0 additions / deletions / replacements). The blocking fact: **Galaxy-dev-Identity
— NrmSimulator's only dependency — shows a difference and is NOT one of the known
12 stale py-common-drift stacks** (m-1030 / m-1034).

**Dependency chain (read from the synthesized templates' cross-stack imports):**

| Stack | imports from | diff? |
|---|---|---|
| Galaxy-dev-NrmSimulator | **Identity** (2 exports: UserPool, WebClient refs) | Code.S3Key ×1 (target) |
| Galaxy-dev-Identity | **Foundation** (3 exports) | Code.S3Key ×5 |
| Galaxy-dev-Foundation | — | CLEAN |

So `cdk deploy Galaxy-dev-NrmSimulator` would deploy **Foundation (clean, no-op)
→ Identity (has diff → UPDATE) → NrmSimulator (target)** — i.e. it would change
**two** stacks, not one.

**Gate analysis:**
- NrmSimulator's own diff: **Code.S3Key only** (`18edd0b8…` → `0bd788ba…`) = the
  apply.py callback payload fix (`4db1b448`). ✓ exactly as expected.
- Identity's diff: **Code.S3Key only** across its 5 Lambdas (M2MProvisioner,
  Migration, Seed, OrderOperationsSeed, Identity). No template / policy change.
- Identity is **not** in the known 12 (m-1030: Baseline, ServiceCatalog,
  OrderIntakeStub, ServiceOrdering, ModelRegistry, IntegrationHub, InventorySync,
  HubSeed, BillingBridge, IntegrationHubStub, InventorySimulator, NrmSimulator).
- Per the dispatch gate ("if it is anything else, STOP and report") **and** the
  m-1034 precedent ("the target's direct dependencies diff-clean"), the gate is
  **not satisfied**. **STOPPED — nothing deployed.**

### 13.2 Root cause of the Identity drift (direction: this branch is BEHIND live)

- The billing-bridge branch (merged with g2-publish at `a6338ac`) does **not**
  carry the py-common RC fixes. Verified: `2f79b7aa` (RC-1 entry-independent
  idempotency record key), `d6c2ef0` (RC-2), `0265be53` (RC-4 `peek_duplicate`)
  are **not ancestors** of billing-bridge HEAD; `GALAXY_IDEMPOTENCY_KEY_PREFIX`
  and `resolve_correlation_value` are absent from this branch's py-common. They
  exist only on the project-reporting branch.
- The live Identity stack was **redeployed 2026-12-11T02:49Z** (UPDATE_COMPLETE
  02:50) — after those RC fixes — carrying the **newer** py-common. (The
  project-reporting change's log records it "restored additively" the Identity VP
  Cedar entries a parallel stale-branch redeploy had lost.)
- Hence the deployed Identity bundles carry newer py-common while this branch's
  synth produces older bundles → Code.S3Key diff.

### 13.3 Impact assessment (why this is likely benign — for the factory's call)

- The py-common RC additions are **project-management-specific** (RC-1 record key
  for the REST-router/async-consumer D6 seam; RC-4 `peek_duplicate`;
  `resolve_correlation_value` for async command envelopes). **Identity does not
  call any of them.**
- `infra/lib/identity-stack.ts` and `services/identity-access/src/**` are
  **byte-identical** between this branch and project-reporting (verified by
  `diff`). So redeploying Identity from this branch would **not** change the Cedar
  schema, the PolicyStore, or any seeded policy — the "restored additively" Cedar
  entries are safe.
- The only change would be rolling the 5 Identity Lambda bundles back to the older
  py-common — behaviorally inert for Identity. Residual risk: idempotency records
  written under the new `galaxy-idempotency#…` key prefix on Identity would be
  orphaned by the rollback (they expire with the 24 h retention) — acceptable for a
  showcase, and Identity's idempotency surface is minimal.

### 13.4 Full-graph diff record (20 stacks)

- **Known 12 (m-1030), 11 present:** Baseline, ServiceCatalog, OrderIntakeStub,
  ServiceOrdering, ModelRegistry, InventorySync, HubSeed, BillingBridge,
  IntegrationHubStub, InventorySimulator, NrmSimulator. (IntegrationHub is
  diff-clean here.)
- **Not in the known 12 (9):** **Identity** (the blocker — NrmSimulator's
  dependency), ComponentIdentities, EventHub, ProductCatalog, CpqSimulator,
  ProductOrdering, PartySimulator, PartyAccount, ProjectManagement.
- **ProjectManagement shows REVERSE drift:** the live stack carries a
  DocumentsBucket + project-reports S3 grant + `DOCUMENTS_BUCKET_NAME` /
  `REPORT_DOWNLOAD_TTL_SECONDS` env + `CommandQueueUrl` / `DocumentsBucketName`
  outputs that this branch's code lacks. Deploying PM from this branch would
  REMOVE those features. PM is **not** in NrmSimulator's dependency chain, so this
  deploy would not touch it — but it is a live-stack-vs-branch divergence the
  factory should track.
- The other 8 (ComponentIdentities, EventHub, ProductCatalog, CpqSimulator,
  ProductOrdering, PartySimulator, PartyAccount) are Code.S3Key-only drifts, not
  in NrmSimulator's dependency chain, untouched by this deploy.

### 13.5 Options for the factory (recommendation: A)

- **A. Approve the NrmSimulator + Identity deploy** (relaxed gate). The Identity
  change is a benign py-common rollback (Cedar untouched; Identity doesn't use the
  new functions). Fastest path to unblock the 9.3 re-run. Risk: low.
- **B. Land the py-common RC fixes on billing-bridge first** (merge/cherry-pick
  `2f79b7aa` / `d6c2ef0` / `0265be53` from project-reporting) so Identity is
  diff-clean, then deploy NrmSimulator (+ Identity, now clean). Cleaner, but a
  code change owned by backend-developer that re-hashes every bundle.
- **C. Refresh Identity from project-reporting** (a branch carrying the newer
  py-common) before deploying NrmSimulator. Touches Identity (out of this
  dispatch's scope).
- **D. Defer** the NrmSimulator redeploy until the global py-common drift is
  resolved (the m-1034 "deploy-2" refresh change). Blocks the 9.3 re-run.

**Not done (pending the factory decision):** the deploy, the callback-path
verification, and the 9.3 re-run review-request.

## 14. NRM-sim redeploy retry — 2026-12-11 — STOP at the diff gate again (BLOCKED): the merge did NOT clear the Identity diff

**Dispatch (retry):** redeploy the NRM simulator with the callback payload fix, now that the branch carries the py-common RC fixes (m-1047 option E).

**Preflight: PASS.** Branch at merge `05142ce4`; the py-common RC commits (2f79b7aa / d6c2ef0 / 0265be53) are now ancestors of HEAD and `GALAXY_IDEMPOTENCY_KEY_PREFIX` is present. FREE plan ACTIVE; CDKToolkit CREATE_COMPLETE; `cdk synth` nag-clean.

### 14.1 Diff gate: FAIL again — STOP, nothing deployed

`cdk diff`: 20 stacks differ. **Galaxy-dev-Identity still shows a diff** (Code.S3Key-only across its 5 Lambdas), so the gate ("Identity must now be diff-clean") is not met. Recorded; STOPPED per the dispatch.

### 14.2 Key finding: the merge did NOT change any bundle hash

The Identity synth hashes are **byte-identical before and after the merge** (M2MProvisioner 518dd02f, Migration bc2aa254, Seed a5df529b, OrderOpsSeed 44cafc77, Identity 16c6b807), and NrmSimulator's is too (0bd788ba). The py-common merge had **zero effect** on any bundle hash.

But the Identity bundles DO include py-common — `services/identity-access/pyproject.toml` declares `galaxy-common` (workspace) and the code imports `galaxy_common`; `UvLocalBundling` step 5 copies `packages/py-common/src` into every service asset. The RC fix changed `idempotency.py` + `observability.py`. A freshly-built Identity bundle would therefore hash differently. It didn't → **the synth is reusing a stale cached bundle**, not rebuilding from the current py-common.

### 14.3 Likely cause: the asset cache keys on the entry dir, not py-common

The Identity entries (`services/identity-access`, four `infra/lambda/*`) were not changed by the merge; only `packages/py-common` (outside them) was. CDK's bundled-asset fingerprint cache (`~/.cdk/cache/fingerprints`) is keyed on the staged input, so a py-common change outside the entry does not invalidate it — the pre-merge bundle is reused. (The NrmSimulator entry changed earlier — the apply.py fix — so its bundle was rebuilt then, but still with the pre-merge py-common.)

### 14.4 Risk: deploying now would ROLL BACK the live Identity py-common

Deployed Identity (9ab4421f…) was rebuilt 2026-12-11T02:49Z from project-reporting, which carried the NEW py-common. The synth (518dd02f…) is the stale cached bundle with the OLD py-common. `cdk deploy Galaxy-dev-NrmSimulator` also deploys its dependency Identity → it would push OLD py-common over the live NEW one — exactly the rollback m-1047 rejected. **Do not deploy.**

### 14.5 What remains / recommendation

The merge was necessary but not sufficient. The Identity diff is a bundling/caching artifact, not source drift (identity-access src + identity-stack.ts + py-common are now byte-identical to project-reporting). To clear it, the Identity bundles must be forced to rebuild against the current py-common (invalidate the CDK asset cache / make the asset hash depend on py-common), then re-synth + re-diff. This is a devops/bundling task. Recommend the factory approve a one-off cache-invalidation + re-synth + re-diff before the deploy, or route the bundling fix first.

---

## 15. NRM-sim redeploy — cache-invalidation attempt (m-1059 option A) — 2026-12-11 — STOP at the diff gate a 3rd time (BLOCKED): the diff is langfuse, NOT py-common

**Dispatch:** factory decision m-1059 (thread m-1058) approved option (A): one-off CDK asset-cache invalidation + re-synth + re-diff; deploy NrmSimulator-only if Identity goes diff-clean; else STOP.

**Done:** deleted `infra/cdk.out` entirely (the 17 stale Dec-8 bundle zips + all staged assets) and ran a full `cdk synth` from scratch — every asset re-staged and re-bundled.

### 15.1 Diff gate: FAIL a 3rd time — STOP, nothing deployed

`cdk diff Galaxy-dev-Identity`: **still shows a diff** — Code.S3Key-only across all 5 Lambdas (M2MProvisioner 9ab4421f→518dd02f, Migration 4482aa54→bc2aa254, Seed 3380b195→a5df529b, OrderOpsSeed 676911bd→44cafc77, Identity 0fb245e9→16c6b807). Foundation diff-clean. The gate ("Identity must be diff-clean") is not met. Recorded; STOPPED per m-1059.

### 15.2 Decisive finding: the rebuilt bundle carries the CORRECT py-common — the diff is langfuse, not py-common

The invalidation worked: the rebuilt Identity bundle (518dd02f…) contains the py-common RC fix (`GALAXY_IDEMPOTENCY_KEY_PREFIX` present in `galaxy_common/idempotency.py`). I downloaded the LIVE M2MProvisioner bundle (9ab4421f…) from the CDK asset bucket (`cdk-hnb659fds-assets-203407759531-us-east-2`) and compared:

- **`galaxy_common/` is byte-identical between live and rebuilt** (`diff -rq` → no differences). Both carry the RC fix.
- The only content differences (excluding `galaxy_common/`) are **`galaxy_agent_tracing/masking.py`** (live 226 lines vs rebuilt 266 lines) plus two minor dependency artifacts (`bin/jp.py`, `jmespath-1.1.0.dist-info/RECORD`).

The `masking.py` delta is the **langfuse-archive placeholder-protection improvement** that merge `05142ce4` also brought in (non-anchored `_PLACEHOLDER_RE`, inert-token `_TOKEN_RE`, `_protect_placeholders()`). Live Identity was rebuilt 2026-12-11T02:49Z from **project-reporting**, which carries the py-common fix but NOT this langfuse masking improvement.

### 15.3 Correction to §14.2 / §14.4 — there is NO py-common rollback risk

§14.2/§14.4 concluded the synth `518dd02f…` was a "stale OLD py-common" bundle and that deploying would roll back the live NEW py-common. **That diagnosis was wrong.** Verified directly: the rebuilt `518dd02f…` bundle's `galaxy_common/` is byte-identical to live `9ab4421f…` — both have the RC fix. There is no py-common rollback. The hash `518dd02f…` is stable across the py-common merge because the bundling fingerprint keys on the entry dir (py-common sits outside it — the option-B root cause, deferred to m-1030), but the rebuilt bundle's CONTENT is correct. The real live↔synth delta is the langfuse `masking.py`, not py-common.

### 15.4 The gate's premise is disproven; cache invalidation cannot clear the diff

m-1059 expected the rebuilt bundle to "match live 9ab4421f" on the assumption py-common was the only delta. It is not: py-common already matched (both have the fix), and the residual diff is the langfuse masking improvement present on the branch but absent from live (project-reporting). **No amount of cache invalidation makes Identity diff-clean** — the diff is a genuine source delta (langfuse), not a stale-cache artifact.

### 15.5 NrmSimulator is READY

The NrmSimulator bundle (0bd788ba…) carries the charge-start callback payload fix: the staged asset's `nrm_simulator/apply.py` is byte-identical to source at `4db1b448`. Its own diff is Code.S3Key-only (18edd0b8→0bd788ba). Foundation (its other dependency) is diff-clean. A single-stack `cdk deploy Galaxy-dev-NrmSimulator` deploys only the NrmSimulator stack — Identity/Foundation are already live and are not redeployed, so the langfuse delta stays as branch drift.

### 15.6 Options for the factory (recommendation: A)

- **A (recommended): deploy NrmSimulator-only.** The NRM-fix goal needs only NrmSimulator, and its bundle is ready. The Identity langfuse delta is unrelated to the NRM fix (agent-tracing masking, tracked under ADR-0016/0017 / m-1030) and is inert for the billing-bridge callback path. Live Identity is functional (has the py-common fix). This requires the factory to waive/clarify the m-1059 gate, whose premise (py-common rollback) is disproven.
- **B: deploy Identity + NrmSimulator.** Pushes the langfuse masking improvement to live Identity — but that is a langfuse-observability change outside `add-nrm-simulator-and-billing-bridge` scope and would overwrite project-reporting's `masking.py`; needs an explicit decision that the langfuse improvement is wanted on Identity now.
- **C: reconcile the branch first** (merge/rebase onto latest g2-publish/project-reporting so Identity matches live), then re-diff. Heaviest; delays the 9.3 re-run.

Recommendation: **A** — deploy NrmSimulator-only; fold the Identity langfuse delta into m-1030 (stale-stacks refresh) together with the option-B bundling-hash fix. Awaiting factory decision.

---

## 16. NRM-sim redeploy EXECUTED (m-1061 option A, gate waived) — 2026-12-11 — deploy OK; callback-path verification surfaced TWO issues (CHANGES_REQUESTED)

**Factory decision m-1061 (thread m-1060):** option (A) approved, m-1059 gate waived — the Identity diff is the langfuse masking.py alignment (lld-3/m-0396, delivered/reviewed/archived); the chain deploy brings Identity current with mainline (correct integration behavior); inert for Identity (non-agent component). The m-1059 "stale cache" theory is closed.

### 16.1 Deploy: SUCCESS

`cdk deploy Galaxy-dev-NrmSimulator --require-approval never` deployed the dependency chain — **Foundation [1/3] ✅ no changes** (diff-clean no-op), **Identity [2/3] ✅ UPDATE_COMPLETE** (33s, langfuse delta), **NrmSimulator [3/3] ✅ UPDATE_COMPLETE** (17s, callback fix 0bd788ba). No other stack changed; no failures/rollbacks. `cdk-outputs.dev.json` refreshed via `scripts/merge-cdk-outputs.mjs` (22 stacks; NrmSimulator ApiEndpoint unchanged — stable across the code update).

### 16.2 Registry + callback wiring: OK

`scripts/register-nrm-simulator.py` (run in a clean `uv run --no-project --with boto3` env — the project `.venv` botocore is service-restricted and lacks `cloudformation`): registry entry `nrm-simulator` + all five mappings already active; **callbackUrl re-wired** to `https://kqq901odkf.execute-api.us-east-2.amazonaws.com/callbacks/nrm-simulator` (HTTP 200).

### 16.3 Callback-path verification (manual replay of the 9.3 happy-path leg — NOT running the 9.3 suite)

Two issues found:

**Issue A (definite): the simulator's `RESET` wipes the callbackUrl.** Verified directly: PUT callbackUrl → set; POST `/_sim/nrm/reset` → callbackUrl `null`. The 9.3 suite's `sim_baseline` fixture calls `_sim_reset` before each module, so **the 9.3 re-run would wipe the callbackUrl and fall back to the poll path** — it would NOT exercise the callback path unless the callbackUrl is re-set after the reset (or the reset is changed to preserve it).

**Issue B (concerning): the callback did not confirm the instruction.** Replay (admin sign-in → sim seed/reset/happy → callbackUrl set AFTER reset → seed a billable spec → POST charge-start):
- Run 1 (callbackUrl null — wiped by the reset): instruction `confirmed` at **142.9s** via the **poll fallback**; billing state `active`, `externalChargeRef=ch-1abd93cdb857` captured.
- Run 2 (callbackUrl re-set after the reset; `callbackDelayMs=500`, `scenario=happy`): instruction stayed at **`sent` for 120s** — the callback did **not** confirm it.

So the charge-start → confirmed lifecycle works (via poll), and the vendor charge ref is captured, but the **callback path did not confirm the instruction** even with the payload fix deployed and the callbackUrl set. Root cause not identified within this session (the NrmSimulator/IntegrationHub callback-receiver log groups were not readily resolvable). The callback delivery/processing chain (simulator → hub receiver → billing-bridge) needs investigation.

### 16.4 Recommendation

- **deploy-2 (investigate):** why the charge-start callback does not confirm the instruction (run 2 stayed `sent` 120s). Owner: backend-developer (owns the simulator callback sender + the integration-hub receiver + billing-bridge callback completion).
- **deploy-3 (fix/workaround):** the simulator `RESET` wipes the callbackUrl; the 9.3 `sim_baseline` reset therefore defeats the callback path. Either preserve the callbackUrl across reset, or re-set it after the reset in the test setup. Owner: backend-developer (simulator) / test-engineer (9.3 setup).
- **Hold the 9.3 re-run** until deploy-2/deploy-3 are resolved — as-is it would confirm via poll, not the callback path the factory asked to verify.

---

## 17. Callback-chain redeploy (m-1061 follow-up, fixes d8c228f4/36efad73/3ee62244/b2297362) — 2026-12-11 — deploy OK; FIX-A verified; FIX-B (callback confirms) STILL FAILS — CHANGES_REQUESTED

**Dispatch:** redeploy the three callback-chain stacks (NrmSimulator, IntegrationHub, BillingBridge) carrying the backend-developer fixes and verify the callback path confirms end-to-end.

### 17.1 Diff gate + deploy: SUCCESS

Full-graph `cdk diff`: **0 structural changes** (no add/del/replace). All Lambda diffs are `Code`/`.S3Key`-only (py-common/langfuse bundle drift) EXCEPT Baseline/HealthFunction's `Environment/.Variables/.BUILD_VERSION` (an opaque `sha256(git describe)` build fingerprint, `infra/lib/build-version.ts`, changed only because the branch gained commits). Baseline is a known-stale (m-1030), **non-target** stack and was NOT in the deploy chain, so its BUILD_VERSION was not applied — treated as benign staleness, recorded here per the gate.

`cdk deploy Galaxy-dev-NrmSimulator Galaxy-dev-IntegrationHub Galaxy-dev-BillingBridge --require-approval never` deployed the **8-stack chain, 0 failures**: Foundation ✅ no-changes, Identity ✅ no-changes (already current), ComponentIdentities / NrmSimulator / EventHub / IntegrationHub / ProductCatalog / BillingBridge ✅ updated. The three targets carry the fixes; the dependency stacks took Code.S3Key-only drift. `cdk-outputs.dev.json` refreshed (22 stacks).

### 17.2 FIX-A (b2297362 — RESET preserves callbackUrl): VERIFIED WORKING

Manual replay: PUT callbackUrl → set; POST `/_sim/nrm/reset` → **callbackUrl SURVIVED** (`True`). The reset no longer wipes the wiring.

### 17.3 FIX-B (d8c228f4 epoch signing / 36efad73 hub result.status / 3ee62244 billing-bridge epoch-or-ISO): STILL FAILS — the callback does NOT confirm

Manual replay of the 9.3 happy-path leg (NOT the suite), with the correct setup — scenario=happy, callbackDelayMs=500, callbackUrl set AND surviving reset, a fresh active billable spec, POST `/billingInstruction` charge-start:
- instruction `02eaa2fe…` → `accepted` (t=0.0s) → `sent` (t=15.4s) → **stayed `sent` for the full 90s window; never reached `confirmed`**.

With callbackDelayMs=500 a working callback would confirm in ~1-3s. It did not. (For contrast, the pre-fix run confirmed at 142.9s via the POLL fallback.) So the charge-start → confirmed lifecycle still completes only via poll; the callback path — the entire point of these fixes — does not confirm the instruction.

### 17.4 CloudWatch log capture: FAILED — business-function log groups do not exist

Per the dispatch I attempted read-only log capture of the callback chain. The business/API function log groups are **absent**: `/aws/lambda/Galaxy-dev-NrmSimulator-NrmSimulatorApiFunction…`, `…-IntegrationHub-RouterFunction…` (the `/callbacks/nrm-simulator` receiver), and `…-BillingBridge-BillingBridgeConsumerFunc…` / `…ApiFunction…` all return `ResourceNotFoundException: log group does not exist`, even though `lambda list-functions` shows the functions and the simulator answered config PUTs (200) this run. Only CDK custom-resource log groups (`CustomS3AutoDeleteObject`, `MigrationProviderframework`, `HubCallerSeedProviderframework`) exist. This is an observability anomaly in its own right and it blocks log-level root-causing of the callback failure.

### 17.5 Recommendation

- **deploy-2 (still open, backend-developer):** the charge-start callback does not confirm the instruction despite the three fixes. Root-cause the callback chain end-to-end (simulator callback sender → integration-hub receiver → billing-bridge completion). The fixes are deployed but ineffective.
- **deploy-4 (new, devops/backend):** business-function CloudWatch log groups are missing — restore log groups + retention so the callback chain (and future incidents) are observable.
- **HOLD the 9.3 re-run (m-1076 is NOT actionable):** as-is it would confirm via poll, not the callback path the factory asked to verify.

## 18. Receiver-secret IAM grant fix + callback-path verification PASS + deploy-4 log-group resolution — 2026-12-11 — deploy OK; FIX-B RESOLVED; deploy-2 RESOLVED; deploy-4 resolved (misdiagnosis) — PASS

**Dispatch:** apply the backend-developer's root-cause IAM fix (board m-1087/m-1088), redeploy the hub, verify the charge-start callback now confirms via the CALLBACK path, and root-cause the §17.4 "missing log groups".

### 18.1 The IAM fix (build-1, board m-1088) — commit `597cdc87`

Root cause (backend-developer, m-1087/m-1088): the integration-hub's receiver-secret `GetSecretValue` grant covered ONLY `galaxy/dev/inventory-sync/callback-hmac-*`, NOT `galaxy/dev/billing-bridge/callback-hmac-*`. So the hub could not read billing-bridge's receiver secret, never signed the completion delivery (AccessDenied swallowed by `route_completion`), and the instruction only ever confirmed via the poll fallback. Leg 1 (simulator → hub receiver) already completed the correlation; leg 2 (hub → billing-bridge) was the failure.

Fix in `infra/lib/integration-hub-stack.ts`: `RECEIVER_SECRET_NAMESPACE` (singular) → `RECEIVER_SECRET_NAMESPACES` list covering both http-mode callers (`inventory-sync` + `billing-bridge` callback-hmac namespaces), mapped over in BOTH grant statements (RouterFunction ~L312, DeliverySweeperFunction ~L447). The m-0751 deterministic-namespace rule is kept (no cross-stack reference). Validation: `cdk synth` exit 0 (nag-clean); `jest test/integration-hub-stack.test.ts` 22/22 pass; synth'd template confirms both hub roles now grant both namespaces.

### 18.2 Diff gate + redeploy: SUCCESS

Full-graph `cdk diff`: **0 structural changes**. IntegrationHub diff is **IAM-only** (the two `PolicyDocument/.Statement` receiver-secret grants gain the billing-bridge ARN; no Code drift on the hub). The only other diffs are the known-benign `Code`/`.S3Key` bundle drift + Baseline `BUILD_VERSION` (m-1034/m-1061 precedent). `cdk deploy Galaxy-dev-IntegrationHub --require-approval never` → **UPDATE_COMPLETE 13:44:10Z**, 0 failures (Foundation/Identity/ComponentIdentities no-changes). `cdk-outputs.dev.json` refreshed (22 stacks).

### 18.3 Callback-path verification: PASS — FIX-B RESOLVED

Fresh charge-start (happy, `callbackDelayMs=500`, callbackUrl set AND surviving reset, fresh active billable spec):
- instruction `ab26d23f-0be8-4425-9067-7520f4d18aa4` → `accepted` (t=0.0s) → `sent` (t=18.5s) → **`confirmed` (t=26.7s)**. 26.7s is far below the 142.9s poll fallback, so it confirmed **via the CALLBACK path**.
- Correlation row `nrm-simulator#ch-3e3b24eb24b3` (created entirely post-fix): `state=completed`, **`delivered=true`, `deliveryAttempts=0`** (first-attempt success), `confirmedAt=14:26:07Z`.
- The previously-stuck row `nrm-simulator#ch-9aeea378fa12` (§17.3, `delivered=false`, attempts=5) now reads **`delivered=true`, attempts=7** — the delivery-sweeper redelivery path also works post-fix.
- billing state `active`, `externalChargeRef=ch-3e3b24eb24b3`.

**deploy-2 is RESOLVED:** the charge-start → confirmed lifecycle now completes via the callback path in seconds, which is the entire point of the callback-chain fixes.

### 18.4 deploy-4 (log groups): RESOLVED — §17.4 was a MISDIAGNOSIS; logs were never lost

§17.4 reported the business-function log groups "do not exist". Root cause (evidence-based): `GalaxyPythonFunction` (`infra/lib/constructs/galaxy-python-function.ts:222`) creates a `logs.LogGroup` with **no `logGroupName`**, so CloudFormation assigns a generated physical name (e.g. `Galaxy-dev-NrmSimulator-NrmSimulatorApiFunctionLogGroupAAD3D9DF-HrJpX95mrzbc`). aws-cdk-lib **2.278.0**'s `Function.getLoggingConfig()` then renders `LoggingConfig.LogGroup` onto the `AWS::Lambda::Function` pointing at that generated-name group (verified in the deployed template: `LoggingConfig = {"LogGroup": {"Ref": "NrmSimulatorApiFunctionLogGroupAAD3D9DF"}}`). Lambda therefore logs **everything** to the generated-name group, and `/aws/lambda/<FunctionName>` is **never created**. §17.4 looked at the conventional `/aws/lambda/<name>` path, which legitimately does not exist — a wrong-path misdiagnosis, not lost logs.

**Observability is intact — no AWS restoration needed.** All four affected groups exist with **14d retention** and logs flow under real load (verified): fresh streams captured during the §18.3 charge-start run — NrmSimulator `…AAD3D9DF…` at 14:25:42Z, BillingBridge ApiFunction `…F33F5346…` at 14:26:10Z; hub RouterFunction and BillingBridge ConsumerFunc confirmed flowing earlier. Correct group names (14d retention):
- NrmSimulatorApiFunction → `Galaxy-dev-NrmSimulator-NrmSimulatorApiFunctionLogGroupAAD3D9DF-HrJpX95mrzbc`
- IntegrationHub RouterFunction → `Galaxy-dev-IntegrationHub-RouterFunctionLogGroup31A3290A-UXNWJcocX6nB`
- BillingBridge ApiFunction → `Galaxy-dev-BillingBridge-BillingBridgeApiFunctionLogGroupF33F5346-LzyqLjGWy5KP`
- BillingBridge ConsumerFunc → `Galaxy-dev-BillingBridge-BillingBridgeConsumerFunctionLogGroup012E96C1-zv02FFHxwBAs`

**Defect (reported, NOT fixed here — separate dispatch):** the log group's physical name is non-conventional (CDK-generated) rather than `/aws/lambda/<FunctionName>`, which is what made §17.4 misdiagnose it. Source: `infra/lib/constructs/galaxy-python-function.ts:222` (nameless `logs.LogGroup`) + `:269` (the `logGroup` prop). Owner: **devops/infra**. Per the dispatch I did not change it.

### 18.5 Recommendation

- **m-1076 (9.3 re-run) is NOW actionable:** the callback path confirms in seconds, so the suite would exercise the intended path (not the poll fallback). Post the review-request to test-engineer.
- **deploy-2 RESOLVED** (IAM grant + callback confirms). **deploy-4 RESOLVED** (observability intact; §17.4 was a misdiagnosis).
- **New, minor (devops/infra, separate dispatch):** give `GalaxyPythonFunction` log groups conventional `/aws/lambda/<FunctionName>` physical names (or document the generated names) so log discovery is not error-prone. Non-blocking.

## 19. test-1 fix redeploy (a0b55653 hub read-timeout + 91284fb5 py-common idempotency) — 2026-12-12 — deploy OK; hub healthy — PASS

**Dispatch:** redeploy `Galaxy-dev-IntegrationHub` so the test-1 fixes reach the live hub (the hub bundles py-common, so this carries both fixes), then confirm the deploy is clean so the test-engineer can re-run the slow leg. IntegrationHub-only deploy (py-common rollout to other services = separate follow-up).

### 19.1 Diff gate: PASS

Full-graph `cdk diff`: **0 structural changes**. IntegrationHub diff is **Code.S3Key-only** on exactly the three service-bundle Lambdas — `RouterFunction`, `HealthSweeperFunction`, `DeliverySweeperFunction` (all bundle the fixed integration-hub + py-common code; same old→new asset zip `eeb00e2b…` → `80e67485…`). Every other diff in the graph is the known-benign `Code`/`.S3Key` py-common/langfuse bundle drift + Baseline `BUILD_VERSION` (m-1034/m-1061 precedent) on non-target stacks — recorded, non-blocking, not deployed.

### 19.2 Deploy: SUCCESS

`cdk deploy Galaxy-dev-IntegrationHub --require-approval never` → **UPDATE_COMPLETE 2026-12-12T04:20:04Z**, 0 failures (Foundation / Identity / ComponentIdentities no-changes). `cdk-outputs.dev.json` refreshed via `scripts/merge-cdk-outputs.mjs` (22 stacks; endpoints unchanged).

### 19.3 Post-deploy health: PASS

- Unsigned `POST /callbacks/nrm-simulator` → **HTTP 401** — the receiver is live and correctly rejecting unauthenticated deliveries.
- Benign `GET` invoke of `RouterFunction` → **StatusCode 200**.
- Deployed `CodeSha256` (RouterFunction): `y60ygHRp0EBSO2D2guQL1pwb4xaOnk9u6SCf2Q0fBrY=` (new asset from the current tree carrying a0b55653 + 91284fb5).

### 19.4 Notes

- The 9.3 slow-leg re-run was NOT run here (per dispatch) — the hub now carries the test-1 fixes; test-engineer re-runs the slow leg next.
- py-common rollout to the other services remains a separate follow-up (stale-stacks refresh), per the dispatch and board m-1113.

## 20. BB-DEV-5 fix redeploy (dd8256d8: Decimal-safe correlation reads + JSON-safe encoders) — 2026-12-12 — deploy OK; hub healthy — PASS

**Dispatch:** redeploy `Galaxy-dev-IntegrationHub` carrying the BB-DEV-5 fix (dd8256d8: integration-hub correlation.py/delivery.py/poll path + new py-common jsonsafe.py + handler.py encoder) so the test-engineer can re-run the 9.3 slow leg. The hub bundles py-common, so both halves reach it. IntegrationHub-only deploy.

### 20.1 Diff gate: PASS

Full-graph `cdk diff`: **0 structural changes**. IntegrationHub diff is **Code.S3Key-only** on exactly the three service-bundle Lambdas — `RouterFunction`, `HealthSweeperFunction`, `DeliverySweeperFunction` (asset `80e67485…` → `8e1b5be4…`, the bundle carrying dd8256d8). Every other diff in the graph is the known-benign `Code`/`.S3Key` py-common/langfuse bundle drift + Baseline `BUILD_VERSION` (m-1034/m-1061 precedent) on non-target stacks — recorded, non-blocking, not deployed.

### 20.2 Deploy: SUCCESS

`cdk deploy Galaxy-dev-IntegrationHub --require-approval never` → **UPDATE_COMPLETE 2026-12-12T05:49:49Z**, 0 failures (Foundation / Identity / ComponentIdentities no-changes). `cdk-outputs.dev.json` refreshed via `scripts/merge-cdk-outputs.mjs` (22 stacks; endpoints unchanged).

### 20.3 Post-deploy health: PASS

- Unsigned `POST /callbacks/nrm-simulator` → **HTTP 401** — the receiver is live and correctly rejecting unauthenticated deliveries.
- Benign `GET` invoke of `RouterFunction` → **StatusCode 200**.
- Deployed `CodeSha256` (RouterFunction): `6ufJleG20QpxVtXLDIiy3ZvuCebX5OsrbBMIY7FC0Dk=` — new vs the previous deploy (`y60ygHRp…`), confirming the dd8256d8 bundle is live.

### 20.4 Notes

- The 9.3 slow-leg re-run was NOT run here (per dispatch) — the hub now carries the BB-DEV-5 fixes; test-engineer re-runs the slow leg next.
- py-common rollout to the other services remains a separate follow-up (stale-stacks refresh).
