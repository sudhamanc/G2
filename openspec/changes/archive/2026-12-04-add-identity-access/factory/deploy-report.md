# Deploy report — add-identity-access (Galaxy-dev-Identity, dev / us-east-2)

**Status: DEPLOYED and verified.** Stack `Galaxy-dev-Identity` is `UPDATE_COMPLETE`; the Act-3 demo runs end to end against the live API.

## Endpoints and outputs (infra/cdk-outputs.dev.json)

| Output | Value |
|---|---|
| IdentityApiUrl | https://lpwzfz7vsk.execute-api.us-east-2.amazonaws.com |
| UserPoolId | us-east-2_3BBv9iAnf |
| UserPoolDomain (prefix) | galaxy-dev-users → full: galaxy-dev-users.auth.us-east-2.amazoncognito.com |
| UserPoolClientId (PKCE web) | 1tcqhgke86atd82sm7vtdavg33 |
| M2MClientId | 40gr9t0cb1pm9qd8isaa6s89t2 |
| PolicyStoreId | BjbiNEaHgmrgYgNCMyegvf |
| Foundation DsqlClusterEndpoint | 25ui3v6nlfd2mtvpbwljdyjvfa.dsql.us-east-2.on.aws |
| Foundation IdempotencyTableName | galaxy-idempotency |

## 9.1 Preflight

- `aws sts get-caller-identity --profile aws-toolkit` → account 203407759531 (credentials fresh after human `aws login`).
- Environment bootstrapped (CDKToolkit present); `npm run infra:check` green.
- **ICA-12 resolved:** a fresh Aurora DSQL cluster only has the predefined `admin` database role; a custom `galaxy` role would need a CREATE ROLE + IAM-grant bootstrap no stack performs. GALAXY_DSQL_USER switched to `admin` with `dsql:DbConnectAdmin` (commit dd2070b); the pinned aurora-dsql-python-connector 0.2.7 auto-generates the admin auth token for user=admin.

## 9.2 Deploy — migrations before seed

- `cdk deploy Galaxy-dev-Identity` succeeded after a sequence of real defects were found and fixed (each surfaced by the deploy, not by unit tests — see "Defects found at deploy" below).
- **Migrations run before seed:** the `Custom::GalaxyMigrations` custom resource (infra/lambda/migrations) applies the twelve `identity_*` DDL migrations and completes before the `Custom::GalaxySeed` resource runs (explicit CFN dependency, verified in the synthed template). The seed then inserts into tables that exist.
- Re-deploy with no changes reports "no changes"; the seed is idempotent on re-run (get-or-create everywhere).

## 9.3 Smoke and demo

- **Smoke:** `npm run smoke` → HTTP 200, status "ok", opaque version `3e858c15daca1272` (16-hex sha256; no git fingerprint).
- **Act-3 demo** (`scripts/demo-identity-access.py --no-prompt`, run with `AWS_PROFILE=aws-toolkit uv run --with boto3 --with "botocore[crt]"`): all steps pass —
  - PM signs in (sub c11bd550…);
  - PM collection sees only customer-a (row filtering + Cedar allow);
  - admin sees both customers;
  - PM GET of a customer-B record → **403** (Cedar deny);
  - admin assignment flip: DELETE PM→customer-a (204) + POST PM→customer-b (201);
  - PM re-query now sees only customer-b (effective for the very next decision, no redeploy/sync);
  - M2M client obtains a client-credentials token (secret read from Secrets Manager at run time) and sees both customers (demo-scope grant).
- **Cedar decisions proven on the deployed pool:** admin allow, PM allow (assigned), PM deny (unassigned), M2M allow.

## Defects found at deploy (and fixed)

These were invisible to the moto-based unit/contract suites and only surfaced against real AWS:

1. **ICA-12 — DSQL user** (dd2070b): fresh cluster has only the `admin` role; switched GALAXY_DSQL_USER to `admin` + `DbConnectAdmin`.
2. **DSQL connector missing `[psycopg]` extra** (86fb7b4): the migration/seed Lambdas couldn't connect; added the extra.
3. **Bogus `AddReplicaRegions=[]` in create_secret** (67b6dd3): the M2M provisioner passed an empty list to a min-length-1 parameter → ParamValidationError. Dropped it (CreateSecret requires only Name). Fake-based tests can't catch botocore request validation.
4. **Idempotency IAM gap** (e9aacb4): the identity Lambda role lacked `dynamodb:UpdateItem` + `ConditionCheckItem` on galaxy-idempotency, so every command (DELETE/POST) 500'd while GETs passed. Granted both.
5. **Demo domain** (c21df22): the demo built the token URL from the domain prefix instead of the full Cognito domain.

## Notes

- The dev environment is kept deployed (idle cost ≈ $0/hour); the human decides keep/clean-up at the end of the run.
- The demo's non-interactive M2M step needs `botocore[crt]` for the `aws login` credential provider; the PKCE path is the interactive default.