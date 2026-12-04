# Build notes — add-identity-access

## Task 1.5 — DSQL cluster creation path (devops-engineer)

**Result: verified. No CLI bootstrap needed.**

- The L1 `CfnCluster` from `aws-cdk-lib/aws-dsql` is stable in the pinned
  aws-cdk-lib **2.278.0** and synths a valid `AWS::DSQL::Cluster`
  CloudFormation resource.
- Verified at synth level by the new test `infra/test/dsql-synth.test.ts`
  (5 tests, all passing), which wires the same app-level guards as
  `bin/galaxy.ts` (app tags, `RegionConfinementCheck`, `RequiredTagsCheck`,
  cdk-nag `AwsSolutionsChecks`) around a minimal dev-configured cluster
  (single-Region, `deletionProtectionEnabled: false`, tagged). It asserts:
  - the `AWS::DSQL::Cluster` resource is present;
  - `DeletionProtectionEnabled: false` renders;
  - the cluster carries `project`/`env`/`component` tags;
  - cdk-nag produces **zero findings** (no suppression required — cdk-nag 3.1
    has no DSQL-specific rules);
  - both synth-time guard aspects pass.
- The CLI-bootstrap-then-import contingency is documented in `infra/README.md`
  (§ "DSQL cluster creation path") as a fallback only, per design Decision
  10c / Risk 1. The Foundation stack's `GalaxyDsqlCluster` construct (task
  5.1) is the single place to swap if the contingency is ever invoked.
- Gate status: `cdk synth` (nag + both aspects), `eslint`, `tsc --noEmit` and
  the full infra jest suite (22 tests) all pass.

### Note for the factory (not a task-1.5 defect)

The root `npm run check` (and therefore `npm run infra:check`) currently fails
on `ruff format` findings in **backend-developer's in-progress files**
(`services/identity-access/src/identity_access/__init__.py`,
`services/identity-access/tests/test_package.py`, and one file in
`packages/py-common`). These are outside devops scope and belong to tasks 1.1 /
1.2 / 3.x, which are still in flight. The infra-only gate
(`npm run synth --workspace @galaxy/infra` plus infra lint/typecheck/test) is
green.

> **Update (tasks 5.1–5.7):** backend-developer has since landed their work;
> the root `npm run check` is now **green across all 7 workspaces** (lint +
> typecheck + test), and `npm run synth` exits 0 with zero cdk-nag findings.

## Tasks 5.1–5.7 — Foundation + Identity stacks (devops-engineer)

**Result: all seven tasks implemented; `npm run synth` exits 0 with zero nag
findings; root `npm run check` green across all 7 workspaces.**

### What was built

- **5.1 `Galaxy-dev-Foundation`** (`lib/foundation-stack.ts`): DSQL L1
  `CfnCluster` (single-Region, `deletionProtectionEnabled: false`, tagged) +
  shared `galaxy-idempotency` DynamoDB table (`PAY_PER_REQUEST`, PK `id`, TTL
  `expiration`). Outputs `DsqlClusterEndpoint`, `IdempotencyTableName`. Jest
  test `test/foundation-stack.test.ts` asserts both resources.
- **5.2 Cognito** (`lib/identity-stack.ts`): `galaxy-dev-users` pool (email
  auto-verify, MFA off, password policy), PKCE public client `galaxy-dev-web`
  (authorization-code grant, `openid email profile`,
  `preventUserExistenceErrors`, SRP + refresh flows, access/ID 60 min + refresh
  30-day token lifetimes), `admin` + `customerProjectManager` groups, hosted-UI
  domain. **TM-07 acceptance recorded in stack comments** (MFA off / no
  Advanced Security Mode).
- **5.3 M2M-provisioning custom resource** (`lambda/m2m-provisioner/`):
  get-or-create the confidential `galaxy-dev-m2m` client via `cognito-idp`,
  write the `ClientSecret` straight to Secrets Manager, return **only the client
  id** to CloudFormation. Standalone uv project (CDK `Provider` onEvent
  handler). Unit tests prove get-or-create idempotency and that the secret never
  appears in logs / the CFN response (TM-06).
- **5.4 Verified Permissions** (L1 `CfnPolicyStore` + 4 `CfnPolicy`): Cedar
  schema (JSON) + `adminFullAccess`, `pmReadDemoCollection`,
  `pmReadAssignedDemoRecord`, `m2mReadDemoCollection`. Validation mode **OFF**
  (showcase; schema stored for reference / future STRICT). **Cedar syntax
  verification recorded in stack comments** (action-reference form
  `GalaxyIdentity::Action::readDemoCollection`, `context.assignedCustomers.contains(...)`
  set membership, inline principal attributes + the context-roles fallback).
- **5.5 Identity HTTP API** (`galaxy-dev-identity`): `GalaxyHttpApi` with the
  authorizer seam **unset** (handler-side auth); all **21 contract routes**
  (15 paths) wired to the identity-access Lambda; documented env vars
  (`GALAXY_DSQL_*`, `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_*`,
  `IDEMPOTENCY_TABLE_NAME`); `GALAXY_POLICY_FORCE_FAIL` never set (TM-20). Jest
  test asserts every contract route + no gateway authorizer + env vars.
- **5.6 Seed custom resource** (`lambda/seed/`): idempotent get-or-create of the
  groups, admin + PM users (generated passwords → Secrets Manager, status
  mirrored in DSQL), customers A/B, demo records, PM→customer-A assignment.
  Standalone uv project. Unit tests prove re-runs create no duplicates and
  passwords never appear in logs / the CFN response (TM-06).
- **5.7 Opaque health version** (`lib/build-version.ts`): `sha256(<git
  describe>).hexdigest()[:16]`, literal `0.0.0-dev` fallback. Unit test proves
  determinism, stability, and no git-SHA substring leak. The existing smoke test
  only requires a non-empty `version` string, so it still passes.

### Handler convention for backend-developer (task 5.5)

The identity-access Lambda bundles `services/identity-access` and its handler is
wired to **`identity_access.router.handler`** — a single router module that
dispatches by path+method to the per-resource `tmf_handler(...,
auth=AuthConfig(...))` handlers. Backend should implement `identity_access/router.py`
exposing `handler`. (If backend prefers per-resource Lambdas instead, the wiring
in `lib/identity-stack.ts` is the single place to change.)

### Bundling fix (required for any service importing `galaxy_common`)

`uv export --no-emit-project` emits locked **third-party** deps but **not** the
workspace/path-dependency sources, and emits workspace deps as editable
`-e ./packages/...` lines that break `--only-binary :all:`. `UvLocalBundling`
now (a) filters those `-e` lines and (b) copies the uv workspace library sources
(`packages/*/src`, i.e. `packages/py-common`) into the asset. Also added
`--no-dev` so dev tools (pytest/ruff/mypy) never ship in a Lambda. The Docker
fallback cannot reach the workspace libs (asset is only the service dir) — noted
in the construct; the local `uv` path is the standard route.

### cdk-nag suppressions (all with written reasons)

Baseline (bin/galaxy.ts): APIG4, IAM4, L1. Identity stack (on constructs):
APIG4 (handler-side auth), COG2/COG8 (TM-07 MFA-off acceptance), L1 (Python
3.13), IAM4/IAM5 (Lambda roles: managed Logs policy + Secrets-Manager ARN
wildcards), and L1/IAM4/IAM5 on the CDK Provider framework internals. Foundation:
DDB3 (PITR off in dev). Also set `@aws-cdk/core:defaultCrossStackReferences:
strong` in `cdk.json` to silence the cross-stack-reference annotation.

### Workspace-runner change

`scripts/workspace-tasks.mjs` now also discovers Python workspaces under
`infra/lambda/` so the two custom-resource packages are linted/type-checked/
tested by the root gate (they were previously invisible to it).

### For the deploy stage (task 9.x)

- Deploy order: `Galaxy-dev-Foundation` → `Galaxy-dev-Identity`.
- **Migrations must be applied before the seed runs** (the seed writes
  `identity_*` rows but does not create tables). Per task 9.2,
  `galaxy_common.db.migrate` applies them at deploy; ensure that happens before
  the seed custom resource executes (the seed is CFN-invoked during the identity
  deploy).
- The Cognito domain prefix `galaxy-dev-users` must be globally unique; if taken,
  change `USER_POOL_DOMAIN` in `lib/identity-stack.ts` (the issuer/JWKS derive
  from the user-pool id, not the domain).
- The PKCE callback URL is a build-stage placeholder
  (`https://galaxy-dev.example.com/oauth2/idpresponse`); align it with the demo
  script's redirect (task 6.1).