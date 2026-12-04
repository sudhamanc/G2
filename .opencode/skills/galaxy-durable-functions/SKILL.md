---
name: Galaxy Lambda Durable Functions
description: Rules and doc links for writing, testing and deploying AWS Lambda Durable Functions (Python) in Galaxy. Covers the replay model, steps, waits and callbacks, sagas, invocation, permissions and local testing. Load before writing or reviewing any durable workflow code.
---

# Lambda Durable Functions in Galaxy

Durable functions are Lambda functions that checkpoint progress. They run multi-step workflows for up to **one year**, and suspend without compute charges during waits and callbacks. Galaxy runs **one execution per plan item** (see `galaxy-orchestration`). Never run a whole order as one execution.

## Read the docs before writing SDK calls

Do not write SDK method signatures, configuration objects or IaC properties from memory. Read the relevant page first. API names differ between languages; we use **Python**.

- SDK guide: https://docs.aws.amazon.com/durable-execution/
  - Key concepts: https://docs.aws.amazon.com/durable-execution/getting-started/key-concepts/
  - Steps: https://docs.aws.amazon.com/durable-execution/sdk-reference/operations/step/
  - Waits: https://docs.aws.amazon.com/durable-execution/sdk-reference/operations/wait/
  - Wait for condition (polling): https://docs.aws.amazon.com/durable-execution/sdk-reference/operations/wait-for-condition/
  - Callbacks: https://docs.aws.amazon.com/durable-execution/sdk-reference/operations/callback/
  - Invoke: https://docs.aws.amazon.com/durable-execution/sdk-reference/operations/invoke/
  - Parallel / Map: https://docs.aws.amazon.com/durable-execution/sdk-reference/operations/parallel/ and https://docs.aws.amazon.com/durable-execution/sdk-reference/operations/map/
  - Child contexts: https://docs.aws.amazon.com/durable-execution/sdk-reference/operations/child-context/
  - Errors and retries: https://docs.aws.amazon.com/durable-execution/sdk-reference/error-handling/errors/ and https://docs.aws.amazon.com/durable-execution/sdk-reference/error-handling/retries/
  - Python guide: https://docs.aws.amazon.com/durable-execution/sdk-reference/languages/python/
  - Testing: https://docs.aws.amazon.com/durable-execution/testing/ (authoring: https://docs.aws.amazon.com/durable-execution/testing/authoring/)
  - Best practices: https://docs.aws.amazon.com/durable-execution/patterns/best-practices/
- Lambda side: https://docs.aws.amazon.com/lambda/latest/dg/durable-functions.html
  - IaC (CDK/CloudFormation): https://docs.aws.amazon.com/lambda/latest/dg/durable-getting-started-iac.html
  - Invoking: https://docs.aws.amazon.com/lambda/latest/dg/durable-invoking.html
  - Security and permissions: https://docs.aws.amazon.com/lambda/latest/dg/durable-security.html
  - Monitoring and history: https://docs.aws.amazon.com/lambda/latest/dg/durable-monitoring.html

If the docs and the installed SDK disagree, trust the installed SDK source and record the discrepancy in your handoff.

## Lambda rules

1. **Durable execution is enabled only when a function is created.** It cannot be added to an existing function, so create a new function with the durable configuration.
2. **Wrap the handler with the SDK** (`@durable_execution` in Python). A plain handler deployed as durable fails every execution.
3. **Invoke with a qualified ARN** (alias `live`, a version or `$LATEST`). Unqualified names fail.
4. **Execution role:**
   - the execution role needs `AWSLambdaBasicDurableExecutionRolePolicy`;
   - durable invokes need `lambda:InvokeFunction` on the target;
   - whatever completes callbacks (integration hub, coordinator, Studio actions) needs `lambda:SendDurableExecutionCallbackSuccess` and `lambda:SendDurableExecutionCallbackFailure`.
5. **Sync, event source mapping or function-URL invocation** requires the durable `ExecutionTimeout` to be ≤ 1800 s. Plan items are started **asynchronously**, which allows long executions.

## Replay model rules

The handler re-runs from the beginning after every wait, failure or resume. Completed operations return their checkpointed results.

1. Code **outside steps must be deterministic**. Timestamps, random values, UUIDs, API calls and database queries go in a step.
2. **Never call durable operations inside a step.** Use a child context to group operations.
3. Closure mutations inside steps are lost on replay. **Return values from steps.**
4. Side effects outside steps repeat on every replay. Use the replay-aware context logger.
5. **Never sleep.** Use a durable wait or callback.
6. External completion (a system callback or human action) uses **wait for callback**. Use wait for condition only when the system can only be polled.
7. **Sagas:** run compensations as **named steps, in reverse order**, from the `except` block around the forward steps.
8. Steps default to **at-least-once** per retry. For non-idempotent calls, use an idempotency key (Galaxy default: `<planItemId>-a<attempt>`), or at-most-once with retries disabled.
9. Name every operation. Tests look operations up by name.

## Security

- Step results and callback payloads are checkpointed. **Never return secrets, credentials or PII from steps.** Fetch them inside steps from Secrets Manager or SSM and return references.
- Validate event payloads at the handler entry and validate callback payloads, since they come from external systems.
- Encrypt the function's log group with KMS. No `DEBUG` logging outside local development.

## Testing

Use the SDK's local test runner for unit tests, and the cloud runner for integration tests. Cover:
- the happy path;
- replay after each wait;
- callback success, failure and timeout;
- retry exhaustion leading to fallout;
- compensation order;
- control callbacks (cancel, amend, retry, skip);
- the rollover guard.

## Troubleshooting

Diagnosis is read-only: `aws lambda get-durable-execution` and `aws lambda get-durable-execution-history` (with `--profile aws-toolkit --region us-east-2`). Never stop an execution or change its state without human approval.
