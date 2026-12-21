# Deploy report — add-installed-base-read-and-adopt (tasks 10.1 / 10.2)

**Status: DEPLOYED (10.1 complete, 6/6 stacks healthy). Smoke (10.2) BLOCKED by two
latent bugs in the test-engineer's dev suite — routed as board red-flag m-2465.**
The deployed surface was verified healthy with in-scope health checks + the
per-function env-wiring check (below) while the suite fix is pending.

Deploy executed under the human's **Option A** decision (board m-2404): `Galaxy-dev-Identity`
+ `Galaxy-dev-IdentityAccess` deployed together so the identity-access split lands as a
clean MOVE, then the four additive stacks in the design's order.

## 1. Preflight (all green)

| Check | Result |
|---|---|
| `aws sts get-caller-identity --profile aws-toolkit` | OK — account `203407759531`, `AccountFullAccessRole` |
| `aws freetier get-account-plan-state` | `FREE` |
| `CDKToolkit` bootstrap (us-east-2) | `CREATE_COMPLETE` |

## 2. Synth + nag

`npx cdk synth` succeeds; cdk-nag `AwsSolutionsChecks` clean for the six target stacks.
Only synth notice is the pre-existing `Galaxy-dev-Orchestration/PlanItemFunction` durability
annotation (not part of this change, not in the deploy set).

## 3. Diff gate — clean MOVE confirmed (re-verified against current AWS)

`cdk diff --exclusively --method=template` over the six-stack set:

| Stack | adds | updates | removes |
|---|---|---|---|
| IntegrationHub | 3 | 9 | 0 |
| Identity | 2 | 8 | **51** (the IA surface) |
| IdentityAccess | **53** | 0 | 0 |
| InventorySimulator | 0 | 1 | 0 |
| InventorySync | 15 | 6 | 0 |
| ProductOrdering | 0 | 6 | 0 |

Identity's 51 removes (24 ApiGatewayV2 + 22 Lambda + 2 IAM + 2 Logs + 1 output) are
mirrored by IdentityAccess's 53 adds (51 + output export + BootstrapVersion param) — a
symmetric **move**, no live resource destroyed. No deployed stack consumes the old
`Galaxy-dev-Identity` IdentityApi endpoint (verified pre-deploy, m-2408), so the move
breaks nothing live.

## 4. Defect found + fixed at the gate (infra, my scope)

The Identity `PolicyStore` update failed first attempt: Verified Permissions `PutSchema`
returned `ValidationException: failed to resolve types: NotificationUnresolvedResolution,
NotificationDelivery, DeadlineSweep, NotificationRule`. Root cause: the
add-notification-service actions (`manageNotificationRules` / `operateNotifications`)
referenced those four entity types in `appliesTo` but `buildCedarSchema()` never declared
them in `entityTypes` — latent while validation is OFF and the stack was not redeployed
since 12-13. **Fix (commit `6a8befb3`):** declared the four entity types. Verified
`put-schema` against the live store `BjbiNEaHgmrgYgNCMyegvf` succeeds post-fix; the
redeploy then completed.

## 5. Deploy results (all six healthy)

| Stack | Status |
|---|---|
| Galaxy-dev-Identity | UPDATE_COMPLETE |
| Galaxy-dev-IdentityAccess | CREATE_COMPLETE |
| Galaxy-dev-IntegrationHub | UPDATE_COMPLETE |
| Galaxy-dev-InventorySimulator | UPDATE_COMPLETE |
| Galaxy-dev-InventorySync | UPDATE_COMPLETE |
| Galaxy-dev-ProductOrdering | UPDATE_COMPLETE |

(ProductOrdering's first attempt hit a transient CloudTrail-window diagnostic; the retry
completed — stack is UPDATE_COMPLETE, no resource failure.)

Outputs refreshed into `infra/cdk-outputs.dev.json` (23 stacks) via
`scripts/merge-cdk-outputs.mjs`. Key endpoints:
- IdentityAccessApiUrl: `https://19poan7n3k.execute-api.us-east-2.amazonaws.com`
- IntegrationHub ApiUrl: `https://kqq901odkf.execute-api.us-east-2.amazonaws.com`
- InventorySync ApiEndpoint: `https://2rg7tclrs2.execute-api.us-east-2.amazonaws.com`
- InventorySimulator ApiEndpoint: `https://wzsuvoowt7.execute-api.us-east-2.amazonaws.com`
- ProductOrdering ApiEndpoint: `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com`
- AdoptionIntakeQueueUrl: `…/galaxy-dev-inventory-adoption-intake`

## 6. Registry read-op seeding (task 7.4)

`scripts/register-inventory-simulator.py` ran against dev: the six read operations
(`get{Product,Service,Resource}InventoryById`, `list{Product,Service,Resource}Inventory`
with `queryParams`) are **declared** on the `inventory-simulator` registry entry (idempotent
re-run confirms "already declared"). The `inventory-simulator-2` entry is skipped — its
hub-managed secrets do not exist yet (known follow-up, not required by this change).

## 7. Smoke (10.2) — BLOCKED by test-suite defects (routed m-2465)

`GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_installed_base_dev.py`
errors in the module fixture: **all 16 legs fail at `_sim_reset` with HTTP 404.** Two
latent bugs in the test file (the suite is 100% cloud-gated and has never run against
live AWS):

1. `_sim_scenario` / `_sim_reset` / `_sim_seed` call `is_call` **without `base="sim"`**,
   so they default to `base="api"` and hit the **inventory-sync** API with the API_BASE
   prefix. Captured: `POST https://2rg7tclrs2…/tmf-api/inventorySyncManagement/v5/_sim/inventory/reset`
   → 404. The control routes live on the **simulator** API (prefix `""`); a direct call
   with simulator-targeting semantics returns 200. Fix: add `base="sim"`.
2. `PO_BASE` (line 94) = `/tmf-api/productOrderingManagement/v1`, but the deployed
   product-ordering API is **v5** (stack `API_BASE` product-ordering-stack.ts:184 +
   contract 1.3.0 server url). Captured: `GET …/v1/productOrder` → 404; `GET …/v5/productOrder`
   → 200. Fix: `PO_BASE` = v5.

Both are test-file defects (test-engineer's domain) — **not** edited by devops per
AGENTS.md §4.3 write scope. Routed as board red-flag **m-2465** with the exact fixes.
The 13-leg smoke + four pinned Cedar cases (8.2) cannot produce per-leg verdicts until
the suite is fixed; the factory should dispatch test-engineer, then re-run 10.2.

## 8. In-scope verification performed meanwhile (deployed surface healthy)

**Health checks (authenticated, admin token):**
- `GET /tmf-api/inventorySyncManagement/v5/installedBase/serviceInventory?customerId=cust-1&siteId=site-1&offset=0&limit=10` → **200**, `X-Total-Count=0`, `X-Result-Count=0`, body `[]` (empty because the suite's seed step never ran; the full chain inventory-sync → hub queryParams → simulator registry read-op responds correctly with TMF pagination headers).
- `GET …/v5/adoptionBatch?offset=0&limit=5` → **200**, body `[]`.
- `GET /tmf-api/productOrderingManagement/v5/productOrder?limit=1` → **200** (returns an existing order).
- Simulator control `POST /_sim/inventory/reset` (admin) → **200**; `PUT …/scenario` and `POST …/seed` routes match (401 without token = route present, code current).

**Per-function env-wiring check (m-1254 lesson) — GREEN:**
- ProductOrdering **API + Consumer**: `GALAXY_INVENTORY_SYNC_API_URL=https://2rg7tclrs2…`
  (matches the InventorySync ApiEndpoint), `GALAXY_INVENTORY_READ_TIMEOUT_S=10`,
  `GALAXY_HUB_URL=https://kqq901odkf…` (matches the IntegrationHub ApiUrl). ✓ (task 7.3)
- InventorySync **Api / AdoptionConsumer / Consumer / Sweeper**: `GALAXY_DSQL_HOST`,
  `GALAXY_DSQL_REGION=us-east-2`, `GALAXY_HUB_URL=https://kqq901odkf…`, `GALAXY_HUB_SEAM=http`;
  adoption functions also carry `GALAXY_INVENTORY_ADOPTION_CHUNK=10` /
  `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES=200`. ✓
- Adoption consumer is queue-triggered (event-source mapping on
  `galaxy-dev-inventory-adoption-intake`) — no queue-URL env required. ✓

## 9. Cost / idle-cost assessment

No resource with an hourly or idle charge was created. All six stacks are serverless /
scale-to-zero (Lambda, API Gateway HTTP, SQS+DLQ, EventBridge, DSQL, Verified Permissions,
Cognito, S3). DSQL cluster is the only always-available data plane (pre-existing, single
Region, deletion protection off in dev). Nothing new incurs idle cost.

## 10. Rollback / cleanup

- Rollback: the change is additive; `cdk destroy` the additive resources / revert the
  additive registry entries. The Identity↔IdentityAccess move is reversible only by
  redeploying the pre-split Identity template (not recommended — the split is committed
  on main).
- Exact cleanup command (human decision only):
  `npx cdk destroy Galaxy-dev-Identity Galaxy-dev-IdentityAccess Galaxy-dev-IntegrationHub Galaxy-dev-InventorySimulator Galaxy-dev-InventorySync Galaxy-dev-ProductOrdering --profile aws-toolkit`
  (Note: destroying Identity/IdentityAccess would take down the identity-access API; the
  four additive stacks can be destroyed independently.)

## 11. Board record

- **m-2401** (my red-flag, blocker) — resolved by the human's Option A decision (m-2404);
  the clean-MOVE deploy landed as recommended. Closing as raiser.
- **m-2465** (red-flag, major, owner test-engineer) — the two dev-suite harness bugs +
  exact fixes; blocks the 10.2 per-leg verdict.
- **m-2454** (RC-CAT-2) — acked + answered (m-2464); separate change's scope.
- **m-2018** (docs handoff) — answered for this deploy (notification stacks untouched).