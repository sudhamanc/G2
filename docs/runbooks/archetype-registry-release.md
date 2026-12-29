# Runbook: archetype registry dev release (human-gated)

Final infrastructure verification gate and human-gated release procedure for
`add-archetype-registry`. It documents the exact deploy sequence for the
changed stacks in **`dev`** (`us-east-2`, profile `aws-toolkit`), the operator
smoke gate, the authorization matrix, rollback notes and the human cleanup
decision. Operational procedures for the registry itself are in
[`archetype-registry-operations.md`](archetype-registry-operations.md).

> **Deployment gate — read first.** Automated deployment is disabled
> (`stages.deploy = false` in `.factory/config.json`; AGENTS.md §4.4). No agent
> runs `cdk deploy`, `cdk destroy`, or any mutating AWS command for this
> change. Every command in §4–§6 is run by a **human operator**, and the
> approval prompt is the human gate — never route around it with scripts.
> Rejecting an approval prompt preserves the existing resources; no stack,
> bucket, table or parameter is deleted on rejection.
>
> **No deployment was run during build.** The build-stage verification below
> is offline only: typecheck, lint, build, unit tests and `cdk synth`
> (including `cdk-nag`). The dev deploy and the operator smoke run (§4–§5) are
> pending the human's approval.

## 1. What this release changes

| Stack | Change in this release | New AWS resources |
|---|---|---|
| `Galaxy-dev-Identity` | Additive Cedar **reference-schema** entry only: action `manageArchetypeRegistry` (`principalTypes: ['User']`, `resourceTypes: ['ArchetypeRegistryResource']`) and the `ArchetypeRegistryResource` entity type. No permit is added here (the policy count stays 10; the only permit lives in `Galaxy-dev-ServiceCatalog`). | None |
| `Galaxy-dev-ProductCatalog` | `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER=/galaxy/dev/service-catalog/api-endpoint` on the API router Lambda only; one read-only `ssm:GetParameter` grant on the exact parameter ARN; migrations `0030`–`0033` (nullable `archetype_code`/`modifiers` columns, idempotent seed backfill, async index); seed declarations. | None (8 Lambdas, 1 HTTP API, 0 SQS, 0 secret, 0 DynamoDB table, 0 SSM parameter — unchanged) |
| `Galaxy-dev-ServiceCatalog` | Migrations `0055`–`0066` (three registry tables, async indexes, audit entity-type CHECK vocabulary `archetype`/`modifier`, `service_catalog_registry_guard`); seeded six archetypes, eight modifiers and seven published patterns with dry-run rows; Cedar policy `name/serviceCatalogManageArchetypeRegistry`; SSM standard `String` parameter `/galaxy/dev/service-catalog/api-endpoint`. No IAM grant is added on this stack (zero `ssm:` statements on its roles). | 1 `AWS::VerifiedPermissions::Policy` (5 → 6), 1 `AWS::SSM::Parameter`; 8 Lambdas, 1 HTTP API, 0 SQS, 0 secret, 0 DynamoDB table — unchanged |

- Deploy order is **unchanged**: `ProductCatalog → ServiceCatalog` (Identity
  precedes both in the delivered platform order). No new stack, Lambda, HTTP
  API, queue/DLQ, secret, DynamoDB table, VPC/NAT or hourly-charged resource is
  added; no audience change.
- EventHub and ComponentIdentities are **not** redeployed: `service_catalog_outbox`
  is already registered with the hub sweeper and no new M2M client is added.
- The three contracts (`contracts/openapi/{product-catalog,service-catalog}.yaml`,
  `contracts/asyncapi/service-catalog.yaml`) are applied at LLD; this release
  ships the matching code, migrations and infra.

## 2. Local verification gate (task 10.1 — passed offline)

Run from the repo root in the `change/add-archetype-registry` checkout:

```bash
npm run typecheck -w @galaxy/infra
npm run lint -w @galaxy/infra
npm run build -w @galaxy/infra
npm run test -w @galaxy/infra
AWS_PROFILE=aws-toolkit npm run synth -w @galaxy/infra
```

Recorded result of this gate (2026-12-27, offline; no AWS mutation):

| Command | Result |
|---|---|
| `npm run typecheck -w @galaxy/infra` | exit 0 |
| `npm run lint -w @galaxy/infra` | exit 0 |
| `npm run build -w @galaxy/infra` | exit 0 |
| `npm run test -w @galaxy/infra` | exit 0 — 32 suites / 653 tests passed |
| `AWS_PROFILE=aws-toolkit npm run synth -w @galaxy/infra` | exit 0 — 28 stacks synthesized; `cdk-nag` `AwsSolutionsChecks` clean with zero findings and **zero new acknowledgments**; region-confinement and required-tags aspects pass |
| Migration lambda suites | `uv run pytest` in `infra/lambda/{service,product}-catalog-migrations` — 16 passed each; the bundled SQL mirrors `services/*/migrations/` byte-identically (16 files `0055`–`0066` + 4 files `0030`–`0033`) |

### Synth assertions (verify clause of task 10.1)

| Assertion | Synthesized evidence |
|---|---|
| Exactly one new exact-ARN `ssm:GetParameter` | `Galaxy-dev-ProductCatalog` `ProductCatalogApiFunctionExecutionRoleDefaultPolicy`: one statement, `Action: ["ssm:GetParameter"]`, `Resource: "arn:aws:ssm:us-east-2:<account>:parameter/galaxy/dev/service-catalog/api-endpoint"` (no wildcard, no `ssm:*`); the API router Lambda's `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER` is `/galaxy/dev/service-catalog/api-endpoint`; no other ProductCatalog role holds an SSM grant |
| No `ssm:PutParameter` in any runtime/stack role policy | Zero `ssm:PutParameter` in `Galaxy-dev-ProductCatalog`, `Galaxy-dev-ServiceCatalog` and `Galaxy-dev-Identity`; `Galaxy-dev-ServiceCatalog` holds no `ssm:` grant at all. **App-wide note:** the only `ssm:PutParameter` in the app is the pre-existing `Galaxy-dev-ProjectManagement` `DocumentPolicySeedFunction` role on `/galaxy/dev/project-management/document-policy`, unchanged and outside this change |
| One SSM `String` parameter in `Galaxy-dev-ServiceCatalog` | `ApiEndpointParameter` (`AWS::SSM::Parameter`): `Name` `/galaxy/dev/service-catalog/api-endpoint`, `Type` `String` (not `SecureString`), `Value` = the stack's API Gateway `ApiEndpoint` joined with `/tmf-api/serviceCatalogManagement/v5`; tags `project=galaxy`, `env=dev`, `component=service-catalog`. It is the only `AWS::SSM::Parameter` in the app |
| New Cedar policy exact text | `Galaxy-dev-ServiceCatalog` `ServiceCatalogManageArchetypeRegistry` (name `name/serviceCatalogManageArchetypeRegistry`): `permit(principal, action == GalaxyIdentity::Action::"manageArchetypeRegistry", resource) when { principal is User && (principal.roles.contains("admin") || principal.roles.contains("serviceDesigner")) };` — no `forbid` on the action, no `Client::`; policy count 5 → 6 |
| Identity reference schema, no permit leaked | `Galaxy-dev-Identity` policy store schema carries `manageArchetypeRegistry` with `principalTypes: ["User"]`, `resourceTypes: ["ArchetypeRegistryResource"]` and the `ArchetypeRegistryResource` entity type; none of the 10 Identity policies mentions the action |
| No new stack / Lambda / HTTP API / SQS / secret / DynamoDB table | `bin/galaxy.ts` unchanged (28 stacks); ProductCatalog: 8 Lambdas, 1 `AWS::ApiGatewayV2::Api`, 0 `AWS::SQS::Queue`, 0 `AWS::SecretsManager::Secret`, 0 `AWS::DynamoDB::Table`, 0 `AWS::SSM::Parameter`; ServiceCatalog: 8 Lambdas, 1 API, 0 SQS, 0 secret, 0 DynamoDB table, 1 SSM parameter; no new stack/API/SQS/secret/DynamoDB resource anywhere |
| Tags `project=galaxy`, `env=dev`, `component=<component>` | `Tags.of(app)` + per-stack `component` tags; `RequiredTagsCheck` aspect passes at synth; the new SSM parameter carries all three tags |
| `cdk-nag` clean, zero new acknowledgments | Synth exit 0 with no nag findings; no `acknowledge` call was added or changed in `infra/lib/**` or `infra/bin/galaxy.ts` |

Run the same gate before any redeploy (`npm run infra:check` from the repo root
also runs root lint/typecheck/test plus synth).

## 3. Authorization matrix

Cedar policy store of `Galaxy-dev-Identity`, validation mode OFF, new action
`manageArchetypeRegistry`. Registry **mutations** (`POST`/`PATCH` on `/archetype`,
`/modifier`) require `manageArchetypeRegistry`; registry **reads** and
`archetypeResolution` are authentication-only (no Cedar call). Product-catalog
mutations keep `manageProductSpecification` (`catalogManager`), approval
(`approveCatalogPromotion`, admin via `adminFullAccess`) and rollback
(`rollbackCatalogPromotion`, `serviceDesigner` + admin) — unchanged.

| Caller (valid access token in the component's `GALAXY_AUTH_AUDIENCE`) | Registry mutation (`POST`/`PATCH` `/archetype`, `/modifier`) | Registry read (`GET /archetype`, `/modifier`, `/archetypeResolution`) |
|---|---|---|
| `serviceDesigner` (User, role `serviceDesigner`) | **201** on create (`Location`), **200** on edit/retire — Cedar `manageArchetypeRegistry` permit | 200 |
| `admin` (User, role `admin`) | **201** / **200** — named in the permit and covered by the delivered `adminFullAccess` blanket | 200 |
| `catalogManager` (User, role `catalogManager` only) | **403 `Forbidden`** — the action is `manageArchetypeRegistry`, not `manageProductSpecification` | 200 |
| Customer project manager (`galaxy-pm`, role `customerProjectManager`) | **403 `Forbidden`** | 200 (catalog definitions only; no customer dimension) |
| Any M2M `Client` principal (client-credentials token) | **403 `Forbidden`** — `principal is User` fails closed; a Client has no `roles` | 200 when the client id is in the target component's `GALAXY_AUTH_AUDIENCE`; a token outside the audience is **401 `InvalidAudience`**. On `archetypeResolution`, a caller accepted by service-catalog but not by product-catalog's audience maps to **503 `UpstreamUnavailable`** naming product-catalog (accepted residual R-5) |
| Unauthenticated / missing / invalid / expired token | **401 `Unauthorized`** (`MissingToken`/`InvalidToken`/`ExpiredToken`/`InvalidTokenType`/`InvalidAudience`) before any work | **401 `Unauthorized`** |
| Any other authenticated `User` (e.g. `orderOperations`, `integrationEngineer`) | **403 `Forbidden`** | 200 (any valid token may read) |
| Verified Permissions outage on a mutation | **503 `PolicyServiceUnavailable`** (fail closed) | 200 (no Cedar call) |

Structural refusals:

- **No DELETE route:** `DELETE` and `PUT` on `/archetype[/{id}]` and
  `/modifier[/{id}]`, and any non-`GET` method on `/archetypeResolution`, match
  no route and answer the delivered TMF **404 `NotFound`**; no DELETE SQL exists
  for definition rows. Retire-never-delete; `retired → active` is **409
  `StateConflict`**; a same-status re-application is a 200 no-op (no event).
- Guard refusals (409) and validation failures (400) name the offending item and
  store nothing, write no audit record and publish no event.
- `catalogManager`-only callers are 403 on registry mutation and remain
  authorized for `productSpecification` mutations (declaration create/edit/
  transition) as before.

## 4. Deploy sequence (human-gated)

All commands run from `infra/` (where `cdk.json` lives) unless stated otherwise.
Each `npx cdk deploy` is an **approval point**; approve only after reviewing
its diff.

### 4.1 Preflight

From the repo root:

```bash
aws sts get-caller-identity --profile aws-toolkit
```

If this fails with expired credentials, the human runs
`aws login --profile aws-toolkit`; the release is blocked until then.

```bash
aws freetier get-account-plan-state --profile aws-toolkit
aws cloudformation describe-stacks --stack-name CDKToolkit \
  --profile aws-toolkit --region us-east-2
```

- Free plan must be active; the release adds no paid service.
- `CDKToolkit` must exist in `us-east-2`. If missing, bootstrap needs human
  approval: `npx cdk bootstrap aws://<account-id>/us-east-2 --profile aws-toolkit`.
- A sudden `AccessDenied` on a call that worked before may mean the project's
  spend limit paused it (AWS Settings > Billing): stop and ask the human.
- Confirm the prerequisite stacks are live (`Galaxy-dev-Foundation`,
  `Galaxy-dev-Identity`, `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-ProductCatalog`, `Galaxy-dev-ServiceCatalog`).
- Run the local gate (§2) and `npm run infra:check` from the repo root; it must
  pass with zero findings.

### 4.2 Review the diff

```bash
cd infra
npx cdk diff --profile aws-toolkit
```

Expected diff (no replacements, no deletions, no hourly/idle-cost resource):

- `Galaxy-dev-Identity`: policy-store **schema** update only (`manageArchetypeRegistry`
  action + `ArchetypeRegistryResource` entity type); policy count unchanged (10).
- `Galaxy-dev-ProductCatalog`: `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER` added
  to the API router Lambda; **one** `ssm:GetParameter` statement on the exact
  parameter ARN; no new resource.
- `Galaxy-dev-ServiceCatalog`: **+1** `AWS::VerifiedPermissions::Policy`
  (`name/serviceCatalogManageArchetypeRegistry`), **+1** `AWS::SSM::Parameter`
  (`/galaxy/dev/service-catalog/api-endpoint`); migration/seed asset hashes
  update; no IAM delta.

Stop if the diff shows any resource replacement/deletion, any `ssm:PutParameter`
grant, or a resource with an hourly or idle charge.

### 4.3 Deploy — unchanged order, ending in `dev`

```bash
cd infra

# 1. Identity — additive Cedar reference schema only (no new policy).
#    Skip if the schema entry is already live; a re-deploy is a no-op.
npx cdk deploy Galaxy-dev-Identity --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json

# 2. ProductCatalog — migrations 0030–0033 + seed declarations + API env/grant.
npx cdk deploy Galaxy-dev-ProductCatalog --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json

# 3. ServiceCatalog — migrations 0055–0066 + registry seed + Cedar policy
#    + /galaxy/dev/service-catalog/api-endpoint SSM parameter.
npx cdk deploy Galaxy-dev-ServiceCatalog --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

What runs inside each stack (CloudFormation custom resources; re-runs are
no-ops via the `schema_migrations` ledger and idempotent seeds):

1. **`Galaxy-dev-ProductCatalog`:**
   - `Custom::GalaxyProductCatalogMigrations` applies `0030`–`0033`:
     `0030` adds nullable `product_specification.archetype_code` (no DEFAULT),
     `0031` adds nullable `modifiers` jsonb, `0032` backfills the deterministic
     seed rows idempotently, `0033` creates `idx_product_spec_archetype` with
     `CREATE INDEX ASYNC`. The columns stay nullable (VS-ADV-1 residual).
   - `Custom::GalaxyProductCatalogSeed` and
     `Custom::GalaxyProductCatalogContentSeed` run after the migration resource
     and seed declarations directly — **no registry call at deploy time** (D9;
     the SSM parameter does not exist yet, by design). Do not treat a 503 from
     product-catalog declaration mutations as a deploy failure between steps 2
     and 3 — it is the fail-closed behaviour until ServiceCatalog deploys.
   - Verify: outputs include `ApiEndpoint`; the stack carries the env and the
     exact-ARN grant. Diagnose a failed custom resource with:
     `aws cloudformation describe-stack-events --stack-name Galaxy-dev-ProductCatalog --profile aws-toolkit --region us-east-2`.

2. **`Galaxy-dev-ServiceCatalog`:**
   - `Custom::GalaxyServiceCatalogMigrations` applies `0055`–`0066`: tables
     `service_catalog_archetype`, `service_catalog_archetype_variant`,
     `service_catalog_modifier`; async indexes `0058`–`0062`; audit CHECK
     vocabulary re-add/validate (`0063`–`0065`, `archetype`/`modifier`);
     `0066` creates `service_catalog_registry_guard` (no seed row). One statement
     per file.
   - `Custom::GalaxyServiceCatalogRoleSeed` and
     `Custom::GalaxyServiceCatalogContentSeed` follow the migration resource;
     the content seed inserts the six seeded archetypes, eight modifiers and
     seven published patterns (with matching dry-run rows and single named PONR
     steps), idempotently and with **no outbox rows or events**.
   - The stack creates the Cedar policy `name/serviceCatalogManageArchetypeRegistry`
     and the SSM standard `String` parameter `/galaxy/dev/service-catalog/api-endpoint`
     (written only by CloudFormation).
   - Verify: outputs include `ApiEndpoint`; the parameter resolves:

     ```bash
     aws ssm get-parameter --name /galaxy/dev/service-catalog/api-endpoint \
       --profile aws-toolkit --region us-east-2
     # expect Type: String, Value ending in /tmf-api/serviceCatalogManagement/v5
     ```

     and the Cedar policy exists:

     ```bash
     aws cloudformation describe-stack-resources \
       --stack-name Galaxy-dev-ServiceCatalog --profile aws-toolkit --region us-east-2 \
       --logical-resource-id ServiceCatalogManageArchetypeRegistry \
       --query 'StackResources[].PhysicalResourceId' --output text
     ```

   - Diagnose a failed custom resource with:
     `aws cloudformation describe-stack-events --stack-name Galaxy-dev-ServiceCatalog --profile aws-toolkit --region us-east-2`.
   - A re-deploy of each stack must report **no changes** and reseeding creates
     no duplicates. Already-applied migrations are skipped on retry, so a
     re-deploy resumes where the failure stopped. Never drop tables to "fix" a
     failed migration without human approval.

## 5. Smoke gate (operator, after the approved deploy)

The operator smoke script (`scripts/smoke_archetype_registry.py`, task 10.2)
reads `infra/cdk-outputs.dev.json`, signs the seeded demo users in through
`tests/integration/cognito_auth.py`, reads secrets from Secrets Manager at run
time (no embedded secrets or endpoints) and prints `PASS`/`FAIL` per check,
exiting 0 on success and 1 on any failure. It is **not** run by any automated
test.

```bash
# List the checks without calling AWS:
AWS_PROFILE=aws-toolkit python3 scripts/smoke_archetype_registry.py --list-checks

# Run the full gate (after both catalogs and the seeds are deployed):
AWS_PROFILE=aws-toolkit python3 scripts/smoke_archetype_registry.py
```

The gate covers the design deploy smoke sequence (design › Test design hooks ›
Deploy smoke sequence):

1. `GET /archetype?status=active` returns the six seeded archetypes, and
   `managed-hardware-service` lists all eight modifiers and the construction
   variant (`buildRequired=yes`, override `Construction complete`).
2. `GET /modifier?status=active` lists eight modifiers.
3. Create a product specification with a valid declaration → 201 and the
   response carries `archetype` and the normalised `modifiers`.
4. Create an archetype for a freshly published pattern → 201 + `Location`.
5. Resolve the created specification version → 200 with the resolved pattern and
   the PONR `name` + `stepId`.
6. Retire a non-referenced archetype → 200.
7. `catalogManager`-only caller → 403 on archetype create; `serviceDesigner`
   → 201.
8. `DELETE` route → 404; unauthenticated → 401.
9. The `manageArchetypeRegistry` policy and the source-component binding are
   effective; the SSM parameter resolves (a declaration create is not 503).

Manual walkthroughs for any failing row: `docs/runbooks/archetype-registry-operations.md`
(§7 troubleshooting maps every error reason) and `docs/demo/add-archetype-registry.md`.
Write the smoke outcome (and the deploy outputs, idle-cost check and rollback
notes) into the change's `factory/` log if the director requests a deploy
record.

## 6. Threat-model verification rows (V-5 / V-6)

### V-5 — Cedar rows (backend/test + deploy smoke)

| Row | Evidence in this release |
|---|---|
| `serviceDesigner` → 201 on registry mutation | `name/serviceCatalogManageArchetypeRegistry` permit (`User` + `admin`/`serviceDesigner`) in `Galaxy-dev-ServiceCatalog`; `manageArchetypeRegistry` action in Identity reference schema; build tests PASS; operator smoke §5 row 7 |
| `catalogManager` → 403 on registry mutation | `catalogManager` holds `manageProductSpecification` only; no permit for `manageArchetypeRegistry`; operator smoke §5 row 7; unit/contract tests PASS |
| customer-project-manager → 403 | No `manageArchetypeRegistry` permit for that role; operator smoke (`galaxy-pm`); unit tests PASS |
| M2M `Client` → 403 | `principal is User` type guard in the permit fails closed for a Client principal; unit tests PASS; operator smoke |
| VP outage (`GALAXY_POLICY_FORCE_FAIL`) → 503 `PolicyServiceUnavailable` | Delivered fail-closed Cedar wrapper; unit/contract tests PASS (the toggle is test-only and never set in the deployed env) |
| unauthenticated → 401 | Delivered handler-side auth before any work; operator smoke §5 row 8; unit tests PASS |
| any valid token reads 200 | Reads and `archetypeResolution` are authentication-only (no Cedar call); operator smoke §5 rows 1/2/5 |
| `manageArchetypeRegistry` policy string + reference-schema entry present | Synth assertions §2 (ServiceCatalog `ServiceCatalogManageArchetypeRegistry` exact statement; Identity schema entry, no Identity permit); infra jest tests (653 total) PASS |
| product-catalog permission matrix unchanged | `Galaxy-dev-ProductCatalog` Cedar policies unchanged (5: `name/catalogManagerManageProductSpecification`, `name/productCatalogPublishBinding`, `name/productCatalogManageReferenceData`, `name/productCatalogDevOnlyAuthoringForbid`, `name/productCatalogRollbackPromotion`); ServiceCatalog rollback/approve permits unchanged |

### V-6 — DevOps rows (synth / cdk-nag / deploy smoke)

| Row | Evidence in this release |
|---|---|
| `npx cdk synth` + `cdk-nag` clean, zero new acknowledgments | §2 — synth exit 0, `AwsSolutionsChecks` clean, no acknowledgment added or changed |
| single new `ssm:GetParameter` exact ARN | §2 — ProductCatalog API role statement: `ssm:GetParameter` on `arn:aws:ssm:us-east-2:<account>:parameter/galaxy/dev/service-catalog/api-endpoint` only (no wildcard, no `ssm:*`) |
| no stack/runtime role policy contains `ssm:PutParameter` | §2 — zero in `Galaxy-dev-ProductCatalog`, `Galaxy-dev-ServiceCatalog`, `Galaxy-dev-Identity`; pre-existing `Galaxy-dev-ProjectManagement` `DocumentPolicySeedFunction` role remains the only app-wide `ssm:PutParameter` (unchanged, outside this change) |
| SSM parameter created by the ServiceCatalog stack | §2 — `ApiEndpointParameter` in `Galaxy-dev-ServiceCatalog`: `String`, `/galaxy/dev/service-catalog/api-endpoint`, value `${ApiEndpoint}/tmf-api/serviceCatalogManagement/v5`; verify §4.3 |
| no new secret / audience / stack / function / queue | §2 — 28 stacks unchanged; ProductCatalog/ServiceCatalog resource counts unchanged except the policy + parameter; no audience change (S-6/F-4) |
| deploy smoke sequence incl. 403/404/SSM-resolve rows | §5 operator smoke script; **not run in build** — human-gated after the approved deploy |

## 7. Rollback notes

- **All DDL is additive and forward-safe.** Product-catalog adds nullable
  `archetype_code` (no DEFAULT) and `modifiers` jsonb, an idempotent seed
  backfill and one `CREATE INDEX ASYNC`; service-catalog adds three new tables,
  five async indexes, a superset audit entity-type CHECK (re-added `NOT VALID`,
  validated async) and the `service_catalog_registry_guard` table. Redeploying
  the previous stack versions leaves the new tables/columns/indexes **inert** —
  no data loss and no schema drop is needed.
- **Restoring the previous code:** deploy the previous templates (human
  approval) in reverse order — `Galaxy-dev-ServiceCatalog`, then
  `Galaxy-dev-ProductCatalog` (roll the pair together: if only ServiceCatalog
  is rolled back while the new ProductCatalog stays live, the SSM parameter
  disappears and declaration mutations fail closed with 503 naming the
  archetype and modifier registry). `Galaxy-dev-Identity`'s schema entry is
  additive and inert. A rollback that restores the old product-catalog version
  removes the declaration requirement (pre-existing behaviour) — no data loss.
- **Registry rows are never deleted.** Retire-never-delete is structural (no
  DELETE route or SQL; `retired → active` is 409), so audit and reference
  history is preserved across any rollback. Patterns referenced by any
  archetype (active or retired) cannot be retired; designers publish a new
  pattern version instead (R-9).
- **Data cleanup is never part of rollback.** Never drop tables or columns to
  roll back or to "fix" a failed migration without explicit human approval.
- **Re-deploy is idempotent:** already-applied migrations are skipped by the
  `schema_migrations` ledger; seeds use get-or-create / `ON CONFLICT DO
  NOTHING` and create no duplicates or events.
- **Residual risks carried (threat-model R-1..R-10):** cross-database
  guard-vs-activation write skew (sub-second, accepted at showcase volume);
  auth-only reads; VS-ADV-1 legacy active rows without a declaration (seed
  backfill only); VS-ADV-2 new active archetype reusing a retired archetype's
  pattern; M2M resolution callers outside product-catalog's audience fail
  closed; audit rows carry `environment='dev'`; retired definitions remain
  content-editable; single guard-row hot-row retry exhaustion → 503.

## 8. Cost and the human's cleanup decision (AGENTS.md §4.4)

- **Idle cost stays near zero.** No new always-on or hourly-charged resource,
  no new DSQL cluster, no ElastiCache, no VPC/NAT. Added cost is existing
  Lambdas' request time, negligible DSQL storage, standard SSM parameters (no
  charge, one parameter) and EventBridge events billed per event (pennies); one
  additive Cedar policy (no hourly charge). There is **no cost-driven reason
  to tear down**.
- **After the deploy, the human decides** whether to keep the dev resources or
  clean them up. The deploy itself, any cleanup and any teardown are human
  actions; no agent executes them.
- **If the human chooses cleanup**, follow the approval-gated teardown in
  `docs/runbooks/deploy-dev.md` (teardown order: destroy
  `Galaxy-dev-ServiceCatalog`, then `Galaxy-dev-ProductCatalog`, with the rest
  of the environment teardown order if a full cleanup is intended). Use
  `npx cdk destroy <stack> --profile aws-toolkit` only through the approval
  prompt.
- **What survives a stack destroy (listed for the human's decision):** the
  registry tables, columns and indexes created by the migration custom
  resources are DDL, not CloudFormation resources — they stay in the shared
  DSQL cluster when the catalog stacks are destroyed (dev-only; destroy
  `Galaxy-dev-Foundation` with the cluster if a full teardown is chosen).
  The SSM parameter and Cedar policy are CloudFormation-managed and go with
  `Galaxy-dev-ServiceCatalog`. Application code never deletes registry rows;
  removing tables or rows is a manual DSQL action only on the human's explicit
  decision.
- **On any rejected approval prompt**, existing resources are preserved — do
  not retry with widened permissions, different credentials or a script.

## Links

- Change: `openspec/changes/archive/2026-12-28-add-archetype-registry/` (proposal, design, tasks,
  `factory/threat-model.md`, `factory/review-code.md`, `factory/test-report.md`)
- ADRs: `docs/adr/0034-archetype-and-modifier-registry-service-catalog.md`,
  `docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md`
- Deploy procedure and teardown: `docs/runbooks/deploy-dev.md`
- Registry operations and error-model troubleshooting:
  `docs/runbooks/archetype-registry-operations.md`
- Demo script: `docs/demo/add-archetype-registry.md`
- Related runbooks: `docs/runbooks/reference-data-operations.md`,
  `docs/runbooks/catalog-promotion-and-expiry.md`
- Operator smoke script: `scripts/smoke_archetype_registry.py`
