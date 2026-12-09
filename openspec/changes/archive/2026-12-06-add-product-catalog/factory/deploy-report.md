# Deploy report — add-product-catalog (stage: deploy-fix, tasks 9.1 + 9.2)

**Agent:** devops-engineer · **Date:** 2026-12-05 → 2026-12-06 (deploy-fix) · **Region:** us-east-2 · **Profile:** aws-toolkit
**Verdict:** `PASS` — the §5 audience blocker is **resolved by ADR-0004** (dedicated `Galaxy-dev-ComponentIdentities`
registry stack, deployed before EventHub). `Galaxy-dev-ProductCatalog` is redeployed on the new topology (local M2M
provisioner removed; it consumes its client id from ComponentIdentities). **All task 9.2 checks pass**, including the
previously blocked **event leg** (exactly one event delivered to a registered listener) and the **TM-02 real-Cedar
proof**. Task 9.1 remains complete. See §5 (resolution) and §4 (results).

---

## 1. Preflight (task 9.1)

| Check | Result |
|---|---|
| `aws sts get-caller-identity` | ✅ account `203407759531`, `AccountFullAccessRole` (credentials valid) |
| `aws freetier get-account-plan-state` | ✅ `FREE` / `ACTIVE`, ~$159.94 credits remaining |
| `CDKToolkit` bootstrap (us-east-2) | ✅ `CREATE_COMPLETE` |
| `npm run infra:check` | ✅ clean (lint + typecheck + all 14 workspace tests + `cdk synth` nag-clean) — the m-0067 event-hub lint blocker was fixed before this run |

## 2. Stacks deployed (dependency order)

Deploy order per ADR-0004: `Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog` (acyclic).

| Stack | Action | Status |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | create (new — ADR-0004 publisher-identity registry) | ✅ `CREATE_COMPLETE` — **adopted** the already-deployed client `2mkkg96kbb5eg0o7rdls3mfvk2` (get-or-create by name; no duplicate client, no secret regeneration) |
| `Galaxy-dev-EventHub` | redeploy (audience folds in the component M2M client ids + the pending m-0044/m-0045/m-0046 fixes) | ✅ `UPDATE_COMPLETE` |
| `Galaxy-dev-ProductCatalog` | redeploy (ADR-0004 topology) | ✅ `UPDATE_COMPLETE` — the local `Custom::GalaxyProductCatalogM2MClient` provisioner/provider/role were **removed** (`DELETE_COMPLETE`); the stack now **consumes** its client id from ComponentIdentities (`GALAXY_M2M_CLIENT_ID`) and keeps its `productCatalogPublishBinding` Cedar policy + scoped `GetSecretValue` grant |

All deployed with `--require-approval never --no-rollback --context env=dev` (human pre-approved). No stack was
destroyed. A no-change re-deploy of `Galaxy-dev-ProductCatalog` reports **"There were no differences"** (idempotent).

**Hub audience (verified live):** `Galaxy-dev-EventHub` API function `GALAXY_AUTH_AUDIENCE` =
`1tcqhgke86atd82sm7vtdavg33,40gr9t0cb1pm9qd8isaa6s89t2,2mkkg96kbb5eg0o7rdls3mfvk2` — the dedicated
product-catalog M2M client is now included, so the catalog's publish call passes audience validation and reaches
the Cedar `publishEvent` decision (§5).

## 3. Outputs / endpoints

| Output | Value |
|---|---|
| `Galaxy-dev-ProductCatalog.ApiEndpoint` | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` |
| `Galaxy-dev-ComponentIdentities.PublisherClientIds` | `{"product-catalog":"2mkkg96kbb5eg0o7rdls3mfvk2"}` (the dedicated M2M publisher client id — ADR-0004) |
| `Galaxy-dev-EventHub.EventHubApiUrl` | `https://aewequ8r24.execute-api.us-east-2.amazonaws.com` (unchanged) |

`infra/cdk-outputs.dev.json` refreshed via `scripts/merge-cdk-outputs.mjs` (6 stacks). Per ADR-0004 the M2M client id
is **no longer an output of `Galaxy-dev-ProductCatalog`** — it is consumed from `Galaxy-dev-ComponentIdentities`.

**Re-deploy idempotency (9.1 verify):** `cdk diff Galaxy-dev-ProductCatalog` → **"There were no
differences"** ✅. The seed is idempotent by construction (`INSERT … ON CONFLICT (name) DO NOTHING`,
proven by `infra/lambda/product-catalog-seed/tests/test_seed.py`); a no-change re-deploy does not re-invoke
the seed/migrations custom resources, so re-running creates no duplicates. The `catalogManager` Cognito
group and the dedicated M2M client (`galaxy-dev-product-catalog-m2m`, confidential, `client_credentials`)
were verified present, and the M2M secret exists in Secrets Manager
(`galaxy/dev/product-catalog/m2m-client-secret`).

## 4. Smoke + security results (task 9.2)

Driven by `scripts/demo-product-catalog.py` (added this stage) + `npm run smoke`.

| # | Check | Expected | Result |
|---|---|---|---|
| 1 | Unauthenticated `GET /productSpecification` | TMF 401 | ✅ `401 MissingToken` (also via `npm run smoke`) |
| 2 | **admin create → 201 + Location** (real-AWS command check, **T-20**) | 201 + Location + `draft` | ✅ `201`, `Location` present, `lifecycleStatus=draft` — **proves the IAM grants moto cannot** (all five idempotency verbs, DSQL connect, VP `IsAuthorized`) |
| 3 | Duplicate `Idempotency-Key` → original result | same id, one spec | ✅ returned the original resource id (no second specification) |
| 4 | Non-role caller (PM, no `catalogManager`) → 403 | 403 | ✅ `403 Forbidden` (fail-closed Cedar) |
| 5 | draft → retired jump | 409 `StateConflict`, state unchanged | ✅ `409 Transition draft -> retired is not allowed`, spec still `draft` |
| 6 | **Real-Cedar proof (TM-02)** — dedicated client publishes as `product-catalog` → accepted; same client as another source → 403 | 202 / 403 | ✅ same client claiming `demo` → `403 Forbidden`; same client publishing as `product-catalog` → `202 accepted` (ADR-0003 binding holds; audience now passes — §5) |
| 7 | **Event leg** — activate a `test` version → exactly one event on the bus, delivered to a registered listener | one envelope | ✅ exactly one `ProductSpecificationStateChangeEvent` delivered to the registered listener's queue: `subject` = the version id, `correlationid` = the request's, `lifecycleStatus=active`, `orderid` absent |

**All seven checks pass.** (`scripts/demo-product-catalog.py`, exit 0; `npm run smoke` green.) The event leg required
two demo-script hardening fixes made during this deploy-fix — see §5b.

## 5. BLOCKER — RESOLVED by ADR-0004 (hub audience vs. ADR-0003 dedicated M2M client)

**Original symptom (2026-12-05).** The hub publish endpoint (`POST /tmf-api/event/v4/publish`) rejected the
product-catalog's dedicated M2M token with **`401 InvalidAudience`** — before the Cedar `publishEvent` binding was
evaluated — so no event reached the bus and the 9.2 event leg + TM-02 proof could not be demonstrated.

**Root cause.** The hub API's `GALAXY_AUTH_AUDIENCE` was `webClientClientId,identityM2mClientId`; the dedicated
product-catalog M2M client (`2mkkg96kbb5eg0o7rdls3mfvk2`, ADR-0003) was **not** in that list. Adding it there required
`EventHub → ProductCatalog`, while `ProductCatalog` already `→ EventHub` for `hubPublishUrl` — a **circular stack
dependency** CDK/CloudFormation cannot resolve (board **m-0076**).

**Resolution — ADR-0004** (`docs/adr/0004-component-identities-stack.md`, amends ADR-0003's provisioning-location
clause). Component M2M publisher identities are provisioned by a dedicated **`Galaxy-dev-ComponentIdentities`**
registry stack, deployed **after Identity and before EventHub**, breaking the cycle:

- `ComponentIdentities` holds the publisher-identity registry and (reusing the delivered `infra/lambda/m2m-provisioner`
  asset, get-or-create by client name) provisions each component's confidential Cognito M2M client + its Secrets
  Manager secret. It **adopted** the already-deployed product-catalog client — no duplicate, no secret regeneration.
- `EventHub` gains a `componentM2mClientIds` input; `GALAXY_AUTH_AUDIENCE` now folds in the component client ids
  (verified live: `…,2mkkg96kbb5eg0o7rdls3mfvk2`).
- `ProductCatalog` **consumes** its client id from ComponentIdentities (`GALAXY_M2M_CLIENT_ID`) and **removed** its
  local M2M provisioner/provider/custom resource; it keeps its `productCatalogPublishBinding` Cedar policy and the
  scoped `GetSecretValue` grant. The dependency graph is acyclic:
  `ComponentIdentities → Identity`; `EventHub → {Identity, ComponentIdentities}`; `ProductCatalog → {Identity,
  ComponentIdentities, EventHub}`.

The security model is unchanged (dedicated client per component, Cedar `sourceComponent` binding, secret only in
Secrets Manager); no audience relaxation was taken. With the audience fixed, the catalog's publish call passes
validation and reaches the Cedar decision — the TM-02 proof (§4 check 6) and the event leg (§4 check 7) now pass.

Board: **m-0076** (red-flag) — answered/resolved by ADR-0004 (m-0078).

## 5b. Event-leg latency — demo-script hardening (deploy-fix finding)

Once the audience was fixed, the event leg still did not deliver on the first deploy-fix attempts. Diagnosis
(CloudWatch + SQS + EventBridge inspection) established two facts, **neither a product/infra defect**:

1. **EventBridge rule-activation latency.** A freshly-registered listener's EventBridge rule only matches events
   published *after* it activates, and activation is variable and slow in this (free-plan) environment — observed
   **3–12 min**. The demo published the event ~4 s after registering the listener, so the event was published
   *before* activation and never retroactively delivered to the new listener's queue (it still matched the *older*
   listeners' rules and landed in their queues — which is why earlier runs "seemed" to lose it). Delivery itself is
   instant once the rule is active (observed t+0 s).
2. **CloudEvents unwrapping.** EventBridge wraps the published envelope in a CloudEvents envelope; the original
   envelope (`subject`, `correlationid`, `data`, `orderid`) lands under **`detail`**. The demo's poll matched on
   `envelope.subject` / `envelope.data.subject` (both absent at the top level), so it never recognised a delivered
   event.

**Fixes (all in `scripts/demo-product-catalog.py`, devops scope):**
- The event leg now publishes a dedicated **rule-activation probe** (distinct type + subject) repeatedly until one
  lands — proving the rule is active — *before* publishing the event under test (timeout 900 s; the probe loop exits
  as soon as activation is observed).
- The poll **unwraps `detail`** to read the original envelope, and **dedupes on the event id** (EventBridge delivery
  is at-least-once; the assertion is that the catalog published ONE event per transition).

After the fix the event leg passes deterministically (final run: "EventBridge rule active after 1 probe" + "exactly
one event delivered … lifecycleStatus=active, orderid absent"). Stale `catalog-verify-*` listener rules/queues
accumulated by repeated demo runs were removed from the bus to keep activation fast and avoid cross-delivery.

## 6. Idle-cost assessment

No hourly-charged service is introduced. New/used resources are all usage-based: Lambda (product-catalog
API + migrations/seed/M2M-provisioner custom-resource functions), API Gateway HTTP API, DSQL ACU-seconds
(shared cluster), DynamoDB on-demand (shared idempotency table), Cognito (one added confidential client —
free), Verified Permissions (two added policies), Secrets Manager (**one added secret ≈ $0.40/month**,
ADR-0003 — the same accepted category as the delivered identity secrets). `cdk destroy` removes everything
except the dedicated M2M client + its secret (the provisioner delete is a no-op by design — TM-06/T-21;
the teardown runbook removes them explicitly).

## 7. Rollback notes

- The change is **additive**: no existing table, policy, group or stack behavior was modified. `Galaxy-dev-EventHub`
  only gained the sweeper-registry entry (and the pending m-0044/45/46 code fixes).
- Rollback = `cdk destroy Galaxy-dev-ProductCatalog` (removes the catalog API, functions, custom resources,
  Cedar policies, group) **and** revert the `GALAXY_OUTBOX_TABLES` registry entry in `Galaxy-dev-EventHub`
  (redeploy EventHub without `product_catalog_outbox`). No data migration exists to reverse; the catalog
  tables are new and nothing else reads them yet.
- **Retained after destroy:** the dedicated M2M client (`galaxy-dev-product-catalog-m2m`) and its Secrets
  Manager secret (`galaxy/dev/product-catalog/m2m-client-secret`) — the provisioner delete is a no-op by
  design; remove them explicitly per the teardown runbook (task 8.3).

## 8. Cleanup command

```
cd infra && npx cdk destroy Galaxy-dev-ProductCatalog Galaxy-dev-ComponentIdentities --profile aws-toolkit
# then revert the EventHub sweeper-registry entry + the componentM2mClientIds audience input and redeploy
# Galaxy-dev-EventHub, and explicitly remove the dedicated M2M client + its secret (teardown runbook —
# the provisioner delete is a no-op by design, TM-06/T-21).
```

## 9. Artifacts

- `infra/lib/component-identities-stack.ts` (new — ADR-0004 registry stack), `infra/lib/product-catalog-stack.ts`,
  `infra/lib/event-hub-stack.ts`, `infra/bin/galaxy.ts` (built in group 6 + deploy-fix; deployed here).
- `infra/lambda/product-catalog-migrations/`, `infra/lambda/product-catalog-seed/` (custom-resource assets).
- `scripts/demo-product-catalog.py` (deploy-verification script; hardened this stage — rule-activation probe +
  CloudEvents `detail` unwrapping + event-id dedupe, §5b).
- `scripts/merge-cdk-outputs.mjs` (refreshes `infra/cdk-outputs.dev.json` from CloudFormation).
- `infra/cdk-outputs.dev.json` (refreshed — 6 stacks incl. ComponentIdentities).
- `docs/adr/0004-component-identities-stack.md` (the resolution).
- Board: m-0076 (red-flag, resolved by ADR-0004 / m-0078), m-0075 (answer on m-0067).