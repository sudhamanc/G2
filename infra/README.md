# `infra/` — Galaxy CDK app

AWS CDK (TypeScript) app for the Galaxy dev environment. One stack per component
group, deployed to **us-east-2 only** (AGENTS.md §7), profile `aws-toolkit`.
Stack naming follows `Galaxy-<env>-<Name>`.

This is the npm workspace `@galaxy/infra`. All `cdk` commands must be run from
this directory (`cdk.json` lives here); the root-level gate is
`npm run infra:check` from the repo root.

## Layout

```text
infra/
  bin/galaxy.ts                   # app entry: tags, aspects, cdk-nag, stack instantiation
  lib/
    baseline-stack.ts             # Galaxy-dev-Baseline (health workload)
    foundation-stack.ts           # Galaxy-dev-Foundation (DSQL cluster + idempotency table)
    identity-stack.ts             # Galaxy-dev-Identity (Cognito, VP, API, custom resources)
    aspects.ts                    # RegionConfinementCheck, RequiredTagsCheck
    build-version.ts              # synth-time BUILD_VERSION (opaque sha256 of git describe)
    constructs/
      galaxy-http-api.ts          # GalaxyHttpApi (shared HTTP API construct)
      galaxy-python-function.ts   # GalaxyPythonFunction (shared Lambda construct)
  lambda/                         # standalone Python custom-resource Lambdas (uv projects)
    m2m-provisioner/              # get-or-create the galaxy-dev-m2m client → Secrets Manager
    seed/                         # idempotent demo seed (groups, users, customers, records)
  test/                           # jest tests (Template.fromStack assertions)
  cdk.json                        # app: "npx tsx bin/galaxy.ts"; context env=dev
```

Later changes add sibling stack files into the same app without restructuring.
The `lambda/` custom resources are standalone uv projects (not uv workspace
members); run their checks from their own directory (`uv run pytest`,
`uv run ruff check .`, `uv run mypy --strict src`).

## Stacks

| Stack | Contents |
|---|---|
| `Galaxy-dev-Baseline` | The health workload only: `HealthFunction` (Python 3.13, arm64, 256 MB, 30 s) + `HealthApi` (HTTP API, throttle 50/100, access logs, 14-day retention) with a `GET /health` route. Output: `HealthEndpointUrl`. Nothing else — component-group isolation. |
| `Galaxy-dev-Foundation` | The platform's first shared data infrastructure (add-identity-access Decision 7): the Aurora DSQL cluster (L1 `CfnCluster`, single-Region, deletion protection off in dev) + the shared `galaxy-idempotency` DynamoDB table (on-demand, PK `id`, TTL `expiration`). Outputs: `DsqlClusterEndpoint`, `IdempotencyTableName`. |
| `Galaxy-dev-Identity` | Cognito (`galaxy-dev-users` pool, PKCE `galaxy-dev-web` client, `admin`/`customerProjectManager` groups, hosted-UI domain), the Verified Permissions policy store (4 Cedar policies), the `galaxy-dev-identity` HTTP API (authorizer seam **unset** — handler-side auth) with every contract route wired to the identity-access Lambda, and the M2M-provisioning + seed custom resources. Deploy order: Foundation → Identity. |

Idle cost is ≈ $0: every resource is per-request/per-event billed
(Lambda, API Gateway HTTP API, CloudWatch Logs) or usage-based (Aurora DSQL
ACU-seconds, DynamoDB on-demand, Verified Permissions per-request, Cognito
per-MAU). No always-on or hourly-charged service.

## Commands

Run from this directory unless noted:

| Command | What it does |
|---|---|
| `npm run synth` | `cdk synth --quiet` — runs the two aspects and cdk-nag; fails on any finding |
| `npm run typecheck` | `tsc --noEmit` |
| `npm run lint` | `eslint .` |
| `npm run test` | `jest` |
| `npx cdk diff --profile aws-toolkit` | Review before every deploy |
| `npx cdk deploy Galaxy-dev-Baseline --profile aws-toolkit --outputs-file cdk-outputs.dev.json` | Deploy (human approval prompt is the gate — never route around it). Writes `infra/cdk-outputs.dev.json`, which the root smoke test reads |
| `npx cdk destroy Galaxy-dev-Baseline --profile aws-toolkit` | Teardown — only on human decision |

From the repo root, the single-command gate is `npm run infra:check`
(root tooling + `cdk synth` with nag and both aspects). See
`docs/runbooks/deploy-dev.md` for the full deploy procedure.

## Synth-time guards (two aspects)

Both aspects run during **synth**, before any resource exists — a violation
fails synth with a non-zero exit and nothing is deployed.

1. **`RegionConfinementCheck`** — fails synth when a stack's region is
   `undefined`, an unresolved token, or anything other than `us-east-2`. The
   error names the offending stack path and its region.
2. **`RequiredTagsCheck`** — fails synth when a taggable construct's effective
   (merged stack + construct) tags lack any of `project`, `env`, `component`.
   The error names the construct path and the missing tag. Runs at READONLY
   priority so it observes the final tag state.

App-level defaults: `Tags.of(app)` sets `project=galaxy` and `env=dev`; each
stack applies `component=<group>` once (one stack = one component group).

## cdk-nag and the suppression policy

cdk-nag v3 `AwsSolutionsChecks` is registered via
`Validations.of(app).addPlugins(...)` in `bin/galaxy.ts`. Nag errors fail
`cdk synth`, so the compliance gate ("zero findings before deploy") holds by
construction.

**Policy:** a suppression is allowed only with a written reason, acknowledged
on the construct via `Validations.of(construct).acknowledge({ id, reason })`,
and reviewed like any other code change. The baseline's three suppressions are
acknowledged in `bin/galaxy.ts`; the identity stack's are acknowledged on the
constructs inside `lib/identity-stack.ts` (and the Foundation table's in
`lib/foundation-stack.ts`).

| Rule | Where | Reason |
|---|---|---|
| `AwsSolutions-APIG4` | baseline health API | The health probe is intentionally unauthenticated for the `add-platform-baseline` change (recorded proposal assumption); no data, no side effects. |
| `AwsSolutions-APIG4` | identity API | Handler-side JWT auth (`tmf_handler` `auth=AuthConfig`) is the decided mechanism (design › Authentication); the gateway authorizer seam is deliberately unset. Unauthenticated requests are stage-throttled and rejected with a TMF 401 in application code. |
| `AwsSolutions-IAM4` | Lambda execution roles | The role uses the AWS-managed `AWSLambdaBasicExecutionRole` policy (CloudWatch Logs write only), the standard minimal Lambda role, plus scoped least-privilege inline statements (design › Security and IAM). |
| `AwsSolutions-IAM5` | Lambda execution roles | Secrets Manager appends a random suffix to secret ARNs, so the secret-path grants use a trailing wildcard confined to the `galaxy/dev/identity` paths. |
| `AwsSolutions-L1` | Python Lambdas | Galaxy standardizes on Python 3.13 (AGENTS.md §5); the rule compares against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy does not target. |
| `AwsSolutions-L1` / `IAM4` / `IAM5` | CDK Provider framework | The custom-resources Provider framework Lambdas and their ServiceRoles are aws-cdk-lib internals Galaxy does not control. |
| `AwsSolutions-DDB3` | idempotency table | Point-in-time Recovery is off in dev (design: DynamoDB PITR off in dev); the table holds ephemeral 24 h-TTL records. |
| `AwsSolutions-COG2` / `COG8` | user pool | MFA off and no Advanced Security Mode (plus tier) for the showcase — the TM-07 acceptance recorded on the user pool. |

## DSQL cluster creation path (verified — task 1.5 of `add-identity-access`)

The Foundation stack's Aurora DSQL cluster is a plain L1 `CfnCluster` from
`aws-cdk-lib/aws-dsql` (stable in the pinned aws-cdk-lib 2.278.0). Verified at
synth level by `test/dsql-synth.test.ts`: `AWS::DSQL::Cluster` synths, passes
cdk-nag `AwsSolutionsChecks` with **zero findings** (no suppression needed),
and passes both synth-time guard aspects. CloudFormation creates the cluster
and waits for it to reach `ACTIVE`; the cluster `Endpoint` (`Fn::GetAtt
Endpoint`) becomes `GALAXY_DSQL_HOST` on every data-accessing Lambda.
**No CLI bootstrap is needed.**

**Contingency (documented, not planned):** if CFN cluster creation ever proves
unreliable at deploy time, the fallback is a one-time AWS CLI bootstrap that
creates the cluster outside CloudFormation, followed by a CDK import:

```bash
# one-time, human-approved (mutating aws command):
aws dsql create-cluster --profile aws-toolkit --region us-east-2 \
  --deletion-protection-enabled=false --tags Key=project,Value=galaxy Key=env,Value=dev
# then in CDK, replace the CfnCluster with an L1 import of the existing cluster
# (CfnCluster.fromClusterName-style) and drop the create path.
```

The Foundation stack's `GalaxyDsqlCluster` construct is the single place to
swap; nothing else references the cluster's creation path.

## Bundling

`GalaxyPythonFunction` bundles the service with **uv local bundling**
(`uv export` from the committed `uv.lock`, then `uv pip install` of
`aarch64-unknown-linux-gnu` wheels into the asset) and falls back to Docker
bundling when `uv` is unavailable or local bundling fails. Set
`GALAXY_DOCKER_BUNDLING=1` to force the Docker path. A stale `uv.lock` fails
both paths at synth — intentional: locks are part of the definition.

## Links

- Contract: `contracts/openapi/health.yaml`
- Change: `openspec/changes/archive/2026-12-04-add-platform-baseline/` (proposal, design, specs)
- Deploy runbook: `docs/runbooks/deploy-dev.md`
- Demo script: `docs/demo/add-platform-baseline.md`