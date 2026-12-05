# Deploy report — add-product-catalog (stage: deploy, tasks 9.1 + 9.2)

**Agent:** devops-engineer · **Date:** 2026-12-05 · **Region:** us-east-2 · **Profile:** aws-toolkit
**Verdict:** `CHANGES_REQUESTED` — the stacks deployed and the catalog API is fully functional, but the
**event-publication path is blocked** by an architectural gap (hub audience vs. ADR-0003 dedicated M2M
client). Task 9.1 is complete; task 9.2 is **partially** complete (security checks pass; the event leg and
the TM-02 real-Cedar proof cannot be demonstrated). See §5.

---

## 1. Preflight (task 9.1)

| Check | Result |
|---|---|
| `aws sts get-caller-identity` | ✅ account `203407759531`, `AccountFullAccessRole` (credentials valid) |
| `aws freetier get-account-plan-state` | ✅ `FREE` / `ACTIVE`, ~$159.94 credits remaining |
| `CDKToolkit` bootstrap (us-east-2) | ✅ `CREATE_COMPLETE` |
| `npm run infra:check` | ✅ clean (lint + typecheck + all 14 workspace tests + `cdk synth` nag-clean) — the m-0067 event-hub lint blocker was fixed before this run |

## 2. Stacks deployed (dependency order)

| Stack | Action | Status | Time |
|---|---|---|---|
| `Galaxy-dev-EventHub` | redeploy (Migration Plan step 0: additive sweeper-registry entry + the pending m-0044/m-0045/m-0046 fixes) | ✅ `UPDATE_COMPLETE` | 27.4s |
| `Galaxy-dev-ProductCatalog` | create (new) | ✅ `CREATE_COMPLETE` | 161.6s |

Both deployed with `--require-approval never --no-rollback --context env=dev` (human pre-approved;
`--no-rollback` per the factory's diagnostic requirement). No stack was destroyed.

**Custom resources (ProductCatalog):** `Custom::GalaxyProductCatalogMigrations` ✅, `Custom::GalaxyProductCatalogSeed`
✅ (depends on Migrations), `Custom::GalaxyProductCatalogM2MClient` ✅ — all `CREATE_COMPLETE`, no failures.

**Sweeper registry (verified live):** `Galaxy-dev-EventHub-EventHubSweeperFunction` env
`GALAXY_OUTBOX_TABLES = "demo_outbox,product_catalog_outbox"` ✅ (the additive entry shipped).

## 3. Outputs / endpoints

| Output | Value |
|---|---|
| `Galaxy-dev-ProductCatalog.ApiEndpoint` | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` |
| `Galaxy-dev-ProductCatalog.M2MClientId` | `2mkkg96kbb5eg0o7rdls3mfvk2` |
| `Galaxy-dev-EventHub.EventHubApiUrl` | `https://aewequ8r24.execute-api.us-east-2.amazonaws.com` (unchanged) |

`infra/cdk-outputs.dev.json` updated with the `Galaxy-dev-ProductCatalog` entry (merged; the file is
gitignored and CDK's `--outputs-file` overwrites, so it was merged manually).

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
| 6 | **Real-Cedar proof (TM-02)** — dedicated client publishes as `product-catalog` → accepted; same client as another source → 403 | 202 / 403 | ❌ **BLOCKED** — hub returns `401 InvalidAudience` (see §5) |
| 7 | **Event leg** — activate a `test` version → exactly one event on the bus, delivered to a registered listener | one envelope | ❌ **BLOCKED** — the catalog cannot publish to the hub (§5) |

Checks 1–5 pass. Checks 6–7 are blocked by the same root cause (§5).

## 5. BLOCKER — the catalog cannot publish to the hub (hub audience vs. ADR-0003)

**Symptom.** The hub publish endpoint (`POST /tmf-api/event/v4/publish`) rejects the product-catalog's
dedicated M2M token with **`401 InvalidAudience`** — before the Cedar `publishEvent` binding is evaluated.
Consequence: the catalog's post-commit `HubPublisher.publish` fails, so **no event reaches the bus**; the
9.2 event leg and the TM-02 real-Cedar proof cannot be demonstrated. (The catalog API itself is unaffected:
per ADR-0001 the publish failure is absorbed post-commit — the PATCH still returns 200 — and the outbox row
is left unpublished for the sweeper.)

**Root cause.** The hub API's `GALAXY_AUTH_AUDIENCE` (set in `infra/lib/event-hub-stack.ts`) is
`webClientClientId,identityM2mClientId` = `1tcqhgke86atd82sm7vtdavg33,40gr9t0cb1pm9qd8isaa6s89t2`. The
dedicated product-catalog M2M client (`2mkkg96kbb5eg0o7rdls3mfvk2`, ADR-0003) is **not** in that list, so
`tmf_handler` audience validation fails closed. The catalog API function is correctly configured
(`GALAXY_M2M_CLIENT_ID`, `GALAXY_HUB_PUBLISH_URL`, `GALAXY_AUTH_TOKEN_ENDPOINT` all verified) — the gap is
entirely on the hub side.

**Why it was not fixed in-scope.** The hub audience lives in the **EventHub** stack, but adding the catalog
M2M client id there requires `EventHub → ProductCatalog`, while `ProductCatalog` already `→ EventHub` for
`hubPublishUrl` (`infra/bin/galaxy.ts:102`, `eventHub.apiEndpoint`). That is a **circular stack dependency**
CDK/CloudFormation cannot resolve — so this is not a mechanical infra edit. It needs a design/architecture
decision.

**Candidate resolutions (all require a design decision — owner: technical-designer, with
solution-architect for any ADR-0003 amendment):**
- **(a)** Provision each component's M2M client in a stack EventHub can reference without a cycle (e.g.
  Identity, or a shared M2M stack) — amends ADR-0003's "the component's own stack provisions it" wording.
- **(b)** Split ProductCatalog into an M2M-client stack deployed *before* EventHub + the API stack *after*.
- **(c)** Relax the hub audience validation to accept any valid pool token, with the Cedar
  `sourceComponent` binding as the real control (a security-posture change).
- **(d)** Have ProductCatalog not reference EventHub for `hubPublishUrl` (e.g. a shared config value).

**Note on the sweeper.** The event-hub sweeper republishes unpublished rows via `publish_envelope`
(direct `PutEvents` under the sweeper's IAM role, bypassing the hub HTTP endpoint), so it could eventually
push the `product_catalog_outbox` row to the bus. That does **not** rescue the event leg as designed: it
runs only after the 60s sweep delay, and it would also deliver the *pre-listener* draft→test event (the
listener is registered between the two transitions), breaking the "exactly one event" assertion. The
immediate publish path is the one that is blocked.

Board: **m-0076** (red-flag, full detail + refs).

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
cd infra && npx cdk destroy Galaxy-dev-ProductCatalog --profile aws-toolkit
# then revert the EventHub sweeper-registry entry and redeploy Galaxy-dev-EventHub,
# and explicitly remove the dedicated M2M client + its secret (teardown runbook).
```

## 9. Artifacts

- `infra/lib/product-catalog-stack.ts`, `infra/lib/event-hub-stack.ts`, `infra/bin/galaxy.ts` (built in group 6; deployed here).
- `infra/lambda/product-catalog-migrations/`, `infra/lambda/product-catalog-seed/` (custom-resource assets).
- `scripts/demo-product-catalog.py` (this stage's deploy-verification script).
- `infra/cdk-outputs.dev.json` (updated with the ProductCatalog outputs).
- Board: m-0076 (red-flag), m-0075 (answer on m-0067).