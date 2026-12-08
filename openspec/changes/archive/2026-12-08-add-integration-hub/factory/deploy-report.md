# Deploy report — add-integration-hub (coupled with add-inventory-sync)

Stage: deploy · Agent: devops-engineer · Date: 2026-12-08 · Env: dev (us-east-2, account 203407759531, profile aws-toolkit)

Both changes deployed in one coupled run (the branch carries the cumulative state). This report covers the
integration-hub stacks; the inventory-sync report is alongside it.

## 1. Stack statuses (all healthy — no rollback states)

| Stack | Status | Role |
|---|---|---|
| Galaxy-dev-IntegrationHub | CREATE_COMPLETE | hub API + router + health/delivery sweepers + migrations + correlation/rate-limit tables + OpenAPI bucket |
| Galaxy-dev-IntegrationHubStub | CREATE_COMPLETE | test-scoped stub target (D15) |
| Galaxy-dev-HubSeed | CREATE_COMPLETE | `hub_caller` seed (leaf — depends on IntegrationHub + InventorySync) |
| Galaxy-dev-ComponentIdentities | UPDATE_COMPLETE | additive registry entries (shared) |
| Galaxy-dev-Identity | UPDATE_COMPLETE | additive Cedar actions + integrationEngineer group (shared) |
| Galaxy-dev-EventHub | UPDATE_COMPLETE | additive outbox registry (shared) |

All 18 `Galaxy-dev-*` stacks end CREATE_COMPLETE / UPDATE_COMPLETE.

## 2. Endpoints (from `infra/cdk-outputs.dev.json`)

- IntegrationHub `ApiUrl`: https://kqq901odkf.execute-api.us-east-2.amazonaws.com
- IntegrationHub `OpenApiBucketName`: galaxy-dev-integration-hub-openapi
- IntegrationHubStub `ApiEndpoint`: https://80q2dzaznd.execute-api.us-east-2.amazonaws.com
- IntegrationHubStub `StubSystemId`: integration-hub-stub
- IntegrationHubStub `CallbackSecretArn`: galaxy/dev/integration-hub/registry/integration-hub-stub/callback-hmac

## 3. Deploy fixes made during the run (4 infra defects, all committed)

1. **e70aaab — L1 stage ordering (F-07).** First deploy failed at `AWS::ApiGatewayV2::Stage`:
   "Unable to find Route by key POST /invoke". The `routeThrottles` path builds the `$default` stage as an L1
   `CfnStage` carrying `RouteSettings`; `CreateStage` validates its route keys at creation time, and CFN created
   the stage and the `CfnRoute`s in parallel. Fix: the stack now adds a stage → every-`CfnRoute` dependency after
   `addRoutes`; `GalaxyHttpApi` doc warns future `routeThrottles` consumers; jest pins the `DependsOn`.
2. **ea4023f — DSQL index sort order.** Migrations custom resource failed: psycopg
   `FeatureNotSupported: specifying sort order not supported for index keys` on `0008`/`0011`
   (`created_at DESC`). DSQL rejects a sort order on index keys; the ascending B-tree still serves
   `ORDER BY created_at DESC` via backward scan. Fixed the bundled copies. **Source-of-truth copies in
   `services/integration-hub/migrations/` are outside devops write scope and still carry `DESC` — the parity test
   is red until backend-developer applies the identical change (board red-flag m-0756).**
3. **fa493a3 — Cedar statement balance.** `InventorySubmitUpdate` CfnPolicy failed Verified Permissions validation
   ("Failed to validate policy body"): an unbalanced `)` after the submitter client id (final paren depth -1).
   Removed the stray paren; jest now guards paren balance on all three Cedar statements.
4. **d4dedaa — dynamodb:Scan grant.** Inventory-simulator `/reset` → `store.delete_all()` 500'd with
   `AccessDeniedException` on `dynamodb:Scan` (the m-0015 missing-verb class). The run state spans many partition
   keys, so reset genuinely scans; added `dynamodb:Scan` to the simulator role's scoped grant; jest pins it.

## 4. Seam flip (task 10.3, D16) — applied and verified

`GALAXY_HUB_SEAM='http'` + `GALAXY_HUB_URL` = the IntegrationHub `ApiUrl` output, set on all three deployed
InventorySync functions (API, consumer, sweeper). Verified from the live Lambda config:

- `Galaxy-dev-InventorySync-InventorySyncApiFunction…`: `SEAM=http`, `URL=https://kqq901odkf.execute-api.us-east-2.amazonaws.com`
- `Galaxy-dev-InventorySync-InventorySyncConsumerFunc…`: `SEAM=http`, same URL
- `Galaxy-dev-InventorySync-InventorySyncSweeperFunct…`: `SEAM=http`, same URL

The dispatch adapter (`HttpHubSeam`) now points at the real hub, not the stub. Reversible: flip
`GALAXY_HUB_SEAM` back to `'stub'` and redeploy.

## 5. Smoke + real-AWS legs

- `npm run smoke`: green (event-hub / product-catalog / service-catalog unauthenticated → TMF 401).
- Real-AWS suite `tests/integration/test_inventory_sync_dev.py` (task 9.3): **5 passed / 9 failed**. The 9 failures
  are a **test-harness bug**, not a deploy defect: `_get_instruction` returns `is_call`'s 3-tuple
  `(status, body, headers)` while callers unpack 2 (`ValueError: too many values to unpack`). This is in `tests/`
  (test-engineer scope) — flagged, not fixed here. An earlier transient `503 DeliveryActivationTimeout` on
  event-hub listener registration did not recur on re-run.
- Integration-hub real-AWS suite (task 8.4, `test_integration_hub_dev.py`) does not exist yet (test-engineer task,
  runs after 10.1); the runbook §3l smoke legs are the deploy-stage verification.

## 6. Cost check

No hourly- or idle-charged service added. All new resources are serverless / scale-to-zero (Lambda, API Gateway
HTTP, DynamoDB on-demand, SQS, EventBridge, S3, Secrets Manager). The handful of new Secrets Manager secrets are
~$0.40/month each.

## 7. Rollback notes

- CloudFormation rolled back the two failed CREATEs automatically; nothing was left in a rollback state.
- Cleanup (human decision only): `npx cdk destroy Galaxy-dev-HubSeed Galaxy-dev-IntegrationHubStub Galaxy-dev-IntegrationHub --profile aws-toolkit`.
  The `hub_caller` seed and hub-managed registry secrets are removed with the stacks; the inventory-sync receiver
  secret lives in the InventorySync stack (see that report).

## 8. Tasks ticked

- 10.1 (preflight + deploy Identity/IntegrationHub/IntegrationHubStub) — done.
- 10.2 (smoke + cost check) — done.
- 10.3 (D16 seam flip) — done (see §4).
## 9. Surgical hub-router redeploy — IH-8.4-2 fix live (2026-12-08)

The IH-8.4-2 fix (commit `e4e85ba`, `services/integration-hub/src/integration_hub/{registry.py,repository.py}`:
`create_system` revives a soft-deleted row instead of 409) was committed but not live — the deployed router
Lambda still ran the pre-fix bundle (board m-0766). Redeployed surgically; no `cdk deploy`, no other function
or stack touched.

**Redeploy**

- Bundle rebuilt on the host with the exact `UvLocalBundling` recipe (`uv export --frozen --no-emit-project
  --no-hashes --no-dev`, editable lines dropped, `uv pip install --target` manylinux aarch64 wheels for
  Python 3.13, then `src/` of the service + `packages/py-common` + `packages/fulfillment-dsl`).
- Bundle verified complete: `integration_hub/repository.py` in the asset contains the revive branch
  (`deleted_at set — revive, not insert`); source trees diff-clean against the worktree.
- `aws lambda update-function-code` on `Galaxy-dev-IntegrationHub-RouterFunction6AC6EF3B-bR6YqiHaf3Nn`
  (Galaxy-dev-IntegrationHub stack): **Successful**, state Active.
- CodeSha256 `WQiN2hrzQA0HJ9kvDk+e8gHO6A3v4g040CvUpZQ8D54=` — matches the local zip's SHA-256 exactly
  (previous: `kPUuF1JM4Ge8bZfzBSm/9d1SPhzjvdKQo+peAfOFkRM=`).

**IH-8.4-2 verification (live, throwaway system `ih842-verify-1796706265`)**

Against the management API (`…/tmf-api/integrationHubManagement/v5`, `galaxy-admin` JWT), with placeholder
secrets in the hub-managed namespace:

1. `POST /integrationSystem` → **201** (created, version 1).
2. `DELETE /integrationSystem/<id>` → **204** (soft-delete).
3. `GET /integrationSystem/<id>` → **404** (no live entry).
4. `POST /integrationSystem` again with the **same id** → **201** — revived, **not 409**. IH-8.4-2 live.
5. Read-back: name replaced with the revived payload, `version: 3`, `healthStatus: "unknown"` — matches the
   unit-test expectations (content replaced wholesale, health reset, version incremented).

**Cleanup:** the throwaway entry was soft-deleted (204) and both placeholder Secrets Manager secrets
(`…/registry/ih842-verify-1796706265/{api-key,callback-hmac}`) scheduled for deletion (7-day recovery window).
No other resources touched; no idle-cost impact.
