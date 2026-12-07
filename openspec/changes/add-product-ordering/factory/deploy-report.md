# Deploy report — add-product-ordering (stage: deploy)

- **Date:** 2026-12-07 · **Account:** 203407759531 · **Region:** us-east-2 · **Profile:** `aws-toolkit`
- **Change:** `add-product-ordering` · **Tasks:** 10.1 (deploy) + 10.2 (smoke)
- **Verdict:** PASS — all six stacks healthy, outputs present, re-deploy is a no-op, reseed creates no duplicates, and the task-10.2 smoke passed **12/12** legs.

## 1. Stacks and status

| Stack | Status | Nature |
|---|---|---|
| `Galaxy-dev-ComponentIdentities` | UPDATE_COMPLETE | additive — `product-ordering` M2M entry (`galaxy-dev-product-ordering-m2m`, secret `galaxy/dev/product-ordering/m2m-client-secret`) |
| `Galaxy-dev-Identity` | UPDATE_COMPLETE | additive — Cedar action `manageProductOrder` |
| `Galaxy-dev-EventHub` | UPDATE_COMPLETE | additive — `product_ordering_outbox` in the sweeper registry; carries the m-0044/m-0045/m-0046 listener-delivery fixes (Migration Plan step 0) |
| `Galaxy-dev-ProductCatalog` | UPDATE_COMPLETE | additive — `GALAXY_AUTH_AUDIENCE` gains the product-ordering M2M client id (D4/ADR-0009) |
| `Galaxy-dev-CpqSimulator` | UPDATE_COMPLETE | re-deployed first to carry the m-0280 fix (dce4e9e) |
| `Galaxy-dev-ProductOrdering` | **CREATE_COMPLETE** | **new** — HTTP API + router Lambda + SQS intake queue + DLQ + consumer Lambda + DSQL migrations + Cedar policies |

Deploy order followed: ComponentIdentities → Identity → EventHub → ProductCatalog → CpqSimulator → ProductOrdering.

## 2. Endpoints and URLs (from `infra/cdk-outputs.dev.json`)

| Component | Endpoint |
|---|---|
| ProductOrdering API | `https://2mqr2tfovf.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/productOrderingManagement/v5`) |
| ProductOrdering intake queue | `galaxy-dev-product-ordering-intake` (+ DLQ) |
| ProductCatalog API | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` |
| CpqSimulator API | `https://tqwg6ahlk2.execute-api.us-east-2.amazonaws.com` (`/_sim/cpq`) |
| EventHub API | `https://aewequ8r24.execute-api.us-east-2.amazonaws.com` (bus `galaxy-events`) |
| Identity | user pool `us-east-2_3BBv9iAnf`, domain `galaxy-dev-users`, policy store `BjbiNEaHgmrgYgNCMyegvf` |

Task-10.1 required outputs **present**: `ApiEndpoint`, `IntakeQueueUrl`, `IntakeQueueArn` ✓.

## 3. Deploy notes

- **First ProductOrdering deploy failed** (`CREATE_FAILED`): the IAM policy for the imported CPQ-simulator role collided on its physical name — CDK names an imported-role grant policy after its logical id, and `CpqSimulatorApiFunctionRolePolicy0EAF38F3` was already managed by `Galaxy-dev-OrderIntakeStub`. **Fixed** by renaming the imported role's construct id (commit `83dd830`); the mechanism is unchanged (`fromRoleArn` + `grantSendMessages`, T-17/AR-1). Redeploy succeeded.
- **Migration custom resource** `CREATE_COMPLETE` (six tables + outbox + async indexes, idempotent via the `schema_migrations` ledger).
- **Re-deploy is a no-op:** `cdk diff` across all six stacks → *no differences*.
- **Reseeding creates no duplicates:** re-invoking the migration function returned `{"status":"migrated","applied":0}` — every version already applied, nothing re-created.

## 4. Smoke results (task 10.2 — design › Migration Plan step 6)

Script: `factory/smoke-product-ordering.py` · run `1796611598` · **12/12 legs passed**.

| Leg | Result |
|---|---|
| 1 unauth create → TMF 401 | PASS |
| 2a CPQ-simulator M2M `happy` → 201 `acknowledged` | PASS |
| 2b order readback (state `acknowledged`, 3 places) | PASS |
| 2c `ProductOrderCreateEvent` on the `component=product-ordering` listener | PASS |
| 3a duplicate `Idempotency-Key` → original result, one order | PASS |
| 3b simulator duplicate-submission → original order | PASS |
| 4 async duplicate `externalId` → no second order | PASS |
| 5 item citing a `draft` version → 400 naming the item | PASS |
| 6 cancel `acknowledged` order → `cancelled` + cancellation events | PASS |
| 7 catalog unavailable → 503 `CatalogUnavailable`, same-key retry → exactly one order | PASS |
| 8a status report → `inProgress` + one state-change event | PASS |
| 8b redelivered report → no change, no second event | PASS |

**Note on leg 2c:** the first smoke attempt missed the create event because the EventBridge listener rule had been created seconds earlier and had not yet propagated when the event fired. With the rule stable, delivery is reliable (confirmed by a direct `put-events` probe and by this run).

## 5. Resources created (ProductOrdering stack)

API Gateway HTTP API + stage + routes · 4 Lambda functions (API router, intake consumer, migration, provider framework) · SQS intake queue + DLQ + queue policy + event-source mapping · DSQL tables (orders, items, relationships, revisions, cancellations, outbox) + async indexes on the shared cluster · 2 Verified Permissions policies (`orderIntakeProductOrder`, `productOrderingPublishBinding`) · CloudWatch log groups (14-day retention) · least-privilege IAM roles/policies. Additive config in the four existing stacks as listed in §1.

## 6. Idle-cost assessment

- **No hourly-charged service added.** Verified: no EC2/ECS/EKS/RDS/ElastiCache/MSK/Kinesis/NAT/VPC/LoadBalancer resource types across all six stacks.
- **One Secrets Manager secret:** `galaxy/dev/product-ordering/m2m-client-secret` (~$0.40/month).
- Everything else is scale-to-zero / pay-per-request (Lambda, API Gateway HTTP API, SQS, EventBridge, DSQL requests, CloudWatch) within the Free-plan envelope.

## 7. Rollback notes

- **Primary rollback:** `cdk destroy Galaxy-dev-ProductOrdering` removes the new stack. The four additive entries (ComponentIdentities, Identity, EventHub, ProductCatalog) are config-only and harmless to leave; reverting them would mean re-deploying those stacks without the product-ordering entries.
- The dedicated M2M client + secret are **retained after destroy** (the provisioner's Delete is a no-op) — remove explicitly per the teardown runbook if desired.
- No data migration exists to reverse; the order tables are new and nothing else reads them yet.

## 8. Cleanup command

```
npx cdk destroy Galaxy-dev-ProductOrdering --profile aws-toolkit
```

(Plus, only if the additive entries are to be reverted: re-deploy `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-Identity`, `Galaxy-dev-EventHub`, `Galaxy-dev-ProductCatalog` without the product-ordering entries. The M2M secret is retained after destroy and removed explicitly per the teardown runbook.)
