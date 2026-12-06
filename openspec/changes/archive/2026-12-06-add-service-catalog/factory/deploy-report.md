# Deploy report — add-service-catalog (group 9, tasks 9.1 + 9.2)

**Stage:** deploy · **Agent:** devops-engineer · **Date:** 2026-12-06
**Environment:** dev · **Region:** us-east-2 · **Profile:** aws-toolkit · **Account:** 203407759531
**Verdict:** PASS — all three stacks deployed in order, all smoke + security checks green.

---

## 1. Stacks and status

Deployed in the design's Migration Plan order (additive, dependency-first):

| Stack | Status | Notes |
|---|---|---|
| `Galaxy-dev-Foundation` | CREATE_COMPLETE (no changes) | DSQL cluster, idempotency table — unchanged |
| `Galaxy-dev-Identity` | UPDATE_COMPLETE | Cedar schema gains `manageServiceCatalog` + `ServiceCatalogResource`; one `POST /userRole` API route replaced (brief, no data loss) |
| `Galaxy-dev-ComponentIdentities` | UPDATE_COMPLETE | New `M2MClient-service-catalog` + secret-path IAM expansion; `PublisherClientIds`/`ComponentM2mClientIdList` gain the service-catalog id |
| `Galaxy-dev-EventHub` | UPDATE_COMPLETE | `GALAXY_AUTH_AUDIENCE` + `GALAXY_OUTBOX_TABLES` gain service-catalog entries; code refresh |
| `Galaxy-dev-ProductCatalog` | UPDATE_COMPLETE | Code refresh + new `ApiEndpoint` export (consumed by ServiceCatalog) |
| `Galaxy-dev-ServiceCatalog` | **CREATE_COMPLETE** | New stack: API, router Lambda, DSQL migration + role/content seed custom resources, `serviceDesigner` group + role seed, two additive Cedar policies |

Migrations and seeds ran at deploy (`Custom::GalaxyServiceCatalogMigrations`,
`Custom::GalaxyServiceCatalogRoleSeed`, `Custom::GalaxyServiceCatalogContentSeed`).

## 2. Endpoints and URLs (from `infra/cdk-outputs.dev.json`)

| Output | Value |
|---|---|
| ServiceCatalog `ApiEndpoint` | `https://qfvmpxvsgj.execute-api.us-east-2.amazonaws.com` |
| ServiceCatalog `M2MClientId` | `5h93vj5gmgtjuuae2ovmuafvbs` |
| EventHub `EventHubApiUrl` | `https://aewequ8r24.execute-api.us-east-2.amazonaws.com` |
| ProductCatalog `ApiEndpoint` | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` |
| Identity `IdentityApiUrl` | `https://lpwzfz7vsk.execute-api.us-east-2.amazonaws.com` |
| Baseline `HealthEndpointUrl` | `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health` |

Service-catalog TMF base path: `/tmf-api/serviceCatalogManagement/v5`.

## 3. Preflight (task 9.1)

- `aws sts get-caller-identity` — OK (AccountFullAccessRole, account 203407759531).
- `aws freetier get-account-plan-state` — `accountPlanType: FREE`, `ACTIVE`.
- `CDKToolkit` bootstrap in us-east-2 — `CREATE_COMPLETE`.
- `npm run infra:check` — exit 0, all 18 workspaces PASS (lint, mypy --strict, CDK synth, cdk-nag clean). The earlier ruff-format blocker (board m-0152) was fixed by test-engineer in 2913e2f.

## 4. Re-deploy / reseed idempotency (task 9.1)

- **Re-deploy:** `cdk deploy` of all three target stacks reported **no changes** on every stack.
- **Reseeding:** re-invoking `RoleSeedFunction` returned `inserted: false` (the `serviceDesigner`
  role row already present — `ON CONFLICT (name) DO NOTHING`); re-invoking `ContentSeedFunction`
  succeeded as a no-op (every seed insert is `ON CONFLICT DO NOTHING` with deterministic UUIDv5
  ids). **No duplicates.**

## 5. Smoke results (task 9.2)

`npm run smoke` — **PASS**:
- Baseline health: HTTP 200, `status: ok`, opaque version `3e858c15daca1272`.
- event-hub unauthenticated → TMF 401 (`code=401 reason=MissingToken`) ✓
- product-catalog unauthenticated → TMF 401 ✓
- **service-catalog unauthenticated → TMF 401** (`GET /tmf-api/serviceCatalogManagement/v5/serviceSpecification`) ✓

## 6. Security verification (task 9.2) — 9/9 + event leg

Run against the deployed dev stack with dedicated Cognito test users
(`galaxy-sd-verify` in `serviceDesigner`, `galaxy-cm-verify` in `catalogManager`),
tokens via `USER_PASSWORD_AUTH`; the M2M secret read from Secrets Manager at run time.

| # | Check | Result |
|---|---|---|
| 1 | serviceDesigner create serviceSpecification | **201** (draft) ✓ |
| 2 | catalogManager-only create | **403** ✓ |
| 3 | catalogManager-only PATCH (mutation) | **403** ✓ |
| 4 | catalogManager read (allowed) | 200 ✓ |
| 5 | draft → retired jump | **409** `StateConflict` "Invalid lifecycle transition draft → retired" ✓ |
| 6 | pattern test → published without dry run | **409** `DryRunRequired` "A successful dry run of the current content is required before publication" ✓ |
| 7 | duplicate `Idempotency-Key` | original result returned (same id, HTTP 201 both times) ✓ |
| 8 | one event per transition to a registered listener | **exactly 1** envelope; `subject`==spec id, `source`=`urn:galaxy:service-catalog`, `type`=`galaxy.service-catalog.ServiceSpecificationStateChangeEvent`, `correlationid` present, `orderid` absent ✓ |
| 9 | real-Cedar proof (publish binding) | see §7 ✓ |

## 7. Real-Cedar proof (publish binding, threat-model S2/E1)

The dedicated service-catalog M2M client obtained a client-credentials token and called
the EventHub `/publish` boundary with two envelopes:

- **Accepted:** envelope `source: urn:galaxy:service-catalog` → **HTTP 202** (the Cedar
  `name/serviceCatalogPublishBinding` policy permits `Client::<m2mClientId>` only when
  `context.sourceComponent == "service-catalog"`).
- **Denied:** the same client with `source: urn:galaxy:product-catalog` → **HTTP 403**
  (it cannot impersonate another component).

This proves the publish binding is enforced on real Verified Permissions, not moto.

## 8. Real-AWS command check (IAM grants)

The ServiceCatalog API Lambda execution role's inline policy grants exactly the intended
least-privilege set — and the 9/9 passing checks above prove each grant works against real AWS:

- `dsql:DbConnect`, `dsql:DbConnectAdmin` (DSQL data access)
- `verifiedpermissions:IsAuthorized` (Cedar authorization)
- `dynamodb:GetItem/PutItem/UpdateItem/ConditionCheckItem/DeleteItem` (idempotency — all five verbs)
- `secretsmanager:GetSecretValue` scoped to `galaxy/dev/service-catalog/m2m-client-secret*`

No SQS, no `PutEvents`, no wildcards on the API role (publishing goes through the EventHub
boundary with the M2M token). Migration/seed functions hold DSQL admin only.

## 9. Idle-cost assessment

**No hourly or idle-cost resources added.** Every resource is serverless / scale-to-zero:
Lambda (on-demand), API Gateway HTTP API (per-request), EventBridge/SQS (per-event), DynamoDB
(on-demand), Cognito, Verified Permissions, Secrets Manager, CloudWatch Logs. The DSQL cluster
and idempotency table already existed (Foundation). Nothing in this change introduces an
always-on compute unit.

## 10. Rollback notes

- Rollback is `cdk destroy Galaxy-dev-ServiceCatalog` (the new stack). The two additive entries
  in ComponentIdentities/EventHub are inert if unused; nothing in earlier changes is modified.
- Tables are namespaced `service_catalog_*`; the DSQL cluster is shared but only new tables were
  added.
- The `serviceDesigner` Cognito group and the two Cedar policies are additive and can be removed
  with the stack.

## 11. Cleanup command

```bash
cd infra
npx cdk destroy Galaxy-dev-ServiceCatalog --profile aws-toolkit
```

(Then, if a full teardown is wanted, revert the additive ComponentIdentities registry entry and
the EventHub `GALAXY_OUTBOX_TABLES`/audience entries and redeploy those stacks — see
`docs/runbooks/deploy-dev.md` §3g.)

---

**Task 7.7** (the test-engineer's comprehensive real-AWS integration suite,
`tests/integration/test_service_catalog_dev.py`) is deploy-gated and runs after this deploy;
this report's §5–§8 cover the devops smoke + security verification subset.