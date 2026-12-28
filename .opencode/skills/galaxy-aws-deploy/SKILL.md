---
name: Galaxy AWS deploy
description: How Galaxy's AWS CDK (TypeScript) app is structured and deployed to the dev environment in us-east-2. Covers the AWS project constraints, stack layout, tagging, cdk-nag, Lambda bundling, durable functions, AgentCore, bootstrap, deploy, smoke tests, cost checks and cleanup. Load for any infra or deployment work.
---

# AWS deployment for Galaxy

## Project constraints (from AGENTS.md §7; never violate them)

- **Profile `aws-toolkit`, region `us-east-2`.** CloudFront's ACM certificate and WAF web ACL (CLOUDFRONT scope) may live in `us-east-1`. Nothing else may.
- **Free plan, serverless only:** Lambda, API Gateway, Step Functions (unused), EventBridge, SQS, SNS, DynamoDB, Aurora DSQL, S3, CloudFront, WAF, Cognito, Verified Permissions, AppSync, Secrets Manager, SSM, Bedrock AgentCore, CloudWatch and X-Ray.
- **Not allowed:** MSK, Kinesis, Amazon MQ, ElastiCache, NAT gateways, VPC-bound designs, Lambda@Edge, StackSets and cross-Region features.
- **Credentials:** expired credentials mean the human runs `aws login --profile aws-toolkit`. A sudden `AccessDenied` may mean the spend limit paused the project (AWS Settings > Billing). If a service seems missing, run `aws freetier get-account-plan-state --profile aws-toolkit`.

## CDK app layout (`infra/`)

```
infra/
  bin/galaxy.ts              # app entry: env = { account: CDK_DEFAULT_ACCOUNT, region: 'us-east-2' }, context env=dev
  lib/
    foundation-stack.ts      # Cognito, Verified Permissions, EventBridge bus, shared DynamoDB tables, DSQL cluster, KMS
    <group>-stack.ts         # one per component group (catalog, ordering, orchestration, integration, pm, agents, ...)
    web-stack.ts             # S3 + CloudFront + WAF for both apps (cert/WAF via a us-east-1 stack only if needed)
    constructs/              # GalaxyPythonFunction, GalaxyDurableFunction, GalaxyQueue (with DLQ), GalaxyHttpApi, ...
  cdk.json  package.json  tsconfig.json
```

- **Stack names:** `Galaxy-<env>-<Name>`.
- **Tags** via `Tags.of(app)`: `project=galaxy`, `env`, plus `component` per construct.
- `cdk-nag` `AwsSolutionsChecks` is applied to the app. Suppressions need a written reason.
- `RemovalPolicy.DESTROY` and `autoDeleteObjects` are allowed in dev only, so cleanup leaves nothing behind.

## Constructs (conventions)

- **Lambda:** Python 3.13, arm64, Powertools, structured logs, X-Ray active, log group retention of 14 days in dev, and environment variables for configuration (never secrets).
  - Bundle with `uv` (export the locked requirements, then install manylinux `aarch64` wheels into the asset) using CDK local bundling, with Docker bundling as the fallback. Docker is available on this machine.
- **Durable functions:** created with the durable configuration from the start. Publish a `live` alias and grant `AWSLambdaBasicDurableExecutionRolePolicy`. Grant `lambda:SendDurableExecutionCallbackSuccess` / `Failure` to the callback completers. **Read the IaC doc first:** https://docs.aws.amazon.com/lambda/latest/dg/durable-getting-started-iac.html
- **APIs:** API Gateway HTTP API with a Cognito JWT authorizer, throttling, access logs and CORS limited to the CloudFront domains.
- **Messaging:** EventBridge custom bus with rules, then SQS per consumer (DLQ, `maxReceiveCount` 5, SSE) and Lambda event source mappings with partial batch responses. EventBridge Scheduler handles the outbox sweeper, jeopardy sweeper and reconciliation.
- **Data:**
  - Aurora DSQL: `AWS::DSQL::Cluster`, single Region, deletion protection off in dev;
  - DynamoDB: on-demand, TTL, PITR off in dev.
- **Live updates:** AppSync Events (`AWS::AppSync::Api`) with Cognito auth.
- **Agents:** Bedrock AgentCore `AWS::BedrockAgentCore::Runtime` per agent, and `AWS::BedrockAgentCore::Gateway` with OpenAPI targets per component. Read the current AgentCore docs and the `amazon-bedrock` skill for property shapes.
- **Secrets:** Secrets Manager secrets are created **empty or with placeholders**. Humans set real values through Studio or the console.

## Deploy procedure (dev)

1. **Preflight:**
   - `aws sts get-caller-identity --profile aws-toolkit`;
   - `aws freetier get-account-plan-state --profile aws-toolkit`;
   - check bootstrap with `aws cloudformation describe-stacks --stack-name CDKToolkit --profile aws-toolkit --region us-east-2`. If it's missing, run `npx cdk bootstrap aws://<account>/us-east-2 --profile aws-toolkit`. That needs human approval.
2. **Synth:** `cd infra && npx cdk synth`. It must be nag-clean.
3. **Diff:** `npx cdk diff --profile aws-toolkit`. Report replacements and deletions, and list any resource with an hourly or idle cost (there should be none).
4. **Deploy:** `npx cdk deploy <stacks> --profile aws-toolkit --require-approval never --outputs-file cdk-outputs.dev.json`. The factory never runs this directly. It uses `node scripts/release.mjs apply --target=dev`, which covers steps 1 to 4 and the shared smoke test (AGENTS.md §4.4).
5. **Migrate:** DSQL migrations run through the custom resource or deploy step defined by the design.
6. **Smoke:** `uv run pytest tests/smoke -q`, which reads the outputs file.
7. **Report:** write `openspec/changes/<id>/factory/deploy-report.md` with:
   - stacks;
   - outputs (URLs);
   - smoke results;
   - an idle-cost assessment;
   - rollback notes;
   - the cleanup command.

## Failure handling

- CloudFormation rolls back automatically. Diagnose with `aws cloudformation describe-stack-events --stack-name <stack> --profile aws-toolkit --region us-east-2`.
- Fix infrastructure issues yourself. Hand app defects to the owning developer.
- **Never delete stacks, buckets or tables to work around a failure** without human approval.

## Cleanup (only on the human's decision)

Run `npx cdk destroy <stacks> --profile aws-toolkit` (approval prompt). Then confirm no retained resources remain (S3 buckets, log groups, DSQL cluster) and list anything left in the deploy report.
