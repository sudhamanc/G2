# Deploy report — add-nrm-simulator-and-billing-bridge

**Stage:** deploy (devops-engineer) · **Env:** dev · **Region:** us-east-2 · **Account:** 203407759531
**Date:** 2026-12-08 · **Profile:** aws-toolkit (FREE plan, ACTIVE)

## 1. The fold (what was merged)

The model-registry was already deployed; its entries live in the live shared
stacks. The billing-bridge worktree's shared stacks carried the billing-bridge
entries but NOT the model-registry entries, so deploying billing-bridge as-is
would have made CFN REMOVE the model-registry entries (drift). Folded first:

- `git merge change/add-model-registry` → merge commit **87419a5**.
- Union resolutions (additive entries kept on BOTH sides):
  - `bin/galaxy.ts`: ModelRegistryStack import + instantiation alongside
    BillingBridge/NrmSimulator (21 stacks).
  - `component-identities-stack.ts`: PUBLISHER_REGISTRY carries BOTH the
    billing-bridge and model-registry entries (nine total incl. cpq-simulator);
    both client-id props + assignments.
  - `identity-stack.ts`: Cedar schema carries BOTH the two billing-instruction
    actions and the five model-registry actions, plus the BillingInstruction +
    ModelProfile/AgentModelBinding/ModelRegistryAudit entity types.
  - `event-hub-stack.ts`: GALAXY_OUTBOX_TABLES gains model_registry_outbox AND
    billing_bridge_outbox (nine tables).
  - tests: merged counts (nine registry entries, nine audience resources), both
    provisioning tests, both Cedar action tests, both teardown blocks.
  - `uv.lock`: members + package blocks unioned; `uv lock` clean (76 pkgs).
  - board messages: 25 id collisions (m-0772..m-0794, m-0816, m-0817) — kept
    ours, renumbered incoming to m-0825..m-0849 with thread refs remapped into
    the new range (the m-0552/m-0553 threads untouched).
- Verified post-merge: `tsc --noEmit` clean; `eslint` clean; jest 25 suites /
  428 tests pass; `cdk synth` clean (nag-clean, DAG) with BOTH enablers'
  entries in the synthesized shared stacks (9 registry entries, 7 Cedar
  actions, 9 outbox tables).

## 2. Stack statuses (all target stacks complete)

| Stack | Status | Note |
|---|---|---|
| Galaxy-dev-ComponentIdentities | UPDATE_COMPLETE | + billing-bridge M2M client (additive) |
| Galaxy-dev-Identity | UPDATE_COMPLETE | + 2 billing Cedar actions (additive) |
| Galaxy-dev-EventHub | UPDATE_COMPLETE | + billing_bridge_outbox (additive) |
| Galaxy-dev-NrmSimulator | CREATE_COMPLETE | new |
| Galaxy-dev-BillingBridge | CREATE_COMPLETE | new (see §6 transient first-deploy failure) |
| Galaxy-dev-ModelRegistry | CREATE_COMPLETE | unchanged (already deployed) |
| Galaxy-dev-ProductCatalog | UPDATE_COMPLETE | dependency side-effect (see §7) |

`cdk diff` on the three shared stacks before deploy: **2 `[+]`** (billing-bridge
M2M client + its export), **16 `[~]`** updates, **0 deletions/replacements** —
purely additive; the model-registry entries were preserved (no drift).

## 3. Endpoints (from infra/cdk-outputs.dev.json)

- **BillingBridge** `ApiEndpoint`: https://3bsu3u1cmb.execute-api.us-east-2.amazonaws.com
  - `IntakeQueueUrl`: https://sqs.us-east-2.amazonaws.com/203407759531/galaxy-dev-billing-bridge-intake
  - `IntakeQueueArn`: arn:aws:sqs:us-east-2:203407759531:galaxy-dev-billing-bridge-intake
  - `SubmitterRoleArn`: arn:aws:iam::203407759531:role/galaxy-dev-billing-bridge-submitter
  - `ApiFunctionRoleArn`: arn:aws:iam::203407759531:role/Galaxy-dev-BillingBridge-BillingBridgeApiFunctionEx-EdU0kqxMTNEX
- **NrmSimulator** `ApiEndpoint`: https://b37pato3ic.execute-api.us-east-2.amazonaws.com
  - `ApiFunctionRoleArn`: arn:aws:iam::203407759531:role/Galaxy-dev-NrmSimulator-NrmSimulatorApiFunctionExec-j1a6XQRxoXjl

## 4. Registry registration (task 10.1)

`scripts/register-nrm-simulator.py` (created for this deploy — the design
referenced it but the build never added it; follows the
`register-inventory-simulator.py` precedent). Idempotent; re-running is a no-op.
It ensures, via the hub management API (the save-time validation + audit path):

1. The registry-namespace API-key secret
   `galaxy/dev/integration-hub/registry/nrm-simulator/api-key` (mirrored from
   the simulator's own `galaxy/dev/nrm-simulator/api-key` — the hub's
   GetSecretValue grant is prefix-scoped to the registry namespace).
2. The four JSONata mappings (created **active**): `startcharge-req`,
   `startcharge-resp`, `stopcharge-req`, `stopcharge-resp` (systemId
   `nrm-simulator`).
3. The registry entry `nrm-simulator` (kind `billing`, mode `simulator`), with
   `startCharge` (callback completion + `/v1/charges/{id}` poll fallback) and
   `stopCharge` (sync).

**Ordering note:** the entry is created BEFORE its mappings — a mapping POST
validates that its systemId is a live entry (`400 UnknownReference` otherwise),
while the entry's operation mapping refs are format-validated at save time and
resolved at call time.

**Verified:** `GET …/integrationSystem?kind=billing` → 200, exactly one entry
`nrm-simulator | kind=billing | mode=simulator |
baseUrl=https://b37pato3ic.execute-api.us-east-2.amazonaws.com`.

**Design deviations (raised on the board, not silently worked around):** the
design › §4.2/§4.3 mapping refs (`nrm/startCharge-req`) and expressions
(`payload.billingAccount.id`) are not valid against the DELIVERED hub — mapping
refs must be kebab-case (`^[a-z][a-z0-9-]{1,62}[a-z0-9]$`) with the
`<systemId>/` part equal to the entry id, and mapping expressions evaluate
against the payload/response ROOT (invoke.py passes `request.payload` / the
response body directly; test_invoke.py `{"state": state, …}`). The script uses
bare kebab-case mapping ids and root-form expressions; the translation intent
is unchanged.

## 5. Smoke results

- **Platform smoke** (`npm run smoke`): **PASS** — health endpoint HTTP 200
  `status:"ok"` opaque version `a77be6daffb69d0b`; event-hub, product-catalog
  and service-catalog unauthenticated probes each → TMF 401 (MissingToken).
- **Billing-bridge auth:** unauthenticated GET on
  `/tmf-api/billingBridgeManagement/v1/billingInstruction` → **401**
  `{code:"401", reason:"MissingToken"}` (deployed + authenticated).
- **Simulator seeded:** `POST /_sim/nrm/seed` → `{seeded:true,
  billingAccounts:2}`; `GET /v1/billingAccounts` (X-Api-Key) → `ba-77`, `ba-88`.
- **Deferred to task 9.3 (real-AWS integration, separate test-engineer
  dispatch):** the full charge-start flow (submit → active → exactly one
  charge; reject-charge-start → fallout; retry → active same key; cancel after
  PONR → charge-stop → stopped; unauthorized → 403; unregistered → 400
  BillingSystemNotRegistered) and the product-catalog billable/non-billable
  product-spec seeding (task 10.1's demo-data step) — these require the
  product-catalog `billable` spec + M2M tokens and are the 9.3 suite's scope.

## 6. Transient first-deploy failure (BillingBridge)

The first `cdk deploy` of the five stacks failed at the BillingBridge
`HubCallerSeed` custom resource (`Integration-hub seed failed`). Diagnosis: the
identical seed Lambda + DSQL cluster succeeded for the HubSeed (inventory-sync)
stack; the `hub_caller` schema has no constraint billing-bridge could trip; the
seed function's env + DSQL grant were correct in the synthesized template. The
failure was a **transient first-deploy propagation race** (IAM role/policy +
DSQL connection on a freshly-created stack; corroborated by a
`CreateLogStream — log group does not exist` CloudTrail entry on the provider
framework function). CloudFormation rolled BillingBridge back automatically;
the shared stacks + NrmSimulator completed. A re-deploy of
`Galaxy-dev-BillingBridge` succeeded (CREATE_COMPLETE, 100s). No stacks were
deleted to work around the failure.

## 7. ProductCatalog side-effect

`Galaxy-dev-ProductCatalog` shows UPDATE_COMPLETE: BillingBridge references
`productCatalog.apiEndpoint` (D12 billability read), so CDK deployed
ProductCatalog as a dependency. Its functions picked up the changed
shared-stack outputs (the ComponentIdentities audience list now includes the
new entries). Benign, completed successfully, and unavoidable given the
cross-stack reference. (ProductCatalog is not a project-management stack.)

## 8. Cost check (idle-cost assessment)

**No hourly-charged service added.** Everything deployed is serverless /
scale-to-zero: Lambda (NrmSimulator API, BillingBridge API + consumer +
sweeper + migration + hub_caller seed), API Gateway HTTP APIs, SQS queue + DLQ,
DSQL (shared cluster — no new cluster), DynamoDB (shared tables), EventBridge
(business bus + Scheduler), Secrets Manager, Cognito, Verified Permissions.
The only standing cost is Secrets Manager secrets (~$1.60/month for the new
secrets: billing-bridge m2m-client-secret, billing-bridge callback-hmac,
nrm-simulator api-key, the two registry-namespace secrets). No NAT, no VPC, no
always-on compute. Free plan respected (no MSK/Kinesis/Neptune/MemoryDB).

## 9. Rollback notes

The change is additive (new stacks + additive shared-stack entries). Rollback =
`cdk destroy Galaxy-dev-BillingBridge Galaxy-dev-NrmSimulator` (removes the two
new stacks) + revert the three additive shared-stack entries (ComponentIdentities
registry, Identity schema actions, EventHub outbox registry) + disable/remove the
`nrm-simulator` registry entry. The `galaxy-dev-billing-bridge-m2m` client + its
Secrets Manager secret are removed with the stack (provisioner Delete is a
no-op — ADR-0004 — so the secret may need manual cleanup). No existing behavior
changes.

## 10. Cleanup command

```bash
cd infra && npx cdk destroy Galaxy-dev-BillingBridge Galaxy-dev-NrmSimulator --profile aws-toolkit
```

## 11. BB-DEV-1 fix redeploy (board m-0857) — 2026-12-08

**Defect:** `infra/bin/galaxy.ts` set the IntegrationHub's `hubAudienceClientIds`
to the inventory-sync client only; the billing-bridge M2M client was omitted, so
its registry read (`GET …/integrationSystem?kind=billing`) was rejected
`401 InvalidAudience` and every charge-start leg 503'd.

**Fix:** appended `componentIdentities.billingBridgeClientId` to
`hubAudienceClientIds` (comma-joined, inventory-sync kept). `cdk synth` nag-clean;
`cdk diff` showed only the RouterFunction's `GALAXY_AUTH_AUDIENCE` /
`GALAXY_HUB_AUDIENCE_CLIENT_IDS` env vars — no replacements or deletions.

**Deploy:** `Galaxy-dev-IntegrationHub` only → `UPDATE_COMPLETE` (2026-12-08T12:54Z).
No other stacks redeployed.

**Verification:** billing-bridge M2M client-credentials token (client
`75iusbfge690luj5mqibeo7jfo`, secret read from Secrets Manager at run time, never
printed) → `GET https://kqq901odkf.execute-api.us-east-2.amazonaws.com/tmf-api/
integrationHubManagement/v5/integrationSystem?kind=billing` → **HTTP 200** with the
`nrm-simulator` registry entry. Full 9.3 suite re-run left to the test-engineer.

## 12. BB-DEV-2 fix redeploy (board m-0865) — 2026-12-08

**Defect:** `infra/lib/product-catalog-stack.ts` set the ProductCatalog's
`GALAXY_AUTH_AUDIENCE` to the PKCE client + the catalog's own M2M client + the
product-ordering M2M client, OMITTING the billing-bridge M2M client. The
billing-bridge's billability read (design D12) is a direct M2M GET to
product-catalog (auth-only, no Cedar), so it was rejected `401 InvalidAudience`
and every charge-start leg 503'd "Product catalog unreachable". Mirrors BB-DEV-1
(the IntegrationHub audience gate, fixed in c684ffe) but for the product-catalog
gate.

**Fix:** added a `billingBridgeM2mClientId` prop to `ProductCatalogStackProps`
and appended it to `GALAXY_AUTH_AUDIENCE`; wired
`componentIdentities.billingBridgeClientId` into the `ProductCatalogStack`
instantiation in `infra/bin/galaxy.ts` (mirroring the existing
`productOrderingM2mClientId` precedent). No Cedar change (reads are auth-only).
`cdk synth` nag-clean; `cdk diff` showed only the ProductCatalogApiFunction's
`GALAXY_AUTH_AUDIENCE` env var — no replacements or deletions.

**Deploy:** `Galaxy-dev-ProductCatalog` only → `UPDATE_COMPLETE`
(2026-12-08). No other stacks redeployed. `cdk-outputs.dev.json` refreshed via
`node scripts/merge-cdk-outputs.mjs` (21 stacks preserved; NOT clobbered by
`--outputs-file`).

**Verification:** billing-bridge M2M client-credentials token (client
`75iusbfge690luj5mqibeo7jfo`, secret read from Secrets Manager at run time, never
printed) → `GET https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com/tmf-api/
productCatalogManagement/v5/productSpecification?limit=1` → **HTTP 200**
(`X-Total-Count: 85`). Was `401 InvalidAudience`. Full 9.3 suite re-run left to
the test-engineer. Commit `d63c0a8`.
