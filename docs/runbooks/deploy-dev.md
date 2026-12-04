# Runbook: deploy the dev environment

Deploys the Galaxy dev environment (us-east-2, profile `aws-toolkit`) through
the CDK app in `infra/`. Written for the `add-platform-baseline` change and
matches its design's Migration Plan one-for-one; later changes extend the same
procedure (more stacks, same gates).

**Hard rules:** every `cdk` command runs from `infra/` (that is where
`cdk.json` lives). Deploy and destroy are human-approval points
(AGENTS.md §4.4) — never route around the approval prompt with scripts.

## 1. Preflight

Confirm credentials and region:

```bash
aws sts get-caller-identity --profile aws-toolkit
```

If this fails with expired credentials, the human runs
`aws login --profile aws-toolkit` and the deploy is blocked until then.

Confirm the CDK toolkit is bootstrapped in us-east-2:

```bash
aws cloudformation describe-stacks --stack-name CDKToolkit \
  --profile aws-toolkit --region us-east-2
```

If the stack does not exist, bootstrap it — **this requires human approval**:

```bash
cd infra
npx cdk bootstrap aws://<account-id>/us-east-2 --profile aws-toolkit
```

(`<account-id>` is the `Account` from the `sts get-caller-identity` call.)

## 2. Compliance gate

From the repo root:

```bash
npm run infra:check
```

This runs the root tooling (lint, typecheck, test across all workspaces) and
then `cdk synth`, which enforces the region-confinement and required-tags
aspects and cdk-nag. **It must pass with zero findings** — a failing gate
means no resources are created, by construction. Fix any finding before
proceeding.

## 3. Diff, then deploy

From `infra/`, review what will change:

```bash
npx cdk diff --profile aws-toolkit
```

Report replacements and deletions, and stop if any resource carries an hourly
or idle cost (there should be none).

Then deploy — the approval prompt is the human gate:

```bash
npx cdk deploy Galaxy-dev-Baseline --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

On success the stack prints its outputs, including `HealthEndpointUrl`, and
writes `infra/cdk-outputs.dev.json` (git-ignored; contains no secrets).

## 4. Smoke test, then idempotency re-run

From the repo root, run the smoke test (it reads the URL from
`infra/cdk-outputs.dev.json`):

```bash
npm run smoke
```

Exit 0 means the endpoint answered HTTP 200 with `status: "ok"` and a
non-empty `version`. Exit 1 means it did not become healthy within the
timeout (tune with `SMOKE_TIMEOUT_S` / `SMOKE_POLL_INTERVAL_S`); diagnose via
the Lambda and API Gateway logs in CloudWatch.

Then confirm the baseline is stable — re-run the deploy from `infra/`:

```bash
npx cdk deploy Galaxy-dev-Baseline --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

It must report **no changes** (idempotent re-deployment).

## 5. Rollback and teardown

- **Failed deploy:** CloudFormation rolls back automatically. Diagnose with:

  ```bash
  aws cloudformation describe-stack-events --stack-name Galaxy-dev-Baseline \
    --profile aws-toolkit --region us-east-2
  ```

  Fix infrastructure issues in `infra/`; hand app defects to the owning
  developer. Never delete stacks to work around a failure without human
  approval.

- **Full teardown** — only on human decision:

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-Baseline --profile aws-toolkit
  ```

  Then confirm no retained resources remain (the baseline uses
  `RemovalPolicy.DESTROY` throughout, so nothing should be left).

## Record

Write the results to `openspec/changes/<change-id>/factory/deploy-report.md`:
stacks, outputs (URL), smoke results, idempotency re-run, tag and idle-cost
checks, rollback notes, and the cleanup command.