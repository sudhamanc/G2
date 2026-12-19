# Deploy report — allow-retired-versions-for-lifecycle-orders (task 5.1)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-17 (UTC)
**Verdict:** deploy succeeded (4 stacks, nag-clean); smoke sequence **partially blocked by a bundled change** — the retired rule itself is proven live, but the accept legs (PO-4/PO-5/PO-10/PO-11) are rejected by the **installed-base** change's unconditional lifecycle validation committed on current main. See §7. Handoff: `CHANGES_REQUESTED` (factory arbitration + installed-base owner).

---

## 1. What was deployed

Task 5.1 scoped three stacks; the deploy needed a **fourth as a hard prerequisite** (§4.2). All four `UPDATE_COMPLETE`, profile `aws-toolkit`, region `us-east-2`, `--exclusively` (rationale §4.1):

| Stack | Status | Updated (UTC) | Change content |
|---|---|---|---|
| `Galaxy-dev-ComponentIdentities` | UPDATE_COMPLETE | 2026-12-17T03:29:30Z | **prerequisite** — additive: notifications + integration-hub M2M clients, two new exports, extended `PublisherClientIds`/`ComponentM2mClientIdList` (bundled notification change) |
| `Galaxy-dev-ProductCatalog` | UPDATE_COMPLETE | 2026-12-17T03:30:56Z | code-only: MigrationFunction (bundled reference-data 0008-0010), SeedFunction, ContentSeedFunction (lifecycle-demo seed), ProductCatalogApiFunction |
| `Galaxy-dev-CpqSimulator` | UPDATE_COMPLETE | 2026-12-17T03:31:30Z | code-only: CpqSimulatorApiFunction + SeedFunction (five `retired-*` templates/scenarios) |
| `Galaxy-dev-ProductOrdering` | UPDATE_COMPLETE | 2026-12-17T03:32:24Z | code-only: MigrationFunction (bundled installed-base 0020-0023), ContentSeedFunction, HubCallerSeedFunction, ProductOrderingApiFunction (the action-aware rule + bundled installed-base validation), ProductOrderingConsumerFunction |

Deploy command (human-approved via the opencode prompt):

```bash
cd infra && npx cdk deploy --exclusively \
  Galaxy-dev-ComponentIdentities Galaxy-dev-ProductCatalog \
  Galaxy-dev-CpqSimulator Galaxy-dev-ProductOrdering \
  --profile aws-toolkit --require-approval never
```

Total time 222.6 s. Outputs file refreshed via `node scripts/merge-cdk-outputs.mjs <4 stacks>` (the repo's established pattern — `--outputs-file` would overwrite the file with only the deployed stacks; 22 stacks now in `infra/cdk-outputs.dev.json`).

## 2. Endpoints (from `infra/cdk-outputs.dev.json`)

| Stack | Endpoint |
|---|---|
| ProductCatalog | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/productCatalogManagement/v5`) |
| CpqSimulator | `https://tqwg6ahlk2.execute-api.us-east-2.amazonaws.com` (base `/_sim/cpq`) |
| ProductOrdering | `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/productOrderingManagement/v5`; intake queue `galaxy-dev-product-ordering-intake`) |

Endpoints unchanged from the previous deploys (same API Gateway resources). The simulator's `targetUrl` already pointed at the ProductOrdering endpoint (verified, no change needed).

## 3. Preflight, synth and diff

- `aws sts get-caller-identity` — live (AccountFullAccessRole, 203407759531); `aws freetier get-account-plan-state` — FREE/ACTIVE; `CDKToolkit` bootstrap present in us-east-2 (CREATE_COMPLETE).
- `npx cdk synth` against **current main** (which bundles installed-base, reference-data, fulfillment-simulators, appointment-flowback, notification-service infra): **exit 0, nag-clean** (cdk-nag `AwsSolutionsChecks` runs as a synth-time policy plugin; errors would fail synth). The one construct annotation (`Galaxy-dev-Orchestration/PlanItemFunction` durability) is pre-existing and not in the deployed stacks.
- `npx cdk diff --exclusively <4 stacks>`: **no replacements, no deletions** — code-only S3Key updates on the three design stacks; ComponentIdentities additive (two new `Custom::GalaxyComponentM2MClient` resources + two new exports + extended outputs + provisioner IAM additions for the two new secrets).
- **Idle-cost assessment: no new resource with an hourly or idle cost.** The only new resources are two Cognito M2M clients (free); everything else is Lambda code updates on existing functions (pay-per-use). Idle cost posture unchanged.

## 4. Deploy decisions (deviations from the handoff, both forced)

### 4.1 `--exclusively` was required

`cdk deploy`/`cdk diff` **without** `--exclusively` select the named stacks **plus all upstream dependencies** (`selectWithUpstream` / `expandUp` in the CDK CLI). All three design stacks reference `Galaxy-dev-Foundation`, `Galaxy-dev-Identity` and `Galaxy-dev-ComponentIdentities` (ProductOrdering also EventHub/IntegrationHub). Current main's `Galaxy-dev-Identity` template carries the **notification change's 8.4 identity-access split** — deploying it would have **destroyed the live IdentityApi** (identity-access HTTP API down until `Galaxy-dev-IdentityAccess` is deployed at that change's 11.2) and removed the `IdentityApiUrl` output. The diff confirmed this (IdentityApi routes/function/log-group destroys + `IdentityApiUrl` output removal). `--exclusively` deploys exactly the named stacks; all cross-stack imports resolve against the already-deployed upstream stacks (verified: every `Fn::ImportValue` in the three templates exists in the deployed stacks, except the one below).

### 4.2 `Galaxy-dev-ComponentIdentities` was a hard prerequisite

Current main's ProductOrdering template adds the **notifications M2M client** to `ProductOrderingApiFunction`'s `GALAXY_AUTH_AUDIENCE` via `Fn::ImportValue: Galaxy-dev-ComponentIdentities:ExportsOutputFnGetAttM2MClientnotificationsClientId69B50DE1` (bundled notification change). The deployed ComponentIdentities stack did **not** export it — the deploy would have failed on the unresolvable export. Deploying ComponentIdentities first is additive-only (diff verified: two new M2M clients, no destroys/replacements). It also adds the integration-hub M2M client (bundled change), harmless.

## 5. Seed verification — the seed CRs did NOT re-run (design assumption falsified)

**Finding:** the design's "seeds ride the existing carriers and re-seed idempotently" assumption does not hold for an existing deployment. The `Seed`/`ContentSeed`/`Migrations` custom resources are declared with `properties: {}` (only `ServiceToken`) — CloudFormation re-invokes a custom resource handler **only when its properties change**, never on a Lambda-code-only update. CFN events confirm: no `Custom::` resource events today on any of the four stacks (the seed CRs' last events are their 12-05/12-06/12-13 CREATEs). Post-deploy probe: lifecycle-demo spec **404**, simulator listed **7** scenarios (not 12).

**Action taken (in-scope, idempotent, same carrier code):** invoked the two seed functions directly —

```bash
aws lambda invoke --function-name Galaxy-dev-ProductCatalog-ContentSeedFunctionC5563-RKWREwJiQrcu --payload '{}' ...
aws lambda invoke --function-name Galaxy-dev-CpqSimulator-SeedFunctionD53A21F3-HjtrQwcqXs4v --payload '{}' ...
```

Both handlers are CFN-provider `onEvent` handlers that run the idempotent get-or-create seed on any non-Delete event and never call cfn-response — direct invocation is safe. Results: ContentSeed `{"status": "seeded"}`; CpqSimulator `{"templatesSeeded": 9, "scenariosSeeded": 5}`.

**Verified post-seed:** lifecycle-demo spec `ee2ff0aa-fe4d-5c52-a316-25bac14436df` → 200, "Enterprise DIA circuit (legacy)", family "Lifecycle Demo DIA", `bandwidthMbps` constraints `{minValue: 10, maxValue: 1000}`, state `active` (the smoke retires it); simulator `GET /scenarios` → **12** names including all five `retired-*`.

**Same mechanism affects the bundled migrations (NOT applied — reported, not actioned):** the `Migrations` CRs also did not re-run, so the bundled changes' migrations are **not** in the `schema_migrations` ledger: product-ordering stops at `0019_validate_ck_product_order_intake_path` (installed-base **0020-0023** absent), product-catalog has no reference-data 0008-0010 entries, inventory-sync has no 0014-0033 entries. Applying them is the bundled changes' deploy scope — their deploy stages must solve the same CR-rerun problem (see board red-flag).

## 6. Smoke sequence results

Run against the deployed environment with the delivered dev-suite helpers (`tests/integration/test_product_ordering_dev.py`) and the retired suite's own assertions (`tests/integration/test_retired_versions_dev.py`), run-id `54067fb1`. The pytest suite itself **skips** (7/7) — conftest's `identity_config` fixture now requires the `Galaxy-dev-IdentityAccess` stack (m-2065 fix, bundled notification change; not deployed until its 11.2). The driver below supplies the same config directly; see §8 for the two latent suite bugs this exposed.

| Leg | Result | Evidence |
|---|---|---|
| retire lifecycle-demo spec (PATCH `lifecycleStatus: retired`) | **PASS** | HTTP 200 |
| PC-1: retired spec readable, state exposed, content unchanged | **PASS** | 200, `lifecycleStatus=retired`, name/family/bandwidthMbps 10-1000 intact |
| PO-4: `retired-disconnect` → 201 acknowledged + one `ProductOrderCreateEvent` | **FAIL — bundled change** | simulator recorded `rejected`/400 `InstalledBaseValidationFailed`: *"productOrderItem[0] (action 'delete') references no installed-base entry; a lifecycle item MUST carry an installedBaseReference (entry id + inventory type)"* |
| PO-5: `retired-change` → 201 | **FAIL — bundled change** | same 400 (action 'modify') |
| PO-6: `retired-new-sales` → 400 naming item/version/state/reason, no order | **PASS** | 400 `InvalidInput`, message exactly: *"productOrderItem[0] references product specification version 'ee2ff0aa-fe4d-5c52-a316-25bac14436df' which is in state 'retired'; retired versions are not available for new sales (item action 'add')"*; `_orders_with_external_id` = 0 |
| PO-10: revision modify-onto-retired accepted, original unchanged | **BLOCKED** | no accepted disconnect order to revise (PO-4 blocked) |
| PO-11: revision add-onto-retired rejected, original untouched | **BLOCKED** | same |
| PO-12: async duplicate → permanent rejection, no order, deterministic re-send | **PASS** | async submission 201; scoped order count stable at 0 (45 s window); consumer logged `outcome=rejected-permanent` (structured log, `external_id=it-ext-retired-async-54067fb1`, `attempt=1`, `reason=InvalidInput`) in `Galaxy-dev-ProductOrdering-ProductOrderingConsumerFunctionLogGroupDF3201EC-frX9NhBJTuJF`; two re-sends → identical 400 bodies, no order |

**Reading:** the action-aware version-state rule itself is **proven live and correct** — the retired rejection (PO-6) and the async permanent-rejection path (PO-12) carry the exact pinned message and behavior, and the retired spec stays readable (PC-1). The accept legs fail **downstream** of the retired rule: the catalog validation (step 5) passes `retired`+`delete`/`modify`, then the bundled installed-base validation (step 5b) rejects the item for lacking `installedBaseReference`. Teardown deleted all orders the run created (none were created — every accept was rejected).

## 7. The cross-change conflict (root cause — factory arbitration needed)

Current main carries two mutually incompatible committed states for lifecycle orders:

1. **installed-base** (`add-installed-base-read-and-adopt`, bundled): `accept.py` step 5b runs installed-base validation for **every** item with `action: modify|delete` and **requires** `item.installedBaseReference` — missing reference → 400 `InstalledBaseValidationFailed` (unconditional; `deps.get_installed_base_client()` always constructs the production client pointing at inventory-sync).
2. **retired-versions** (this change): the five `retired-*` CPQ templates are lifecycle orders (`delete`/`modify`/`add`) **without** `installedBaseReference` (authored before installed-base; only the newer `tpl-lifecycle-change-*` templates carry references).

Consequence: on current main, **no lifecycle order citing the retired demo version can be accepted** — the smoke's accept legs are unreachable. The conflict is deeper than the templates: even with references added, the accept path would then need (a) the inventory-sync installed-base read API **deployed** (current deployed bundle predates it; its migrations 0014-0033 unapplied — §5) and (b) product-ordering migrations **0020-0023** applied (`repository.py`'s item INSERT always includes the `installed_base_*` columns — without them every accepted order 500s on `UndefinedColumn`). None of that chain is deployed.

**Resolution options (factory/installed-base owner — not devops' call):**
- (a) installed-base owner updates the `retired-*` templates to carry `installedBaseReference` **and** the factory sequences the installed-base chain deploy (inventory-sync migrations + API, product-ordering 0020-0023, a valid seeded installed-base entry) before re-running this smoke; or
- (b) installed-base owner makes the validation conditional (weakens its spec — their call); or
- (c) factory re-decides the bundling (e.g. this deploy on the pre-installed-base build — contradicts the handoff's "bundles current main" expectation).

## 8. Latent dev-suite bugs exposed (test-engineer scope, non-blocking)

1. **`tests/integration/conftest.py` `identity_config`** now requires the `Galaxy-dev-IdentityAccess` stack (m-2065 fix) — this **skips the entire retired-versions suite** (and every other cloud suite using the fixture) until the notification change's 11.2 deploy. The retired suite only needs `region` + an admin token from it; suggest decoupling (e.g. resolve region from env, admin token via a pool-only path) so suites are not gated on an unrelated change's stack.
2. **`_consumer_function_name`** (test_product_ordering_dev.py, used by the retired suite) filters `"ConsumerFunction" in FunctionName` — the deployed consumer function name is truncated to 40 chars (`Galaxy-dev-ProductOrderin-ProductOrderingConsumerF-HbY1kHrtnYQR`), so the substring never matches (raises `IntegrationError`/`StopIteration`). The smoke worked around it with the literal name. Suggest matching on `"ConsumerF"` or resolving via the stack's function-name output/tag.
3. The retired suite's `_wait_for_rejection_logs` polls `/aws/lambda/<fn>` — the consumer uses a **custom CDK log group** (`Galaxy-dev-ProductOrdering-ProductOrderingConsumerFunctionLogGroupDF3201EC-frX9NhBJTuJF`), so that poll would find nothing even with the name fixed (m-1429 lesson).

## 9. Rollback

Per HLD Migration Plan step 6: redeploy the previous product-ordering build; the seeded templates/scenarios/spec are inert data (an un-retired demo spec breaks nothing); nothing stored by the new rule needs reversing. No data migration was applied by this deploy (§5 — the bundled migrations did not run). The lifecycle-demo spec is now `retired` (terminal) — a re-run of the smoke finds it already retired (PATCH 409 skipped); that is the documented re-run behavior.

## 10. Cleanup

```bash
cd infra && npx cdk destroy Galaxy-dev-ComponentIdentities Galaxy-dev-ProductCatalog Galaxy-dev-CpqSimulator Galaxy-dev-ProductOrdering --profile aws-toolkit
```

(Only on the human's cleanup decision; note ComponentIdentities is shared — destroying it removes all component M2M clients.)

## 11. Board threads

- Red-flag posted: cross-change conflict (§7) — addressed to backend-developer (installed-base owner) + factory.
- Red-flag posted: seed/migration CR re-run assumption falsified (§5) — addressed to factory (durable CDK-pattern decision).
- Review-request posted to test-engineer (§8 suite bugs + smoke evidence).
- Reply posted on m-2018 (notification docs reconciliation — not this deploy's scope).
- m-2065 verified + closed (factory instruction in the handoff); m-1759 already answered (m-1857/m-1950/m-2068).
