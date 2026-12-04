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

## Task 6.1 — Act 3 demo script (devops-engineer, reassigned from backend-developer)

**Result: `scripts/demo-identity-access.py` written; `python -m py_compile` and
`--help` dry run succeed (the task's verify criteria); full run happens in the
deploy group.**

- Stdlib-only (urllib/json/base64/hashlib/secrets/argparse); `boto3` is imported
  lazily **only** for the M2M secret read, so run with
  `uv run --with boto3 python scripts/demo-identity-access.py`.
- Flow per the task text: semi-interactive PKCE sign-in (S256 verifier, hosted-UI
  authorize URL, human pastes the redirect URL, code exchange) with
  `GALAXY_DEMO_PM_TOKEN`/`GALAXY_DEMO_ADMIN_TOKEN` fallbacks; PM collection
  query (asserts customer-a only); 403 on a customer-B record id (discovered via
  the admin's full view); admin assignment flip (DELETE PM→A, POST PM→B, both
  with `Idempotency-Key`); PM re-query (asserts customer-b only); M2M
  client-credentials token (secret from `galaxy/dev/identity/m2m-client-secret`
  read at run time) calling the protected collection (asserts both customers).
- Config resolution: CLI flags → `infra/cdk-outputs.dev.json`
  (`Galaxy-dev-Identity`: `IdentityApiUrl`, `UserPoolDomain`, `UserPoolClientId`,
  `M2MClientId`). The API URL carries the same TM-03 guard as the smoke test
  (https + `*.execute-api.us-east-2.amazonaws.com`, `--allow-url` override).
  `--no-prompt` fails instead of prompting (CI/non-interactive).
- Exit codes: 0 demo complete, 1 a step failed, 2 usage/config.
- The callback URL constant in the script matches the stack's
  `DEMO_CALLBACK_URL`; if task 6.1's deploy-stage alignment changes the stack
  value, update `CALLBACK_URL` in the script to match.
- tasks.md: checkbox 6.1 ticked; owner tag updated to devops-engineer per the
  factory's reassignment (scripts/ is devops' write scope).

## Task 6.2 — smoke test opaque-version assertions (devops-engineer) — BLOCKED on test scope

**Script change: done and verified. Test-suite update: blocked — `tests/**` is
outside devops-engineer's enforced edit scope** (`.opencode/agents/devops-engineer.md`
allows edits only in `infra/*`, `scripts/*`, `.github/*`, `package.json`,
`package-lock.json`, `docs/runbooks/*`, `openspec/changes/*/tasks.md`,
`openspec/changes/*/factory/*`; everything else is denied).

### What changed in `scripts/smoke-test.mjs` (committed)

- Success now additionally requires `body.version` to be the **opaque build
  identifier**: `^[0-9a-f]{16}$` (sha256 truncation, infra/lib/build-version.ts)
  or the literal `0.0.0-dev` fallback. A git SHA (40 hex) or `git describe`
  string (e.g. `v1.0.0-5-g1a2b3c4`) fails with a "fingerprint leak" message
  (closes the baseline TM-01 finding at the deploy gate).
- The request is made **without any token** (unchanged behaviour, now asserted
  by the suite below and documented in the script header): the health probe
  stays reachable unauthenticated (identity-access health-probe scenario).
- Verified manually against local stubs: 16-hex → exit 0; `0.0.0-dev` → exit 0;
  40-hex SHA → exit 1 + "fingerprint leak"; `v1.0.0-5-g1a2b3c4` → exit 1 +
  "fingerprint leak"; arbitrary `abc1234` → exit 1; a stub that 500s on any
  `Authorization` header never triggered.

### What the test suite needs (blocked — needs scope grant or test-engineer)

`tests/scripts/smoke-test.test.mjs` (node:test, run via `node --test
tests/scripts/`; not part of the root `npm run check` gate):

1. The existing happy-path stub uses `version: 'abc1234'`, which the new
   assertion correctly rejects — the suite is **red** until this stub becomes an
   opaque value (e.g. `'a1b2c3d4e5f60718'`), and its assertion can also match
   `/opaque version/` (the success message now says "opaque version").
2. New tests to add: `0.0.0-dev` fallback → exit 0; 40-hex git SHA → exit 1 +
   `/not an opaque build identifier/` + `/fingerprint leak/`; `v1.0.0-5-g1a2b3c4`
   → exit 1 likewise; and a header-capturing stub asserting the smoke script
   sends **no** `authorization` header (health-probe reachable without a token).

Checkbox 6.2 is **not** ticked: the exit criteria require the suite updated and
passing, which devops cannot do under the current permission config.