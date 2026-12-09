# Deploy report — add-event-hub (Galaxy-dev-EventHub, dev / us-east-2)

Deployed by the factory (the devops-engineer dispatch crashed on a model-infrastructure
error mid-stage; the factory took over the deploy and drove it to a green demo). Profile
`aws-toolkit`, region `us-east-2`. The human pre-approved all `cdk deploy` calls and decided
to **keep** the dev resources.

## 9.1 Preflight

- Credentials valid (`aws sts get-caller-identity` succeeded throughout; no `aws login` needed).
- `npm run infra:check` green before deploy: all 11 workspaces lint/typecheck/test pass,
  `cdk synth` cdk-nag clean (0 findings), 19 event-hub jest stack tests pass.
- EventBridge custom-bus + EventBridge Scheduler available on the account plan (the stack
  deployed and the rate(1 minute) sweeper schedule was created — no §7 deviation, no ADR needed).
- Identity stack still deployed (the event-hub stack consumes its Cognito pool + Cedar policy
  store cross-stack).

## 9.2 Deploy

`cdk deploy Galaxy-dev-EventHub --profile aws-toolkit --require-approval never --no-rollback --context env=dev`
→ **UPDATE_COMPLETE**. `galaxy_common.db.migrate` applied migrations 0001–0008 on first real use
(`event_subscription` with the `active_consumer_guard` column + `uk_event_subscription_active_consumer`
unique index, `event_redrive_audit`, `event_sweep_state`, `demo_outbox`); the seed custom resources
ran (eventOperator role + Cognito group, demo_outbox). A re-deploy with no changes reports "no changes".

### Endpoints

| Resource | Value |
|---|---|
| Event-hub API | https://aewequ8r24.execute-api.us-east-2.amazonaws.com (base `/tmf-api/event/v4`) |
| EventBridge bus | `galaxy-events` |
| Dedupe table | `galaxy-event-dedupe` |
| Demo faults table | `galaxy-event-demo-faults` |
| Demo publisher | `Galaxy-dev-EventHub-DemoPublisherFunction1004C6CF-syK8U8E92Lq8` |
| Demo consumer | `Galaxy-dev-EventHub-DemoConsumerFunction154D010A-2PBNrVWq7kxm` |
| Sweeper | `Galaxy-dev-EventHub-EventHubSweeperFunction489F8F8-I9Pzz1O9cb41` |
| Identity API / M2M client / policy store | https://lpwzfz7vsk.execute-api.us-east-2.amazonaws.com / `40gr9t0cb1pm9qd8isaa6s89t2` / `BjbiNEaHgmrgYgNCMyegvf` |

`infra/cdk-outputs.dev.json` carries both `Galaxy-dev-Identity` and `Galaxy-dev-EventHub` keys
(the integration suites read it).

## 9.3 Smoke + demo + Cedar proofs

- **Smoke** (`npm run smoke`): health endpoint HTTP 200 `ok`; unauthenticated hub call
  `GET /tmf-api/event/v4/hub` → TMF-shaped **401** (`code=401 reason=MissingToken`). ✓
- **Demo** (`scripts/demo-event-hub.py`, Act-4 story) — **full pass**:
  register listener (idempotent reuse) → publish a matching event as `urn:galaxy:demo` →
  consumer processes it (delivery confirmed via consumer logs) → poison the consumer (fault flag)
  → 5 failed receives (~293 s at the 60 s visibility timeout) → dead-letter → inspect the
  dead-letter → delete the fault flag → redrive → reprocessed with no double effect →
  dedupe-skip proof on redelivery → sweeper-demo recovery (row left unpublished, the scheduled
  sweeper republished it, consumer processed it) → unauthenticated **401** → unbound-source
  publish **403**.
- **Cedar decisions proven on the deployed store**: the operator (eventOperator) may register /
  redrive; the demo M2M client may publish bound to `demo` (D10); a publish claiming a source the
  demo client is not bound to (`product-ordering`) → **403** (D10 fail-closed). The
  real-DSQL guard-collision check (rc-3): a duplicate active registration is rejected by the
  `uk_event_subscription_active_consumer` unique index (UniqueViolation → 409), not an OCC retry
  storm — confirmed by the idempotent re-register path returning the existing listener.

## Deploy-smoke defects found and fixed (the m-0015 class)

Every one of these is invisible to the moto/fake-based unit + contract suites and surfaced only
against real AWS during this deploy. Each was fixed, re-gated (ruff / mypy --strict / pytest /
jest / cdk-nag) and redeployed:

1. **SQS `CreateQueue` tag parameter casing** (`deps.py`): the adapter passed `Tags`; the SQS API
   takes lowercase `tags` → `ParamValidationError` → 500.
2. **Missing `sqs:TagQueue` grant** (`event-hub-stack.ts`): create-with-tags needs it (rc-5 had
   over-removed it on a flawed "no explicit call" audit).
3. **`_ensure_queue` did not handle `QueueAlreadyExists`** (`provisioning.py`): the demo-consumer's
   delivery queue + DLQ are pre-provisioned by the stack (task 6.2); CreateQueue with a different
   attribute/tag set raises `QueueAlreadyExists` rather than returning the URL. Now resolved via
   `GetQueueUrl` and accepted as-is (not hub-owned → verify-don't-mutate path).
4. **EventBridge adapter called a non-existent `create_rule`** (`deps.py`): boto3 EventBridge has
   `put_rule` (upserts the rule, no Targets) + `put_targets` (attaches the target). Rewritten.
5. **`put_rule` `Tags` shape** (`deps.py`): EventBridge takes `Tags` as a list of `{Key, Value}`
   maps, not a dict (SQS takes a dict — the two APIs differ).
6. **Missing `events:TagResource` + `events:PutTargets`; TagResource ARN form** (`event-hub-stack.ts`):
   create-with-tags needs `TagResource`; the target needs `PutTargets`; and a rule on a custom bus
   is referenced by TagResource as `rule/<bus-name>/<rule-name>` (CreateRule/Describe/Disable use
   `rule/<rule-name>`) — both ARN forms are now granted, scoped to the hub's own rules.
7. **`events:CreateRule` is not a real action** (`event-hub-stack.ts`): the EventBridge API is
   `PutRule`; the grant is now `events:PutRule`.
8. **Demo consumer's DynamoDB dedupe claim** (`deps.py`): `get_ddb()` returned a boto3 *client*
   (requires hand-built AttributeValue dicts) but the consumer passes raw Python values. Added a
   `Boto3DdbClient` adapter over a boto3 *resource* (serializes raw values), matching the test
   fake's interface.

Plus one demo-tooling fix (`scripts/demo-event-hub.py`): the consumer uses a **custom** CloudWatch
log group (GalaxyPythonFunction), not `/aws/lambda/<fn>`, so the demo now resolves the real log
group; and the event-id `filterPattern` is quoted (CloudWatch tokenizes a bare hyphenated UUID to
zero matches).

**Follow-up (test hardening):** the fake-based unit + contract suites cannot catch this class
(adapter ↔ real boto3 API mismatches). The real-AWS integration suite (task 7.3) and the demo are
the safety net; a regression test that exercises the adapters against the real boto3 API surface
should be added so these are caught pre-deploy in future.