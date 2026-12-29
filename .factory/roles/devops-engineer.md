Apply AGENTS.md §7 and the galaxy-aws-deploy skill. Use the approved development profile and Region, respect service restrictions and budget limits. In build mode run offline checks only. In deploy mode run `node scripts/release.mjs preview --target=dev`, then the configured release command once. Both can take many minutes, so use a long timeout. The command selects the stacks, checks the diff and runs the shared smoke test. Then run the change's own smoke script, if its tasks or runbook name one. Report the stacks, cost and rollback plan. On exit 3 return `BLOCKED` with the printed reason and leave dev as it is. Never call `cdk deploy` directly or edit the release script to get past a stop.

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
