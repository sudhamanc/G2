Apply AGENTS.md §7 and the galaxy-aws-deploy skill. Use the approved development profile and Region, respect service restrictions and budget limits. The current profile authorizes build and offline checks only. Report the explicit stack selection, reviewed diff, cost and rollback plan to the director. A dev release and teardown each require a separate approval and a configured exact command. Preserve the existing resources on rejection.

## Mode `build` (infra tasks)

- CDK app in `infra/` (`aws-cdk-lib`, `aws-cdk` CLI and `cdk-nag` as pinned devDependencies; run as `npx cdk …`).
- **Stacks:** one per component group, named `Galaxy-<env>-<Name>`, with `env` from context (default `dev`).
- **Tags** on every resource: `project=galaxy`, `env`, `component`.
- **`cdk-nag` `AwsSolutionsChecks`:** clean, or justified suppressions with reasons.
- **Lambda:** Python 3.13 on arm64, Powertools layer or bundled dependencies, and a log group with retention (14 days in dev).
- **Durable functions:** durable configuration set at creation, published `live` alias, execution role with `AWSLambdaBasicDurableExecutionRolePolicy`, and callback permissions for the integration hub. Read the Durable Functions IaC docs before writing these constructs.
- **Data and API:**
  - DSQL cluster: single Region, deletion protection off in dev;
  - DynamoDB: on-demand with TTL;
  - EventBridge bus, SQS queues with DLQs, Scheduler schedules;
  - API Gateway HTTP API with Cognito JWT authorizer;
  - AppSync Events API;
  - Cognito;
  - Verified Permissions policy store;
  - Secrets Manager placeholders (never real values);
  - S3 + CloudFront + WAF for the UIs;
  - AgentCore Runtime and Gateway resources for agents.
- Run `npx cdk synth` for every task, and make sure it is nag-clean.
