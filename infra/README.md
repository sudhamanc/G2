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
    aspects.ts                    # RegionConfinementCheck, RequiredTagsCheck
    build-version.ts              # synth-time BUILD_VERSION (git describe)
    constructs/
      galaxy-http-api.ts          # GalaxyHttpApi (shared HTTP API construct)
      galaxy-python-function.ts   # GalaxyPythonFunction (shared Lambda construct)
  test/                           # jest tests (Template.fromStack assertions)
  cdk.json                        # app: "npx tsx bin/galaxy.ts"; context env=dev
```

Later changes add sibling stack files into the same app without restructuring.

## Stacks

| Stack | Contents |
|---|---|
| `Galaxy-dev-Baseline` | The health workload only: `HealthFunction` (Python 3.13, arm64, 256 MB, 30 s) + `HealthApi` (HTTP API, throttle 50/100, access logs, 14-day retention) with a `GET /health` route. Output: `HealthEndpointUrl`. Nothing else — component-group isolation. |

Idle cost is ≈ $0: every resource is per-request/per-event billed
(Lambda, API Gateway HTTP API, CloudWatch Logs). No always-on or
hourly-charged service.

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
and reviewed like any other code change. The current list is exactly three
entries, all in `bin/galaxy.ts`:

| Rule | Reason |
|---|---|
| `AwsSolutions-APIG4` | The health probe is intentionally unauthenticated for the `add-platform-baseline` change (recorded proposal assumption); no data, no side effects; exposure revisited in `add-identity-access`. |
| `AwsSolutions-IAM4` | CDK's generated Lambda execution role uses the AWS-managed `AWSLambdaBasicExecutionRole` policy (CloudWatch Logs write only), the standard minimal Lambda role; a custom inline-policy role is out of scope for the baseline. |
| `AwsSolutions-L1` | Galaxy standardizes on Python 3.13 (AGENTS.md §5); the rule compares against the latest runtime known to aws-cdk-lib 2.278 (python3.15), which Galaxy does not target. |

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
- Change: `openspec/changes/add-platform-baseline/` (proposal, design, specs)
- Deploy runbook: `docs/runbooks/deploy-dev.md`
- Demo script: `docs/demo/add-platform-baseline.md`