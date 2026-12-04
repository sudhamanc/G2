# Deploy report — add-platform-baseline (dev, us-east-2)

- **Date:** 2026-12-04
- **Agent:** devops-engineer (deploy stage, tasks 7.1–7.2)
- **Profile / region:** `aws-toolkit` / `us-east-2`
- **Account:** 203407759531 (FREE plan, ACTIVE; remaining credits $139.98)

## Stacks

| Stack | Region | Status | Result |
|---|---|---|---|
| `Galaxy-dev-Baseline` | us-east-2 | `CREATE_COMPLETE` (first deploy, then idempotent re-deploy with no changes) | ✅ deployed |

Stack ARN: `arn:aws:cloudformation:us-east-2:203407759531:stack/Galaxy-dev-Baseline/ff43a470-efdd-11f1-adac-0affcfaf0377`

## Preflight (task 7.1)

- `aws sts get-caller-identity --profile aws-toolkit` — succeeded (assumed-role `AccountFullAccessRole`, account 203407759531).
- `aws freetier get-account-plan-state --profile aws-toolkit` — `accountPlanType: FREE`, `ACTIVE`.
- CDKToolkit bootstrap in us-east-2 — present, `CREATE_COMPLETE` (no bootstrap needed, no approval required).
- `npm run infra:check` — **passed with zero findings**: lint, typecheck and tests across both workspaces (`services/health`, `infra`) all PASS; `cdk synth` clean (region-confinement aspect, required-tags aspect and cdk-nag `AwsSolutionsChecks` with the single acknowledged `AwsSolutions-APIG4` suppression).
- `npx cdk diff --profile aws-toolkit` — all additions (first deploy), **no replacements, no deletions**, no resource with hourly or idle cost.

## Endpoints and outputs

From `infra/cdk-outputs.dev.json`:

| Output | Value |
|---|---|
| `Galaxy-dev-Baseline.HealthEndpointUrl` | `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health` |

## Smoke results (task 7.2)

- `npm run smoke` — **exit 0**: HTTP 200, `status: "ok"`, `version: "6c0e371-dirty"` (contract-validated, not just reachability).
- Idempotent re-deploy (`npx cdk deploy Galaxy-dev-Baseline …`) — **no changes reported** (stable stack, no changeset).

## Resources created

All 10 stack resources are in the baseline component group only:

| Resource | Type | Cost model |
|---|---|---|
| `HealthFunction` | `AWS::Lambda::Function` (Python 3.13, arm64) | per-request |
| `HealthFunctionLogGroup` | `AWS::Logs::LogGroup` (14-day retention) | per-ingested-GB |
| `HealthApi/Api` | `AWS::ApiGatewayV2::Api` (HTTP API) | per-request |
| `HealthApi/Stage` (`$default`) | `AWS::ApiGatewayV2::Stage` | per-request (inherits API) |
| `HealthApi/AccessLogs` | `AWS::Logs::LogGroup` (14-day retention) | per-ingested-GB |
| `HealthApi/GET--health` Route, Integration, `Lambda::Permission` | API child resources | no separate charge |
| `HealthFunction/ServiceRole` | `AWS::IAM::Role` | free |
| `CDKMetadata` | `AWS::CDK::Metadata` | free |

## Tag verification

Every taggable resource carries `project=galaxy`, `env=dev`, `component=baseline` (verified via `lambda list-tags`, `logs list-tags-log-group` ×2, `apigatewayv2 get-api`, `iam list-role-tags`, and stack tags):

- Stack tags ✅, Lambda ✅, function log group ✅, API access-log group ✅, HTTP API ✅, execution role ✅.
- Non-taggable children (Route, Integration, Lambda permission, Stage, CDKMetadata) inherit the API/stack tags.

## Idle-cost assessment

**No always-on or hourly-charged resources.** The idle inventory contains only per-request/per-event resources (Lambda invocations, API Gateway HTTP requests, CloudWatch log ingestion) plus free IAM roles and metadata. At zero traffic the stack costs $0/hour. All resources belong to the `Galaxy-dev-Baseline` stack only — component-group isolation holds.

## Rollback notes

- A failed deploy rolls back automatically via CloudFormation; diagnose with `aws cloudformation describe-stack-events --stack-name Galaxy-dev-Baseline --profile aws-toolkit --region us-east-2`.
- The stack uses `RemovalPolicy.DESTROY` throughout (dev), so teardown leaves nothing behind.

## Cleanup command

```bash
cd infra && npx cdk destroy Galaxy-dev-Baseline --profile aws-toolkit
```

(Human approval required; run only on the human's cleanup decision.)