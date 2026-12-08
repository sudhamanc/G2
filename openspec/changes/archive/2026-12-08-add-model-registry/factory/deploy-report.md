# Deploy report — add-model-registry (Galaxy-dev-ModelRegistry + additive shared stacks, dev / us-east-2)

- **Date:** 2026-12-08 (UTC)
- **Agent:** devops-engineer (deploy stage, mode `deploy`)
- **Account / region:** 203407759531 / us-east-2, profile `aws-toolkit` (credentials valid at preflight; FREE plan, ACTIVE)
- **Branch:** `change/add-model-registry` @ `9f42b7a` (cumulative state cut from `change/add-integration-hub` `40835aa`)
- **Human approval:** all `cdk deploy` commands pre-approved for this factory run.

## 1. Preflight

| Check | Result |
|---|---|
| `aws sts get-caller-identity --profile aws-toolkit` | OK — `AccountFullAccessRole` in `203407759531` |
| `aws freetier get-account-plan-state` | `accountPlanType: FREE`, `ACTIVE` |
| `CDKToolkit` bootstrap in us-east-2 | present (`CREATE_COMPLETE`) |
| `npm run infra:check` | **green** (lint + typecheck + test across 37 workspaces + `cdk synth`, nag-clean) |

**Environment note (no code change):** the first `infra:check` run failed on
`mypy --strict` in `packages/py-common` / `services/*` and on pytest collection
(`moto` → `LooseVersion` AttributeError). Root cause was a **corrupt local uv
venv** — installed wheels missing `py.typed` markers / broken distribution
metadata (`psycopg`, `aws-lambda-powertools`, `pyjwt`, `cloudevents`,
`responses`, `werkzeug`). The same failures reproduced on the base commit
`40835aa`, confirming environment drift, not a regression from this change.
Fixed with `uv sync --reinstall-package <pkg>` for the six packages; no source
or lockfile changes. After the repair `infra:check` is fully green.

## 2. Diff review (pre-deploy)

`npx cdk diff` over the four target stacks showed **additive changes only** —
no resource replacements, no deletions:

- `Galaxy-dev-ComponentIdentities`: `[+]` M2M client `model-registry`
  (+ its client-id export), `[~]` `PublisherClientIds` / `ComponentM2mClientIdList`
  outputs gain the `model-registry` entry (ADR-0004 registry).
- `Galaxy-dev-Identity`: `[+]` Cedar policy `modelRegistryRead`, `[~]`
  `PolicyStore` (schema gains the five model-registry actions), `[~]` the
  provisioner/migration/seed/identity functions (env only).
- `Galaxy-dev-EventHub`: `[~]` sweeper/api/demo functions (env only —
  `GALAXY_OUTBOX_TABLES` gains `model_registry_outbox`), `[+]` a
  `BootstrapVersion` SSM parameter (CDK bookkeeping).
- `Galaxy-dev-ModelRegistry`: new stack — all `[+]`.

Zero `us-east-1` references in the ModelRegistry template (verified by grep on
the synth output). No VPC/NAT, no hourly-charged service (see §6).

## 3. Deploy (task 9.1)

Deployed in the prescribed order; all stacks ended **UPDATE_COMPLETE /
CREATE_COMPLETE**:

| Stack | Result | Time |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | UPDATE_COMPLETE | — |
| `Galaxy-dev-Identity` | UPDATE_COMPLETE | — |
| `Galaxy-dev-EventHub` | UPDATE_COMPLETE | 27.6 s (changeset) |
| `Galaxy-dev-ModelRegistry` | **CREATE_COMPLETE** | 182.7 s |

The `Custom::GalaxyModelRegistryMigrations` custom resource ran during the
ModelRegistry create and completed (`CREATE_COMPLETE`); the migration function
ran once (99.4 s, no errors). **Re-deploy check:** a second `cdk diff` over all
four stacks reports **no differences** (task 9.1 verify met).

`infra/cdk-outputs.dev.json` refreshed via `scripts/merge-cdk-outputs.mjs`
(all 19 `Galaxy-dev-*` stacks; `Galaxy-dev-ModelRegistry.ApiEndpoint` present).

### Endpoints (from `infra/cdk-outputs.dev.json`)

| Output | Value |
|---|---|
| `Galaxy-dev-ModelRegistry.ApiEndpoint` | `https://2wo0c3uxif.execute-api.us-east-2.amazonaws.com` |
| TMF base path | `/tmf-api/modelRegistryManagement/v1` |
| `Galaxy-dev-EventHub.EventHubApiUrl` (unchanged) | `https://aewequ8r24.execute-api.us-east-2.amazonaws.com` |
| `Galaxy-dev-Baseline.HealthEndpointUrl` | `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health` |

## 4. Smoke (task 9.2)

`npm run smoke` — **green**:

- health `200`, `status: "ok"`, opaque version `a77be6daffb69d0b`;
- event-hub unauthenticated → TMF `401` (`code=401 reason=MissingToken`) ✓;
- product-catalog unauthenticated → TMF `401` ✓;
- service-catalog unauthenticated → TMF `401` ✓.

Model-registry deploy-stage probes (unauthenticated, no token):

| Probe | Result |
|---|---|
| `GET /tmf-api/modelRegistryManagement/v1/modelProfile` | `401` TMF `{code,reason:MissingToken}` ✓ |
| `GET …/modelProfileResolution/reasoning` | `401` TMF ✓ |
| `GET …/agentModelBinding` | `401` TMF ✓ |
| `POST …/modelProfile` | `401` TMF ✓ |

**Real-AWS command checks (m-0015 lesson — several, all against live AWS):**

1. **DSQL ledger + tables** (IAM-auth token via `aws dsql
   generate-db-connect-admin-auth-token`, psycopg query): `schema_migrations`
   carries all eight model-registry entries — `0001_model_registry_outbox`,
   `0001_model_registry_profile`, `0002_model_registry_binding`,
   `0002_idx_model_registry_outbox_published_at`, `0003_model_registry_audit`,
   `0004_idx_model_registry_profile_state`,
   `0005_idx_model_registry_profile_provider`,
   `0006_idx_model_registry_binding_profile_name`,
   `0007_idx_model_registry_audit_created_at`,
   `0008_idx_model_registry_audit_target` — and the four tables
   (`model_registry_profile`, `model_registry_binding`, `model_registry_audit`,
   `model_registry_outbox`) exist in `public`.
2. **Cedar schema** (`aws verifiedpermissions get-schema`): the store
   `BjbiNEaHgmrgYgNCMyegvf` now defines `readModelRegistry`,
   `manageModelProfile`, `manageAgentModelBinding`, `testModelProfile`,
   `readModelRegistryAudit`.
3. **Cognito M2M client** (`aws cognito-idp list-user-pool-clients`):
   `galaxy-dev-model-registry-m2m` (`7gapn85jfjmg0bedfteakunatk`) exists; its
   secret is in `galaxy/dev/model-registry/m2m-client-secret`
   (`aws secretsmanager get-secret-value` succeeds).
4. **EventHub sweeper registry** (`aws lambda get-function-configuration`):
   `GALAXY_OUTBOX_TABLES` ends with `model_registry_outbox` ✓.
5. **Authenticated read path** (seeded `galaxy-admin` user via
   `USER_PASSWORD_AUTH`, password read from Secrets Manager at run time):
   - `GET /modelProfile` → `200` `[]` (JWT auth + `readModelRegistry` permit +
     DSQL read all wired);
   - `GET /modelProfileResolution/no-such-profile` → `404` TMF
     `{code:404, reason:ProfileNotFound}` (distinguishable resolution failure);
   - `GET /registryAuditEntry` → `200` `[]` (admin audit read).
   - The model-registry **publisher** M2M token is rejected on the API with
     `401 InvalidAudience` — expected: the API audience is the PKCE web client
     only; the M2M client is the hub-publish identity (design › Migration Plan
     step 2 / ADR-0004), not an API caller.

**Deferred to task 7.3 (separate test-engineer dispatch, per factory handoff):**
the admin create → resolve → bind → rebind → test → deactivate round-trip, the
hub-listener event legs (`ModelProfileStateChangeEvent` /
`AgentModelBindingChangeEvent`), the non-admin `403` probes and the
connectivity-test legs. Task 7.3 was **not** run and **not** ticked here.

## 5. Resources created (Galaxy-dev-ModelRegistry)

- 2 Lambdas (Python 3.13 arm64): `ModelRegistryApiFunction`, `MigrationFunction`
  (+ the CDK framework-onEvent migration provider) — scale-to-zero;
- API Gateway HTTP API `galaxy-dev-model-registry` (route `ANY /{proxy+}`,
  handler-side RS256/JWKS auth, stage throttle 100/50, access logs);
- 4 log groups (API function, migration function, API access logs, migration
  provider) with dev retention;
- IAM execution roles + least-privilege policies (DSQL admin connect, scoped
  `secretsmanager:GetSecretValue` on `galaxy-model-*` + the M2M secret path,
  VP `IsAuthorized`, logs/X-Ray);
- Verified Permissions: `ModelRegistryPublishBinding` policy (+ the additive
  `modelRegistryRead` permit and schema actions in Identity);
- DSQL: 4 tables + 6 async indexes in the **existing** cluster
  `25ui3v6nlfd2mtvpbwljdyjvfa` (no new cluster);
- Cognito: 1 M2M client (in ComponentIdentities) + 1 Secrets Manager secret.

## 6. Idle-cost assessment

**No hourly-charged service is added.** Everything is serverless /
pay-per-use: 2 scale-to-zero Lambdas, API Gateway HTTP API (per-request),
Verified Permissions policies (free), Cognito M2M client (free), CloudWatch
logs (per-GB, 14-day retention). The DSQL tables live in the existing cluster
(DSQL bills per operation; idle tables cost nothing). **One** Secrets Manager
secret (`galaxy/dev/model-registry/m2m-client-secret`, ≈ $0.40/month — the
accepted pattern from prior deploys). 0 `us-east-1` resources, no VPC/NAT, no
always-on compute.

## 7. Rollback notes

- CloudFormation rolled back nothing; all four stacks succeeded on the first
  attempt.
- To revert: `npx cdk destroy Galaxy-dev-ModelRegistry --profile aws-toolkit`
  removes the new stack; the three shared-stack changes are additive env/policy
  entries and can be left in place (harmless) or reverted by redeploying the
  previous branch's templates. The DSQL tables/migrations are additive and
  idempotent via the `schema_migrations` ledger — dropping the stack does not
  drop the tables (they are owned by the migration custom resource's DDL, not
  by CFN resources in this stack; see cleanup below).
- The migration custom resource is idempotent (ledger-guarded), so a re-deploy
  after any rollback is safe.

## 8. Cleanup command

```bash
npx cdk destroy Galaxy-dev-ModelRegistry --profile aws-toolkit   # from infra/
```

Retained after destroy (dev-only, listed for the human's cleanup decision):
the four `model_registry_*` DSQL tables (drop manually if desired — they hold
no data yet), the `galaxy/dev/model-registry/m2m-client-secret` Secrets Manager
secret (CDK-owned by ComponentIdentities — destroyed with that stack, not this
one), and the log groups (CDK-owned, destroyed with the stack).
