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

## 3b. Identity stack — migrations before seed (add-identity-access, ICA-02)

`Galaxy-dev-Identity` consumes the Foundation outputs (DSQL cluster endpoint,
cluster ARN, idempotency table), so deploy it **after** `Galaxy-dev-Foundation`:

```bash
npx cdk deploy Galaxy-dev-Foundation Galaxy-dev-Identity --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**There is no manual migration step.** The stack applies the `identity_*` DSQL
migrations itself, in order, during the deploy:

1. The `Custom::GalaxyMigrations` custom resource (`infra/lambda/migrations/`)
   runs the bundled migrations — byte-identical copies of
   `services/identity-access/migrations/`, with the parity enforced by a unit
   test — against the shared DSQL cluster. Each migration is applied once and
   recorded in the `schema_migrations` ledger table; re-runs are no-ops. The
   runner mirrors `galaxy_common.db.migrate`'s semantics (one DDL per
   transaction, `CREATE INDEX ASYNC` jobs waited on via `sys.wait_for_job`)
   without importing py-common.
2. The `Custom::GalaxySeed` custom resource carries an explicit CloudFormation
   dependency on the migration resource: CFN does not start seeding until the
   tables exist (the seed inserts `identity_*` rows but creates no tables).

**Proving the ordering (task 9.2).** On a fresh cluster — or after dropping the
`identity_*` tables and the `schema_migrations` ledger:

1. `npx cdk deploy Galaxy-dev-Identity --profile aws-toolkit` — must succeed;
2. the migration Lambda's log group (`MigrationFunction`) shows
   `migrations applied: 12` (or fewer on a re-run, 0 when up to date);
3. the seed completes and the stack outputs include `IdentityApiUrl`;
4. re-run the same deploy — it must report **no changes** (the migration
   resource is not re-invoked without property changes; the seed is idempotent).

If the migration resource fails, CloudFormation rolls back the stack
automatically. Diagnose with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-Identity \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped. Never drop tables to "fix" a failed migration without
human approval.

## 3c. Web client OAuth config — do not wipe (defect test-cld-2 / board m-0017)

The PKCE public client `galaxy-dev-web` must keep its **live OAuth config**:
`AllowedOAuthFlows=[code]`, `AllowedOAuthScopes=[openid,email,profile]`,
`CallbackURLs=[https://galaxy-dev.example.com/oauth2/idpresponse]`,
`AllowedOAuthFlowsUserPoolClient=true`. The hosted-UI authorization-code + PKCE
sign-in (and the Playwright e2e, task 7.3) cannot start without it.

**Root cause of the drift:** a runtime
`aws cognito-idp update-user-pool-client` call made to enable
`ALLOW_USER_PASSWORD_AUTH` for the demo reset the OAuth fields to null (Cognito
drops the OAuth config when the update does not carry `AllowedOAuthFlowsUserPoolClient`
and the flows/scopes/callbacks). CloudFormation only re-applies a resource when
the resource's properties change **between template versions**, so a later
deploy that touched other resources (e.g. an IAM grant) left the drifted client
untouched.

**Durable fix (applied):**
1. The full OAuth config is re-applied to the live client via the CLI (keeps the
   existing `ClientId` — a force-replace would mint a new id and break the
   deployed SPA config, the e2e, and `cdk-outputs.dev.json`).
2. `ALLOW_USER_PASSWORD_AUTH` is now codified in the CDK template
   (`infra/lib/identity-stack.ts`, `authFlows: { userPassword: true,
   userSrp: true }`), so the template — not an ad-hoc CLI call — is the single
   source of truth for `ExplicitAuthFlows` and a future `cdk deploy` cannot wipe
   it.

**Verify after any change to the client:**

```bash
USER_POOL_ID=<UserPoolId output>; CLIENT_ID=<UserPoolClientId output>
aws cognito-idp describe-user-pool-client \
  --user-pool-id "$USER_POOL_ID" --client-id "$CLIENT_ID" \
  --profile aws-toolkit --region us-east-2 \
  --query 'UserPoolClient.{Flows:AllowedOAuthFlows,Scopes:AllowedOAuthScopes,Callbacks:CallbackURLs,OAuthOn:AllowedOAuthFlowsUserPoolClient,AuthFlows:ExplicitAuthFlows}'
```

Expect `Flows=[code]`, `Scopes=[openid,email,profile]`, `Callbacks` non-empty,
`OAuthOn=true`, and `AuthFlows` containing all three `ALLOW_*` flows. If the
OAuth fields are ever null again, re-apply with:

```bash
aws cognito-idp update-user-pool-client \
  --user-pool-id "$USER_POOL_ID" --client-id "$CLIENT_ID" \
  --allowed-o-auth-flows code \
  --allowed-o-auth-scopes openid email profile \
  --callback-urls https://galaxy-dev.example.com/oauth2/idpresponse \
  --allowed-o-auth-flows-user-pool-client \
  --explicit-auth-flows ALLOW_USER_PASSWORD_AUTH ALLOW_USER_SRP_AUTH ALLOW_REFRESH_TOKEN_AUTH \
  --profile aws-toolkit --region us-east-2
```

## 3d. Component-identities stack — deploy (ADR-0004, add-product-catalog deploy-fix)

`Galaxy-dev-ComponentIdentities` is the publisher-identity registry
(ADR-0004, amending ADR-0003). It breaks the EventHub↔ProductCatalog M2M
audience cycle (board m-0076): the hub's `GALAXY_AUTH_AUDIENCE` must list each
component publisher's dedicated M2M client id, but a component stack cannot be
a dependency of the hub it publishes to (ProductCatalog already depends on
EventHub for the publish URL). This stack is deployed **after Identity and
before EventHub**; it depends only on Identity (user pool id/arn). Full deploy
order: Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog
→ ServiceCatalog (§3g) → CpqSimulator / OrderIntakeStub (§3h) →
ProductOrdering (§3i) → ServiceOrdering (§3j) → PartySimulator / PartyAccount (§3k) →
IntegrationHub / IntegrationHubStub (§3l) → InventorySimulator / InventorySync (§3m).

It reuses the delivered `infra/lambda/m2m-provisioner` asset (get-or-create by
client name) to provision each registry entry's dedicated confidential M2M
publisher client + its secret written **straight to Secrets Manager** (never in
CloudFormation state; only the client id is returned). The registry initially
has one entry — `product-catalog` (`galaxy-dev-product-catalog-m2m`, secret
`galaxy/dev/product-catalog/m2m-client-secret`); future publishers add one
entry. The provisioner is get-or-create, so it **adopts** an already-deployed
client + secret (no duplicate, no regeneration); removing a component's old M2M
custom resource does not delete them (Delete is a no-op, TM-06/T-21).

```bash
npx cdk deploy Galaxy-dev-ComponentIdentities --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

Verify: the stack outputs include `PublisherClientIds` (the component→client-id
map) and `ComponentM2mClientIdList` (comma-joined ids, folded into EventHub's
`GALAXY_AUTH_AUDIENCE`); a re-deploy reports **no changes**.

## 3e. Event-hub stack — deploy (add-event-hub)

`Galaxy-dev-EventHub` consumes the Foundation outputs (DSQL cluster,
idempotency table), the Identity outputs (policy store, user pool, M2M
client) and the ComponentIdentities output (`ComponentM2mClientIdList`, folded
into the hub's `GALAXY_AUTH_AUDIENCE` — ADR-0004), so deploy it **after** all
three:

```bash
npx cdk deploy Galaxy-dev-EventHub --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

Same migrations-before-seed pattern as §3b: the stack applies the hub's DSQL
migrations (`event_subscription`, `event_redrive_audit`, `event_sweep_state` +
async indexes, and the `demo_outbox` table) itself during the deploy
(`Custom::GalaxyEventHubMigrations`, byte-identical copies of
`services/event-hub/migrations/` + `outbox/` with parity enforced by a unit
test; re-runs are no-ops), and the seed custom resource (the `eventOperator`
system role row in `identity_role`) carries an explicit dependency on it. The
`eventOperator` Cognito group and the two **additive** Cedar policies
(`name/eventOperatorHubAccess`, `name/demoPublishBinding`) are created by the
stack in the existing policy store — no existing identity-access policy
changes.

Verify: the stack outputs include `EventHubApiUrl`, `DemoPublisherFunctionName`,
`DemoConsumerFunctionName`, `DemoFaultsTableName`; a re-deploy with no changes
reports **no changes** and the seeds create no duplicates.

**Fix-event-hub-followups redeploy (additive).** The EventHub redeploy for
`fix-event-hub-followups` adds the shared activation probe queue
`galaxy-eventhub-_probe` (CFN-managed, 300 s retention, no DLQ) and two API
function env vars (`GALAXY_EVENTHUB_ACTIVATION_BUDGET_S`,
`GALAXY_EVENTHUB_PROBE_QUEUE`); registration is now acknowledged only when
delivery is verified active, unregister **removes** the bus rule instead of
disabling it, and the sweeper reconciles orphaned `galaxy-eventhub-*` rules on
every run. Existing registrations keep their rules and keep receiving events
(no re-registration needed for delivery — design › Migration Plan step 2);
the activation guarantee covers registrations acknowledged after this change.

Then smoke and demo (deploy task 9.3): `npm run smoke` now includes an
unauthenticated event-hub probe (expects a TMF-shaped 401; skipped with a
notice when the hub stack is not deployed), and
`uv run --with boto3 python scripts/demo-event-hub.py` plays Act 4 — see
`docs/demo/add-event-hub.md`; its fix-story legs (registration activation,
rule removal, re-registration with a different query) are documented in
`docs/demo/fix-event-hub-followups.md`.

## 3f. Product-catalog stack — deploy (add-product-catalog)

`Galaxy-dev-ProductCatalog` consumes the Foundation outputs (DSQL cluster,
idempotency table), the Identity outputs (policy store, user pool, token
endpoint), the EventHub output (publish URL) and the ComponentIdentities output
(the product-catalog M2M publisher client id — **consumed, not provisioned**;
ADR-0004), so deploy it **after all four**:

```bash
npx cdk deploy Galaxy-dev-ProductCatalog --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

Same migrations-before-seed pattern as §3b/§3e: the stack applies the
`product_*` DSQL migrations (`product_specification`, `product_characteristic`,
`product_service_link`, `product_spec_usage` + async indexes, and
`product_catalog_outbox`) itself during the deploy
(`Custom::GalaxyProductCatalogMigrations`, byte-identical copies of
`services/product-catalog/migrations/` + `outbox/` with parity enforced by a
unit test; re-runs are no-ops). The seed custom resource
(`Custom::GalaxyProductCatalogSeed`, dependent on the migration resource)
get-or-creates the `catalogManager` system role row in `identity_role`; the
`catalogManager` Cognito group is declarative. The dedicated confidential
client `galaxy-dev-product-catalog-m2m` and its secret
(`galaxy/dev/product-catalog/m2m-client-secret` — never in CloudFormation
state; only the client id is returned) are provisioned by the
`Galaxy-dev-ComponentIdentities` registry stack (§3d, ADR-0004) — **not** by
this stack, which consumes that client id. Two **additive** Cedar policies are
created in the existing Identity policy store by CDK `CfnPolicy` resources:
`name/catalogManagerManageProductSpecification` and
`name/productCatalogPublishBinding` (the latter interpolates the consumed
ComponentIdentities client id — the `DemoPublishBinding` precedent; it pins the
dedicated client to `sourceComponent == "product-catalog"`).

**EventHub sweeper registry (additive, ships with this change's EventHub
redeploy).** The `Galaxy-dev-EventHub` sweeper's `GALAXY_OUTBOX_TABLES` env
gains `product_catalog_outbox` (`'demo_outbox,product_catalog_outbox'`).
Redeploy EventHub **before** (or together with) ProductCatalog — the same
redeploy also ships the pending m-0044/m-0045/m-0046 fixes, which the demo's
"registered listener receives the event" leg depends on (Migration Plan step
0). No other EventHub behavior changes.

Verify: the stack outputs include `ApiEndpoint` (the M2M client id is **not** an
output of this stack — it is owned by `Galaxy-dev-ComponentIdentities` and
exposed there as `PublisherClientIds` / `ComponentM2mClientIdList`, ADR-0004);
a re-deploy reports **no changes** and the seed creates no duplicates. Diagnose a failed
migration resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-ProductCatalog \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, Migration Plan step 3)

`npm run smoke` includes the unauthenticated product-catalog probe (expects a
TMF-shaped 401; added by task 6.3). Then the manual checks, with a
`catalogManager`-capable token (the delivered `galaxy-admin` user works via
`adminFullAccess`; `galaxy-pm` is the 403 branch):

```bash
API_URL=<ApiEndpoint output>
BASE="$API_URL/tmf-api/productCatalogManagement/v5"
ADMIN_TOKEN=<admin access token>; PM_TOKEN=<pm access token>

# 1. Unauthenticated read → TMF-shaped 401 (no token).
curl -si "$BASE/productSpecification" | head -1

# 2. catalogManager create → 201 + Location (Idempotency-Key required).
curl -si -X POST "$BASE/productSpecification" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"name":"smoke-spec","characteristics":[]}' | head -3

# 3. Duplicate Idempotency-Key → the original result, one specification.
# 4. Non-role caller mutation → 403 (PM_TOKEN on any mutation).
# 5. draft → retired jump → 409 StateConflict (state unchanged, no event).
# 6. Activate a test version → exactly one event on the bus, delivered to a
#    registered listener (depends on the EventHub redeploy above).
# 7. Real-Cedar proof (TM-02): the dedicated client publishing as
#    urn:galaxy:product-catalog is accepted; the SAME client claiming any
#    other source component → 403 fail closed at the hub boundary.
# 8. Real-AWS command check (T-20, the m-0015 lesson): a create with
#    Idempotency-Key through the deployed stack succeeds — moto cannot prove
#    the IAM grants.
```

Record the results (endpoints, smoke outcomes, the Cedar proof, the command
check) in `openspec/changes/archive/2026-12-06-add-product-catalog/factory/deploy-report.md`.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Events never reach a registered listener | EventHub not redeployed with the m-0044/m-0045/m-0046 fixes and/or the sweeper-registry entry | Redeploy `Galaxy-dev-EventHub` (Migration Plan step 0) |
| Sweeper does not republish `product_catalog_outbox` rows | `GALAXY_OUTBOX_TABLES` registry entry not deployed | Redeploy `Galaxy-dev-EventHub`; check the sweeper function env |
| `500` on every create/delete while reads pass | Missing DynamoDB idempotency verb (the m-0015 class) | Compare the API function's IAM grant list against the identity stack's (all five verbs) |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the `M2MClientId` output and the `name/productCatalogPublishBinding` policy exists in the store |
| `503 PolicyServiceUnavailable` on mutations | Verified Permissions unreachable | Fail closed by design — retry; reads keep working |

## 3g. Service-catalog stack — deploy (add-service-catalog)

`Galaxy-dev-ServiceCatalog` consumes the Foundation outputs (DSQL cluster,
idempotency table), the Identity outputs (policy store, user pool, token
endpoint), the EventHub output (publish URL), the ComponentIdentities output
(the service-catalog M2M publisher client id — **consumed, not provisioned**;
ADR-0004) and the ProductCatalog output (`ApiEndpoint` →
`GALAXY_PRODUCT_CATALOG_URL`), so deploy it **after all five** — the last
stack in the deploy order:

```bash
cd infra
npx cdk deploy Galaxy-dev-ServiceCatalog --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

Same migrations-before-seed pattern as §3b/§3e/§3f: the stack applies the
`service_catalog_*` DSQL migrations (spec, characteristic, pattern, dry-run,
rule, rule-target, rule-head guard row + 14 async indexes, and
`service_catalog_outbox` + its published-at index) itself during the deploy
(`Custom::GalaxyServiceCatalogMigrations`, byte-identical copies of
`services/service-catalog/migrations/` + `outbox/` with parity enforced by a
unit test; re-runs are no-ops). Two seed custom resources follow, each with
an explicit dependency on the migration resource:
`Custom::GalaxyServiceCatalogRoleSeed` (the `serviceDesigner` role row in
`identity_role`; the `serviceDesigner` Cognito group is declarative) and
`Custom::GalaxyServiceCatalogContentSeed` (the demo content: CFS "Managed
SD-WAN Site" + RFS "Edge Activation" `active`, the Act-1 pattern `published`
with a matching dry-run record, attached to the CFS — deterministic UUIDv5
ids, idempotent, no outbox rows). Two **additive** Cedar policies are created
in the existing Identity policy store by CDK `CfnPolicy` resources:
`name/serviceDesignerManageServiceCatalog` and
`name/serviceCatalogPublishBinding` (the latter interpolates the consumed
ComponentIdentities client id — it pins the dedicated client to
`sourceComponent == "service-catalog"`). The action
`GalaxyIdentity::Action::"manageServiceCatalog"` is registered in the
identity stack's Cedar schema (`buildCedarSchema()`).

**EventHub sweeper registry (additive, ships with this change's EventHub
redeploy).** The `Galaxy-dev-EventHub` sweeper's `GALAXY_OUTBOX_TABLES` env
gains `service_catalog_outbox` (`'demo_outbox,product_catalog_outbox,service_catalog_outbox'`).
Redeploy EventHub **before** (or together with) ServiceCatalog — the
"listener receives the event" leg of the demo depends on it. No other
EventHub behavior changes.

**Known-systems seam (design › D6).** Call-step `system` values are validated
against `GALAXY_KNOWN_SYSTEMS` (stack-level env, default `cosmos,oso,nrm,cpq`,
non-secret, read once per environment). Until the integration-hub registry
(change 7) exists this config list is the only source; adding a system for a
demo is a stack env change + redeploy of this stack, no code.

Verify: the stack outputs include `ApiEndpoint` and `M2MClientId` (the M2M
client id is also owned by `Galaxy-dev-ComponentIdentities`, exposed there as
`PublisherClientIds` / `ComponentM2MClientIdList`, ADR-0004); a re-deploy
reports **no changes** and the seeds create no duplicates. Diagnose a failed
migration resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-ServiceCatalog \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, task 9.2)

`npm run smoke` includes the unauthenticated service-catalog probe (expects a
TMF-shaped 401 on
`/tmf-api/serviceCatalogManagement/v5/serviceSpecification`; added by task
6.4). Then the manual checks, with a `serviceDesigner`-capable token (the
delivered `galaxy-admin` user works via `adminFullAccess`; `galaxy-pm` is the
403 branch):

```bash
API_URL=<ApiEndpoint output>
BASE="$API_URL/tmf-api/serviceCatalogManagement/v5"
DESIGN_TOKEN=<serviceDesigner-capable access token>; PM_TOKEN=<pm access token>

# 1. Unauthenticated read → TMF-shaped 401 (no token).
curl -si "$BASE/serviceSpecification" | head -1

# 2. serviceDesigner create → 201 + Location (Idempotency-Key required).
curl -si -X POST "$BASE/serviceSpecification" \
  -H "Authorization: Bearer $DESIGN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"name":"smoke-cfs","serviceRole":"CFS","characteristics":[]}' | head -3

# 3. catalogManager-only (or galaxy-pm) caller → 403 on every mutation.
# 4. draft → retired jump → 409 StateConflict (state unchanged, no event).
# 5. test → published without a dry run → 409 DryRunRequired.
# 6. Duplicate Idempotency-Key → the original result, one resource.
# 7. One event per transition delivered to a registered listener registered
#    with component=service-catalog (depends on the EventHub redeploy above).
# 8. Real-Cedar proof (TM-02): the dedicated client publishing as
#    urn:galaxy:service-catalog is accepted; the SAME client claiming any
#    other source component → 403 fail closed at the hub boundary.
# 9. Real-AWS command check (the m-0015 lesson): a create with
#    Idempotency-Key through the deployed stack succeeds — moto cannot prove
#    the IAM grants.
```

Record the results (endpoints, smoke outcomes, the Cedar proof, the command
check) in `openspec/changes/archive/2026-12-06-add-service-catalog/factory/deploy-report.md`,
then run the real-AWS integration suite (task 7.7,
`tests/integration/test_service_catalog_dev.py`). The demo walkthrough is
`docs/demo/add-service-catalog.md`.

## 3h. CPQ-simulator and order-intake-stub stacks — deploy (add-cpq-simulator)

The CPQ simulator (`Galaxy-dev-CpqSimulator`) and its test-scoped target
(`Galaxy-dev-OrderIntakeStub`) are the first delivered simulators (ADR-0008).
Deploy order (stack dependency):

```text
Foundation → Identity → ComponentIdentities → CpqSimulator → OrderIntakeStub
```

Neither stack touches DSQL — run state is simulator-owned DynamoDB
(`cpq-simulator-state`, `stub-orders`), so there are **no migrations, no
Cedar policies and no EventHub sweeper-registry changes**. The simulator
stack consumes the Identity outputs (auth config, token endpoint) and the
ComponentIdentities output `SimulatorClientIds` (the
`galaxy-dev-cpq-simulator-m2m` client id — **consumed, not provisioned**;
the `SIMULATOR_REGISTRY` entry, kept separate from `PUBLISHER_REGISTRY` so
the client id never joins the hub audience). The stub stack imports the
simulator's API-function role for the cross-stack `sqs:SendMessage` grant.

```bash
cd infra
npx cdk deploy Galaxy-dev-ComponentIdentities --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json   # additive: the cpq-simulator entry
npx cdk deploy Galaxy-dev-CpqSimulator --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
npx cdk deploy Galaxy-dev-OrderIntakeStub --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

The `Custom::GalaxyCpqSimulatorSeed` custom resource runs at deploy
(get-or-create: the default config + 7 scenarios + 3 templates; a re-deploy
never wipes operator configuration and creates no duplicates). **Default
config: scenario `happy`, sync channel, `targetUrl` unset** — submissions
are rejected `400 TargetNotConfigured` until an operator points them
(fail-safe default).

Verify: the CpqSimulator outputs include `ApiEndpoint`, `StateTableName`,
`ApiFunctionRoleArn`; the OrderIntakeStub outputs include `ApiEndpoint`,
`QueueUrl`; a re-deploy reports **no changes**. Diagnose a failed seed with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-CpqSimulator \
  --profile aws-toolkit --region us-east-2
```

### Point the target, then smoke (deploy verification, Migration Plan step 4)

Point the simulator's `targetUrl` at the stub (config only — this is the
seam change 9 will use to repoint at the real product-ordering endpoint):

```bash
API_URL=<CpqSimulator ApiEndpoint output>
STUB_URL=<OrderIntakeStub ApiEndpoint output>
BASE="$API_URL/_sim/cpq"
ADMIN_TOKEN=<admin access token>; PM_TOKEN=<pm access token>

curl -s -X PUT "$BASE/config" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d "{\"targetUrl\": \"$STUB_URL\"}"
```

Then the smoke checks (each maps to a Migration Plan step-4 item):

1. Unauthenticated control call (`GET $BASE/config`, no token) → TMF-shaped
   **401**;
2. Non-admin (`PM_TOKEN` on any route) → TMF-shaped **403**, no state change;
3. Admin `happy` submission (`POST $BASE/submissions` with an
   `Idempotency-Key`) → **201** recorded with order id `po-1` at the stub;
4. Re-submit the same target-facing `Idempotency-Key` → the **original
   result**, one order at the stub;
5. `invalid-payload` scenario → recorded **400** naming the item, **no
   retry**;
6. `downstream-error` at 100% failure → retries with the **same key**,
   attempt count recorded;
7. Async mode (`channel: {mode: async, kind: sqs, target: <QueueUrl>}`) →
   channel marker + acceptance recorded;
8. Invalid config (`PUT /config {"failureRate": 150}`) → **400**, previous
   config still in effect;
9. Reset (`POST $BASE/reset`) → empty collection, `X-Total-Count: 0`.

Record the results (endpoints, smoke outcomes, the cost check — no
hourly-charged service is added) in
`openspec/changes/archive/2026-12-06-add-cpq-simulator/factory/deploy-report.md`, then run the
real-AWS integration suite (task 7.5,
`tests/integration/test_cpq_simulator_dev.py`). The demo walkthrough is
`docs/demo/add-cpq-simulator.md`.

## 3i. Product-ordering stack — deploy (add-product-ordering)

`Galaxy-dev-ProductOrdering` consumes the Foundation outputs (DSQL cluster,
idempotency table), the Identity outputs (policy store, user pool, token
endpoint), the EventHub output (publish URL), the ProductCatalog output (catalog
API URL) and the ComponentIdentities outputs (the product-ordering M2M publisher
client id — **consumed, not provisioned**; ADR-0004, and the CPQ simulator's
client id for the audience + Cedar config), and it imports the CpqSimulator
output `ApiFunctionRoleArn` for the intake-queue `sqs:SendMessage` grant — so
deploy it **after all of them**. Full deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog
           → CpqSimulator → ProductOrdering
```

```bash
cd infra
npx cdk deploy Galaxy-dev-ProductOrdering --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**Four additive entries ship with this change** (design › Migration Plan
steps 1–4; all are config/registry additions — no existing behavior changes):

1. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'product-ordering', clientName:
   'galaxy-dev-product-ordering-m2m', secretName:
   'galaxy/dev/product-ordering/m2m-client-secret'}` — its client id folds into
   the hub's `GALAXY_AUTH_AUDIENCE` automatically; deploy ComponentIdentities
   **before** ProductOrdering (the stack consumes the client id).
2. `Galaxy-dev-Identity` `buildCedarSchema()` +=
   `GalaxyIdentity::Action::"manageProductOrder"` (the TM-SC-5 pattern) —
   deploy Identity before ProductOrdering.
3. `Galaxy-dev-EventHub` sweeper env `GALAXY_OUTBOX_TABLES` +=
   `product_ordering_outbox` (regex-validated before interpolation) — redeploy
   EventHub **before** (or together with) ProductOrdering; the same redeploy
   also ships the pending m-0044/m-0045/m-0046 fixes, which the demo's
   "registered listener receives the event" leg depends on (Migration Plan step
   0).
4. `Galaxy-dev-ProductCatalog` `GALAXY_AUTH_AUDIENCE` += the product-ordering
   M2M client id, so the component's catalog-read tokens pass audience
   validation (design › D4/ADR-0009) — deploy ProductCatalog before
   ProductOrdering. No cycle: ComponentIdentities deploys before both.

Same migrations-before-seed pattern as §3b/§3e/§3f: the stack applies the
`product_order*` DSQL migrations (`product_order`, `product_order_item`,
`product_order_item_relationship`, `product_order_revision`,
`product_order_cancellation` + seven async indexes, and
`product_ordering_outbox` + its published-at index) itself during the deploy
(`Custom::GalaxyProductOrderingMigrations`, byte-identical copies of
`services/product-ordering/migrations/` + `outbox/` with parity enforced by a
unit test; re-runs are no-ops). There is **no seed custom resource** — the
component seeds no data. Two **additive** Cedar policies are created in the
existing Identity policy store by CDK `CfnPolicy` resources:
`name/orderIntakeProductOrder` (grants `manageProductOrder` to the CPQ
simulator's client id — interpolated from the ComponentIdentities
`SIMULATOR_REGISTRY` output, a deploy-time token, never a literal) and
`name/productOrderingPublishBinding` (pins the dedicated publisher client to
`sourceComponent == "product-ordering"`). The intake queue + DLQ
(`maxReceiveCount` 5) carry a queue policy granting `SendMessage` **only** to
the imported CPQ simulator role (scoped cross-stack grant, never a wildcard).

Verify: the stack outputs include `ApiEndpoint`, `IntakeQueueUrl`,
`IntakeQueueArn`; a re-deploy reports **no changes** and reseeding creates no
duplicates. Diagnose a failed migration resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-ProductOrdering \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, Migration Plan step 6)

Then the manual checks (task 10.2), with an admin-capable token (the delivered
`galaxy-admin` user works via `adminFullAccess`):

```bash
API_URL=<ApiEndpoint output>
BASE="$API_URL/tmf-api/productOrderingManagement/v5"
ADMIN_TOKEN=<admin access token>

# 1. Unauthenticated create → TMF-shaped 401 (no token).
curl -si -X POST "$BASE/productOrder" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{"productOrderItem":[]}' | head -1

# 2. CPQ-simulator M2M happy → 201 acknowledged + ProductOrderCreateEvent on
#    the bus (listener registered with component=product-ordering; point the
#    simulator's targetUrl here first — config only, see §3h).
# 3. Duplicate Idempotency-Key → original result, one order.
# 4. Async duplicate with the same externalId → no second order.
# 5. Item citing a draft version → 400 naming the item.
# 6. Cancel an acknowledged order → cancelled + cancellation events.
# 7. Catalog unavailable (simulated) → 503, then same-key retry → exactly
#    one order.
# 8. Status report advancing acknowledged → inProgress + one state-change
#    event; redelivered report → no change, no second event.
```

Record the results (endpoints, smoke outcomes, the cost check — no
hourly-charged service is added; one Secrets Manager secret ~$0.40/month) in
`openspec/changes/archive/2026-12-06-add-product-ordering/factory/deploy-report.md`, then run the
real-AWS integration suite (task 8.4,
`tests/integration/test_product_ordering_dev.py`). The demo walkthrough is
`docs/demo/add-product-ordering.md`.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Events never reach a registered listener | EventHub not redeployed with the m-0044/m-0045/m-0046 fixes and/or the `product_ordering_outbox` registry entry | Redeploy `Galaxy-dev-EventHub` (Migration Plan step 0). `eventType`-filtered listeners are guaranteed delivery for events published after acknowledgment since `fix-event-hub-followups`; a listener registered **before** that change was never activation-verified — re-register it (unregister + register) if events still miss |
| Sweeper does not republish `product_ordering_outbox` rows | `GALAXY_OUTBOX_TABLES` registry entry not deployed | Redeploy `Galaxy-dev-EventHub`; check the sweeper function env |
| `503 CatalogUnavailable` on every create | ProductCatalog audience entry missing, or `GALAXY_CATALOG_API_URL` wrong | Check the ProductCatalog `GALAXY_AUTH_AUDIENCE` includes the product-ordering client id; check the stack env |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the ComponentIdentities `PublisherClientIds` entry and the `name/productOrderingPublishBinding` policy exists in the store |
| `500` on every create while reads pass | Missing DynamoDB idempotency verb (the m-0015 class) | Compare the API function's IAM grant list against the identity stack's (all five verbs) |
| `503 PolicyServiceUnavailable` on commands | Verified Permissions unreachable | Fail closed by design — retry; reads keep working |

**Change-6 seam note (operational).** The status-report endpoint
(`POST /productOrder/{id}/fulfillmentStatusReport`) is what change 6's plan
coordinator will call to drive progression and cancellation confirmation. Two
behaviors to know when that lands: a state-changing report delivered while an
order is `held` is rejected 409 — the coordinator must **re-report after a
hold release**; and a `pastPONR` fact is attached to the cancellation record
(`pastPonrReport`), never a silent `cancelled` — the follow-on decision is
orchestration's.

## 3j. Service-ordering stack — deploy (add-service-ordering)

`Galaxy-dev-ServiceOrdering` consumes the Foundation outputs (DSQL cluster,
idempotency table), the Identity outputs (policy store, user pool, token
endpoint), the EventHub output (publish URL), the ProductOrdering output
(order-read API URL), the ServiceCatalog output (evaluation + spec-read API
URL) and the ComponentIdentities output (the service-ordering M2M client id —
**consumed, not provisioned**; ADR-0004), so deploy it **after all of them** —
the last stack in the deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog
           → ProductOrdering → ServiceCatalog → ServiceOrdering
```

```bash
cd infra
npx cdk deploy Galaxy-dev-ServiceOrdering --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**Five additive entries ship with this change** (design › Migration Plan
steps 1–5; all are config/registry additions — no existing behavior changes):

1. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'service-ordering', clientName:
   'galaxy-dev-service-ordering-m2m', secretName:
   'galaxy/dev/service-ordering/m2m-client-secret'}` — its client id folds into
   the hub's `GALAXY_AUTH_AUDIENCE` automatically; deploy ComponentIdentities
   **before** ServiceOrdering (the stack consumes the client id).
2. `Galaxy-dev-Identity` `buildCedarSchema()` +=
   `GalaxyIdentity::Action::"manageServiceOrder"` (the TM-SC-5 pattern) —
   deploy Identity before ServiceOrdering.
3. `Galaxy-dev-ProductOrdering` `GALAXY_AUTH_AUDIENCE` += the service-ordering
   M2M client id, so the component's order-read tokens pass audience
   validation (design › D3/ADR-0015) — deploy ProductOrdering before
   ServiceOrdering.
4. `Galaxy-dev-ServiceCatalog` `GALAXY_AUTH_AUDIENCE` += the same client id
   (design › D4/ADR-0015) — deploy ServiceCatalog before ServiceOrdering.
5. `Galaxy-dev-EventHub` sweeper env `GALAXY_OUTBOX_TABLES` +=
   `service_ordering_outbox` (regex-validated before interpolation) — redeploy
   EventHub **before** (or together with) ServiceOrdering; the same redeploy
   must carry the pending m-0082 fixes, which the demo's "registered listener
   receives the event" leg depends on.

Same migrations-before-seed pattern as §3b/§3e/§3f: the stack applies the
`service_order*` DSQL migrations (`service_order`, `service_order_item`,
`decomposition_run`, `service_order_cancellation`, `service_order_revision` +
seven async indexes, and `service_ordering_outbox` + its published-at index)
itself during the deploy (`Custom::GalaxyServiceOrderingMigrations`,
byte-identical copies of `services/service-ordering/migrations/` + `outbox/`
with parity enforced by a unit test; re-runs are no-ops via the
`schema_migrations` ledger). There is **no seed custom resource** — the
component seeds no data. Three **additive** Cedar policies are created in the
existing Identity policy store by CDK `CfnPolicy` resources:
`name/serviceOrderingCommand` (grants `manageServiceOrder` to the
service-ordering M2M client id — interpolated from the ComponentIdentities
output, a deploy-time token, never a literal),
`name/serviceOrderingRegisterHub` (grants the same client the hub registration
action) and `name/serviceOrderingPublishBinding` (pins the publisher client to
`sourceComponent == "service-ordering"`). The delivery queue + DLQ
(`galaxy-eventhub-service-ordering` + `-dlq`, `maxReceiveCount` 5) carry a
queue policy granting `SendMessage` **only** to EventBridge (the hub's bus
rule target; scoped + SSL-only, the demo-consumer pattern) and carry **no**
`owner=event-hub` tag (the hub never deletes it on unregister); the consumer
Lambda is wired as an SQS event source (`ReportBatchItemFailures`, batch 10).
The deploy-time hub listener registration (`Custom::GalaxyServiceOrderingHubRegistration`,
`POST /hub` with `{callback: "sqs:service-ordering", query:
"component=product-ordering"}` using the component M2M token) is
ensure-idempotent: `201` / `409 AlreadyRegistered` → success, any other error
→ fail the deploy.

Verify: the stack outputs include `ApiEndpoint`, `DeliveryQueueUrl`,
`DeliveryQueueArn`; a re-deploy reports **no changes**; re-running the hub
registration reports AlreadyRegistered. Diagnose a failed migration or
registration resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-ServiceOrdering \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, Migration Plan step 7)

`npm run smoke` includes the unauthenticated service-ordering probe (expects a
TMF-shaped 401). Then the manual checks (task 10.2), with an admin-capable
token (the delivered `galaxy-admin` user works via `adminFullAccess`;
`galaxy-pm` is the 403 branch):

```bash
API_URL=<ApiEndpoint output>
BASE="$API_URL/tmf-api/serviceOrderingManagement/v5"
ADMIN_TOKEN=<admin access token>

# 1. Unauthenticated trigger → TMF-shaped 401 (no token).
curl -si -X POST "$BASE/decomposition" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{"productOrderId": "00000000-0000-0000-0000-000000000000"}' | head -1

# 2. Authorized sync trigger on a CPQ-simulator order → one ServiceOrder with
#    per-site items + ServiceOrderCreateEvent on the bus (listener with
#    component=service-ordering; seed the catalog first — see
#    docs/demo/add-service-ordering.md).
# 3. Duplicate trigger (both entries) → original result, nothing duplicated.
# 4. Order citing a spec with no active rule → whole-order failure, failure
#    report retrievable via GET /decomposition/{po}, one
#    DecompositionFailedEvent, no service orders.
# 5. Catalog unavailable (simulated) → 503, then retry → exactly one set.
# 6. Cancellation event → service orders through the cancellation states to
#    cancelled with events.
# 7. Status report advancing acknowledged → inProgress + one state-change
#    event; redelivered report → no change, no second event.
```

Record the results (endpoints, smoke outcomes, the cost check — no
hourly-charged service is added; one Secrets Manager secret ~$0.40/month) in
`openspec/changes/archive/2026-12-08-add-service-ordering/factory/deploy-report.md`, then run the
real-AWS integration suite (task 8.3,
`tests/integration/test_service_ordering_dev.py`). The demo walkthrough is
`docs/demo/add-service-ordering.md`.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Events never reach a registered listener | EventHub not redeployed with the m-0082 fixes and/or the `service_ordering_outbox` registry entry | Redeploy `Galaxy-dev-EventHub`; register listeners with `component=` (m-0082 caveat) |
| Sweeper does not republish `service_ordering_outbox` rows | `GALAXY_OUTBOX_TABLES` registry entry not deployed | Redeploy `Galaxy-dev-EventHub`; check the sweeper function env |
| `503 DependencyUnavailable` on every decomposition | ProductOrdering or ServiceCatalog audience entry missing, or the API URL env wrong | Check both stacks' `GALAXY_AUTH_AUDIENCE` include the service-ordering client id; check `GALAXY_PRODUCT_ORDERING_API_URL` / `GALAXY_SERVICE_CATALOG_API_URL` |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the ComponentIdentities `PublisherClientIds` entry and the `name/serviceOrderingPublishBinding` policy exists in the store |
| `500` on every command while reads pass | Missing DynamoDB idempotency verb (the m-0015 class) | Compare the API function's IAM grant list against the identity stack's (all five verbs) |
| `503 PolicyServiceUnavailable` on commands | Verified Permissions unreachable | Fail closed by design — retry; reads keep working |
| Async channel never fires | Hub listener registration failed at deploy, or the bus rule is not active | Check the `Custom::GalaxyServiceOrderingHubRegistration` resource; re-deploy the stack (registration is ensure-idempotent) |

**Change-6 seam note (operational).** The status-report endpoint
(`POST /serviceOrder/{id}/fulfillmentStatusReport`) is what change 6's plan
coordinator will call to drive progression, report PONR facts and confirm
cancellations — the coordinator is the PONR reporter; service-ordering stores
and reports the fact, never decides it. Two behaviors to know when that
lands: a state-changing report delivered while a service order is `held` is
rejected 409 — the coordinator must **re-report after a hold release**; and
the cancellation-confirmation loop back to product-ordering is change 6's
roll-up (service-ordering deliberately does not call product-ordering's
command API in this change — a product order cancelled mid-flight stays
`pendingCancellation` until the coordinator confirms on product-ordering's
own report path).

## 3k. Party-simulator and party-account stacks — deploy (add-party-account)

Two new stacks. `Galaxy-dev-PartySimulator` is independent of the platform
stacks beyond Identity (the control-API auth). `Galaxy-dev-PartyAccount`
consumes the Foundation outputs (DSQL cluster, idempotency table), the
Identity outputs (policy store, user pool, token endpoint), the EventHub
output (publish URL), the PartySimulator output (`ApiEndpoint` — the
`PARTY_SYSTEM_BASE_URL` the sync pulls from) and the ComponentIdentities
output (the party-account M2M publisher client id — **consumed, not
provisioned**; ADR-0004), plus the product-ordering M2M client id (the
named-Client permit `name/partyResolveReferenceClient`). Full deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → PartySimulator
           → PartyAccount
```

```bash
cd infra
npx cdk deploy Galaxy-dev-PartySimulator --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
npx cdk deploy Galaxy-dev-PartyAccount --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**Three additive platform entries ship with this change** (design › Migration
Plan step 0; all are config/registry additions — no existing behavior changes):

1. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'party-account', clientName:
   'galaxy-dev-party-account-m2m', secretName:
   'galaxy/dev/party-account/m2m-client-secret'}` — its client id folds into
   the hub's `GALAXY_AUTH_AUDIENCE` automatically; deploy ComponentIdentities
   **before** PartyAccount (the stack consumes the client id).
2. `Galaxy-dev-Identity` `buildCedarSchema()` += the actions `readPartyData`
   (resource types `PartyCollection`, `PartyRecord`),
   `recordPartyInteraction` (`PartyInteraction`) and `triggerReferenceSync`
   (`PartyReferenceSync`), plus the `orderOperations` Cognito group +
   `identity_role` row seed (the delivered `eventOperator` pattern) — deploy
   Identity before PartyAccount.
3. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` += `party_account_outbox`
   and `GALAXY_AUTH_AUDIENCE` += the party-account client id — redeploy
   EventHub **before** PartyAccount (the event leg of the smoke depends on
   it).

`Galaxy-dev-PartySimulator` runs its **seed custom resource at deploy**
(idempotent get-or-create: seed snapshots + default config; a re-deploy
creates no duplicates and never wipes operator config). Confirm the seeded
customer external ids match the identity-access demo keys (`customer-a`,
`customer-b`) — the PM→customer-A assignment scopes party-account's data with
no change to identity-access (D7/ADR-0011).

`Galaxy-dev-PartyAccount` applies the `party_*` DSQL migrations
(`party_customer`, `party_role`, `party_account`, `party_interaction`,
`party_sync_run` + async indexes, and `party_account_outbox` + its
published-at index) itself during the deploy
(`Custom::GalaxyPartyAccountMigrations`, byte-identical copies of
`services/party-account/migrations/` + `outbox/` with parity enforced by a
unit test; re-runs are no-ops). Six **additive** Cedar policies are created
in the existing Identity policy store by CDK `CfnPolicy` resources:
`name/partyReadCollection`, `name/partyReadAssignedRecord`,
`name/partyRecordInteraction`, `name/partyTriggerReferenceSync`,
`name/partyResolveReferenceClient` (the **named-Client** permit pinning the
product-ordering M2M client id — never a blanket `principal is Client` grant)
and `name/partyAccountPublishBinding` (pins the dedicated publisher client to
`sourceComponent == "party-account"`). The commands queue + DLQ
(`galaxy-dev-party-account-commands`, `maxReceiveCount` 5) carry **no
in-stack `SendMessage` grant** — the queue is IAM-only and the grants land
with the product-ordering / order-operations backends (T-12); the deploy/test
tooling uses the deployer's credentials. The scheduled sweep is an
EventBridge Scheduler schedule on the sync function at the deployment-
configured interval — the **`sweepInterval` CDK prop** (default 5 minutes);
changing it is a stack-parameter change, not an env var.

Verify: the stack outputs include `ApiEndpoint` (both stacks),
`CommandsQueueUrl` and `CommandsQueueArn` (PartyAccount); a re-deploy reports
**no changes** and reseeding creates no duplicates. Diagnose a failed
migration resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-PartyAccount \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, Migration Plan step 3)

Then the manual checks (task 11.2), with an admin-capable token (the delivered
`galaxy-admin` user works via `adminFullAccess`) and the PM token (`galaxy-pm`,
assigned to customer-a):

```bash
PA_URL=<PartyAccount ApiEndpoint output>
EXT="$PA_URL/galaxy/party-account/v1"
CUST="$PA_URL/tmf-api/customerManagement/v5/customer"
SIM_URL=<PartySimulator ApiEndpoint output>
ADMIN_TOKEN=<admin access token>
PM_TOKEN=<PM access token>

# 1. Unauthenticated lookup → TMF-shaped 401 (no token).
curl -si "$CUST" | head -1

# 2. Admin lookup by external id → 200 with system of record
#    (customer, billing account, party role); unknown external id → TMF 404
#    naming the id.
curl -s "$EXT/reference/account/ba-77" -H "Authorization: Bearer $ADMIN_TOKEN"

# 3. PM collection query → only assigned customers; PM direct request for an
#    unassigned customer → TMF 403 no item data.
curl -s "$CUST" -H "Authorization: Bearer $PM_TOKEN"

# 4. Resolution with one resolvable + one unresolvable reference → explicit
#    unresolvable list.
curl -s -X POST "$EXT/resolvePartyContext" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"relatedParty": [{"role": "siteContact", "externalId": "ext-party-3"},
                         {"role": "siteContact", "externalId": "ext-party-missing"}],
       "billingAccount": {"externalId": "ba-77"}}'

# 5. Duplicate Idempotency-Key on resolution/recording/refresh → original
#    result, one side effect.
# 6. Rename in the simulator + on-demand refresh → new name with refreshed
#    timestamp and exactly one PartyRoleAttributeValueChangeEvent on the bus
#    (listener registered with component=party-account — never eventType,
#    m-0082; depends on the EventHub redeploy above).
# 7. Simulator down scenario → sync run records the failure
#    (SourceOfTruthUnavailable), last-known-good intact, next scheduled run
#    recovers.
# 8. Non-admin refresh trigger → 403; PM interaction recording → 403.
```

Record the results (endpoints, smoke outcomes, the cost check — no
hourly-charged service is added; one Secrets Manager secret ~$0.40/month) in
`openspec/changes/archive/2026-12-08-add-party-account/factory/deploy-report.md`, then run the
real-AWS integration suite (task 9.3,
`tests/integration/test_party_account_dev.py`, `GALAXY_RUN_CLOUD_TESTS=1`).
The demo walkthrough is `docs/demo/add-party-account.md`.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Events never reach a registered listener | EventHub not redeployed with the `party_account_outbox` registry entry and/or the audience entry | Redeploy `Galaxy-dev-EventHub` (Migration Plan step 0); register listeners with `component=party-account` (m-0082 caveat) |
| Sweeper does not republish `party_account_outbox` rows | `GALAXY_OUTBOX_TABLES` registry entry not deployed | Redeploy `Galaxy-dev-EventHub`; check the sweeper function env |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the ComponentIdentities `PublisherClientIds` entry and the `name/partyAccountPublishBinding` policy exists in the store |
| Sync runs fail `SourceOfTruthUnavailable` | Simulator `down` scenario selected, or `PARTY_SYSTEM_BASE_URL` wrong | Check the simulator's config (`GET $SIM_URL/_sim/party/config`); check the stack env |
| `503 PolicyServiceUnavailable` on gated operations | Verified Permissions unreachable | Fail closed by design — retry; authentication-only reads keep working |
| `500` on commands while reads pass | Missing DynamoDB idempotency verb (the m-0015 class) | Compare the API **and consumer** function IAM grant lists (all five verbs on both — TM-PA-03) |

**D10 live-swap seam (operational).** Swapping the party simulator for a live
party system is a **configuration change, no deploy of the component code**:
point `PARTY_SYSTEM_BASE_URL` at the live system's base URL (the sync pulls
`/customers`, `/partyRoles`, `/billingAccounts` from it — the live system must
serve that shape, or the mapping lands in the integration hub's system
registry when it is delivered). The URL is fixed stack configuration — no
caller-supplied URL is ever fetched (no SSRF surface, T-7).

## 3l. Integration-hub and integration-hub-stub stacks — deploy (add-integration-hub)

`Galaxy-dev-IntegrationHub` consumes the Foundation outputs (DSQL cluster,
idempotency table), the Identity outputs (user pool, policy store, audience)
and the ComponentIdentities outputs (the **caller components' M2M client
ids** — imported into `GALAXY_HUB_AUDIENCE_CLIENT_IDS`, consumed not
provisioned; ADR-0004), so deploy it **after all of them**. It does **not**
publish to the event bus (design D13 — no `PUBLISHER_REGISTRY` entry, no
`GALAXY_OUTBOX_TABLES` entry). `Galaxy-dev-IntegrationHubStub` consumes the
hub's `apiEndpoint` output (the stub signs its callbacks to
`{hubApiEndpoint}/callbacks/integration-hub-stub`), so deploy it **after**
the hub. Full deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → … → IntegrationHub
           → IntegrationHubStub
```

```bash
cd infra
npx cdk deploy Galaxy-dev-IntegrationHub --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
npx cdk deploy Galaxy-dev-IntegrationHubStub --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

What the deploy does:

1. **`Galaxy-dev-IntegrationHub`** — HTTP API (`galaxy-dev-integration-hub`,
   handler-side auth, throttled per design §8.5: stage default 100 rps/200
   burst, `/callbacks/*` 20/40, `/invoke` + `/poll` 50/100, management
   50/100), the router Lambda, the health-sweeper + delivery-sweeper Lambdas
   with two 1-minute Scheduler rules, the DSQL migration custom resource
   (the five `hub_*` tables + seven async indexes — byte-identical copies of
   `services/integration-hub/migrations/`, idempotent via the
   `schema_migrations` ledger), the two DynamoDB tables
   (`galaxy-hub-callback-correlation` with TTL attribute `ttl`,
   `galaxy-hub-rate-limit`), the S3 bucket
   `galaxy-dev-integration-hub-openapi` (encrypted, public access blocked)
   and the `hub_caller` seed custom resource. Outputs: `ApiUrl` (the
   consumers' `GALAXY_HUB_URL`) and `OpenApiBucketName`.
2. **`Galaxy-dev-IntegrationHubStub`** (test-scoped, D15) — one Lambda +
   HTTP API behaving like a vendor fulfillment system, with its registry
   callback secret created in the hub-managed namespace
   `galaxy/dev/integration-hub/registry/integration-hub-stub/callback-hmac`
   (CFN-managed; the hub's registry-namespace `GetSecretValue` grant already
   covers it — no cross-component grants). Outputs: `ApiEndpoint`,
   `CallbackSecretArn`, `StubSystemId`. **Retired or absorbed when the
   change-8 simulators land** — it must never become a de-facto simulator.

**Additive identity entries ship with this change** (design › Migration Plan
step 1 — deploy Identity before the hub): the four Cedar actions
`manageIntegrationSystem`, `manageMapping`, `viewIntegrationSystem`,
`viewMapping` in `buildCedarSchema()`, the `integrationEngineer` Cognito
group + role attribute seed, and the Cedar grants (integrationEngineer +
admin blanket on all four actions; **the read actions are NOT granted to
`customerProjectManager`** — F-01).

**Deferred: the `hub_caller` seed (D16, factory-scheduled).** The seed
custom resource registers inventory-sync (http mode) and imports its API
endpoint + receiver-secret ARN from the InventorySync stack — which lives on
branch `change/add-inventory-sync` (not yet merged into this branch). The
router + delivery-sweeper receiver-secret grants and
`GALAXY_HUB_AUDIENCE_CLIENT_IDS` are threaded through
`IntegrationHubStackProps` and left as marked TODOs in `bin/galaxy.ts` +
`integration-hub-stack.ts` for the factory to wire **after the merge**
(tasks 7.2/10.3). Until then the hub deploys and serves the management API,
the test call and the callback receiver; the seam's M2M invoke leg needs the
seed (the demo's step 6 prerequisite).

Verify: the stack outputs include `ApiUrl` + `OpenApiBucketName` (hub) and
`ApiEndpoint` + `CallbackSecretArn` + `StubSystemId` (stub); a re-deploy
reports **no changes** and reseeding creates no duplicates. Diagnose a
failed migration resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-IntegrationHub \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, task 10.2 / Migration Plan step 5)

The full walkthrough is the demo script
[`docs/demo/add-integration-hub.md`](../demo/add-integration-hub.md); the
deploy smoke is its short form. With `HUB_URL` = the `ApiUrl` output,
`STUB_URL` = the stub `ApiEndpoint` output and an admin access token:

```text
1. Unauthenticated management read → TMF-shaped 401 (no token).
2. Register a system pointing at the stub (id `integration-hub-stub`,
   api-key auth + a hub-managed secret, hmac-sha256 callback + the
   stub's CallbackSecretArn, two operations) → 201 + Location.
3. Upload an OpenAPI description → 201 metadata.
4. Create + activate a proposed mapping → 200; a test call before
   activation → 200 {failed, mapping-not-active}; after activation →
   200 {accepted|completed}.
5. One invoke round-trip against the stub target (the seam leg, once the
   hub_caller seed is deployed) → 200 {accepted, externalRef}; the stub's
   signed callback completes the wait; poll → 200 {confirmed}.
6. A replayed callback → 200 {result: duplicate}; an unsigned callback →
   401 InvalidSignature.
7. Flip mode simulator→live and re-point the baseUrl (no deploy) → 200;
   the next call goes to the new endpoint; the versions endpoint shows
   the audit trail.
8. The health endpoint responds (the stub's /health; the hub's health
   sweeper marks the entry healthy within one interval).
```

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Every management request 401s after deploy | Audience env mismatch (the CR-01 class) | Check `GALAXY_AUTH_AUDIENCE` + `GALAXY_HUB_AUDIENCE_CLIENT_IDS` on the router Lambda match the Identity/ComponentIdentities outputs |
| `403 CallerNotRegistered` on `/invoke` | The `hub_caller` seed is not deployed (D16 deferral) or the caller's client id is not in the audience | Deploy the seed after the `change/add-inventory-sync` merge (task 10.3); check `GALAXY_HUB_AUDIENCE_CLIENT_IDS` |
| The stub never calls back | `GALAXY_HUB_CALLBACK_URL` unset/wrong on the stub (the CR-02 class) | Check the stub stack wires it from the hub's `apiEndpoint` output |
| `400 SsrfBlocked` on register/patch | The `baseUrl` host resolves to a blocked range, is not https, or carries userinfo/port | The guard is working as designed — register a public https endpoint |
| `503 PolicyServiceUnavailable` on management | Verified Permissions unreachable | Fail closed by design — retry; the seam (M2M, no Cedar) keeps working |
| Test call `mapping-not-active` | The referenced mappings are still `proposed` | Activate them (`POST /mapping/{id}/activate`) — proposed mappings are never used by calls |


## 3m. Inventory-simulator and inventory-sync stacks — deploy (add-inventory-sync)

Two independent new stacks plus **three additive entries** (design › Migration
Plan steps 1–3; all are config/registry additions — no existing behavior
changes):

1. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'inventory-sync', clientName:
   'galaxy-dev-inventory-sync-m2m', secretName:
   'galaxy/dev/inventory-sync/m2m-client-secret'}` — its client id folds into
   the hub's `GALAXY_AUTH_AUDIENCE` automatically; deploy ComponentIdentities
   **before** InventorySync (the stack consumes the client id).
2. `Galaxy-dev-Identity` `buildCedarSchema()` +=
   `GalaxyIdentity::Action::"submitInventoryUpdate"` and
   `GalaxyIdentity::Action::"manageInventoryAssignment"` (the TM-SC-5 pattern)
   — deploy Identity before InventorySync.
3. `Galaxy-dev-EventHub` sweeper env `GALAXY_OUTBOX_TABLES` +=
   `inventory_sync_outbox` (regex-validated before interpolation) — redeploy
   EventHub **before** (or together with) InventorySync.

Full deploy order (the two new stacks are independent of each other):

```text
Foundation → Identity → ComponentIdentities → EventHub → InventorySimulator
                                                       → InventorySync
```

```bash
cd infra
npx cdk deploy Galaxy-dev-InventorySimulator --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
npx cdk deploy Galaxy-dev-InventorySync --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**`Galaxy-dev-InventorySimulator`** (deploy first, or in parallel): HTTP API +
router Lambda (`inventory_simulator.router.handler`), the
`inventory-simulator-state` DynamoDB single table (on-demand + TTL), and two
Secrets Manager secrets: `galaxy/dev/inventory-simulator/api-key` (the
registry entry's API key) and
`galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac` (the
**registry entry's** callback secret in the hub-managed namespace — created by
this stack until change 7's hub takes ownership; **forward obligation: change
7 must adopt, not duplicate, this secret**). The simulator's role reads both,
scoped, and **never** the receiver secret
`galaxy/dev/inventory-sync/callback-hmac`. Outputs: `ApiEndpoint`,
`ApiFunctionRoleArn`.

**`Galaxy-dev-InventorySync`**: HTTP API + router Lambda
(`inventory_sync.router.handler`) + SQS intake queue + DLQ
(`maxReceiveCount` 5) + consumer Lambda (`inventory_sync.consumer.handler`) +
reconciliation-sweeper Lambda (`inventory_sync.sweeper.handler`, Scheduler
rule `rate(1 minute)`, function ARN directly — no alias, ADR-0012). The
migration custom resource applies the five DSQL tables (`inventory_update`,
`inventory_projection`, `inventory_assignment`, `inventory_fallout`,
`inventory_sync_outbox`) + nine async indexes (byte-identical bundled copies,
parity-enforced; `schema_migrations` ledger — re-deploys are no-ops) and
**seeds the three assignments** (product/service → the simulator registry
entry, resource → NULL; reseeding creates no duplicates). Three **additive**
Cedar policies are created in the Identity store by `CfnPolicy` resources:
`name/inventorySubmitUpdate` (order-operations role + the deploy-time
client-id token), `name/inventoryManageAssignment` (admin/order-operations
**only** — system clients excluded) and
`name/inventorySyncPublishBinding` (pins the publisher client to
`sourceComponent == "inventory-sync"`). The intake queue policy grants
`SendMessage` **only** to the stack-created submitter role
(`galaxy-dev-inventory-sync-submitter`, scoped cross-stack grant, never a
wildcard — AR-1). The receiver callback secret
`galaxy/dev/inventory-sync/callback-hmac` is read **only** by the API
function's role (TM-IS-01/TM-IS-04 split — the consumer and sweeper do not
even get `GALAXY_CALLBACK_HMAC_SECRET_ARN`). Outputs: `ApiEndpoint`,
`IntakeQueueUrl`, `IntakeQueueArn`, `SubmitterRoleArn`.

**Known deploy-stage dependency (board m-0345 / test-report TEST-IS-5):** the
stack sets `GALAXY_HUB_SEAM='stub'`, but the test-scoped stub is never bundled
(only `src/` ships) and `get_hub_seam()` raises for any seam other than `http`
— the deployed component therefore **accepts but does not dispatch** (the
instruction stays `accepted`; the sweeper re-raises) until the integration hub
(change 7) exists or the factory-arbitrated stack fix lands. The
dispatch-dependent smoke legs below are gated on that resolution.

Verify: both stacks' outputs are present; a re-deploy reports **no changes**;
reseeding creates no duplicates. Diagnose a failed migration resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-InventorySync \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, Migration Plan step 6)

Then the manual checks (task 11.2), with an admin-capable token (the delivered
`galaxy-admin` user works via `adminFullAccess`):

```bash
API_URL=<InventorySync ApiEndpoint output>
BASE="$API_URL/tmf-api/inventorySyncManagement/v5"
ADMIN_TOKEN=<admin access token>

# 1. Unauthenticated submit → TMF-shaped 401 (no token).
curl -si -X POST "$BASE/inventoryUpdate" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{}' | head -1

# 2. Unauthorized caller → 403 (galaxy-pm on any command).
# 3. Submit with no assignment for the type (resource → NULL seed) → 400
#    NoSourceOfTruthAssigned naming the type, no instruction created.
# 4. happy-path submit → 201 accepted → sent → confirmed, projection active
#    + timestamp, InventoryUpdateStateChangeEvent and ProductStateChangeEvent
#    on the bus (listener registered with component=inventory-sync — the
#    m-0082 caveat). [Gated on the hub-seam resolution above.]
# 5. Duplicate Idempotency-Key over the other entry (async queue with the
#    submitter role) → original result, one instruction.
# 6. reject scenario → failed + fallout item naming the order item, system
#    and reason, projection unchanged; operator retry → confirmed, fallout
#    resolved. [Gated on the hub seam.]
# 7. timeout scenario → retried with the same key; late-confirm → polling
#    fallback retrieves the confirmation, applied exactly once. [Gated.]
# 8. Cancel an accepted instruction → cancelled, no call; cancel a sent
#    instruction → 409 PastPointOfNoReturn.
# 9. Termination instruction after confirmation → projection terminated +
#    the type's state-change event. [Gated.]
# 10. Switch the product assignment to a second registered system →
#     subsequent updates go to the new system, none to the old. [Gated.]
# 11. Unauthorized assignment change → 403, unchanged.
```

Record the results (endpoints, smoke outcomes, the cost check — no
hourly-charged service is added; four Secrets Manager secrets ≈ $1.60/month)
in `openspec/changes/archive/2026-12-08-add-inventory-sync/factory/deploy-report.md`, then run
the real-AWS integration suite (task 9.3,
`tests/integration/test_inventory_sync_dev.py`). The demo walkthrough is
`docs/demo/add-inventory-sync.md`.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Instructions stay `accepted` forever; sweeper errors in CloudWatch | The hub-seam dependency (m-0345/TEST-IS-5): `GALAXY_HUB_SEAM='stub'` with no bundled stub | Factory arbitration — change 7's hub (`GALAXY_HUB_SEAM=http` + `GALAXY_HUB_URL`) or the stack fix; do not work around by editing the stack env alone |
| Events never reach a registered listener | EventHub not redeployed with the `inventory_sync_outbox` registry entry | Redeploy `Galaxy-dev-EventHub`; register listeners with `component=inventory-sync` (m-0082 caveat) |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the ComponentIdentities `PublisherClientIds` entry and the `name/inventorySyncPublishBinding` policy exists in the store |
| `500` on every create while reads pass | Missing DynamoDB idempotency verb (the m-0015 class) | Compare the API function's IAM grant list against the identity stack's (all five verbs) |
| `503 PolicyServiceUnavailable` on commands | Verified Permissions unreachable | Fail closed by design — retry; reads keep working |
| Callback confirmations rejected 401 `InvalidSignature` | Receiver-secret split broken (TM-IS-01) — the signer holds the wrong secret | The hub/stub signs with the receiver secret `galaxy/dev/inventory-sync/callback-hmac`; the simulator signs **to the hub** with the registry-namespace secret — check which leg failed in the logs |

### Operations knobs

- **Sweeper cadence** (`sweeper_interval`): the Scheduler rule is
  `rate(1 minute)`; the retry-policy env vars
  (`GALAXY_INVENTORY_MAX_ATTEMPTS` / `_BACKOFF_INITIAL` /
  `_BACKOFF_COEFFICIENT` / `_BACKOFF_MAX` / `_CONFIRMATION_TIMEOUT` /
  `_DISPATCH_GRACE`, defaults 3 / 2 s / 2.0 / 60 s / 30 s / 30 s) are set in
  `infra/lib/inventory-sync-stack.ts` — change there and redeploy (no runtime
  config surface).
- **Change-7 handover:** when the integration hub lands, the hub **adopts**
  the registry-namespace callback secret
  `galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac`
  (do not duplicate it), the test-scoped stub is deleted, and the dispatch
  adapter repoints via `GALAXY_HUB_SEAM=http` + `GALAXY_HUB_URL` — the
  adapter module is the only code that touches the hub.

## 3n. Model-registry stack — deploy (add-model-registry)

One new stack plus **three additive entries** in the shared stacks (design ›
Migration Plan; all config/registry additions — no existing behavior changes):

1. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'model-registry', clientName:
   'galaxy-dev-model-registry-m2m', secretName:
   'galaxy/dev/model-registry/m2m-client-secret'}` — its client id folds into
   the hub's `GALAXY_AUTH_AUDIENCE` automatically; deploy ComponentIdentities
   **before** ModelRegistry (the stack consumes the client id).
2. `Galaxy-dev-Identity` `buildCedarSchema()` += the five model-registry
   actions (`readModelRegistry`, `manageModelProfile`,
   `manageAgentModelBinding`, `testModelProfile`, `readModelRegistryAudit`)
   plus the additive `modelRegistryRead` permit and the
   `ModelRegistryPublishBinding` publish policy — deploy Identity before
   ModelRegistry.
3. `Galaxy-dev-EventHub` sweeper env `GALAXY_OUTBOX_TABLES` +=
   `model_registry_outbox` — redeploy EventHub **before** (or together with)
   ModelRegistry.

Full deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → ModelRegistry
## 3n. NRM-simulator and billing-bridge stacks — deploy (add-nrm-simulator-and-billing-bridge)

Two independent new stacks plus **three additive entries** (design › §10; all
are config/registry additions — no existing behavior changes):

1. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'billing-bridge', clientName:
   'galaxy-dev-billing-bridge-m2m', secretName:
   'galaxy/dev/billing-bridge/m2m-client-secret'}` — its client id folds into
   the hub's `GALAXY_AUTH_AUDIENCE` automatically; deploy ComponentIdentities
   **before** BillingBridge (the stack consumes the client id).
2. `Galaxy-dev-Identity` `buildCedarSchema()` +=
   `GalaxyIdentity::Action::"submitBillingInstruction"` and
   `GalaxyIdentity::Action::"manageBillingInstruction"` (the TM-SC-5 pattern)
   — deploy Identity before BillingBridge.
3. `Galaxy-dev-EventHub` sweeper env `GALAXY_OUTBOX_TABLES` +=
   `billing_bridge_outbox` (regex-validated before interpolation) — redeploy
   EventHub **before** (or together with) BillingBridge.

A fourth entry is **not** a shared-stack edit: the `hub_caller` row for
billing-bridge (`component='billing-bridge'`, `mode='http'`, `callback_url` =
the API endpoint + `/callbacks/billing-bridge`, receiver-secret ARN) is seeded
by a custom resource **inside** `Galaxy-dev-BillingBridge` (the HubSeedStack
pattern — HubSeedStack itself stays the inventory-sync instance), so it depends
on IntegrationHub deploying first.

Full deploy order (the two new stacks are independent of each other):

```text
Foundation → Identity → ComponentIdentities → EventHub → IntegrationHub
                                                      → NrmSimulator
                                                      → BillingBridge
```

```bash
cd infra
npx cdk deploy Galaxy-dev-ComponentIdentities Galaxy-dev-Identity \
  Galaxy-dev-EventHub Galaxy-dev-ModelRegistry --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
node scripts/merge-cdk-outputs.mjs   # refresh infra/cdk-outputs.dev.json
```

The `Custom::GalaxyModelRegistryMigrations` custom resource runs the DSQL
migrations during the stack create (ledger-guarded, idempotent — a re-deploy
after any rollback is safe). The four `model_registry_*` tables live in the
**existing** DSQL cluster (no new cluster).

### Smoke (deploy verification, tasks 9.1/9.2)

`npm run smoke` from the repo root (baseline health + the existing component
401 probes), then the model-registry deploy-stage probes (unauthenticated —
each must be a TMF-shaped `401`):

| Probe | Expected |
|---|---|
| `GET <ApiEndpoint>/tmf-api/modelRegistryManagement/v1/modelProfile` | `401` `{code:401, reason:MissingToken}` |
| `GET …/modelProfileResolution/reasoning` | `401` TMF |
| `GET …/agentModelBinding` | `401` TMF |
| `POST …/modelProfile` | `401` TMF |

Real-AWS checks (the m-0015 lesson — several, all against live AWS):

1. DSQL ledger: `schema_migrations` carries the eight model-registry entries
   and the four tables exist in `public`.
2. Cedar schema: the store defines the five model-registry actions.
3. Cognito: the `galaxy-dev-model-registry-m2m` client exists and its secret
   (`galaxy/dev/model-registry/m2m-client-secret`) is readable.
4. EventHub sweeper: `GALAXY_OUTBOX_TABLES` ends with `model_registry_outbox`.
5. Authenticated read path (seeded `galaxy-admin` via `USER_PASSWORD_AUTH`):
   `GET /modelProfile` → `200`; `GET /modelProfileResolution/no-such-profile`
   → `404 ProfileNotFound`; `GET /registryAuditEntry` → `200`. The publisher
   M2M token is rejected on the API with `401 InvalidAudience` — expected: the
   API audience is the PKCE web client only; the M2M client is the
   hub-publish identity.

The full admin round-trip (create → resolve → bind → rebind → test →
deactivate, the hub-event legs, the non-admin 403s and the connectivity-test
legs) is the real-AWS integration suite
(`tests/integration/test_model_registry_dev.py`, task 7.3) — run it after the
deploy. The demo walkthrough is `docs/demo/add-model-registry.md`.

### Secret rotation (model API keys)

The registry stores secret **references** (ARNs under the `galaxy-model-`
prefix), never values. Rotating a model API key is a reference update — five
steps, no deploy:

1. **Store the new key** in Secrets Manager under a new secret name inside the
   `galaxy-model-` prefix (the function's `GetSecretValue` IAM is scoped to
   that prefix):

   ```bash
   aws secretsmanager create-secret --name galaxy-model-<provider>-<date> \
     --secret-string '{"apiKey": "<new-key>"}' --profile aws-toolkit --region us-east-2
   ```

2. **Point the profile at the new reference** (admin; audited — the audit
   records the old and new reference identifiers only, never a value):

   ```bash
   curl -s -X PATCH "$BASE/modelProfile/<profile-id>" \
     -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/merge-patch+json" \
     -H "Idempotency-Key: $(uuidgen)" \
     -d '{"secretReference": "arn:aws:secretsmanager:us-east-2:<acct>:secret:galaxy-model-<provider>-<date>"}'
   ```

3. **Verify connectivity** with the new key — `POST /modelProfile/<id>/test`
   must report `healthy` (or an `unhealthy` reason that is not
   `authenticationFailed`):

   ```bash
   curl -s -X POST "$BASE/modelProfile/<profile-id>/test" \
     -H "Authorization: Bearer $ADMIN_TOKEN"
   ```

4. **Confirm resolution** returns the new ARN and no credential value:
   `GET /modelProfileResolution/<name>`.

5. **Retire the old secret** once no profile references it (check the audit
   trail / `GET /modelProfile` for references), then delete it:

   ```bash
   aws secretsmanager delete-secret --secret-id galaxy-model-<provider>-<old> \
     --recovery-window-in-days 7 --profile aws-toolkit --region us-east-2
   ```

A profile left pointing at a deleted secret fails resolution with
`409 SecretReferenceMissing` (distinguishable — never a silent fallback).
npx cdk deploy Galaxy-dev-NrmSimulator --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
npx cdk deploy Galaxy-dev-BillingBridge --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**`Galaxy-dev-NrmSimulator`** (deploy first, or in parallel): HTTP API +
router Lambda (`nrm_simulator.router.handler`), the `nrm-simulator-state`
DynamoDB single table (on-demand + TTL), and two Secrets Manager secrets:
`galaxy/dev/nrm-simulator/api-key` (the registry entry's API key) and
`galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac` (the
**registry entry's** callback secret in the hub-managed namespace — created by
this stack until the hub takes ownership of the namespace; **forward
obligation: the hub must adopt, not duplicate, this secret**). The simulator's
role reads both, scoped, and **never** the receiver secret
`galaxy/dev/billing-bridge/callback-hmac` (TM-IS-01 split). Outputs:
`ApiEndpoint`, `ApiFunctionRoleArn`.

**`Galaxy-dev-BillingBridge`**: HTTP API + router Lambda
(`billing_bridge.router.handler`) + SQS intake queue + DLQ
(`maxReceiveCount` 5) + consumer Lambda (`billing_bridge.consumer.handler`) +
reconciliation-sweeper Lambda (`billing_bridge.sweeper.handler`, Scheduler
rule `rate(1 minute)`, function ARN directly — no alias, ADR-0012). The
migration custom resource applies the four DSQL tables (`billing_instruction`,
`billing_state`, `billing_fallout`, `billing_bridge_outbox`) + async indexes
(byte-identical bundled copies, parity-enforced; `schema_migrations` ledger —
re-deploys are no-ops). Four **additive** Cedar policies are created in the
Identity store by `CfnPolicy` resources: `name/billingSubmitInstruction`,
`name/billingManageInstruction`, `name/billingViewRegistry` (the
`viewIntegrationSystem` grant to the M2M client) and
`name/billingBridgePublishBinding` (pins the publisher client to
`sourceComponent == "billing-bridge"`). The intake queue policy grants
`SendMessage` **only** to the stack-created submitter role
(`galaxy-dev-billing-bridge-submitter`, trust = account root — the dev test
harness assumes it; change 6 revisits the trust scope). The receiver callback
secret `galaxy/dev/billing-bridge/callback-hmac` is read **only** by the API
function's role (TM-IS-01/TM-IS-04 split — the consumer and sweeper do not even
get `GALAXY_CALLBACK_HMAC_SECRET_ARN`). Outputs: `ApiEndpoint`,
`IntakeQueueUrl`, `IntakeQueueArn`, `SubmitterRoleArn`, `ApiFunctionRoleArn`.

**Registry registration (deploy-plan step — the m-0380 lesson):** after both
stacks deploy, run the idempotent registration script (it reads the **live**
stack outputs):

```bash
AWS_PROFILE=aws-toolkit python3 scripts/register-nrm-simulator.py
```

It ensures, via the hub management API (the save-time validation + audit path):
the registry-namespace API-key secret (mirrored from the simulator's own), the
four JSONata mappings (`startcharge-req` / `startcharge-resp` /
`stopcharge-req` / `stopcharge-resp`, created **active**), and the registry
entry `nrm-simulator` (kind `billing`, mode `simulator`, `startCharge`
callback-completion with a `/v1/charges/{id}` poll fallback, `stopCharge`
sync). Re-running is a no-op. Verify:
`GET …/integrationSystem?kind=billing` → exactly one entry.

Verify: both stacks' outputs are present; a re-deploy reports **no changes**.
Diagnose a failed migration or seed resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-BillingBridge \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, Migration Plan step 6)

Then the manual checks (task 10.2), with an admin-capable token (the delivered
`galaxy-admin` user works via `adminFullAccess`):

```bash
API_URL=<BillingBridge ApiEndpoint output>
BASE="$API_URL/tmf-api/billingBridgeManagement/v5"
ADMIN_TOKEN=<admin access token>

# 1. Unauthenticated submit → TMF-shaped 401 (no token).
curl -si -X POST "$BASE/billingInstruction" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{}' | head -1

# 2. Unauthorized caller → 403 (galaxy-pm on any command).
# 3. Submit a charge-start for a billable item (product-catalog needs the
#    billable spec seeded — deploy-1) → 201 accepted → sent → confirmed,
#    billingState active + exactly one charge in the simulator,
#    BillingInstructionStateChangeEvent and CustomerBillStateChangeEvent on
#    the bus (listener registered with component=billing-bridge — the
#    m-0082 caveat).
# 4. Duplicate Idempotency-Key over the other entry (async queue with the
#    submitter role) → original result, one instruction.
# 5. Switch the simulator to reject-charge-start → next activation → failed +
#    fallout item naming the order item, system and reason; switch back and
#    operator retry → active with the same key, no double-bill.
# 6. Cancel a sent instruction → 409 PastPointOfNoReturn; charge-stop for an
#    active item → stopped.
# 7. No registered billing system (registry entry disabled) → 400
#    BillingSystemNotRegistered, no instruction created.
```

Record the results (endpoints, smoke outcomes, the cost check — no
hourly-charged service is added; the new Secrets Manager secrets ≈ $1.60/month)
in `openspec/changes/archive/2026-12-12-add-nrm-simulator-and-billing-bridge/factory/deploy-report.md`,
then run the real-AWS integration suite (task 9.3). The demo walkthrough is
`docs/demo/add-nrm-simulator-and-billing-bridge.md`.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| `401 InvalidAudience` with the M2M token on the API | Expected — the publisher client is the hub-publish identity, not an API caller | Use a user token (PKCE) for API calls |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the ComponentIdentities `PublisherClientIds` entry and the `ModelRegistryPublishBinding` policy exists in the store |
| `503 PolicyServiceUnavailable` on any operation | Verified Permissions unreachable | Fail closed by design — retry; never a workaround toggle |
| Events never reach a listener | EventHub not redeployed with the `model_registry_outbox` registry entry, or listener registered with `eventType=` | Redeploy EventHub; register listeners with `component=model-registry` (m-0082 caveat) |
| `409 SecretReferenceMissing` at resolution | The referenced secret was deleted | Re-store the key and PATCH the profile's `secretReference` (rotation steps above) |
| Connectivity test `unhealthy: unreachable` with a real provider URL | SSRF guard rejected the host (private/link-local/metadata range) or DNS failure | The guard is intentional (T-4); only public provider endpoints are allowed |
| First `cdk deploy` fails at the `HubCallerSeed` custom resource | Transient first-deploy propagation race (IAM role/policy + DSQL connection on a freshly-created stack — deploy-report §6) | Re-deploy `Galaxy-dev-BillingBridge` — CFN rolled back automatically; nothing was deleted |
| `400 BillingSystemNotRegistered` on every charge-start | The registry entry was never registered (or was disabled) | Run `scripts/register-nrm-simulator.py` (idempotent); verify `GET …/integrationSystem?kind=billing` |
| `400 AmbiguousBillingSystem` | More than one live entry of kind `billing` | Disable the extra entry — the demo registers exactly one |
| Events never reach a registered listener | EventHub not redeployed with the `billing_bridge_outbox` registry entry | Redeploy `Galaxy-dev-EventHub`; register listeners with `component=billing-bridge` (m-0082 caveat) |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the ComponentIdentities `PublisherClientIds` entry and the `name/billingBridgePublishBinding` policy exists in the store |
| `500` on every create while reads pass | Missing DynamoDB idempotency verb (the m-0015 class) | Compare the API function's IAM grant list against the identity stack's (all five verbs) |
| `503 PolicyServiceUnavailable` on commands | Verified Permissions unreachable | Fail closed by design — retry; reads keep working |
| Callback confirmations rejected 401 `InvalidSignature` | Receiver-secret split broken (TM-IS-01) — the signer holds the wrong secret | The hub signs with the receiver secret `galaxy/dev/billing-bridge/callback-hmac`; the simulator signs **to the hub** with the registry-namespace secret — check which leg failed in the logs |
| Instructions stay `accepted` forever; sweeper errors | The sweeper's hub wiring, or the hub unreachable | Check the sweeper's CloudWatch logs; the sweeper re-dispatches with the same key — no state is lost |

### Operations knobs

- **Sweeper cadence** (`sweeper_interval`): the Scheduler rule is
  `rate(1 minute)`; the retry-policy env vars
  (`GALAXY_BILLING_MAX_ATTEMPTS` / `_BACKOFF_INITIAL` /
  `_BACKOFF_COEFFICIENT` / `_BACKOFF_MAX` / `_CONFIRMATION_TIMEOUT` /
  `_DISPATCH_GRACE`, defaults 5 / PT2S / 2.0 / PT5M / PT2M / PT30S) are set in
  `infra/lib/billing-bridge-stack.ts` — change there and redeploy (no runtime
  config surface). A demo wanting a fast fail-over can lower
  `GALAXY_BILLING_MAX_ATTEMPTS` to 1.
- **Change-6 handover (orchestration):** the async submitter is the future
  orchestration — it imports the stack's `SubmitterRoleArn` output; the
  submitter role's trust (account root) is the seam and **change 6 revisits
  the trust scope**. The hub **adopts** the registry-namespace callback secret
  `galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac` (do not
  duplicate it).

## 3o. Project-management stack — deploy (add-project-management-core)

One new stack plus **four additive entries** (design › Migration Plan 2–4; all
are config/registry additions — no existing behavior changes):

1. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'project-management', clientName:
   'galaxy-dev-project-management-m2m', secretName:
   'galaxy/dev/project-management/m2m-client-secret'}` — its client id folds
   into the **hub's** `GALAXY_AUTH_AUDIENCE` automatically (ADR-0004); deploy
   ComponentIdentities **before** ProjectManagement (the stack consumes the
   client id).
2. `Galaxy-dev-Identity` `buildCedarSchema()` += the
   `GalaxyIdentity::Action::"readProjectData"` / `"manageProjectData"` actions
   and the `ProjectCollection` / `ProjectRecord` entity types — deploy Identity
   before ProjectManagement. The five Cedar policies are `CfnPolicy` resources
   of the **ProjectManagement** stack (`name/projectManagementReadCollection`,
   `name/projectManagementReadAssignedRecord`,
   `name/projectManagementManageRecord`, `name/projectManagementRegisterHub`,
   `name/projectManagementPublishBinding`), plus the
   `name/projectManagementResolveReferenceClient` named-Client permit in the
   **PartyAccount** stack (the consumer's party-account customer resolution —
   without it every projection event dead-letters).
3. `Galaxy-dev-EventHub` sweeper env `GALAXY_OUTBOX_TABLES` +=
   `project_outbox` — redeploy EventHub **before** (or together with)
   ProjectManagement. The component's hub-listener registration (query
   `component=product-ordering`) runs as a custom resource **inside** the
   ProjectManagement stack (ensure-idempotent — re-registration creates no
   duplicates).
4. `Galaxy-dev-ProductOrdering`: the PM M2M client id is appended to the API
   function's `GALAXY_AUTH_AUDIENCE` via the `projectManagementM2mClientId`
   prop (the PM-DEFECT-2 fix, commit `793b4d7`) — the audience is an explicit
   prop list, it does **not** fold in automatically for this API. Deploy
   ProductOrdering before ProjectManagement (the consumer reads orders back
   with its own M2M token).

Full deploy order (Foundation is delivered; the additive updates to the
existing stacks go first):

```text
Foundation → Identity → ComponentIdentities → EventHub
           → PartyAccount → ProductOrdering → ProjectManagement
```

```bash
cd infra
npx cdk deploy Galaxy-dev-Identity --profile aws-toolkit
npx cdk deploy Galaxy-dev-ComponentIdentities --profile aws-toolkit
npx cdk deploy Galaxy-dev-EventHub --profile aws-toolkit
npx cdk deploy Galaxy-dev-PartyAccount --profile aws-toolkit
npx cdk deploy Galaxy-dev-ProductOrdering --profile aws-toolkit
npx cdk deploy Galaxy-dev-ProjectManagement --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**`Galaxy-dev-ProjectManagement`** (new): HTTP API (base path
`/tmf-api/projectManagement/v5`, handler-side auth — the authorizer seam is
deliberately unset) + router Lambda (`project_management.router.handler`, the
16 contracted operations) + consumer Lambda
(`project_management.consumer.handler`, SQS ESM on the delivery queue
`galaxy-eventhub-project-management` + DLQ, `maxReceiveCount` 5, batch 10,
`ReportBatchItemFailures`). The migration custom resource applies the eight
DSQL tables (`project_customer_project`, `project_site`, `project_order`,
`project_order_site`, `project_order_item`, `project_milestone`,
`project_ra_item`, `project_task`) + async indexes + `project_outbox`
(byte-identical bundled copies, parity-enforced; `schema_migrations` ledger —
re-deploys are no-ops). The consumer's env drops only the JWT/Cedar/idempotency
vars and retains the dedupe table, hub publish URL, both fixed base URLs and
the M2M vars (design › §8). Outputs: `ApiEndpoint`, `DeliveryQueueUrl`.

Verify: the stack's outputs are present; a re-deploy reports **no changes**
(task 9.1); the hub-listener registration is ensure-idempotent (no duplicates).
Diagnose a failed migration or registration resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-ProjectManagement \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, Migration Plan step 6)

```bash
PM_URL=<ProjectManagement ApiEndpoint output>
# 1. Unauthenticated reads → TMF-shaped 401 (no token) on all five
#    collections (customerProject, projectSite, milestone, raItem,
#    projectTask).
curl -si "$PM_URL/tmf-api/projectManagement/v5/customerProject" | head -1
# 2. Accept a CPQ order for a seeded customer (customer-a) → the customer
#    project appears with its sites + milestone (event-fed; the full
#    walkthrough — including the jeopardy forward seam, RAID/task transitions
#    and the scoping legs — is docs/demo/add-project-management-core.md).
# 3. Raise a risk and close it → two timestamped transitions.
# 4. Assigned PM (galaxy-pm → customer-a) sees the project; a request for an
#    unassigned customer's project → clean TMF 403 with no data.
# 5. Real-AWS suite (task 8.3 — 14 tests, all 24 spec-delta scenarios):
GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_project_management_dev.py -q
```

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Projection never materializes; consumer logs 401 `InvalidAudience` on the order read-back | The PM M2M client missing from the product-ordering audience (the PM-DEFECT-2 class) | Check `Galaxy-dev-ProductOrdering`'s `GALAXY_AUTH_AUDIENCE` includes the ComponentIdentities `projectManagementClientId`; redeploy |
| Every projection event dead-letters on customer resolution (404) | The order's relatedParty customer is not registered in party-account (e.g. the stale `party-acme` template default) | Re-point the CPQ template's relatedParty at a registered customer (the demo's setup step) |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the ComponentIdentities entry and the `name/projectManagementPublishBinding` policy exists in the store |
| Consumer's party-account resolution denied (Cedar) | The `name/projectManagementResolveReferenceClient` permit missing | Redeploy `Galaxy-dev-PartyAccount` (the permit is a PartyAccount-stack resource) |
| Events never reach a registered listener | Listener registered with `eventType=` instead of `component=` (m-0082) | Register with `component=project-management` |
| `503 PolicyServiceUnavailable` on reads/writes | Verified Permissions unreachable | Fail closed by design — retry; the consumer is unaffected (no Cedar call) |

### Operations knobs

- **Delivery queue:** `galaxy-eventhub-project-management` (+ `-dlq`,
  `maxReceiveCount` 5) — the Studio DLQ redrive (change 9) picks up dead
  letters; consumers dedupe on `eventId`, so a redrive is effect-free.
- **Forward seam:** the jeopardy signal's producer lands with orchestration
  (skeleton #6, `add-orchestration`) — the consumer branches on the pinned
  payload `{orderId, orderItemId, jeopardy, reason, at}` (inline in
  `contracts/asyncapi/project-management.yaml`), so the reconciliation needs
  no change here. Until then the leg is inert (the test suite seeds the signal
  directly).

**Additive extension — `add-project-reporting-and-appointments` (#7).** The
same stack was extended additively (no new stack, no new secret): the command
queue `project-management-commands` + DLQ + ESM and the command-consumer
Lambda (async command entry), the documents bucket
`galaxy-dev-project-management-documents` (report PDFs under
`project-reports/`), the router env additions (`DOCUMENTS_BUCKET_NAME`,
`REPORT_DOWNLOAD_TTL_SECONDS`) and its `project-reports/*` S3 grant, and
migrations `0021`–`0028` (the `project_appointment` + `project_status_report`
tables). **Migration-CR caveat (deploy-report §3):** the migration custom
resource has static properties, so an UPDATE deploy does not re-invoke it —
after an additive-migration deploy, invoke the deployed `MigrationFunction`
directly (ledger-idempotent; a second invocation reports `applied: 0`).
Rollback of these additions: §5 "add-project-reporting-and-appointments (#7)
rollback".

**Additive extension — `add-project-documents-and-notes`.** The same stack was
extended additively (no new stack, no new secret, **no new environment
variable**): the router role's documents-bucket grant extends to
`project-documents/*` (Get/Put + Delete for staging cleanup — there is no
`s3:CopyObject` IAM action; the staging→final copy is authorized by Get on the
source + Put on the destination) and `project-documents-staging/*` (Get/Put/
Delete + ListBucket with the prefix condition); **one lifecycle rule** expires
`project-documents-staging/` after 1 day (the orphan backstop — the
`project-documents/` and `project-reports/` prefixes are excluded); the SSM
document-policy parameter (below); and migrations `0060`–`0073` (the
`project_document`, `project_document_version`, `project_document_requirement`
and `project_note` tables). **Migration-CR caveat (deploy-report §3):** the
migration custom resource has static properties, so an UPDATE deploy does not
re-invoke it — after this deploy, invoke the deployed `MigrationFunction`
directly (ledger-idempotent; a second invocation reports `applied: 0`).
Rollback of these additions: §5
"add-project-documents-and-notes rollback".

### Editing the document upload policy (no deploy)

The upload restrictions (max file size, MIME allow-list) and the custom
document-type vocabulary live in **one SSM String parameter** —
`/galaxy/dev/project-management/document-policy` — as closed JSON:

```json
{
  "maxFileSizeBytes": 26214400,
  "allowedMimeTypes": ["application/pdf", "application/msword", "..."],
  "customDocumentTypes": []
}
```

**The parameter is seeded ONCE by a custom resource (RC-PD-1)** —
`Custom::GalaxyProjectManagementDocumentPolicySeed` (handler
`infra/lambda/project-management-document-policy-seed`), **not** as a
CDK-managed `ssm.StringParameter`. A template-managed value would be
drift-corrected on every `cdk deploy`, silently reverting any operator edit
back to the declared defaults and breaking the deploy-free promise. The seed
CR creates the parameter **only when absent** (Put without overwrite), is a
no-op on Update, and removes it on stack Delete (the teardown note in §5).
Both the router's read-only `ssm:GetParameter` grant and the seed function's
Get/Put/Delete grants target the exact deterministic parameter ARN — no
wildcard.

**To change the restrictions, edit the parameter in place — no deployment:**

```bash
POLICY_PARAM=/galaxy/dev/project-management/document-policy

# 1. Read the current value:
aws ssm get-parameter --name "$POLICY_PARAM" --profile aws-toolkit --region us-east-2 \
  --query Parameter.Value --output text

# 2. Edit it (example: add a custom document type; keep the schema closed —
#    only maxFileSizeBytes / allowedMimeTypes / customDocumentTypes):
aws ssm get-parameter --name "$POLICY_PARAM" --profile aws-toolkit --region us-east-2 \
  --query Parameter.Value --output text \
  | python3 -c 'import json,sys; p=json.load(sys.stdin); p["customDocumentTypes"]=["siteSurveyReport"]; print(json.dumps(p))' > policy.json
aws ssm put-parameter --name "$POLICY_PARAM" --type String --overwrite \
  --value "$(cat policy.json)" --profile aws-toolkit --region us-east-2

# 3. Verify — the change is live within the reader's 30 s TTL, no deploy:
sleep 31
PM_URL=<ProjectManagement ApiEndpoint output>
curl -s "$PM_URL/tmf-api/projectManagement/v5/documentUploadPolicy" \
  -H "Authorization: Bearer $PM_TOKEN" | python3 -m json.tool
curl -s "$PM_URL/tmf-api/projectManagement/v5/documentType" \
  -H "Authorization: Bearer $PM_TOKEN"   # the vocabulary shows the custom type
```

**Behavior while editing (the reader's pinned failure modes):**

- **TTL:** the router caches the policy for a **30-second monotonic
  in-process TTL** per Lambda execution environment — an edit takes effect
  within ≤30 s per warm environment (the verification above waits 31 s).
- **Malformed JSON is a read failure:** the reader parses with a closed
  Pydantic model (`extra: forbid`), so a typo **cannot widen restrictions** —
  it serves the last-known-good policy (below) and logs a warning. Validate
  the JSON before `put-parameter` if you can.
- **SSM outage:** a `GetParameter` failure serves the **last-known-good**
  policy if the cache holds one (any age — a stale restriction is still a
  restriction); a **cold environment with no cache** refuses upload operations
  with TMF `503 PolicyUnavailable` — fail closed, an unvalidated upload is
  never accepted.
- **Tightening caveat (threat model TM-3):** the last-known-good rule holds
  for *loosening* but not for *tightening* — if you remove a MIME type after
  an incident while SSM is unavailable, warm environments keep serving the
  stale allow-list **beyond the advertised ≤30 s TTL**. An SSM outage can
  delay a restriction rollout; for an urgent tightening during an SSM outage,
  the only immediate lever is the stack itself (revert the policy edit is
  impossible while SSM is down — plan for it).
- **A redeploy never reverts your edit** (RC-PD-1) — but a **stack destroy +
  recreate** re-seeds the declared defaults (the CR's Delete removes the
  parameter with the stack; the next deploy seeds it fresh).

## 3p. Orchestration stack — deploy (add-orchestration)

One new stack plus **four additive entries** (design › Migration Plan 2–5; all
are config/registry additions — **no delivered component's data or behavior
changes**; orchestration only reads their APIs and events):

1. `Galaxy-dev-Identity` — the **client-id-independent** Cedar entries only:
   the two Cedar **schema actions** `orchestrationCommand` and the **new read
   action `viewOrchestrationData`** (+ their entity types) in
   `buildCedarSchema()`, and the two **role-keyed grants**
   (`name/orchestrationCommandAccess` → order-operations;
   `name/orchestrationReadAccess` → order-operations + integrationEngineer,
   admin riding the delivered `adminFullAccess` blanket; **not**
   customerProjectManager; fail closed like commands — m-1129/TM-ORCH-01). The
   **client-id-pinned** policies (`registerHub`, the `publishEvent` binding,
   the named-Client report grants) live in the **Orchestration** stack (entry
   4 below), **not** here: they interpolate the orchestration M2M client id,
   which ComponentIdentities provisions, and ComponentIdentities depends on
   Identity — pinning them in Identity would close a CFN cycle (m-1143; the
   delivered `serviceOrderingCommand`/`serviceOrderingRegisterHub`/
   `serviceOrderingPublishBinding` precedent). Deploy Identity **before**
   Orchestration.
2. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'orchestration', clientName:
   'galaxy-dev-orchestration-m2m', secretName:
   'galaxy/dev/orchestration/m2m-client-secret'}` — its client id folds into
   the **hub's** `GALAXY_AUTH_AUDIENCE` automatically (ADR-0004); deploy
   ComponentIdentities **before** Orchestration (the stack consumes the client
   id as a prop).
3. `Galaxy-dev-EventHub` sweeper env `GALAXY_OUTBOX_TABLES` +=
   `orchestration_outbox` — redeploy EventHub **before** (or together with)
   Orchestration. The component's three hub-listener registrations run as a
   custom resource **inside** the Orchestration stack, with **distinct**
   consumer_ids (the m-1253 decision m-1259 — the hub derives the bus-rule AND
   delivery-queue name from the consumer_id and enforces one active
   registration per consumer, migration 0008): `sqs:orchestration-so`
   (`component=service-ordering`), `sqs:orchestration-po`
   (`component=product-ordering`) and `sqs:orchestration-self`
   (`component=orchestration` — own item events). Ensure-idempotent —
   re-registration reports AlreadyRegistered per consumer, creates no
   duplicates. The handler also **retires the legacy single-consumer
   registration** (`orchestration`, superseded) so the stale bus rule does not
   dangle after the old queue is replaced (idempotent — once retired the list
   finds nothing).
4. `Galaxy-dev-IntegrationHub` — a `hub_caller` seed row for `orchestration`
   with `mode='durable'` (the delivered ADR-0017 registry; the hub then honors
   `callbackId` and completes durable waits), **plus the cross-stack IAM grant
   the durable-completion path needs** (TM-ORCH-03): the hub's execution role
   gains `lambda:SendDurableExecutionCallbackSuccess` +
   `lambda:SendDurableExecutionCallbackFailure` on the **orchestration
   plan-item function ARN only** (`galaxy-dev-orchestration-plan-item`, no
   wildcard, no other function, no `lambda:InvokeFunction`), as an additive
   IntegrationHub-stack entry built from the **deterministic ARN string** of
   the plan-item function (explicit `functionName`, a shared exported constant;
   **never a cross-stack token reference** — Orchestration consumes
   IntegrationHub's endpoint, so an IntegrationHub → Orchestration token
   reference would close a CFN cycle; the delivered m-0751 precedent). Deploy
   IntegrationHub **before** Orchestration. Without the grant the
   durable-completion path fails at runtime; without the ARN pin it is
   over-scoped.

Full deploy order (Foundation is delivered; the additive updates to the
existing stacks go first):

```text
Foundation → Identity → ComponentIdentities → EventHub
           → IntegrationHub → Orchestration
```

```bash
cd infra
npx cdk deploy Galaxy-dev-Identity --profile aws-toolkit
npx cdk deploy Galaxy-dev-ComponentIdentities --profile aws-toolkit
npx cdk deploy Galaxy-dev-EventHub --profile aws-toolkit
npx cdk deploy Galaxy-dev-IntegrationHub --profile aws-toolkit
npx cdk deploy Galaxy-dev-Orchestration --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
node scripts/merge-cdk-outputs.mjs   # refresh infra/cdk-outputs.dev.json
```

**`Galaxy-dev-Orchestration`** (new): HTTP API (base path
`/tmf-api/processFlowManagement/v4`, handler-side auth — the authorizer seam is
deliberately unset) + router Lambda (`orchestration.router.handler`, the 14
contracted operations) + coordinator Lambda (`orchestration.coordinator.handler`,
**THREE SQS ESMs** — one per hub delivery queue `galaxy-eventhub-orchestration-so`
/ `-po` / `-self` (+ a DLQ each, `maxReceiveCount` 5, batch 10,
`ReportBatchItemFailures`; the coordinator branches on `detail.type` and
validates each event's `source` against the consuming queue's component,
TM-ORCH-04) + the **plan-item
durable function** (`orchestration.item_execution.handler`, the repository's
first Lambda Durable Functions use — created **with durable execution enabled**
via `durableConfig`, published version + alias **`live`**, execution role with
`AWSLambdaBasicDurableExecutionRolePolicy` + self-invoke for the rollover +
`SendDurableExecutionCallback*` for the coordinator/fallout path) + sweeper
Lambda (`orchestration.sweeper.handler`, EventBridge Scheduler `rate(5 min)`).
The migration custom resource applies the six DSQL tables
(`orchestration_plan`, `orchestration_plan_item`, `orchestration_fallout_task`,
`orchestration_plan_revision`, `orchestration_order_status`,
`orchestration_outbox`) + async indexes (byte-identical bundled copies,
parity-enforced; `schema_migrations` ledger — re-deploys are no-ops). The
stack also carries the **client-id-pinned Cedar policies**
(`name/orchestrationRegisterHub`, `name/orchestrationPublishBinding` pinned to
`sourceComponent == "orchestration"`, the named-Client report grants
`name/orchestrationServiceOrderReport` / `name/orchestrationProductOrderReport`
— TM-ORCH-05, `Client::<id>`-bound, never a blanket `principal is Client` —
and `name/orchestrationHubLegacyCleanup` granting `listHub` +
`unregisterHub` for the m-1253 legacy-consumer retire), consuming the
`m2mClientId` from ComponentIdentities as a prop. Outputs: `ApiEndpoint`,
`DeliveryQueueUrls` (JSON map consumerId → queueUrl — the three hub bus-rule
targets), `PlanItemFunctionArn`.

Verify: the stack's outputs are present; a re-deploy reports **no changes**
(task 10.1); the hub-registration custom resource is ensure-idempotent (re-running
reports AlreadyRegistered per consumer); the galaxy-events bus carries the
THREE rules `galaxy-eventhub-orchestration-so` / `-po` / `-self` (one per
consumer — the m-1253 fix) and the legacy `orchestration` consumer is retired
(the registration handler's cleanup; its rule is gone). Diagnose a failed migration or registration
resource with:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-Orchestration \
  --profile aws-toolkit --region us-east-2
```

Already-applied migrations are skipped on retry, so a re-deploy resumes where
the failure stopped.

### Smoke (deploy verification, Migration Plan step 7 / task 10.2)

```bash
ORCH_URL=<Orchestration ApiEndpoint output>
# 1. Unauthenticated read → TMF-shaped 401 (no token).
curl -si "$ORCH_URL/tmf-api/processFlowManagement/v4/processFlow" | head -1
# 2. CPM-role caller (galaxy-pm) → 403 on reads AND commands (viewOrchestrationData
#    / orchestrationCommand are not granted to customerProjectManager).
# 3. Accept a CPQ order → service orders → plans built (ServiceOrderCreateEvent)
#    → items execute against the integration-hub stub: ONE hub-completed durable
#    wait (the stub's signed callback completes the wait via the callbackId —
#    proves the TM-ORCH-03 cross-stack grant end to end).
# 4. A scripted failure lands in fallout and an operator retry resumes it;
#    jeopardy raises and clears.
# 5. The plan graph (GET /processFlow/{id}) and the order status
#    (GET /orderStatus/{orderId}) read back from the projections.
# 6. Real-AWS suite (task 8.4 — run AFTER this deploy):
GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_orchestration_dev.py -q
```

The full walkthrough — including the demo story (plan graph, callbacks
resolving waits, saga compensation, fallout + operator retry, jeopardy) — is
`docs/demo/add-orchestration.md`.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| A hub-completed durable wait never completes (the item stays `waiting`) | The TM-ORCH-03 cross-stack grant missing, or the `hub_caller` row not in `durable` mode | Check the IntegrationHub stack's grant on `galaxy-dev-orchestration-plan-item` and the `hub_caller` seed row (`mode='durable'`); redeploy IntegrationHub |
| Publish rejected 403 at the hub boundary | Wrong M2M client, or the publish binding not yet resolved | Check `GALAXY_M2M_CLIENT_ID` matches the ComponentIdentities entry and the `name/orchestrationPublishBinding` policy exists in the store |
| Upstream report denied (Cedar) | The named-Client report grant missing | Redeploy `Galaxy-dev-Orchestration` (the `name/orchestrationServiceOrderReport` / `name/orchestrationProductOrderReport` permits are Orchestration-stack resources) |
| `503 PolicyServiceUnavailable` on reads/commands | Verified Permissions unreachable | Fail closed by design — retry; the coordinator/sweeper are unaffected (no Cedar call on those paths) |
| Events never reach a registered listener | Listener registered with `eventType=` instead of `component=` (m-0082) | Register with `component=orchestration` |
| Plan-item invoke fails with an unqualified-ARN error | The durable function invoked unqualified | Invocations use the **qualified alias** `live` ARN (`GALAXY_PLAN_ITEM_FUNCTION_ARN`); unqualified fails for durable functions |

### Operations knobs

- **Delivery queues:** `galaxy-eventhub-orchestration-so` / `-po` / `-self`
  (+ a `-dlq` each, `maxReceiveCount` 5) — the Studio DLQ redrive (change 9)
  picks up dead letters; the coordinator dedupes on `eventId`, so a redrive is
  effect-free.
- **Sweeper cadence:** the EventBridge Scheduler rule fires `rate(5 min)` —
  jeopardy for timer-less items can lag the threshold by up to 5 minutes
  (step-timer items raise jeopardy exactly at their `jeopardyAfter` wait
  timeout); the risk fraction is `GALAXY_JEOPARDY_RISK_THRESHOLD` (default
  `0.2`).
- **Forward seam:** the jeopardy signal's consumer is project-management
  (§3o "Forward seam") — orchestration's `PlanJeopardyRaisedEvent` /
  `PlanJeopardyClearedEvent` carry the pinned payload, so the reconciliation
  needs no change there.

Rollback of this change: §5 "Orchestration stack teardown".

## 3q. Notifications stack + email-capture simulator — deploy (add-notification-service)

Two new stacks plus **four additive cross-stack entries** (design › Migration
Plan + Stack layout; all additive entries are config/registry additions —
**no delivered component's data or behavior changes**; the notifications
component only reads their APIs and events):

1. `Galaxy-dev-ComponentIdentities` `PUBLISHER_REGISTRY` +=
   `{component: 'notifications', clientName:
   'galaxy-dev-notifications-m2m', secretName:
   'galaxy/dev/notifications/m2m-client-secret'}` — its client id folds into
   the **hub's** `GALAXY_AUTH_AUDIENCE` automatically (ADR-0004); deploy
   ComponentIdentities **before** Notifications (the stack consumes the
   client id as a prop).
2. `Galaxy-dev-Identity` Cedar: the **`manageNotificationRules`** (admin) and
   **`operateNotifications`** (orderOperations; admins pass) actions/policies,
   plus the M2M Client read grants bound to `sourceComponent == "notifications"`
   on identity-access `user`/`userRole`/`role`/`customerAssignment` +
   project-management `projectTask`/`customerProject` + product-ordering
   `productOrder` reads (build verifies each callee's delivered gate posture —
   audience-only vs audience+Cedar, the m-1252 lesson — and follows it).
   Deploy Identity **before** Notifications.
3. `notificationsM2mClientId` audience props on the `Galaxy-dev-ProductOrdering`,
   `Galaxy-dev-ProjectManagement` and `Galaxy-dev-IdentityAccess` stacks (the
   m-1252 pattern, applied up front) — redeploy those stacks **before** (or
   together with) Notifications.
4. `Galaxy-dev-EventHub` sweeper env `GALAXY_OUTBOX_TABLES` +=
   `notification_outbox` — redeploy EventHub **before** (or together with)
   Notifications (announcement recovery).

The **capture API-key secret** `galaxy/dev/email-capture-simulator/api-key`
is provisioned by CDK with the email-capture simulator stack (the
inventory-simulator precedent — the value is generated, stored in Secrets
Manager only, never in code, the repo or logs, V-7).

**Deploy order** (the approval prompt is the human gate):

```text
Foundation → Identity → ComponentIdentities → EventHub
  → ProductOrdering / ProjectManagement / IdentityAccess (audience props)
  → EmailCaptureSimulator → Notifications
```

```bash
cd infra
npx cdk deploy Galaxy-dev-EmailCaptureSimulator Galaxy-dev-Notifications \
  --profile aws-toolkit --outputs-file cdk-outputs.dev.json
```

The Notifications stack owns: the DSQL cluster + database + the migrations
custom resource (**sole holder of `DbConnectAdmin`** — every runtime role
holds plain `DbConnect`, TM-7); DynamoDB
`galaxy-notifications-consumed-events` (TTL 7 d) +
`galaxy-notifications-run-lock`; the three hub delivery queues
`galaxy-eventhub-notifications-{po,orch,pm}` + DLQs (hub-verified redrive
policy, `maxReceiveCount` 5) + `notifications-rule-commands` + DLQ; the four
Lambdas (`notifications-api`, `notifications-event-consumer` with SQS ESM × 3,
`notifications-sweep`, `notifications-command-consumer`) + the two CR
functions; the HTTP API + Cognito JWT authorizer; the EventBridge Scheduler
rules (`rate(1 hour)` sweep, `rate(1 day)` retention); and the deploy-time
CRs, which run at deploy and are **idempotent re-runs**:

- **migrations CR** — the 18 files + the outbox table, idempotent via the
  `schema_migrations` ledger;
- **seed CR** — the six seed rules, **all enabled**, ensure-by-natural-key
  (the `name` unique index is the idempotency key; a re-deploy is a no-op):
  `po-sent-order-operations` carries recipient specifier
  `role:orderOperations` (delivered TMF role name, exact match) and
  `at-risk-placeholder` is enabled on `PlanItemAtRiskRaisedEvent` (producer
  ownership remains `add-four-date-model`);
- **listener-registration CR** — the three component-scoped hub registrations
  (`notifications-po` / `-orch` / `-pm`; 201 / 409 `AlreadyRegistered` → done).

### Smoke (deploy verification, task 11.2)

With an admin token (`ADMIN_TOKEN`) and the `ApiEndpoint` output of
`Galaxy-dev-Notifications`. The same checks ship as the operator smoke script
`scripts/smoke_notifications_deploy.py` (`AWS_PROFILE=aws-toolkit python3
scripts/smoke_notifications_deploy.py`), or run the steps by hand:

```bash
NOTIF_BASE="<ApiEndpoint>/tmf-api/notificationManagement/v1"

# 1. The six seeded rules, ALL enabled — at-risk enabled on
#    PlanItemAtRiskRaisedEvent, po-sent recipient specifier role:orderOperations:
curl -s "$NOTIF_BASE/notificationRule?limit=100" -H "Authorization: Bearer $ADMIN_TOKEN" \
  | python3 -c 'import json,sys; [print(r["name"], "enabled=" + str(r["enabled"]), r.get("eventTypes"), r.get("recipientSpecifiers")) for r in json.load(sys.stdin)]'
# 2. No token → TMF-shaped 401:
curl -s -o /dev/null -w '%{http_code}\n' "$NOTIF_BASE/notificationRule"
# 3. A non-admin caller's rule create → 403 (PM_TOKEN on a mutation):
curl -s -X POST "$NOTIF_BASE/notificationRule" -H "Authorization: Bearer $PM_TOKEN" \
  -H "Content-Type: application/json" -H "Idempotency-Key: smoke-$(uuidgen)" \
  -d '{"name": "smoke", "category": "jeopardy", "triggerKind": "event",
       "eventTypes": ["PlanJeopardyRaisedEvent"], "channels": ["in-app"],
       "recipientSpecifiers": [{"kind": "projectPm"}], "severity": "info",
       "inAppTitleTemplate": "t", "inAppBodyTemplate": "b",
       "emailSubjectTemplate": "s", "emailBodyTemplate": "e"}' \
  -w '\n%{http_code}\n'
# 4. Propagation: publish a synthetic jeopardy envelope on the bus (the demo
#    doc's step 3) → the assigned PM's notification within 30 s + the
#    captured email in the inbox (docs/demo/add-notification-service.md).
# 5. At-risk propagation: publish a synthetic PlanItemAtRiskRaisedEvent for
#    the same customer-a order (the demo doc's step 4) → the assigned PM's
#    at-risk notification within 30 s (the seeded enabled at-risk rule).
# 6. The on-demand sweep → a task-due notification for an open task in its
#    due-date window (the demo doc's step 7).
```

Then run the real-AWS integration suite (task 9.3 — deploy-gated; moto
cannot catch IAM gaps):

```bash
GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_notifications_dev.py -q
```

A re-deploy must report **no changes**; the seed + registration re-runs are
no-ops. Cost check: no hourly-charged service added (scale-to-zero Lambdas +
DSQL serverless + per-message SES + usage-billed capture simulator) — idle
cost stays ≈ $0.

### Common failures

- **Consumer rejects every message** (`component-prefix mismatch` /
  `unknown delivery queue`): the ESM wiring is a deployment defect — check
  the three `galaxy-eventhub-notifications-*` queue ARNs on the consumer's
  event-source mappings.
- **Resolution fails for every event** (messages redeliver → DLQ): the M2M
  audience props (entry 3) or the Cedar M2M read grants (entry 2) are missing
  — the consumer's upstream reads get 401/403.
- **No captured emails** (transport=capture): check
  `GALAXY_EMAIL_CAPTURE_URL` (validated absolute-https at startup — a bad
  value fails the consumer's cold start) and the API-key secret grant.
- **Announcements never reach the bus**: `notification_outbox` is missing
  from the EventHub sweeper's `GALAXY_OUTBOX_TABLES` (entry 4).

### Operations knobs

- **Email transport:** `GALAXY_EMAIL_TRANSPORT` (`capture` ↔ `ses`) is fixed
  stack configuration — switching to SES is a stack-config change (verified
  sender identity + the scoped `ses:SendEmail` grant), never a rule or user
  edit (ADR-0028).
- **Sweep cadence:** the Scheduler rules fire `rate(1 hour)` (sweep) /
  `rate(1 day)` (retention); the demo uses the authorized on-demand trigger
  (`POST /deadlineSweep`, 429 overlap guard).
- **Retention:** `GALAXY_NOTIFICATION_RETENTION_DAYS` (default 180) —
  **checkpoints are exempt** (TM-3; retired solely by the closed-task
  freshness leg).
- **AppSync live publish:** `GALAXY_APPSYNC_EVENTS_ENDPOINT` +
  `GALAXY_APPSYNC_EVENTS_API_KEY_SECRET` are both optional — absent ⇒ the
  publish is a no-op (D7 fail-open); the hub announcements remain the durable
  leg.

Rollback of this change: §5 "Notifications stack teardown".

## 3r. Cosmos and OSO fulfillment-simulator stacks — deploy (add-fulfillment-simulators)

Two independent new stacks (`Galaxy-dev-CosmosSimulator` +
`Galaxy-dev-OsoSimulator`, one parameterized stack class
`infra/lib/fulfillment-simulator-stack.ts` instantiated twice — design §9).
Both are **additive**: no existing stack, table, policy or contract changes.
They consume the Identity stack's `userPoolId` / `webClientClientId` as
props (strings — no CFN dependency), so there is **no deploy-time dependency
on IntegrationHub**: the callback endpoint is runtime configuration (the
`callbackUrl` knob). The two simulator stacks are independent of each other —
deploy order between them is free.

```text
Foundation → Identity → … → IntegrationHub → CosmosSimulator · OsoSimulator
                                              (order free between the two)
```

```bash
cd infra
npx cdk deploy Galaxy-dev-CosmosSimulator Galaxy-dev-OsoSimulator \
  --profile aws-toolkit --outputs-file cdk-outputs.dev.json
node scripts/merge-cdk-outputs.mjs   # refresh infra/cdk-outputs.dev.json
```

Each stack creates: the `<sys>-simulator-state` DynamoDB table (on-demand,
DESTROY, GSI1 `records-by-time` + GSI2 `callbacks-due`), **two Secrets
Manager secrets** (`galaxy/dev/<sys>-simulator/api-key` and the
hub-managed-namespace `galaxy/dev/integration-hub/registry/<sys>/callback-hmac`
— both with generated placeholder values, immediately functional), the HTTP
API (authorizer seam deliberately unset — handler-side JWT, APIG4 ack; stage
throttle rate 100 / burst 50), the router Lambda (120 s timeout — the
bounded-injection budget), the callback queue + DLQ (`maxReceiveCount` 5,
SSL-only deny), the dispatcher Lambda (SQS ESM + Scheduler `rate(1 minute)`
backstop — one function, two triggers, one delivery path), and the seed
custom resource.

### The seed custom resource

The CFN Provider `onEvent` seed is **get-or-create, never overwrite**:
`CONFIG#global` is created **only if absent** (a redeploy never wipes an
operator's configuration); the `WORKTYPE#` / `SCENARIO#` definitions are put
(identical data every deploy — safe to re-put). Its IAM is narrowed to
`GetItem` + `PutItem` only (the m-0227/RC-4 lesson). The provisioner's Delete
is a **no-op** — nothing to clean up on the table side beyond the CFN-managed
resources.

### The scoped-secret grants (the split-secret topology)

The two function roles read **disjoint** secrets — neither can read any
receiver secret (the hub/billing-bridge side owns those):

| Principal | Secret grant | Other grants |
|---|---|---|
| Router role | `secretsmanager:GetSecretValue` on the **api-key secret only** (the router never signs) | DynamoDB on the table + indexes; `sqs:SendMessage` on its callback queue |
| Dispatcher role | `secretsmanager:GetSecretValue` on the **callback-hmac secret only** (never the api-key, never any receiver secret) | DynamoDB Get/Update/Query + indexes (no Put/Scan/Delete); SQS via the event source mapping |
| SeedFunction role | none | `dynamodb:GetItem` + `PutItem` only |
| Scheduler invoke role | none | `lambda:InvokeFunction` on the dispatcher only |

No M2M client, no ComponentIdentities entry (the simulators are targets, not
clients — D8), no `events:PutEvents` grant (they publish **no hub events**),
no DSQL, no VP.

### Smoke (deploy verification, Migration Plan step 3)

`npm run smoke` from the repo root, then the deploy-stage probes (each must
be a TMF-shaped `401` — unauthenticated control call; non-admin → `403`):

| Probe | Expected |
|---|---|
| `PUT <ApiEndpoint>/_sim/cosmos/config` (no token) | `401` `{code:401, reason:MissingToken}` |
| `PUT <ApiEndpoint>/_sim/oso/config` (no token) | `401` TMF |
| `POST <ApiEndpoint>/v1/workOrders` (no `X-Api-Key`) | vendor `401` `{"error":{"code":"UNAUTHORIZED",…}}` |
| `POST …/v1/workOrders` (valid key + `Idempotency-Key`) | `201` with `workOrderId` + status `pending` |
| re-send the same key | the **original** work item (one work item) |
| missing `siteRef` | vendor `400` naming the field, nothing created |
| unknown work reference | vendor `404` |
| `PUT …/config` `{"failureRate": 150}` | TMF `400`, **previous config in effect** |
| `POST …/reset` then `GET …/workRecords` | empty collection, `X-Total-Count` 0 |

The full Migration-Plan-step-3 list (status materialization progression,
`partial-failure` determinism reset→run→reset→run, `fail-first-succeeds-on-
retry`, `timeout` hold + same-key retry, cancel in-flight/completed,
`late-callback` with a stub receiver + repoint) is the **deploy-gated
real-AWS suite** `tests/integration/test_fulfillment_simulators_dev.py` (24
checks, `@pytest.mark.cloud`) — run it after the deploy with
`GALAXY_RUN_CLOUD_TESTS=1` (API keys are read from Secrets Manager at run
time). The demo walkthrough is
`docs/demo/add-fulfillment-simulators.md`.

### Operations knobs

- **`callbackUrl`** (admin, `PUT /_sim/<sys>/config`): the hub callback
  receiver's URL — read at **delivery** time, so a repoint applies to every
  undelivered callback. **Seeded default: `null`** (fail-safe — callbacks are
  not delivered until an operator points them). Consequence: works accepted
  while it is unset have their callbacks held **`suppressed`** at delivery —
  a later repoint does **not** resurrect them (the work still completes via
  polling). Only an explicit `PUT {"callbackUrl": null}` clears it.
- **Reset semantics** (`POST /_sim/<sys>/reset`): clears run state and
  restores the seeded config **except `callbackUrl`, which is preserved** —
  it is environment wiring, not run state.
- **Scenario / seed / latency / failure rate / callback delay**: all
  admin-configurable without redeployment; changes take effect for
  **subsequent accepts** (in-flight works keep their persisted plans).
  Bounds: `latencyMs`/`timeoutHoldMs` 0–25 000, `failureRate` 0–100,
  `callbackDelayMs` ≥ 0 (unbounded — ADR-0021), `seed` 1–64 chars.
- **Callback delivery**: fast lane ≤ 900 s (SQS `DelaySeconds` ceiling) +
  `rate(1 minute)` backstop; 5 delivery attempts then recorded `failed`;
  the DLQ is a defect channel, not a retry channel.
- **Secret rotation**: both secrets are plain updates — the router caches the
  api-key value per warm environment for 300 s (rotation picked up within the
  TTL); the dispatcher reads the callback-hmac at delivery time.

### Change-9 handover (registration is `wire-walking-skeleton-demo`, not here)

1. **Registry ids** `cosmos` / `oso` are **assumed** — coordinate the final
   ids with change 9 before its wiring. If the ids differ, only the
   hub-managed secret paths (`galaxy/dev/integration-hub/registry/<sys>/callback-hmac`)
   and the registry entry change (configuration; no simulator or stack-shape
   change).
2. **JSONata mappings** are authored in change 9 from the published contracts
   (`contracts/openapi/simulators/{cosmos,oso}.yaml` — the mapping source).
3. **Pattern-step bindings**: the fulfillment patterns' steps bind to the
   registry operations (`activateWork` → `POST /v1/workOrders` with
   completion `callback` + `externalRefPath: $.workOrderId` /
   `$.provisioningJobId`; `getWorkStatus` → `GET /v1/workOrders/{id}`;
   `cancelWork` → `POST /v1/workOrderCancellations`; `listWork` →
   `GET /v1/workOrders`).
4. **The hub must adopt, not duplicate**, the registry-namespace callback
   secrets (TM-IS-01 / NRM precedent) — the simulator stacks create them
   until the hub takes namespace ownership.

Rollback of this change: §5 "Fulfillment-simulator stacks teardown".

## 3s. Installed-base reads + adoption lifecycle — deploy (add-installed-base-read-and-adopt)

All **additive** (design › Migration Plan): no existing table, policy, stack
behavior or event changes. The deploy order is the design's:

```text
IntegrationHub (queryParams, ADR-0025) → Identity (4 Cedar actions + audience)
  → InventorySimulator (read surface) → InventorySync (tables, APIs, queue,
  consumer, sweeper, registry seeding) → ProductOrdering (validation step)
```

`Galaxy-dev-ProductOrdering` now consumes the `Galaxy-dev-InventorySync`
`ApiEndpoint` output (`GALAXY_INVENTORY_SYNC_API_URL` on **both** the API and
the consumer function — the m-1254 lesson: assert every function's upstream env
at smoke), so InventorySync deploys **before** ProductOrdering.

```bash
cd infra
npx cdk deploy Galaxy-dev-IntegrationHub Galaxy-dev-Identity \
  Galaxy-dev-InventorySimulator Galaxy-dev-InventorySync Galaxy-dev-ProductOrdering \
  --profile aws-toolkit --outputs-file cdk-outputs.dev.json
```

What each stack adds:

- **IntegrationHub**: the `queryParams` substitution (invoke step 4c) +
  registry save-time validation — code only, no registry data change here.
- **Identity**: the four Cedar-schema actions (`readInstalledBase`,
  `submitAdoptionBatch`, `manageAdoptionBatch`, `viewAdoptionBatch`) registered
  in `buildCedarSchema()`; the audience wiring itself lives in the InventorySync
  stack (below).
- **InventorySimulator**: the additive `GET` collection routes (the read
  surface), the `/_sim/inventory/seed` control route (admin-gated) and the
  scenario-enum extension. No new secret, no new IAM.
- **InventorySync**: the `adoption_batch` + `adoption_entry` tables and the
  additive fallout/projection column changes (migrations `0014..0033`, applied
  by the migration custom resource — the content-hash trigger re-invokes it on
  a code-only change, idempotent); the read + adoption API families on the
  router; the new `galaxy-dev-inventory-adoption-intake` queue + DLQ
  (`maxReceiveCount` 5) + adoption consumer Lambda (the queue policy grants
  `sqs:SendMessage` **only** to the dedicated submitter execution role via
  scoped cross-stack grants — TM-9/AR-1); the sweeper extension (no IAM
  change); **four additive Cedar policies** in the Identity store
  (`name/inventoryReadInstalledBase` — the `orderOperations`/`integrationEngineer`/`admin`
  roles + the **pinned product-ordering M2M client**; `name/inventorySubmitAdoptionBatch`;
  `name/inventoryManageAdoptionBatch` — `orderOperations` only, system clients
  excluded; `name/inventoryViewAdoptionBatch` — `orderOperations`/`integrationEngineer`/`admin`
  **only**, `customerProjectManager` and system clients excluded, SR-TM-1);
  the audience env `GALAXY_AUTH_AUDIENCE` += the product-ordering M2M client id
  (per-caller CDK prop, never a literal — m-1252); `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES`
  (200) + `GALAXY_INVENTORY_ADOPTION_CHUNK` (10) on the API + consumer +
  sweeper. Outputs add `AdoptionIntakeQueueUrl`, `AdoptionIntakeQueueArn`,
  `AdoptionConsumerRoleArn`.
- **ProductOrdering**: the lifecycle-intake validation step + the four nullable
  installed-base columns on `product_order_item` (migrations `0020..0023`) +
  `GALAXY_INVENTORY_SYNC_API_URL` / `GALAXY_INVENTORY_READ_TIMEOUT_S` (10) on
  both functions.

### Registry read-operation seeding (a data change — run once after deploy)

The inventory-simulator registry entries gain the **six declared read
operations** (`get{Product,Service,Resource}InventoryById` with
`pathParams: {id: id}`; `list{Product,Service,Resource}Inventory` with the
`queryParams` mapping `customerId`/`siteId`/`specificationId`/`state`/`offset`/`limit`)
via the delivered seeding script — idempotent, re-runnable:

```bash
AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/register-inventory-simulator.py
# → [create|skip] inventory-simulator … [verify] six read operations present
```

No new `hub_caller` row (inventory-sync's existing caller row covers the new
operations — D12). The same operations are re-declarable per registry entry for
future live systems (config only, no deploy — AGENTS.md §2.3).

### Smoke (deploy verification, Migration Plan step 6 / task 10.2)

With an admin-capable token (the delivered `galaxy-admin` user works via
`adminFullAccess`):

```bash
IS_URL=<InventorySync ApiEndpoint output>
ISBASE="$IS_URL/tmf-api/inventorySyncManagement/v5"
PO_URL=<ProductOrdering ApiEndpoint output>
ADMIN_TOKEN=<admin access token>

# 1. Unauthenticated installed-base read → TMF-shaped 401 (no token).
# 2. Unauthorized read → 403 (galaxy-pm on readInstalledBase — Cedar deny, audited).
# 3. Read the unassigned type (resource → NULL seed) → 400 NoSourceOfTruthAssigned.
# 4. Seed the estate (admin): POST <InventorySimulator>/_sim/inventory/seed with
#    the demo entries (svc-seed-0001 active, svc-seed-terminated-0001 terminated);
#    happy-path filtered read → 200 with the seeded entries + totals headers.
# 5. timeout scenario → 503 SourceSystemUnavailable naming the source; retry
#    after reset → entries.
# 6. Lifecycle order referencing an active entry → 201 with the reference
#    retrievable from the order; unknown entry → 400 naming item + entry;
#    terminated entry → 400 naming the state.
# 7. Async duplicate of a rejected order → the original rejection; timeout during
#    intake → 503, no order, same-key retry → exactly one order.
# 8. Adoption batch of three valid entries → completed, all readable, and no
#    product order / service order / orchestration plan / instruction created
#    (query all three components).
# 9. Invalid entry → rejected + batch partial; reject scenario → entry failed +
#    fallout, operator retry → adopted once (same-key assertion at the
#    simulator's idempotency records); resubmission with the same key → the
#    original result.
# 10. Cancel an accepted batch → cancelled, no call; cancel a dispatched batch
#     → 409 PastPointOfNoReturn.
# 11. InventoryAdoptionStateChangeEvent and ServiceStateChangeEvent (batch
#     reference) on the bus (listener registered with component=inventory-sync).
# 12. Amendment of a completed order → TMF error; order and installed base
#     unchanged (OM-INV-04).
# 13. The four pinned Cedar cases (factory/test-report.md §8.2): customerProjectManager
#     denied 403 on viewAdoptionBatch while orderOperations/integrationEngineer
#     are accepted; VP outage → 503 PolicyServiceUnavailable; the product-ordering
#     M2M client denied on viewAdoptionBatch + the adoption commands, accepted on
#     readInstalledBase; role-set consistency.
```

Record the results (endpoints, smoke outcomes, the per-function env wiring
check, the cost check — no hourly-charged service is added; no new secret) in
`openspec/changes/archive/2026-12-23-add-installed-base-read-and-adopt/factory/deploy-report.md`,
then run the real-AWS integration suite
(`tests/integration/test_installed_base_dev.py`, `GALAXY_RUN_CLOUD_TESTS=1`).
The demo walkthrough is `docs/demo/add-installed-base-read-and-adopt.md`.

### Adoption operations (submit / cancel / retry / fallout)

- **Submit (sync):** `POST $ISBASE/adoptionBatch` with `Idempotency-Key`
  (required) + the closed `AdoptionBatchCreate` payload → `201` (state
  `accepted`).
- **Submit (async):** `SendMessage` on the `AdoptionIntakeQueueUrl` output with
  the message attributes `Idempotency-Key` (required — absent → permanent
  400-class rejection) + `X-Correlation-Id`, from a principal with
  `sqs:SendMessage` on the queue (the queue policy is the authorization
  boundary).
- **Read:** `GET $ISBASE/adoptionBatch?state=…`, `GET $ISBASE/adoptionBatch/{id}`,
  `GET $ISBASE/adoptionEntry?batchId=…` (filters `result`/`inventoryType`) —
  all behind `viewAdoptionBatch` (403 for `customerProjectManager` and system
  clients by design).
- **Cancel:** `POST $ISBASE/adoptionBatch/{id}/cancel` — `accepted` →
  `cancelled` (no source-of-truth call); after the first dispatch → `409
  PastPointOfNoReturn` naming the dispatched count (dispatched entries are not
  recalled).
- **Retry (fallout recovery):** `POST $ISBASE/adoptionBatch/{id}/retry` —
  re-dispatches every `failed` entry with the **same per-entry key**
  (`<batchId>#e<index>`); on confirmation the fallout item resolves
  (`GET $ISBASE/inventoryFallout` shows it resolved) and the rollup
  re-evaluates (`partial → completed` when the last failed entry adopts).
- **Sweeper:** the delivered `rate(1 minute)` rule now also scans due adoption
  entries (re-dispatch / poll / fail + fallout) and rolls up resolved batches —
  no separate schedule; a batch may sit open for months with no rollover
  machinery (ADR-0012 extension).

Rollback of this change: §5 "Inventory-simulator and inventory-sync teardown"
(the additions below). The six registry read operations are additive registry
data — inert if unused; to revert, remove them from the `inventory-simulator`
entries via the hub management API (`PATCH
/tmf-api/integrationHubManagement/v5/integrationSystem/inventory-simulator`,
`application/merge-patch+json`) — a registry data change, no redeploy.

## 3t. Project hierarchy model — operator gate (add-project-hierarchy-model)

This change ships with **deployment disabled** (`stages.deploy: false`): there
is no executable deployment task, and the dev release plus the smoke checks are
a **human-run operator gate** performed before the change is considered
delivered (AGENTS.md §4.4). This section records the required release order,
the SSM config seam, the migration-ledger check, the infrastructure validation
gate and the dev smoke checks. It adds **no `cdk deploy` command** — the
per-stack deploys are the existing §3i / §3o / §3j sections; the order is the
constraint this gate states.

### Release order (unchanged)

The stack deploy order is **unchanged from the delivered order**:
**ProductOrdering before ProjectManagement** — the ProjectManagement stack
consumes the ProductOrdering `ApiEndpoint` output as `PRODUCT_ORDERING_BASE_URL`
(the order-feed consumer reads orders back with its own M2M token). The SSM
config seam (below) removes the **reverse** stack-level edge
(product-ordering → project-management) **instead of reordering the stacks** —
there is no CDK import of the PM stack, no `cdk.Lazy`, no
`Fn.importValue`/`exportValue` between the two, so the CDK `DependencyCycle` is
broken without reordering (board m-4084, ADR-0045). Then **service-ordering**.

Deploy in this order with the existing per-stack sections:
`Galaxy-dev-ProductOrdering` (§3i) → `Galaxy-dev-ProjectManagement` (§3o) →
`Galaxy-dev-ServiceOrdering` (§3j).

### SSM config seam (the one new parameter)

`/galaxy/dev/project-management/api-endpoint` — the project-management API base
URL.

- The **project-management stack is the sole writer**, writing the parameter
  from its own `ApiEndpoint` output. It is infrastructure-written configuration
  — never request- or event-derived — so the no-SSRF-surface property is
  unchanged.
- The **product-ordering functions are read-only consumers**: they receive only
  the parameter **name** via `PROJECT_MANAGEMENT_BASE_URL_PARAM` (static stack
  configuration) and resolve the base URL **at invocation** through the
  platform's Parameters mechanism — the **base URL is cached per execution
  environment, the response is never cached** (site release state is read fresh
  at every intake). One least-privilege `ssm:GetParameter` grant on the two
  product-ordering functions, scoped to the parameter ARN **constructed from
  account/region context** (never imported from the PM stack).
- **Fail closed:** until the ProjectManagement stack has deployed and written
  the parameter, product-ordering **child-order intake fails closed with `503
  ProjectManagementUnavailable`** — nothing stored, the idempotency record is
  not consumed as a success, and a retry under the same `Idempotency-Key`
  creates exactly one order once the parameter is readable.

### Migration-ledger check

The migration custom resources apply the new migrations and record them in the
`schema_migrations` DSQL ledger (re-deploys are no-ops):

- **project-management `0145`–`0159`** (15 files): the three hierarchy tables
  (`project_rollout_group`, `project_release`, `project_release_site`), the two
  `project_site` columns (`release_state`, `rollout_group_id`) with the
  conformant `NOT VALID` → async-`VALIDATE` constraint pattern, the re-runnable
  `released` backfill (`0154`), and the five `CREATE INDEX ASYNC` statements.
- **product-ordering `0028`–`0036`** (9 files): the three reference columns
  (`order_classification`, `parent_order_id`, `project_external_id`), the
  classification CHECK + same-component parent FK with the same conformant
  pattern, and the two `CREATE INDEX ASYNC` statements.

Confirm both migration custom resources completed:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-ProjectManagement \
  --profile aws-toolkit --region us-east-2
aws cloudformation describe-stack-events --stack-name Galaxy-dev-ProductOrdering \
  --profile aws-toolkit --region us-east-2
```

**Expected:** the `Custom::GalaxyProjectManagementMigrations` /
`Custom::GalaxyProductOrderingMigrations` resources are `CREATE_COMPLETE` /
`UPDATE_COMPLETE`, and the `schema_migrations` ledger carries the PM `0145`–
`0159` and PO `0028`–`0036` entries. The backfill (`0154`) is **re-runnable** —
a second application is a no-op and produces **no** outbox rows and **no**
audit entries.

### Infrastructure validation gate

Before the release, the app must synth clean with **no `DependencyCycle`**,
cdk-nag must report zero findings beyond the delivered baseline, and the
bundled-migration parity tests must pass:

```bash
npm run synth --workspace @galaxy/infra
(cd infra/lambda/project-management-migrations && uv run pytest tests/test_migrations.py -q)
(cd infra/lambda/product-ordering-migrations && uv run pytest tests/test_migrations.py -q)
```

**Expected:** synth completes — cdk-nag `AwsSolutionsChecks` runs as a synth
plugin (zero findings beyond the baseline) and there is **no `DependencyCycle`**
(the SSM seam keeps the ProductOrdering and ProjectManagement stacks acyclic).
Each parity suite's `test_bundled_sql_is_byte_identical_to_service_migrations`
passes — the bundled `sql/` copies are byte-identical to the service migrations
(PM 15 files, PO 9 files).

### Dev smoke checks (after both stacks)

Run **after both** the ProductOrdering and ProjectManagement stacks have
deployed — child-order intake succeeds only once the PM stack has written the
SSM parameter. The full umbrella → groups → releases → child orders → roll-up
walkthrough is `docs/demo/add-project-hierarchy-model.md`; the gate checks are:

```bash
PO_URL=<ProductOrdering ApiEndpoint output>
PM_URL=<ProjectManagement ApiEndpoint output>
PM_BASE="$PM_URL/tmf-api/projectManagement/v5"
ADMIN_TOKEN=<galaxy-admin access token>

# 1. releaseView is M2M-only — a user token is denied (Cedar
#    readProjectReleaseView is bound to sourceComponent == "product-ordering").
curl -si "$PM_BASE/customerProject/<project-id>/releaseView" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | head -1
```

**Expected (each check):**

1. **Umbrella accepted → sites unreleased.** The CPQ simulator's
   `tpl-umbrella-order` template is accepted `201` with `orderClassification:
   "umbrella"`; the project's sites report `releaseState: "unreleased"`,
   `changePath: "inPlace"`; no service orders are created for the umbrella.
2. **A rollout group + a release → sites released.** `createRolloutGroup` /
   `assignRolloutGroupSite` / `createRelease` / `releaseRelease` succeed; the
   release's sites move `unreleased → released` atomically.
3. **A child order → roll-up event.** A child order naming a released site is
   accepted `201`; as it progresses, the umbrella rolls up and publishes a
   parent `ProductOrderStateChangeEvent` next to the child's own event.
4. **`releaseView` is M2M-only.** The curl above returns **`403`** for a user
   token (the read is bound to the product-ordering M2M `sourceComponent`).
5. **Child-order intake fails closed before the parameter exists.** Before the
   ProjectManagement deploy writes `/galaxy/dev/project-management/api-endpoint`,
   a child order naming a project returns **`503
   ProjectManagementUnavailable`** (nothing stored); after the PM deploy and
   parameter write, the same submission succeeds.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Child-order intake `503 ProjectManagementUnavailable` after both stacks deployed | The PM stack has not written the SSM parameter, or the PO functions' `ssm:GetParameter` grant is missing | Confirm `Galaxy-dev-ProjectManagement` completed (it writes the parameter from its `ApiEndpoint`); check the PO functions' `PROJECT_MANAGEMENT_BASE_URL_PARAM` and the read-only grant |
| `DependencyCycle` on synth | A stack-level PO → PM reference was reintroduced | The SSM seam must stay: no CDK import, no `cdk.Lazy`, no `Fn.importValue`/`exportValue` between the two stacks |
| Backfill appears to have run twice | Re-ran `0154` | It is a no-op by design (no events, no audit entries) — nothing to fix |
| `releaseView` returns data for a user token | The Cedar `sourceComponent` binding is missing | The read is M2M-only; check the additive `readProjectReleaseView` permit binds `sourceComponent == "product-ordering"` |

## 3u. PM assignment and checklists — operator gate (add-pm-assignment-and-checklists)

This change ships with **deployment disabled** (`stages.deploy: false`): there
is **no executable deploy task in `tasks.md`** — no `cdk deploy` task, and no
scheduling or seeding step that runs on its own. The dev release (stacks +
migrations + seed) and the dev smoke checks are a **human-approved operator
release gate** that must be executed by the operator **before the change is
archived** (AGENTS.md §4.4; factory deploy-off rule). This section records the
required release order, the exact commands, the seed idempotency check, the
dev smoke checks, and the rollback/teardown notes. The operator does **not**
add a new `cdk deploy` form — the per-stack commands below are the existing
stacks' deploys, and the order is the constraint this gate states.

### Preflight

From the repo root:

```bash
aws sts get-caller-identity --profile aws-toolkit
npm run infra:check
```

**Expected:** the STS call returns the dev account, and `npm run infra:check`
(lint + typecheck + tests across the workspaces, then `cdk synth` with the
region/tag aspects and cdk-nag) exits 0 with **zero findings**. If
credentials are expired the human runs `aws login --profile aws-toolkit` and
the gate is blocked until then. The synth stage alone (same cdk-nag gate):

```bash
cd infra
npx cdk synth --profile aws-toolkit
```

**Expected:** synth succeeds with cdk-nag clean beyond the delivered
baseline (no new finding; the deployments add no hourly-charged resource).

### Deploy order

Deploy **in this order** (later steps consume earlier outputs — Identity
groups + Cedar schema and IdentityAccess routes must exist before the seed
runs; the `PortalEvents` stack has a stack-level dependency on
`ProjectManagement` and one-way edges to EventHub/ComponentIdentities, so it
goes **after** ProjectManagement):

1. **`Galaxy-dev-Identity`** — the `programManager` and `internalReadOnly`
   Cognito groups (declarative `UserPoolGroup`, task 11.1) and the identity
   migrations bundle including **`0013_identity_program_assignment.sql`** and
   **`0014_idx_identity_program_assignment_pgm.sql`** (task 2.4); the Cedar
   schema addenda — `manageProjectAssignment`, the `UnassignedQueue`,
   `ProjectAssignmentRule`, `ProjectChecklistTemplate` and `MyFollowUps`
   entity types, `UnassignedQueue` in both `readProjectData.appliesTo` and
   `manageProjectAssignment.appliesTo`, `MyFollowUps` in
   `readProjectData.appliesTo` (tasks 11.2 + 11.8).
2. **`Galaxy-dev-IdentityAccess`** — the `programAssignment` routes
   (`list/create/get/deleteProgramAssignment`) on the delivered router
   (admin-only, idempotent, audited; task 5.1).
3. **`Galaxy-dev-ProjectManagement`** — the migrations bundle **`0029`–`0051`**
   (23 files: the three ALTERs, the eight new `project_*` tables, ten
   `CREATE INDEX ASYNC` files, the readiness CHECK and backfill — task 2.x,
   parity-tested), and **Cedar only**: the additive permits (task 11.2 — the
   extended role lists, the owning-PM/supervising-PGM `ProjectRecord` permit,
   the `UnassignedQueue` **dual-action** permit
   `ProjectManagementUnassignedQueueAccess`, the oversight-scoped
   `ProjectAssignmentRule` write permit + its unscoped read permit, the
   `ProjectChecklistTemplate` permit, the `internalReadOnly` read-any permit)
   **plus** the role-free **`ProjectManagementOwnFollowUpsRead`** permit on
   `MyFollowUps` (task 11.8).
4. **`Galaxy-dev-PortalEvents`** — the AppSync Events API (namespaces
   `/projects/{projectId}` and `/users/{userId}/followups`), the portal
   bridge consumer queue + Lambda and its hub registration, the publish-side
   API-key secret (held by the bridge only), and the **AppSync Events Lambda
   authorizer** wired as the subscription authorizer (tasks 11.4 + 11.5).
5. **The seed** (idempotent API-created data — see below).

> **No DSQL table grants.** Table-level `GRANT`s are **withdrawn / not
> applicable** on the shared Foundation cluster: every component Lambda
> connects as the built-in DSQL `admin` role (ICA-12), so table-level grants
> are not expressible (m-3470 / decision m-3540). Task **11.3 is closed as not
> applicable** (2026-12-29 project owner decision, m-4484 / decision m-3540):
> the shared admin DSQL login is kept (ICA-12), there are no per-component
> DSQL roles and no stack change; it is not part of this release. The operator
> must **not** claim that table grants were applied. Append-only and
> acceptance immutability rest on the code-level control: no `UPDATE`/`DELETE`
> SQL exists for `project_assignment_history`, `project_task_action` or
> `project_customer_acceptance` (the acceptance archive has a single `INSERT`),
> enforced by the static source-scan test of task 12.7, alongside the
> always-409 contract routes, the second-capture 409 and the Cedar permits.

Deploy the four stacks from `infra/` (the approval prompt is the human gate):

```bash
cd infra
npx cdk deploy Galaxy-dev-Identity --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
npx cdk deploy Galaxy-dev-IdentityAccess --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
npx cdk deploy Galaxy-dev-ProjectManagement --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
npx cdk deploy Galaxy-dev-PortalEvents --profile aws-toolkit \
  --outputs-file cdk-outputs.dev.json
```

**Expected:** each deploy completes; `infra/cdk-outputs.dev.json` contains
`Galaxy-dev-ProjectManagement.ApiEndpoint`,
`Galaxy-dev-IdentityAccess.IdentityAccessApiUrl`,
`Galaxy-dev-Identity.UserPoolClientId`/`UserPoolId`,
`Galaxy-dev-PortalEvents.EventsApiRealtimeEndpoint`. The ProjectManagement
migration custom resource is content-triggered, so the deploy re-invokes it
and records `0029`–`0051` in the `schema_migrations` ledger (re-running is a
no-op); the Identity migration custom resource records `0013`/`0014`.

Verify the bundle copies are byte-identical to the service migrations (the
delivered parity tests) **before** deploying:

```bash
(cd infra/lambda/project-management-migrations && uv run pytest tests/test_migrations.py -q)
(cd infra/lambda/migrations && uv run pytest tests/test_migrations.py -q)
```

**Expected:** both suites pass (the project-management parity test pins
`0029`–`0051` verbatim; the identity bundle pins `0013`/`0014`).

Confirm the migration custom resources completed and applied the new
versions:

```bash
aws cloudformation describe-stack-events --stack-name Galaxy-dev-ProjectManagement \
  --profile aws-toolkit --region us-east-2
aws cloudformation describe-stack-events --stack-name Galaxy-dev-Identity \
  --profile aws-toolkit --region us-east-2
```

**Expected:** `Custom::GalaxyProjectManagementMigrations` and
`Custom::GalaxyMigrations` are `CREATE_COMPLETE` / `UPDATE_COMPLETE`; the
migration functions' log groups report the applied set (the
`schema_migrations` ledger now carries PM `0029`–`0051` and identity
`0013`/`0014`; a re-run applies `0`). Diagnose a failed migration or
registration resource with the same `describe-stack-events` call.

### Seed run (idempotent) and its idempotency check

The seed is **API-created** (never hard-coded in a component or a migration)
and idempotent by natural key. It creates the demo users in every role
(`pm-1`, `pm-2`, `pgm-1`, `internal-ro-1`, `admin`, and the deactivated
`pm-deactivated`), the four TMF672 role rows (`admin`, `customerProjectManager`,
`programManager`, `internalReadOnly`) and their `/userRole` memberships, the
customer assignments (`pm-1`→`customer-a`, `pm-2`→`customer-a`/`customer-b`),
the supervision (`pgm-1`→`pm-1`/`pm-2`), the handoff template (mandatory mix,
priority 1, active) and the **closure template whose items include the
mandatory `customerAcceptance` item** (`itemKey: customerAcceptance` — the
template invariant; a closure template without it is refused `400
ClosureAcceptanceItemRequired`), and the three rules (`customer-b` → `pm-2`,
plus the deactivated-target and non-covering-target fail-safe rules). The
script refuses a closure payload that lacks the mandatory item before it calls
the API.

From the repo root (it resolves the API URLs from
`infra/cdk-outputs.dev.json` and signs in as `galaxy-admin`; the admin token
can be passed instead with `--admin-token`):

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py
```

**Expected:** exit 0, `seed complete: creates=<N> by_kind={...}
deactivated=...` (the first run issues the creates it needs; on an
already-seeded environment `creates=0`).

**Idempotency check — run it a second time:**

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py
```

**Expected:** exit 0 with **`creates=0`** (no creates on the second run;
state unchanged). The same invariant can be proven without AWS first:

```bash
.venv/bin/python scripts/seed_pm_assignment_and_checklists.py --self-check
```

**Expected:** `seed self-check PASS`, exit 0 — including "closure template
payload carries a mandatory customerAcceptance item" and "second run issues no
creates". A config error exits 2; a seed failure prints `seed failed: …` and
exits 1.

### Dev smoke checks (after the seed)

Run the smoke script from the repo root. It resolves the PM API URL, the CPQ
simulator URL and the AppSync Events URL from `infra/cdk-outputs.dev.json`,
signs in as the seeded demo users (passwords from Secrets Manager; tokens can
be passed explicitly with `--admin-token`/`--pm1-token`/`--pm2-token`/
`--pgm-token`/`--readonly-token`) and needs the Foundation cluster endpoint
for the `MissingCustomerAcceptance` fixture. It never deploys or destroys
anything.

**CPQ simulator target requirement:** leg 1 (order → queue) only succeeds
when the CPQ simulator's `targetUrl` points at ProductOrdering; an order
accepted by `Galaxy-dev-OrderIntakeStub` is recorded there and never reaches
ProductOrdering, so no `ProductOrder` event reaches ProjectManagement. The
shared release smoke (`scripts/smoke-test.mjs`) repoints the simulator for
its own agreement/intake checks and restores it to `OrderIntakeStub` at the
end of every `release.mjs apply`. The PM smoke script handles this itself: it
resolves `Galaxy-dev-ProductOrdering.ApiEndpoint` from
`infra/cdk-outputs.dev.json`, sets
`PUT /_sim/cpq/config {"targetUrl": <ProductOrdering endpoint>}` for the run
and restores the previous `targetUrl` afterwards, even when a leg fails. No
manual repointing is needed before or after the run.

```bash
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_pm_assignment_and_checklists.py
```

**Expected:** every leg prints `PASS`, ending `smoke checks PASS`, exit 0.
The ten legs and their observable outcomes:

1. **order → queue** — an accepted CPQ order for `customer-a` appears in the
   **summary-only** unassigned queue (`customerExternalId: customer-a`, state
   `active`, no `sites`/`tasks` keys).
2. **two-claim race** — `pm-1` and `pm-2` claim the project concurrently:
   exactly one `200`, one `409 AlreadyClaimed`; the winner owns the project
   and it leaves the queue.
3. **recall emits the assignment event** — the recalled task returns `open`
   with owner `null`; `/projects/{projectId}` receives the
   `ProjectTaskAssignmentChangeEvent` (guaranteed by payload). The paired
   `ProjectTaskStateChangeEvent` is a **best-effort same-batch hint**
   (m-3409): the check accepts it when the bridge sees the pair in the same
   SQS batch, and still passes when the state event lands in a separate
   batch and is acknowledged without publishing. A standalone bypass state
   event is likewise not published; its liveness rides the ≤30 s fallback
   poll.
4. **follow-ups without checklist items** — `GET /myFollowUps` has exactly
   the keys `projects` and `tasks`, no `checklistItems`, and is scoped to the
   caller.
5. **readiness gate** — `readyForExecution` is `409
   OpenMandatoryChecklistItems` naming the open mandatory handoff items
   (readiness stays `pending`), then `200` `ready` once they are complete (an
   open optional item does not block).
6. **closure gate order** — `409 NoClosureChecklist` for a project without a
   closure checklist; `409 MissingCustomerAcceptance` with the checklist
   items complete (message names the acceptance); `409
   OpenMandatoryClosureItems` naming the open mandatory closure items.
7. **acceptance immutable** — PATCH and DELETE of the acceptance record and a
   second capture with a different key are `409 ImmutableRecord`; one record
   exists; it stays retrievable unchanged after closure, and closure succeeds
   once the checklist is complete and acceptance captured.
8. **overdue scoping** — `pm-1` sees only own, `pm-2` only own, `pgm-1` the
   supervised union, `admin` and `internalReadOnly` all; entries carry task,
   project, owner, due date and `daysPastDue`.
9. **read-only refusal** — `internalReadOnly` gets `403 Forbidden` on the
   unassigned queue, claim, readiness, rule maintenance and checklist
   completion, while reading any customer's project (`200`) and all overdue.
10. **AppSync** — `pm-1`'s own `/users/{pm-1-sub}/followups` channel accepts
    and receives the transfer event; `pm-2` subscribing to
    `/users/{pm-1-sub}/followups` is refused.

The same legs can be proven without AWS first:

```bash
.venv/bin/python scripts/smoke_pm_assignment_and_checklists.py --self-check
```

**Expected:** `smoke checks PASS`, exit 0.

Review and record the result in
`openspec/changes/add-pm-assignment-and-checklists/factory/deploy-report.md`
(stacks, outputs, seed creates / idempotency re-run, smoke output summary,
tag and idle-cost checks, rollback notes). The gate is complete only when the
deploy, the second seed run (`creates=0`) and every smoke leg have passed.

### Rollback and teardown

Rollback is the reverse of this gate; nothing in the change is destructive to
delivered data (all migrations are additive and the delivered tables keep
their new nullable columns, which the rolled-back code ignores):

- **Remove the PortalEvents stack** (the AppSync Events API, bridge queue,
  Lambda and authorizer — the change's only new stack):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-PortalEvents --profile aws-toolkit
  ```

- **Revert the additive Cedar/group entries** — redeploy the previous code of
  the three stacks: `Galaxy-dev-Identity` (the two new groups and the schema
  addenda), `Galaxy-dev-IdentityAccess` (the `programAssignment` routes) and
  `Galaxy-dev-ProjectManagement` (the additive Cedar permits including
  `ProjectManagementOwnFollowUpsRead`). There are **no DSQL table grants to
  revert** (task 11.3 closed as not applicable — see above): the grant leg
  was never applied. The
  migration ledger entries for `0029`–`0051` remain harmless to the
  rolled-back code; do **not** drop tables to roll back without an explicit
  human decision (dropping the tables is destructive; the additive columns
  and tables are inert to the previous code).
- **Seed data is DSQL rows, deleted via the APIs** — the configuration rows
  can be removed through the delivered endpoints (as `admin`, with tokens):
  the rules (`DELETE /projectAssignmentRule/{id}`), the templates
  (`DELETE /projectChecklistTemplate/{id}`, once no instance is left), the
  supervision (`DELETE /programAssignment/{id}`), the customer assignments
  (`DELETE /customerAssignment/{id}`), the role memberships
  (`DELETE /userRole/{id}`). The demo users' fixture passwords remain as
  Secrets Manager secrets (`galaxy/dev/identity/fixture-<username>-password`)
  — remove them only on explicit human decision. Projects, tasks, checklists
  and acceptance records created by the smoke have **no delete API** — they
  are removed only with the shared DSQL cluster (Foundation teardown, an
  explicit human decision, AGENTS.md §4.4).
- **Re-seed** after a rollback with the same seed command; it is get-or-create
  and a second run creates nothing.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| `cdk deploy Galaxy-dev-PortalEvents` fails at hub registration | The PM stack (or EventHub/ComponentIdentities) was not deployed first, or the PM M2M client is missing from ComponentIdentities | Deploy in the order above: Identity → IdentityAccess → ProjectManagement → PortalEvents |
| A `projectAssignment` call returns `401`/`404` | `Galaxy-dev-IdentityAccess` was not redeployed (routes absent) | Redeploy `Galaxy-dev-IdentityAccess` |
| Seed fails resolving an API URL | `infra/cdk-outputs.dev.json` is stale (missing `ApiEndpoint` or `IdentityAccessApiUrl`) | Re-run the deploys with `--outputs-file cdk-outputs.dev.json`; pass `--api-url` / `--identity-api-url` explicitly if needed |
| Seed second run reports `creates > 0` | The environment was changed between runs (a row deleted or a user missing) | Inspect the summary's `by_kind`; the seed is get-or-create — a deleted row is legitimately re-created. Re-run once more and confirm `creates=0` |
| Smoke fails at leg 6 (`MissingCustomerAcceptance`) | The script could not reach DSQL to build the legacy-checklist fixture (missing Foundation `DsqlClusterEndpoint` output or credentials) | Check the `Galaxy-dev-Foundation.DsqlClusterEndpoint` output and `AWS_PROFILE=aws-toolkit` |
| Smoke fails at a real-Cedar leg with `403` for the owning PM | `packages/py-common` policy helper does not carry the inline `User` `sub` attribute (m-3425) in the deployed code | Confirm the deployed PM API bundle includes the py-common fix (task 3.3) and redeploy `Galaxy-dev-ProjectManagement` |
| Smoke fails at leg 4/9 for `orderOperations`/`integrationEngineer`/role-less callers | `MyFollowUps` permit/schema or the `list_my_follow_ups` resource change (tasks 6.7/11.8) missing from the deployed stacks | Confirm 11.8 is in `Galaxy-dev-Identity` + `Galaxy-dev-ProjectManagement`, task 6.7 in the PM API bundle; redeploy |
| Smoke fails at leg 10 (AppSync) | The PortalEvents stack (Events API + authorizer) is not deployed, or the events URL output is missing | Deploy `Galaxy-dev-PortalEvents`; pass `--events-url wss://<api-id>.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime` |
| Operator asks whether table grants were applied | Task 11.3 is closed as not applicable (2026-12-29 project owner decision, m-4484 / decision m-3540): the shared admin DSQL login is kept (ICA-12), no per-component DSQL roles, no stack change | Record "not applied / not applicable"; do not claim grants; do not hand-write grants |

## 3v. Assignment through user groups — release gate (assign-projects-through-user-groups)

This change ships through the **one pre-approved dev release** — the exact
command `node scripts/release.mjs apply --target=dev`, run by
`devops-engineer` **once** after the evidence check and the code and security
reviews are PASS. No other deployment command form is used (AGENTS.md §4.4);
dev teardown is human-only. This section records the preconditions, the
preflight, the stack release order, the exit-code handling, the post-release
dev checks and the rollback guidance; the results go in
`openspec/changes/assign-projects-through-user-groups/factory/deploy-report.md`.

### Preconditions

1. Task **10.1** has taken the coordinator's turn and `infra/bin/galaxy.ts`
   contains the **two additive property lines** inside the existing
   `new WebHostingStack(...)` call, nothing reformatted:

   ```ts
     eventHubApiEndpoint: eventHub.apiEndpoint,
     portalLiveChannelUrl: portalEvents.eventsRealtimeEndpoint,
   ```

   `eventHubApiEndpoint` is a **required** `WebHostingStackProps` prop, so the
   whole-app synth/deploy succeeds only after those two lines exist. Every
   other stack change builds and tests with the stack tests passing the props
   directly.
2. The evidence check passes and the code and security reviews are both PASS
   on the current files (AGENTS.md §4.3).
3. The deploy stage is assigned by the director; the release runs **once**.
4. Valid AWS credentials (`aws sts get-caller-identity --profile aws-toolkit`)
   in `us-east-2` — if the session is expired the human runs
   `aws login --profile aws-toolkit` and the release is blocked until then.

### Preflight (not deployment)

**Deploy-stage operator gate:** run by `devops-engineer` at the deploy stage,
after task 10.1 has taken the coordinator's turn; it is a check, not a
deployment, and it cannot succeed before the two `infra/bin/galaxy.ts` lines
exist (`eventHubApiEndpoint` is a required prop). From the repo root:

```bash
npm --prefix infra run synth
```

**Expected:** synth completes with **zero `cdk-nag` findings beyond the
delivered baseline** and no `DependencyCycle` (no new stack, queue, table,
Lambda, secret or hourly-charged resource; idle cost stays ≈ $0). Synth is a
check, not a deployment. The migration bundles can be parity-checked offline
before the release (these run at the docs/build stage and were measured
2027-01-01: 17 and 13 passed):

```bash
uv run --directory infra/lambda/project-management-migrations pytest tests -q
uv run --directory infra/lambda/migrations pytest tests -q
```

**Expected:** both bundle parity tests pass (project-management bundle pins
`0160`–`0169`; identity bundle pins `0022`; copies byte-identical to the
service migrations).

### Release order

`node scripts/release.mjs apply --target=dev` deploys the changed stacks in
dependency order; the operator verifies the order and the outcomes recorded in
the deploy report:

1. **`Galaxy-dev-Identity`** — the Cedar **reference schema** additions
   (`GroupQueue`, `GroupTarget`, `AssignmentTarget`; the action
   `readAssignmentTarget`; `GroupQueue` in `readProjectData.appliesTo`;
   `GroupQueue` and `GroupTarget` in `manageProjectAssignment.appliesTo` —
   schema-only, validation stays `OFF`, no policy count change) and the
   identity migration bundle including **`0022_identity_user_display_name.sql`**
   (`identity_user.display_name text`, nullable).
2. **`Galaxy-dev-ProjectManagement`** — the migrations bundle
   **`0160`–`0169`** (owner-group column, one-owner two-column `CHECK` NOT
   VALID + `ALTER TABLE ASYNC … VALIDATE CONSTRAINT`, group-queue and
   `unassigned_v2` partial indexes, `DROP INDEX` of the superseded unassigned
   index, history group columns + nullable `owner_user_id`, rule `target_group_id`
   + nullable `target_user_id` and the exactly-one `CHECK`), and the **five
   additive Cedar policies** in the policy store (project-management policy
   count **15 → 20**): `ProjectManagementGroupQueueAssign`,
   `ProjectManagementGroupQueueClaim` (with `&& !(context has targetUserGroups)`),
   `ProjectManagementGroupQueueReadGroup`,
   `ProjectManagementGroupQueueReadCollection` and
   `ProjectManagementReadAssignmentTarget`; the two in-place `has`-guards on
   the delivered `ProjectManagementManageAssignmentRecord` (`context has
   targetOwner`) and `ProjectManagementAssignmentRuleScope` (`context has
   targetUserId`). The new `GET /groupQueue` and `GET /assignmentTarget` routes
   attach to the delivered router Lambda — **no new IAM statement**.
3. **`Galaxy-dev-IdentityAccess`** — exactly one new IAM statement
   `ssm:GetParameter` on the **exact ARN**
   `arn:aws:ssm:us-east-2:<account>:parameter/galaxy/dev/project-management/api-endpoint`
   (no wildcard, no `GetParameters`, no `DescribeParameters`, no new egress
   grant) and the new environment variable **`GALAXY_PM_API_ENDPOINT_PARAMETER`**
   naming `/galaxy/dev/project-management/api-endpoint` for the
   group-deletion guard.
4. **`Galaxy-dev-WebHosting`** — the two new props wired by the two
   `infra/bin/galaxy.ts` lines (`eventHubApiEndpoint` required,
   `portalLiveChannelUrl` optional); the Studio distribution gains the
   **`/tmf-api/event/*`** behavior forwarding to the event hub (uncached,
   `ALL_VIEWER_EXCEPT_HOST_HEADER`, `HTTPS_ONLY`; the Portal distribution gets
   no event-hub behavior); the Studio runtime config carries
   **`VITE_EVENT_HUB_API_BASE_URL: '/'`**; the Portal runtime config carries
   **`VITE_APPSYNC_EVENTS_URL`** as `wss://<host>/event/realtime` and its CSP
   `connect-src` adds exactly that `wss://<host>` host (ADV-4 synth-time shape
   assertion; no publishing key or secret enters either config or bundle).

### The release command and exit-code handling

From the repo root:

```bash
node scripts/release.mjs apply --target=dev
```

Run exactly this command **once**, by `devops-engineer`, after the
preconditions above. Handle the exit code per AGENTS.md §4.4:

- **Exit 0:** released and smoke-tested. Run this change's own post-release
  checks below, write `factory/deploy-report.md` and archive.
- **Exit 1:** the deploy or the release smoke test failed. Record the failed
  stage and route the cause to its owner; do not re-run blindly.
- **Exit 3:** a safety check stopped it. If it asks for a commit or for `main`,
  do that, repeat the test and reviews, then release again. If it names a
  deletion, a replacement, a standing charge or an expired AWS session,
  escalate to the human. Never work around a stop.

No other deployment command form (`cdk deploy`, `cdk destroy`, etc.) is used;
teardown of dev is human-only and needs a person in a terminal.

### Post-release live checks (operator gate)

**Dev operational rules:** one live suite at a time, sequential; never during
a release; dev Lambda concurrency is **10**; **never** run
`tests/integration/test_project_management_dev.py` against dev; no leg of this
change's smoke submits an order (no CPQ simulator call); the smoke script
never deploys or destroys anything. Confirm `GALAXY_POLICY_FORCE_FAIL` is not
set on any deployed function.

From the repo root, after the release exits 0:

```bash
# Offline self-checks (no network, no AWS — can run before or after the release):
.venv/bin/python scripts/seed_pm_assignment_and_checklists.py --self-check
.venv/bin/python scripts/smoke_assign_through_groups.py --self-check
# Live seed, once (idempotent; resolves API URLs from infra/cdk-outputs.dev.json
# and signs in as galaxy-admin):
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/seed_pm_assignment_and_checklists.py
# Live smoke, once (sequential; temporary group created and always deleted in a
# finally block; no order submitted):
AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_assign_through_groups.py
```

**Expected:** both self-checks end `PASS` (seed prints `seed self-check PASS`;
smoke prints `smoke self-check PASS`, exit 0); the live seed prints `seed
complete: creates=<N> by_kind={…} deactivated=…` with the group-assignment
fixtures — user groups **"Connectivity PMs"** (admin `pm-1`, members `pm-2`
and `pm-noemail`, covering `customer-b`) and **"Field Services"** (admin
`pm-3`, member `pm-2`, covering `customer-a`), projects "Demo project 1 -
unassigned", "Demo project 2 - group queue" (waiting in Connectivity PMs's
queue), "Demo project 3 - owned by pm-1", "Demo project 4 - closed", the
overdue task, and the display-name/eligibility fixtures (`pm-noemail` by
identifier, `ops-1` only `orderOperations`, `u-9` deactivated); a second run
would report `creates=0` — the live seed is run **once** here. The live smoke
prints every leg `PASS`, ending `smoke checks PASS`, exit 0, and exits 1 on
any failed check (2 on usage/config error):

1. **setup** — admin creates a temporary user group "Smoke assign through
   groups PMs" (administrator `pm-1`, members `pm-2` and `pm-noemail`, covered
   customer `customer-b`) and one manual project for `customer-a` (unassigned).
2. **admin group assignment** — `POST /customerProject/{id}/assign` with
   `targetGroupId` → `200` with `ownerGroupId`/`ownerGroupName`/`ownerDisplayName`;
   the project leaves the shared unassigned queue and appears in
   `GET /groupQueue` as a summary entry carrying the owning group's name.
3. **group queue reads** — a member (`pm-2`) reads the queue; a member who
   does not cover the project's customer (`pm-noemail`) reads the summary but
   its direct project read stays `403`; `GET /groupQueue` for a non-member
   (`ops-1`) is `403` with no data.
4. **refusals** — non-member claim (`pm-3`) → `403` with the message naming
   the failing condition and no group name/id; member not covering the
   customer (`pm-noemail`) → `400 InvalidTarget` naming the customer; group
   admin naming a non-member target → `403`; non-admin naming a group target
   → `403`; every refusal changes no owner and echoes `X-Correlation-Id`.
5. **deletion guard** — `DELETE /userGroup/{id}` of the group owning the
   project → `409 GroupOwnsProjects` naming the project, group and project
   intact.
6. **eligible-target list** — the group admin's `GET /assignmentTarget` person
   list offers only the eligible member; `search` escapes `%` and `_`
   literally and never matches a labeled user's identifier; `kind=group` is
   admin-only.
7. **group-admin assignment** — the group admin picks `pm-2` from that list
   and assigns the queued project → `200`; `pm-2` sees the project in
   `GET /myFollowUps`.
8. **deletion guard after reassignment** — `DELETE /userGroup/{id}` → `204`
   and the group is gone (`404`).
9. **hosted Portal live channel** — the deployed Portal's
   `/runtime-config.js` carries `VITE_APPSYNC_EVENTS_URL` as
   `wss://<host>/event/realtime` with no publishing key (the "Live updates are
   not configured" banner branch is not taken), and the page loads
   `/runtime-config.js` and opens the live connection.

The smoke's temporary group is always deleted in its `finally` block
(reassigned first if an earlier leg failed); the smoke project has no delete
API and stays assigned to `pm-2`. The deploy stage also records the **real
Verified Permissions** results for the five new project-management policies
against the deployed store — including whether `.isEmpty()` is accepted or the
recorded `containsAny` fallback must be routed to `backend-developer` (never
worked around) — the deletion-guard `409`/`503`/`204` results, and the dev
cluster results for the two-column `CHECK` constraints and the `DROP INDEX`.

### DSQL build-stage verifications and recorded fallbacks

- **Two-column `CHECK` constraints** (`ck_project_customer_project_one_owner`
  from `0161`/`0162`; `ck_project_assignment_rule_one_target` from
  `0168`/`0169`): confirm on the dev cluster that the `NOT VALID` +
  `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` form applied. If DSQL refuses a
  two-column `CHECK`, the recorded fallback is to enforce the invariant inside
  the single conditional `UPDATE` (whose `WHERE` clause is already the
  invariant) plus a validation read in the same transaction, keeping the
  column pair — recorded as a build-stage check, not a spec change.
- **`DROP INDEX idx_project_customer_project_unassigned`** (`0165`): confirm
  the form applied. If the runner or the local subset refuses the drop, the
  delivered index stays and is harmless (the `_v2` index is the efficient one;
  the new unassigned query's predicate is a subset of its rows).
- **Cedar `.isEmpty()` / `containsAny`:** record in `factory/deploy-report.md`
  whether the deployed Verified Permissions engine accepts
  `!context.administeredGroups.isEmpty()` / `!context.memberGroups.isEmpty()`
  in `ProjectManagementGroupQueueReadCollection` (the delivered
  `add-user-groups` report records accepted). If not accepted, the recorded
  semantically identical fallback is the policy-text-only
  `context.administeredGroups.containsAny(context.administeredGroups)` /
  `context.memberGroups.containsAny(context.memberGroups)`, routed to
  `backend-developer`; a predicate failure denies (fail closed), never
  allows. Never widen a permit.

### Rollback, cost and teardown

- **Rollback:** redeploy the previous stack versions
  (`Galaxy-dev-Identity`, `Galaxy-dev-ProjectManagement`,
  `Galaxy-dev-IdentityAccess`, `Galaxy-dev-WebHosting`). The additive columns,
  constraints and indexes stay and are harmless to the previous code
  (`owner_group_id` stays null); the additive Cedar policies are removed with
  the stack version; the hosting revert removes the `/tmf-api/event/*`
  behavior and the runtime-config keys, so the Portal returns to the
  "Live updates are not configured" banner and the ≤ 30 s fallback and the
  Studio dead-letter path through its own address returns `404` (no screen
  uses it yet). The seed is untouched and idempotent; re-seed with the same
  command (`creates=0`). The two `infra/bin/galaxy.ts` lines are reverted with
  the next holder's coordinator turn (do not edit the file outside the turn
  rule). There are no table grants to revert (shared admin DSQL login, ICA-12);
  do not drop tables to roll back without an explicit human decision.
- **Cost:** no new queue, secret, table, Lambda, distribution, WAF rule or
  hourly-charged resource; idle cost ≈ $0.
- **Teardown:** human-only, in a terminal (AGENTS.md §4.4); do not run
  `cdk destroy` from the factory.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Preflight synth fails at `infra/bin/galaxy.ts` (`eventHubApiEndpoint` missing) | Task 10.1's two additive `infra/bin/galaxy.ts` lines have not been taken in the coordinator's turn | Wait for the turn and add exactly the two property lines; do not edit `infra/bin/galaxy.ts` outside it |
| Preflight synth fails with a new `cdk-nag` finding | A resource/statement without the required suppression or least-privilege shape | Fix in the owning infra stack; never suppress without a written reason; route to `devops-engineer` |
| Release exit 1 at a migration custom resource | A migration was refused by DSQL (e.g. the two-column `CHECK` or `DROP INDEX`) | Check `describe-stack-events` and the migration function log; apply the recorded fallback above (or route the refusal to `backend-developer`); do not re-run blindly |
| Group delete returns `503 The policy configuration is unavailable` after release | `GALAXY_PM_API_ENDPOINT_PARAMETER` missing/renamed or the SSM parameter value is malformed/non-`https://` | Confirm the identity-access env var and exact-ARN `ssm:GetParameter` grant and the project-management SSM parameter value; no request/token was sent |
| Hosted Portal still shows the not-configured banner | The two `infra/bin/galaxy.ts` lines or `Galaxy-dev-WebHosting` were not deployed, or `portalLiveChannelUrl` was omitted | Confirm the wired props and redeploy `Galaxy-dev-WebHosting`; check `/runtime-config.js` carries `VITE_APPSYNC_EVENTS_URL` |
| Studio `/tmf-api/event/*` returns `404` | `Galaxy-dev-WebHosting` not redeployed with `eventHubApiEndpoint`, or the path is requested on the Portal address (the Portal has no event-hub behavior) | Redeploy `Galaxy-dev-WebHosting`; use the Studio address |
| Live seed reports `creates > 0` on a re-run | A row was deleted or a user missing between runs | The seed is get-or-create; inspect `by_kind`, re-run once and confirm `creates=0` (on the release gate, the live seed is run once) |
| Live smoke fails a leg with an unexpected `403` for an eligible member | The deployed project-management or identity-access bundle is stale (Cedar permit or the `!(context has targetUserGroups)` claim guard missing) | Confirm the release deployed `Galaxy-dev-ProjectManagement` and `Galaxy-dev-IdentityAccess`; re-run the release through the operator gate and record the failure in the deploy report |
| Real-VP check shows a predicate error instead of deny on an omitted key | A delivered permit dereferences `targetOwner`/`targetUserId` without its `context has …` guard | The two `has`-guards on the delivered statements and the five new policies must be in the deployed policy set; route to `backend-developer`/`devops-engineer` and fix the policy text |

---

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

## 4a. Web apps (add-web-hosting)

`scripts/release.mjs` builds Studio and the Project Portal and publishes them with
the stacks. The addresses are the `StudioUrl` and `PortalUrl` outputs of
`Galaxy-dev-WebHosting`. The smoke test checks both apps.

- **Smoke test says an address does not match `infra/lib/web-origins.ts`:** the
  distribution is new. Copy the output into that file, commit and release again.
  Until then sign-in fails with `redirect_mismatch`. The Cognito callback list
  and the documents-bucket CORS are generated from that file; a release redeploys
  those stacks, so confirm the old address is gone from both.
- **An app shows "not built":** the stack was synthesized without a build. Release
  through the script.
- **An API call returns an HTML 403:** the web firewall blocked it. Look at the
  sampled requests of the `galaxy-dev-web` ACL in the WAF console (CloudFront scope).
- **A screen needs a new API:** add its path to `infra/lib/web-hosting-stack.ts`.

### Hosted document upload check (TM-1)

Run this after a release that changes hosting, sign-in or the portal's S3
client. The smoke test does not open a browser or upload a document, so the
portal's document upload from its public address is checked here at release (no
live browser upload check is recorded yet):

1. Sign in at the Portal address as a caller allowed to upload on a project it is
   assigned to (for example `galaxy-pm` on a `customer-a` project) and open
   `/projects/<projectId>/documents`.
2. Click **Upload document** (`documents-upload-button`), pick a small PDF with a
   document type and scope, and submit. **Expected:** the dialog closes and the
   document appears in the list.
3. In the browser's Network panel the PUT goes directly to
   `https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com/…`
   (the virtual-hosted documents-bucket host) and returns 200. A path-style host
   `https://s3.us-east-2.amazonaws.com/…` means the browser's content security
   policy blocked the PUT before it was sent — the addressing pin is missing.

**Why (TM-1, virtual-hosted addressing).** The portal's `connect-src` allows
exactly three destinations: `'self'`, the Cognito sign-in host and the
virtual-hosted documents-bucket host — never a `*.amazonaws.com` wildcard.
`services/project-management/src/project_management/deps.py` (`get_s3()`)
therefore pins `botocore.config.Config(s3={'addressing_style': 'virtual'})`
alongside the regional `endpoint_url`, so presigned PUT and GET URLs use that
exact host. The unit regression test
`services/project-management/tests/test_deps.py` asserts the presigned PUT host.
The documents bucket is private and its CORS allows only the portal origin. Do
not fix a path-style host by widening the CSP.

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

- **Identity-stack teardown** (`Galaxy-dev-Identity`, added by
  `add-identity-access`; TM-06 / design › Teardown runbook). Two caveats make
  this stack different from the baseline:

  1. **Non-CFN resources survive `cdk destroy`.** The M2M client
     `galaxy-dev-m2m` and every secret under `galaxy/dev/identity/`
     (`m2m-client-secret`, `admin-user-password`, `pm-user-password`) are
     created by the custom-resource Lambdas, not by CloudFormation. After
     destroy they remain — the M2M secret is **valid credentials** (~$0.40/month
     for the secret alone), so delete them explicitly.
  2. **Non-empty user pool.** `cdk destroy` can fail to delete a user pool that
     still contains users. Delete the seeded users (`galaxy-admin`,
     `galaxy-pm`) before destroying the stack.

  Run these steps **before** `cdk destroy Galaxy-dev-Identity`, in order.
  Capture the user pool id first (the `M2MClientId` output is also only
  available while the stack exists):

  ```bash
  USER_POOL_ID=$(aws cloudformation describe-stacks \
    --stack-name Galaxy-dev-Identity --profile aws-toolkit --region us-east-2 \
    --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text)

  # 1. Delete the seeded users (required before the user pool can be deleted).
  aws cognito-idp admin-delete-user --user-pool-id "$USER_POOL_ID" \
    --username galaxy-admin --profile aws-toolkit --region us-east-2
  aws cognito-idp admin-delete-user --user-pool-id "$USER_POOL_ID" \
    --username galaxy-pm --profile aws-toolkit --region us-east-2

  # 2. Delete the orphaned M2M client (not CFN-managed).
  M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
    --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
    --query "UserPoolClients[?ClientName=='galaxy-dev-m2m'].ClientId" --output text)
  aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
    --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2

  # 3. Delete the galaxy secret paths (M2M secret + seeded user passwords).
  #    Irreversible in dev — no recovery window.
  for SECRET in m2m-client-secret admin-user-password pm-user-password; do
    aws secretsmanager delete-secret \
      --secret-id "galaxy/dev/identity/$SECRET" \
      --force-delete-without-recovery \
      --profile aws-toolkit --region us-east-2
  done
  ```

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-Identity --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/identity \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws cloudformation describe-stacks --stack-name Galaxy-dev-Identity \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  ```

  If the stack was already destroyed before this cleanup ran, the same
  `cognito-idp` and `secretsmanager` commands still apply — look up the user
  pool id in the Cognito console (or `aws cognito-idp list-user-pools`) since
  the stack outputs are gone.

- **Product-catalog stack teardown** (`Galaxy-dev-ProductCatalog`, added by
  `add-product-catalog`; design › Migration Plan step 4; threat-model
  TM-06/T-21). Destroy it **before** `Galaxy-dev-EventHub`,
  `Galaxy-dev-Identity` and `Galaxy-dev-Foundation` — it consumes their
  outputs. Most resources are CFN-managed and go with the stack: the API +
  Lambda, the two additive Cedar policies
  (`name/catalogManagerManageProductSpecification`,
  `name/productCatalogPublishBinding` — `CfnPolicy` resources of this stack,
  in the Identity stack's store) and the `catalogManager` Cognito group.

  Two things are **not** CFN-managed and survive `cdk destroy`. (The dedicated
  M2M client `galaxy-dev-product-catalog-m2m` + its secret
  `galaxy/dev/product-catalog/m2m-client-secret` are owned by
  `Galaxy-dev-ComponentIdentities` — ADR-0004 — and are cleaned up in its
  teardown below, not here.)

  1. **DSQL tables created by the migration custom resource** —
     `product_specification`, `product_characteristic`, `product_service_link`,
     `product_spec_usage` (and their async indexes) and `product_catalog_outbox`
     are DDL applied by `Custom::GalaxyProductCatalogMigrations`, not CFN
     resources. If you are also destroying `Galaxy-dev-Foundation` (full
     teardown), the shared cluster goes with it and this step is moot. If you
     keep the cluster, drop the tables with any DSQL client (`admin` role):

     ```sql
     DROP TABLE IF EXISTS product_catalog_outbox;
     DROP TABLE IF EXISTS product_spec_usage;
     DROP TABLE IF EXISTS product_service_link;
     DROP TABLE IF EXISTS product_characteristic;
     DROP TABLE IF EXISTS product_specification;
     ```

  2. **The `catalogManager` seed row** (DML by `Custom::GalaxyProductCatalogSeed`
     in `identity_role`, `is_system = true`) — survives the destroy; harmless
     (a re-deploy re-seeds it idempotently). Optional cleanup:
     `DELETE FROM identity_role WHERE name = 'catalogManager';`

  **Revert the sweeper-registry entry:** `GALAXY_OUTBOX_TABLES` on the
  `Galaxy-dev-EventHub` sweeper goes back to `'demo_outbox'` — an additive
  config change in the EventHub stack, applied by redeploying it. Moot under a
  full teardown (the EventHub stack is destroyed anyway).

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-ProductCatalog --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-ProductCatalog \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  # (The product-catalog M2M client + secret are owned by
  #  Galaxy-dev-ComponentIdentities — ADR-0004 — verified in its teardown.)
  ```

- **Service-catalog stack teardown** (`Galaxy-dev-ServiceCatalog`, added by
  `add-service-catalog`; design › Migration Plan step 3). Destroy it
  **before** `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-Identity` and `Galaxy-dev-Foundation` — it consumes their
  outputs. Most resources are CFN-managed and go with the stack: the API +
  router Lambda, the two additive Cedar policies
  (`name/serviceDesignerManageServiceCatalog`,
  `name/serviceCatalogPublishBinding` — `CfnPolicy` resources of this stack,
  in the Identity stack's store) and the `serviceDesigner` Cognito group.

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** —
     `service_catalog_spec`, `service_catalog_characteristic`,
     `service_catalog_pattern`, `service_catalog_dry_run`,
     `service_catalog_rule`, `service_catalog_rule_target`,
     `service_catalog_rule_head` (and their async indexes) and
     `service_catalog_outbox` are DDL applied by
     `Custom::GalaxyServiceCatalogMigrations`, not CFN resources. If you are
     also destroying `Galaxy-dev-Foundation` (full teardown), the shared
     cluster goes with it and this step is moot. If you keep the cluster,
     drop the tables with any DSQL client (`admin` role):

     ```sql
     DROP TABLE IF EXISTS service_catalog_outbox;
     DROP TABLE IF EXISTS service_catalog_rule_head;
     DROP TABLE IF EXISTS service_catalog_rule_target;
     DROP TABLE IF EXISTS service_catalog_rule;
     DROP TABLE IF EXISTS service_catalog_dry_run;
     DROP TABLE IF EXISTS service_catalog_pattern;
     DROP TABLE IF EXISTS service_catalog_characteristic;
     DROP TABLE IF EXISTS service_catalog_spec;
     ```

  2. **The `serviceDesigner` seed row** (DML by
     `Custom::GalaxyServiceCatalogRoleSeed` in `identity_role`,
     `is_system = true`) — survives the destroy; harmless (a re-deploy
     re-seeds it idempotently). Optional cleanup:
     `DELETE FROM identity_role WHERE name = 'serviceDesigner';`

  3. **The seeded demo content** (CFS/RFS/pattern rows in the
     `service_catalog_*` tables by `Custom::GalaxyServiceCatalogContentSeed`)
     — moot once the tables are dropped (step 1), or on a full teardown.

  **Revert the sweeper-registry entry:** `GALAXY_OUTBOX_TABLES` on the
  `Galaxy-dev-EventHub` sweeper goes back to
  `'demo_outbox,product_catalog_outbox'` — an additive config change in the
  EventHub stack, applied by redeploying it. Moot under a full teardown (the
  EventHub stack is destroyed anyway).

  **Revert the ComponentIdentities registry entry:** remove the
  `service-catalog` entry (`{component: 'service-catalog', clientName:
  'galaxy-dev-service-catalog-m2m', secretName:
  'galaxy/dev/service-catalog/m2m-client-secret'}`) from
  `infra/lib/component-identities-stack.ts` and redeploy
  `Galaxy-dev-ComponentIdentities` — the client id then leaves the hub's
  `GALAXY_AUTH_AUDIENCE` automatically. The entry is inert if unused, so
  this is only needed for a clean teardown.

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-ServiceCatalog --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-ServiceCatalog \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  # (The service-catalog M2M client + secret are owned by
  #  Galaxy-dev-ComponentIdentities — ADR-0004 — deleted explicitly in its
  #  teardown below.)
  ```

- **CPQ-simulator and order-intake-stub teardown** (`Galaxy-dev-CpqSimulator`
  + `Galaxy-dev-OrderIntakeStub`, added by `add-cpq-simulator`; design ›
  Migration Plan step 5). Destroy them in **reverse deploy order** —
  `Galaxy-dev-OrderIntakeStub` **before** `Galaxy-dev-CpqSimulator` (the stub
  stack imports the simulator's API-function role for the SQS grant), and
  both **before** `Galaxy-dev-ComponentIdentities` and `Galaxy-dev-Identity`.
  Everything the two stacks create is CFN-managed and goes with the stacks —
  the APIs + Lambdas, the `cpq-simulator-state` and `stub-orders` DynamoDB
  tables (DESTROY policy), the stub SQS queue and recorder, the seed custom
  resource. No DSQL tables, no Cedar policies, no Cognito groups, no
  sweeper-registry entries.

  1. **Revert the `ComponentIdentities` `SIMULATOR_REGISTRY` entry:** remove
     the `cpq-simulator` entry (`{component: 'cpq-simulator', clientName:
     'galaxy-dev-cpq-simulator-m2m', secretName:
     'galaxy/dev/cpq-simulator/m2m-client-secret'}`) from
     `infra/lib/component-identities-stack.ts` and redeploy
     `Galaxy-dev-ComponentIdentities`. The entry is inert if unused, so this
     is only needed for a clean teardown.
  2. **Explicitly remove the M2M client and its secret.** The provisioner's
     Delete is a **no-op** (ADR-0004, threat-model T-15) — the client
     `galaxy-dev-cpq-simulator-m2m` and the secret
     `galaxy/dev/cpq-simulator/m2m-client-secret` survive every destroy and
     the secret is **valid credentials** (~$0.40/month). Delete them after
     the stack destroys (the commands also work if the stacks were already
     destroyed — look up the user pool id in the Cognito console):

     ```bash
     USER_POOL_ID=<UserPoolId from the Identity stack outputs>
     M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
       --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
       --query "UserPoolClients[?ClientName=='galaxy-dev-cpq-simulator-m2m'].ClientId" --output text)
     aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
       --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
     aws secretsmanager delete-secret \
       --secret-id "galaxy/dev/cpq-simulator/m2m-client-secret" \
       --force-delete-without-recovery --profile aws-toolkit --region us-east-2
     ```

  Then destroy the stacks (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-OrderIntakeStub --profile aws-toolkit
  npx cdk destroy Galaxy-dev-CpqSimulator --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-OrderIntakeStub \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws cloudformation describe-stacks --stack-name Galaxy-dev-CpqSimulator \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/cpq-simulator \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

- **Product-ordering stack teardown** (`Galaxy-dev-ProductOrdering`, added by
  `add-product-ordering`; design › Migration Plan step 7; threat-model T-23).
  Destroy it **before** `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-Identity` and `Galaxy-dev-Foundation` — it consumes their outputs
  (and imports the CpqSimulator role ARN for the queue grant, so destroy
  `Galaxy-dev-ProductOrdering` before `Galaxy-dev-CpqSimulator` too). Most
  resources are CFN-managed and go with the stack: the API + router Lambda +
  consumer Lambda, the intake queue + DLQ, the migration custom resource and
  the two additive Cedar policies (`name/orderIntakeProductOrder`,
  `name/productOrderingPublishBinding` — `CfnPolicy` resources of this stack,
  in the Identity stack's store).

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** —
     `product_order`, `product_order_item`,
     `product_order_item_relationship`, `product_order_revision`,
     `product_order_cancellation` (and their async indexes) and
     `product_ordering_outbox` are DDL applied by
     `Custom::GalaxyProductOrderingMigrations`, not CFN resources. If you are
     also destroying `Galaxy-dev-Foundation` (full teardown), the shared
     cluster goes with it and this step is moot. If you keep the cluster,
     drop the tables with any DSQL client (`admin` role):

     ```sql
     DROP TABLE IF EXISTS product_ordering_outbox;
     DROP TABLE IF EXISTS product_order_cancellation;
     DROP TABLE IF EXISTS product_order_revision;
     DROP TABLE IF EXISTS product_order_item_relationship;
     DROP TABLE IF EXISTS product_order_item;
     DROP TABLE IF EXISTS product_order;
     ```

  2. **The `product_spec_usage` seam rows** (DML by the acceptance
     transactions, `consumer_component = 'product-ordering'`) — they survive
     the destroy and keep blocking deletion of the referenced catalog versions
     (the catalog's delete guard reads them). Moot once the catalog tables are
     dropped or on a full teardown. Optional cleanup if you keep the catalog:
     `DELETE FROM product_spec_usage WHERE consumer_component = 'product-ordering';`

  3. **The dedicated M2M client and its secret.** The provisioner's Delete is
     a **no-op** (ADR-0004, threat-model T-23/AR-4) — the client
     `galaxy-dev-product-ordering-m2m` and the secret
     `galaxy/dev/product-ordering/m2m-client-secret` survive every destroy and
     the secret is **valid credentials** (~$0.40/month). Remove them
     explicitly after the stack destroys (the commands also work if the stack
     was already destroyed — look up the user pool id in the Cognito console):

     ```bash
     USER_POOL_ID=<UserPoolId from the Identity stack outputs>
     M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
       --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
       --query "UserPoolClients[?ClientName=='galaxy-dev-product-ordering-m2m'].ClientId" --output text)
     aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
       --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
     aws secretsmanager delete-secret \
       --secret-id "galaxy/dev/product-ordering/m2m-client-secret" \
       --force-delete-without-recovery --profile aws-toolkit --region us-east-2
     ```

  **Revert the four additive entries** (design › Migration Plan step 7 — all
  are config/registry changes applied by redeploying the owning stack; each is
  inert if unused, so this is only needed for a clean teardown):

  1. `Galaxy-dev-ComponentIdentities`: remove the `product-ordering` entry
     (`{component: 'product-ordering', clientName:
     'galaxy-dev-product-ordering-m2m', secretName:
     'galaxy/dev/product-ordering/m2m-client-secret'}`) from
     `infra/lib/component-identities-stack.ts` and redeploy — the client id
     then leaves the hub's `GALAXY_AUTH_AUDIENCE` automatically.
  2. `Galaxy-dev-Identity`: remove the
     `GalaxyIdentity::Action::"manageProductOrder"` registration from
     `buildCedarSchema()` and redeploy.
  3. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` on the sweeper goes back to
     `'demo_outbox,product_catalog_outbox,service_catalog_outbox'` — redeploy.
  4. `Galaxy-dev-ProductCatalog`: remove the product-ordering M2M client id
     from `GALAXY_AUTH_AUDIENCE` and redeploy.

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-ProductOrdering --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-ProductOrdering \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/product-ordering \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

- **Service-ordering stack teardown** (`Galaxy-dev-ServiceOrdering`, added by
  `add-service-ordering`; design › Migration Plan step 8; threat-model
  T-24/AR-4). Destroy it **before** `Galaxy-dev-ComponentIdentities`,
  `Galaxy-dev-EventHub`, `Galaxy-dev-Identity` and `Galaxy-dev-Foundation` —
  it consumes their outputs. Most resources are CFN-managed and go with the
  stack: the API + router Lambda + consumer Lambda, the delivery queue + DLQ +
  ESM, the migration custom resource, the hub-registration custom resource and
  the three additive Cedar policies (`name/serviceOrderingCommand`,
  `name/serviceOrderingRegisterHub`, `name/serviceOrderingPublishBinding` —
  `CfnPolicy` resources of this stack, in the Identity stack's store).

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** —
     `service_order`, `service_order_item`, `decomposition_run`,
     `service_order_cancellation`, `service_order_revision` (and their async
     indexes) and `service_ordering_outbox` are DDL applied by
     `Custom::GalaxyServiceOrderingMigrations`, not CFN resources. If you are
     also destroying `Galaxy-dev-Foundation` (full teardown), the shared
     cluster goes with it and this step is moot. If you keep the cluster,
     drop the tables with any DSQL client (`admin` role):

     ```sql
     DROP TABLE IF EXISTS service_ordering_outbox;
     DROP TABLE IF EXISTS service_order_revision;
     DROP TABLE IF EXISTS service_order_cancellation;
     DROP TABLE IF EXISTS decomposition_run;
     DROP TABLE IF EXISTS service_order_item;
     DROP TABLE IF EXISTS service_order;
     ```

  2. **The hub listener registration** (the `event_subscription` row + bus
     rule the deploy-time registration created) — unregister it **before** the
     destroy (the hub deletes its own queue on unregister):

     ```bash
     API_URL=<EventHubApiUrl output>
     ADMIN_TOKEN=<admin access token>
     BASE="$API_URL/tmf-api/event/v4"
     curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/hub?state=active&limit=50"
     curl -s -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/hub/<subscription-id>"
     ```

     (The stack's own delivery queue `galaxy-eventhub-service-ordering` + DLQ
     are CFN-managed and go with the stack; only the hub-created registration
     artifacts need this step.)

  3. **The dedicated M2M client and its secret.** The provisioner's Delete is
     a **no-op** (ADR-0004, threat-model T-24/AR-4) — the client
     `galaxy-dev-service-ordering-m2m` and the secret
     `galaxy/dev/service-ordering/m2m-client-secret` survive every destroy and
     the secret is **valid credentials** (~$0.40/month). Remove them
     explicitly after the stack destroys (the commands also work if the stack
     was already destroyed — look up the user pool id in the Cognito console):

     ```bash
     USER_POOL_ID=<UserPoolId from the Identity stack outputs>
     M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
       --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
       --query "UserPoolClients[?ClientName=='galaxy-dev-service-ordering-m2m'].ClientId" --output text)
     aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
       --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
     aws secretsmanager delete-secret \
       --secret-id "galaxy/dev/service-ordering/m2m-client-secret" \
       --force-delete-without-recovery --profile aws-toolkit --region us-east-2
     ```

  **Revert the five additive entries** (design › Migration Plan step 8 — all
  are config/registry changes applied by redeploying the owning stack; each is
  inert if unused, so this is only needed for a clean teardown):

  1. `Galaxy-dev-ComponentIdentities`: remove the `service-ordering` entry
     (`{component: 'service-ordering', clientName:
     'galaxy-dev-service-ordering-m2m', secretName:
     'galaxy/dev/service-ordering/m2m-client-secret'}`) from
     `infra/lib/component-identities-stack.ts` and redeploy — the client id
     then leaves the hub's `GALAXY_AUTH_AUDIENCE` automatically.
  2. `Galaxy-dev-Identity`: remove the
     `GalaxyIdentity::Action::"manageServiceOrder"` registration from
     `buildCedarSchema()` and redeploy.
  3. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` on the sweeper goes back to
     `'demo_outbox,product_catalog_outbox,service_catalog_outbox,product_ordering_outbox'`
     — redeploy.
  4. `Galaxy-dev-ProductOrdering`: remove the service-ordering M2M client id
     from `GALAXY_AUTH_AUDIENCE` and redeploy.
  5. `Galaxy-dev-ServiceCatalog`: remove the service-ordering M2M client id
     from `GALAXY_AUTH_AUDIENCE` and redeploy.

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-ServiceOrdering --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-ServiceOrdering \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/service-ordering \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

- **Party-account and party-simulator teardown** (`Galaxy-dev-PartyAccount` +
  `Galaxy-dev-PartySimulator`, added by `add-party-account`; design ›
  Migration Plan step 4; threat-model T-15). Destroy them in **reverse deploy
  order** — `Galaxy-dev-PartyAccount` **before** `Galaxy-dev-PartySimulator`
  (it imports the simulator's `ApiEndpoint` output), and both **before**
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`, `Galaxy-dev-Identity`
  and `Galaxy-dev-Foundation`. Most resources are CFN-managed and go with the
  stacks: the APIs + Lambdas (router, consumer, sync entry), the commands
  queue + DLQ, the scheduler sweep schedule, the migration custom resource,
  the six additive Cedar policies (`name/partyReadCollection`,
  `name/partyReadAssignedRecord`, `name/partyRecordInteraction`,
  `name/partyTriggerReferenceSync`, `name/partyResolveReferenceClient`,
  `name/partyAccountPublishBinding` — `CfnPolicy` resources of the
  PartyAccount stack, in the Identity stack's store), the
  `party-simulator-state` DynamoDB table (DESTROY policy) and the simulator
  seed custom resource.

  Four things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** —
      `party_customer`, `party_role`, `party_account`, `party_interaction`,
      `party_sync_run` (and their async indexes) and `party_account_outbox`
      are DDL applied by `Custom::GalaxyPartyAccountMigrations`, not CFN
      resources. If you are also destroying `Galaxy-dev-Foundation` (full
      teardown), the shared cluster goes with it and this step is moot. If you
      keep the cluster, drop the tables with any DSQL client (`admin` role):

      ```sql
      DROP TABLE IF EXISTS party_account_outbox;
      DROP TABLE IF EXISTS party_sync_run;
      DROP TABLE IF EXISTS party_interaction;
      DROP TABLE IF EXISTS party_account;
      DROP TABLE IF EXISTS party_role;
      DROP TABLE IF EXISTS party_customer;
      ```

  2. **The `orderOperations` seed row** (DML by the Identity stack's role seed
      in `identity_role`, `is_system = true`) — survives the destroy; harmless
      (a re-deploy re-seeds it idempotently). Optional cleanup:
      `DELETE FROM identity_role WHERE name = 'orderOperations';`

  3. **The dedicated M2M client and its secret.** The provisioner's Delete is
      a **no-op** (ADR-0004, threat-model T-15) — the client
      `galaxy-dev-party-account-m2m` and the secret
      `galaxy/dev/party-account/m2m-client-secret` survive every destroy and
      the secret is **valid credentials** (~$0.40/month). Remove them
      explicitly after the stack destroys (the commands also work if the stack
      was already destroyed — look up the user pool id in the Cognito console):

      ```bash
      USER_POOL_ID=<UserPoolId from the Identity stack outputs>
      M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
        --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
        --query "UserPoolClients[?ClientName=='galaxy-dev-party-account-m2m'].ClientId" --output text)
      aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
        --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
      aws secretsmanager delete-secret \
        --secret-id "galaxy/dev/party-account/m2m-client-secret" \
        --force-delete-without-recovery --profile aws-toolkit --region us-east-2
      ```

  4. **Runtime-created listener pipelines** — if the demo's listener
      (`component=party-account`) was registered, unregister it **before** the
      destroy (the hub deletes its own queues on unregister), per the
      EventHub teardown's orphan sweep below.

  **Revert the three additive entries** (design › Migration Plan step 4 — all
  are config/registry changes applied by redeploying the owning stack; each is
  inert if unused, so this is only needed for a clean teardown):

  1. `Galaxy-dev-ComponentIdentities`: remove the `party-account` entry
      (`{component: 'party-account', clientName:
      'galaxy-dev-party-account-m2m', secretName:
      'galaxy/dev/party-account/m2m-client-secret'}`) from
      `infra/lib/component-identities-stack.ts` and redeploy — the client id
      then leaves the hub's `GALAXY_AUTH_AUDIENCE` automatically.
  2. `Galaxy-dev-Identity`: remove the `readPartyData`,
      `recordPartyInteraction` and `triggerReferenceSync` action registrations
      (and their entity types) from `buildCedarSchema()` and redeploy.
  3. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` on the sweeper goes back to
      `'demo_outbox,product_catalog_outbox,service_catalog_outbox,product_ordering_outbox'`
      — redeploy.

  Then destroy the stacks (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-PartyAccount --profile aws-toolkit
  npx cdk destroy Galaxy-dev-PartySimulator --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-ServiceOrdering \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/service-ordering \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws cloudformation describe-stacks --stack-name Galaxy-dev-PartyAccount \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws cloudformation describe-stacks --stack-name Galaxy-dev-PartySimulator \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/party-account \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

- **Change-9 repoint seam (no teardown needed).** When `add-product-ordering`
  (change 4) lands, the simulator is repointed with **target configuration
  only** — `PUT /_sim/cpq/config {"targetUrl": "<real product-ordering
  ApiEndpoint>"}` (the real endpoint uses the same TMF630 base path, so the
  simulator appends the same resource paths) — no code change, no redeploy.
  The stub stack is then retired with the destroy commands above.

- **Integration-hub and integration-hub-stub teardown**
  (`Galaxy-dev-IntegrationHub` + `Galaxy-dev-IntegrationHubStub`, added by
  `add-integration-hub`; design › Migration Plan). Destroy
  `Galaxy-dev-IntegrationHubStub` **before** `Galaxy-dev-IntegrationHub`
  (the stub imports the hub's `apiEndpoint` output), and both **before**
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-Identity` and
  `Galaxy-dev-Foundation` (the hub consumes their outputs). Most resources
  are CFN-managed and go with the stacks: the two HTTP APIs, the router +
  health-sweeper + delivery-sweeper + stub Lambdas, the two Scheduler rules,
  the migration custom resource, the two DynamoDB tables
  (`galaxy-hub-callback-correlation`, `galaxy-hub-rate-limit`), the S3
  bucket `galaxy-dev-integration-hub-openapi` and the stub's registry
  callback secret (`galaxy/dev/integration-hub/registry/integration-hub-stub/
  callback-hmac` — a CFN `Secret` of the stub stack).

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** — `hub_system`,
     `hub_system_version`, `hub_mapping`, `hub_openapi`, `hub_caller` (and
     their async indexes) are DDL applied by
     `Custom::GalaxyIntegrationHubMigrations`, not CFN resources. If you are
     also destroying `Galaxy-dev-Foundation` (full teardown), the shared
     cluster goes with it and this step is moot. If you keep the cluster,
     drop the tables with any DSQL client (`admin` role):

     ```sql
     DROP TABLE IF EXISTS hub_caller;
     DROP TABLE IF EXISTS hub_openapi;
     DROP TABLE IF EXISTS hub_mapping;
     DROP TABLE IF EXISTS hub_system_version;
     DROP TABLE IF EXISTS hub_system;
     ```

  2. **Manually created registry secrets.** The demo (and any operator) may
     create secrets in the hub-managed namespace by hand — e.g.
     `galaxy/dev/integration-hub/registry/integration-hub-stub/api-key`
     (the demo's auth secret). The provisioner/stack delete does **not**
     touch them; remove them explicitly (the secret is ~$0.40/month):

     ```bash
     aws secretsmanager list-secrets \
       --filters Key=name,Values=galaxy/dev/integration-hub/registry \
       --profile aws-toolkit --region us-east-2
     aws secretsmanager delete-secret \
       --secret-id galaxy/dev/integration-hub/registry/integration-hub-stub/api-key \
       --force-delete-without-recovery --profile aws-toolkit --region us-east-2
     ```

  3. **The additive identity entries** (design › Migration Plan step 1) —
     revert them by editing the Identity stack and redeploying it: remove
     the four Cedar actions (`manageIntegrationSystem`, `manageMapping`,
     `viewIntegrationSystem`, `viewMapping`) from `buildCedarSchema()`, the
     `integrationEngineer` Cognito group + role attribute seed and the
     integration-hub Cedar grants (integrationEngineer + admin blanket; the
     read actions are not granted to `customerProjectManager`). Each entry
     is inert once the hub stacks are destroyed, so this is only needed for
     a clean teardown.

  Then destroy the stacks (human-approval prompts):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-IntegrationHubStub --profile aws-toolkit
  npx cdk destroy Galaxy-dev-IntegrationHub --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-IntegrationHub \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets \
    --filters Key=name,Values=galaxy/dev/integration-hub \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

- **Inventory-simulator and inventory-sync teardown** (`Galaxy-dev-InventorySimulator`
  and `Galaxy-dev-InventorySync`, added by `add-inventory-sync`; design ›
  Migration Plan step 7; threat-model T-28). Destroy **both** before
  `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`, `Galaxy-dev-Identity`
  and `Galaxy-dev-Foundation` — they consume those stacks' outputs (the two new
  stacks are independent of each other, so either order between them works):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-InventorySync Galaxy-dev-InventorySimulator \
    --profile aws-toolkit
  ```

  Most resources are CFN-managed and go with the stacks: both HTTP APIs +
  router/consumer/sweeper Lambdas, the intake queue + DLQ, the submitter
  execution role, the migration custom resource, the additive Cedar
  policies (`name/inventorySubmitUpdate`, `name/inventoryManageAssignment`,
  `name/inventorySyncPublishBinding` — and, from
  `add-installed-base-read-and-adopt`, `name/inventoryReadInstalledBase`,
  `name/inventorySubmitAdoptionBatch`, `name/inventoryManageAdoptionBatch`,
  `name/inventoryViewAdoptionBatch` — `CfnPolicy` resources of the
  InventorySync stack, in the Identity stack's store), the simulator's
  DynamoDB state table, and the simulator stack's two Secrets Manager secrets
  (`galaxy/dev/inventory-simulator/api-key`,
  `galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac`).
  The adoption additions of `add-installed-base-read-and-adopt` are likewise
  CFN-managed and go with the stack: the `galaxy-dev-inventory-adoption-intake`
  queue + DLQ, the adoption consumer Lambda + its execution role, the four
  new Cedar policies above and the audience addition (the product-ordering
  M2M client id in `GALAXY_AUTH_AUDIENCE` — a stack env, no separate cleanup).

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** —
     `inventory_update`, `inventory_projection`, `inventory_assignment`,
     `inventory_fallout` (and their async indexes), `adoption_batch` +
     `adoption_entry` (from `add-installed-base-read-and-adopt`) and
     `inventory_sync_outbox`
     are DDL applied by the migration custom resource, not CFN resources. If
     you are also destroying `Galaxy-dev-Foundation` (full teardown), the
     shared cluster goes with it and this step is moot. If you keep the
     cluster, drop the tables with any DSQL client (`admin` role):

     ```sql
     DROP TABLE IF EXISTS inventory_sync_outbox;
     DROP TABLE IF EXISTS adoption_entry;
     DROP TABLE IF EXISTS adoption_batch;
     DROP TABLE IF EXISTS inventory_fallout;
     DROP TABLE IF EXISTS inventory_assignment;
     DROP TABLE IF EXISTS inventory_projection;
     DROP TABLE IF EXISTS inventory_update;
     ```

  2. **The receiver callback secret** `galaxy/dev/inventory-sync/callback-hmac`
     — created by the InventorySync stack's `CallbackHmacSecret` construct; if
     it is CFN-managed it goes with the stack, but verify after the destroy
     (a retained secret is a valid signing credential):

     ```bash
     aws secretsmanager list-secrets \
       --filters Key=name,Values=galaxy/dev/inventory-sync \
       --profile aws-toolkit --region us-east-2   # expect no matches
     ```

  3. **The dedicated M2M client and its secret.** The provisioner's Delete is
     a **no-op** (ADR-0004, threat-model T-28) — the client
     `galaxy-dev-inventory-sync-m2m` and the secret
     `galaxy/dev/inventory-sync/m2m-client-secret` survive every destroy and
     the secret is **valid credentials** (~$0.40/month). Remove them
     explicitly after the stack destroys (the commands also work if the stack
     was already destroyed — look up the user pool id in the Cognito console):

     ```bash
     USER_POOL_ID=<UserPoolId from the Identity stack outputs>
     M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
       --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
       --query "UserPoolClients[?ClientName=='galaxy-dev-inventory-sync-m2m'].ClientId" --output text)
     aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
       --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
     aws secretsmanager delete-secret \
       --secret-id "galaxy/dev/inventory-sync/m2m-client-secret" \
       --force-delete-without-recovery --profile aws-toolkit --region us-east-2
     ```

  **Revert the additive entries** (design › Migration Plan step 7 — all
  are config/registry changes applied by redeploying the owning stack; each is
  inert if unused, so this is only needed for a clean teardown):

  1. `Galaxy-dev-ComponentIdentities`: remove the `inventory-sync` entry
     (`{component: 'inventory-sync', clientName:
     'galaxy-dev-inventory-sync-m2m', secretName:
     'galaxy/dev/inventory-sync/m2m-client-secret'}`) from
     `infra/lib/component-identities-stack.ts` and redeploy — the client id
     then leaves the hub's `GALAXY_AUTH_AUDIENCE` automatically.
  2. `Galaxy-dev-Identity`: remove the
     `GalaxyIdentity::Action::"submitInventoryUpdate"` and
     `GalaxyIdentity::Action::"manageInventoryAssignment"` registrations from
     `buildCedarSchema()` and redeploy.
  3. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` on the sweeper goes back to
     `'demo_outbox,product_catalog_outbox,service_catalog_outbox,product_ordering_outbox'`
     — redeploy.
  4. (`add-installed-base-read-and-adopt`): remove the four
     `GalaxyIdentity::Action::` registrations (`readInstalledBase`,
     `submitAdoptionBatch`, `manageAdoptionBatch`, `viewAdoptionBatch`) from
     `buildCedarSchema()` and redeploy Identity; the six registry read
     operations on the `inventory-simulator` entries are removed via the hub
     management API (§3s rollback note).

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-InventorySync \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws cloudformation describe-stacks --stack-name Galaxy-dev-InventorySimulator \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  ```


- **NRM-simulator and billing-bridge teardown** (`Galaxy-dev-NrmSimulator`
  and `Galaxy-dev-BillingBridge`, added by
  `add-nrm-simulator-and-billing-bridge`; design › §10; deploy-report §9).
  Destroy **both** before `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-Identity`, `Galaxy-dev-IntegrationHub` and `Galaxy-dev-Foundation`
  — they consume those stacks' outputs (the two new stacks are independent of
  each other, so either order between them works):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-BillingBridge Galaxy-dev-NrmSimulator \
    --profile aws-toolkit
  ```

  Most resources are CFN-managed and go with the stacks: both HTTP APIs +
  router/consumer/sweeper Lambdas, the intake queue + DLQ, the submitter
  execution role, the migration custom resource, the four additive Cedar
  policies (`name/billingSubmitInstruction`, `name/billingManageInstruction`,
  `name/billingViewRegistry`, `name/billingBridgePublishBinding` — `CfnPolicy`
  resources of the BillingBridge stack, in the Identity stack's store), the
  `hub_caller` seed row's custom resource, the simulator's DynamoDB state
  table, and the Secrets Manager secrets of both stacks
  (`galaxy/dev/billing-bridge/{m2m-client-secret,callback-hmac}`,
  `galaxy/dev/nrm-simulator/api-key`,
  `galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac`) — verify
  after the destroy (a retained secret is a valid signing credential):

  ```bash
  aws secretsmanager list-secrets \
    --filters Key=name,Values=galaxy/dev/billing-bridge \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws secretsmanager list-secrets \
    --filters Key=name,Values=galaxy/dev/integration-hub/registry/nrm-simulator \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

  Three things need explicit attention:

  1. **DSQL tables created by the migration custom resource** —
      `billing_instruction`, `billing_state`, `billing_fallout` (and their
      async indexes) and `billing_bridge_outbox` are DDL applied by
      `Custom::GalaxyBillingBridgeMigrations`, not CFN resources. If you are
      also destroying `Galaxy-dev-Foundation` (full teardown), the shared
      cluster goes with it and this step is moot. If you keep the cluster, drop
      the tables with any DSQL client (`admin` role):

      ```sql
      DROP TABLE IF EXISTS billing_bridge_outbox;
      DROP TABLE IF EXISTS billing_fallout;
      DROP TABLE IF EXISTS billing_state;
      DROP TABLE IF EXISTS billing_instruction;
      ```

  2. **The dedicated M2M client and its secret.** The provisioner's Delete is
      a **no-op** (ADR-0004) — the client
      `galaxy-dev-billing-bridge-m2m` and the secret
      `galaxy/dev/billing-bridge/m2m-client-secret` may survive every destroy
      and the secret is **valid credentials** (~$0.40/month). Remove them
      explicitly after the stack destroys (the commands also work if the stack
      was already destroyed — look up the user pool id in the Cognito console):

      ```bash
      USER_POOL_ID=<UserPoolId from the Identity stack outputs>
      M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
        --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
        --query "UserPoolClients[?ClientName=='galaxy-dev-billing-bridge-m2m'].ClientId" --output text)
      aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
        --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
      aws secretsmanager delete-secret \
        --secret-id "galaxy/dev/billing-bridge/m2m-client-secret" \
        --force-delete-without-recovery --profile aws-toolkit --region us-east-2
      ```

  3. **The `nrm-simulator` registry entry** (created via the hub management
      API, not CFN) survives the stack destroys. Disable or remove it through
      the hub management API (the same path `scripts/register-nrm-simulator.py`
      uses) — otherwise a later billing-bridge deploy would resolve a dead
      `baseUrl`:

      ```bash
      HUB_MGMT=<IntegrationHub management base, /tmf-api/integrationHubManagement/v5>
      curl -si -X DELETE "$HUB_MGMT/integrationSystem/nrm-simulator" \
        -H "Authorization: Bearer $ADMIN_TOKEN"
      ```

  **Revert the three additive entries** (all are config/registry changes
  applied by redeploying the owning stack; each is inert if unused, so this is
  only needed for a clean teardown):

  1. `Galaxy-dev-ComponentIdentities`: remove the `billing-bridge` entry
      (`{component: 'billing-bridge', clientName:
      'galaxy-dev-billing-bridge-m2m', secretName:
      'galaxy/dev/billing-bridge/m2m-client-secret'}`) from
      `infra/lib/component-identities-stack.ts` and redeploy — the client id
      then leaves the hub's `GALAXY_AUTH_AUDIENCE` automatically.
  2. `Galaxy-dev-Identity`: remove the
      `GalaxyIdentity::Action::"submitBillingInstruction"` and
      `GalaxyIdentity::Action::"manageBillingInstruction"` registrations from
      `buildCedarSchema()` and redeploy.
  3. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` on the sweeper loses
      `billing_bridge_outbox` — redeploy.

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-BillingBridge \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws cloudformation describe-stacks --stack-name Galaxy-dev-NrmSimulator \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  ```

- **Project-management stack teardown** (`Galaxy-dev-ProjectManagement`, added
  by `add-project-management-core`; design › Migration Plan (Rollback)).
  Destroy it **before** `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-Identity` and `Galaxy-dev-Foundation` — it consumes their outputs
  (and the `ApiEndpoint` outputs of `Galaxy-dev-PartyAccount` /
  `Galaxy-dev-ProductOrdering`). Most resources are CFN-managed and go with the
  stack: the HTTP API + router/consumer Lambdas, the delivery queue + DLQ +
  ESM, the migration custom resource, the hub-registration custom resource and
  the five additive Cedar policies
  (`name/projectManagementReadCollection`,
  `name/projectManagementReadAssignedRecord`,
  `name/projectManagementManageRecord`, `name/projectManagementRegisterHub`,
  `name/projectManagementPublishBinding` — `CfnPolicy` resources of this
  stack, in the Identity stack's store). The SSM document-policy parameter
  `/galaxy/dev/project-management/document-policy` (added by
  `add-project-documents-and-notes`) is removed by the `DocumentPolicySeed`
  custom resource's Delete on stack destroy — it does not survive (a later
  re-deploy re-seeds the declared defaults).

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** —
      `project_customer_project`, `project_site`, `project_order`,
      `project_order_site`, `project_order_item`, `project_milestone`,
      `project_ra_item`, `project_task`, `project_appointment`,
      `project_status_report`, `project_document`,
      `project_document_version`, `project_document_requirement` and
      `project_note` (the last four added by
      `add-project-documents-and-notes`; `project_appointment` /
      `project_status_report` by `add-project-reporting-and-appointments`;
      and their async indexes) and `project_outbox` are DDL applied by
      `Custom::GalaxyProjectManagementMigrations`, not CFN resources. If you
      are also destroying `Galaxy-dev-Foundation` (full teardown), the shared
      cluster goes with it and this step is moot. If you keep the cluster,
      drop the tables with any DSQL client (`admin` role):

      ```sql
      DROP TABLE IF EXISTS project_outbox;
      DROP TABLE IF EXISTS project_note;
      DROP TABLE IF EXISTS project_document_requirement;
      DROP TABLE IF EXISTS project_document_version;
      DROP TABLE IF EXISTS project_document;
      DROP TABLE IF EXISTS project_status_report;
      DROP TABLE IF EXISTS project_appointment;
      DROP TABLE IF EXISTS project_task;
      DROP TABLE IF EXISTS project_ra_item;
      DROP TABLE IF EXISTS project_milestone;
      DROP TABLE IF EXISTS project_order_item;
      DROP TABLE IF EXISTS project_order_site;
      DROP TABLE IF EXISTS project_order;
      DROP TABLE IF EXISTS project_site;
      DROP TABLE IF EXISTS project_customer_project;
      ```

  2. **The hub listener registration** (the `event_subscription` row + bus
      rule the deploy-time registration created) — unregister it **before**
      the destroy (the hub deletes its own queue on unregister):

      ```bash
      API_URL=<EventHubApiUrl output>
      ADMIN_TOKEN=<admin access token>
      BASE="$API_URL/tmf-api/event/v4"
      curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/hub?state=active&limit=50"
      curl -s -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/hub/<subscription-id>"
      ```

      (The stack's own delivery queue `galaxy-eventhub-project-management` +
      DLQ are CFN-managed and go with the stack; only the hub-created
      registration artifacts need this step.)

  3. **The dedicated M2M client and its secret.** The provisioner's Delete is
      a **no-op** (ADR-0004) — the client `galaxy-dev-project-management-m2m`
      and the secret `galaxy/dev/project-management/m2m-client-secret` survive
      every destroy and the secret is **valid credentials** (~$0.40/month).
      Remove them explicitly after the stack destroys (the commands also work
      if the stack was already destroyed — look up the user pool id in the
      Cognito console):

      ```bash
      USER_POOL_ID=<UserPoolId from the Identity stack outputs>
      M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
        --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
        --query "UserPoolClients[?ClientName=='galaxy-dev-project-management-m2m'].ClientId" --output text)
      aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
        --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
      aws secretsmanager delete-secret \
        --secret-id "galaxy/dev/project-management/m2m-client-secret" \
        --force-delete-without-recovery --profile aws-toolkit --region us-east-2
      ```

  **Revert the additive entries** (design › Migration Plan 2–4 — all are
  config/registry changes applied by redeploying the owning stack; each is
  inert if unused, so this is only needed for a clean teardown):

  1. `Galaxy-dev-ComponentIdentities`: remove the `project-management` entry
      (`{component: 'project-management', clientName:
      'galaxy-dev-project-management-m2m', secretName:
      'galaxy/dev/project-management/m2m-client-secret'}`) from
      `infra/lib/component-identities-stack.ts` and redeploy — the client id
      then leaves the hub's `GALAXY_AUTH_AUDIENCE` automatically.
  2. `Galaxy-dev-Identity`: remove the `readProjectData` /
      `manageProjectData` action registrations (and the `ProjectCollection` /
      `ProjectRecord` entity types) from `buildCedarSchema()` and redeploy.
  3. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` on the sweeper loses
      `project_outbox` — redeploy.
  4. `Galaxy-dev-PartyAccount`: remove the
      `projectManagementResolveReferenceClient` named-Client permit (the
      `projectManagementM2mClientId` prop) and redeploy.
  5. `Galaxy-dev-ProductOrdering`: remove the project-management M2M client id
      from `GALAXY_AUTH_AUDIENCE` (the `projectManagementM2mClientId` prop —
      the PM-DEFECT-2 fix, commit `793b4d7`) and redeploy.

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-ProjectManagement --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-ProjectManagement \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets \
    --filters Key=name,Values=galaxy/dev/project-management \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

  **Rollback of a failed deploy:** CloudFormation rolls back automatically —
  diagnose with the `describe-stack-events` command in §3o. The change is
  purely additive (new tables, a new stack, additive Cedar/identity entries);
  no existing component's data or behavior changes, so rolling back =
  redeploying the previous template per stack (or reverting the five additive
  entries above). To redeploy after a rollback, use the deploy order
  `Foundation → Identity → ComponentIdentities → EventHub → PartyAccount →
  ProductOrdering → ProjectManagement` (§3o).

- **`add-project-reporting-and-appointments` (#7) rollback** — the additive
  extension of the delivered ProjectManagement stack (change #7 design ›
  Migration Plan › Rollback: *"undeploy the additive queue/ESM, drop the two
  new tables and the S3 prefix, revert the contract additions. No existing
  component's data or behavior changes."*). The four steps are independent;
  run them in order for a full rollback.

  1. **Undeploy the additive queue/ESM and stack additions.** The command
     queue `project-management-commands` + DLQ + ESM, the command-consumer
     Lambda + role, the documents bucket
     `galaxy-dev-project-management-documents` and the router env/grant
     additions (`DOCUMENTS_BUCKET_NAME`, `REPORT_DOWNLOAD_TTL_SECONDS`, the
     `project-reports/*` S3 grant) are CFN resources of
     `Galaxy-dev-ProjectManagement` introduced by commit `e5fb68a5`.
     Redeploy the pre-#7 template — CFN deletes the queue, DLQ, ESM, consumer
     and bucket (the bucket carries `autoDeleteObjects`, so the exported PDFs
     go with it):

     ```bash
     cd infra
     git checkout e5fb68a5^ -- lib/project-management-stack.ts \
       test/project-management-stack.test.ts
     npx cdk deploy Galaxy-dev-ProjectManagement --profile aws-toolkit
     # restore the branch state afterwards:
     git checkout HEAD -- lib/project-management-stack.ts \
       test/project-management-stack.test.ts
     ```

     The API router still serves the nine new routes after this step — they
     are additive **service code**, not stack resources, and the design's
     rollback does not require removing them (no existing behavior changes).
     **One route stops working after this step:** the pre-#7 template also
     removes the router's `DOCUMENTS_BUCKET_NAME` /
     `REPORT_DOWNLOAD_TTL_SECONDS` env and the `project-reports/*` S3 grant,
     so `POST /statusReport/{id}/export` fails at runtime (empty bucket name
     -> contained 500) until the #7 service commits are reverted or the env
     is restored. The other eight routes are unaffected (report generation
     does not touch the bucket). To remove the API surface too, revert the
     #7 service commits and redeploy the stack.

  2. **Drop the two new DSQL tables.** They are DDL applied by the migration
     custom resource (migrations `0021`–`0028`), not CFN resources — they
     survive every destroy. Drop them with any DSQL client (`admin` role),
     children first:

     ```sql
     DROP TABLE IF EXISTS project_status_report;
     DROP TABLE IF EXISTS project_appointment;
     ```

     Clear their ledger rows too, so a later re-deploy re-applies them if the
     tables are wanted again:

     ```sql
     DELETE FROM schema_migrations WHERE version IN (
       '0021_project_appointment',
       '0022_idx_project_appointment_project',
       '0023_idx_project_appointment_site',
       '0024_idx_project_appointment_status',
       '0025_idx_project_appointment_start',
       '0026_project_status_report',
       '0027_idx_project_status_report_project',
       '0028_idx_project_status_report_generated');
     ```

  3. **Drop the S3 `project-reports/` prefix.** Moot if step 1 destroyed the
     bucket (it went with the stack). If the bucket survived — e.g. you
     removed only the queue/ESM by hand — empty the prefix:

     ```bash
     aws s3 rm s3://galaxy-dev-project-management-documents/project-reports/ \
       --recursive --profile aws-toolkit --region us-east-2
     ```

  4. **Revert the contract additions.** The appointment / jeopardy-summary /
     statusReport operations and the two event types were added to
     `contracts/openapi/project-management.yaml` and
     `contracts/asyncapi/project-management.yaml` in commit `a30ea614`.
     Restore the 16-operation / five-event contracts:

     ```bash
     git checkout a30ea614^ -- contracts/openapi/project-management.yaml \
       contracts/asyncapi/project-management.yaml
     ```

     (`a30ea614` also carries the change's design.md — the command above
     restores **only** the two contract files; revert the whole commit only
     if the design document should go too.)

  **No existing component's data or behavior changes at any step:** the #6
  tables, the delivery queue, the five events, the Cedar policies and the
  outbox sweeper registry are untouched — the rollback only removes what #7
  added.

- **`add-project-documents-and-notes` rollback** — the additive extension of
  the delivered ProjectManagement stack (design › Migration Plan step 6:
  *"rollback is a stack revert of the additive grants/parameter plus removing
  the new tables' migration; documents data is disposable demo data"*). The
  steps are independent; run them in order for a full rollback.

  1. **Revert the additive stack resources.** The two prefix-scoped
     documents-bucket grants, the `ExpireStagingUploads` lifecycle rule and
     the `DocumentPolicySeed` custom resource (+ its function and provider)
     are CFN resources of `Galaxy-dev-ProjectManagement`. Redeploy the
     pre-change template — CFN deletes the grants/rule/CR and the seed CR's
     Delete removes the SSM parameter
     `/galaxy/dev/project-management/document-policy` with the stack:

      ```bash
      cd infra
      git checkout <pre-change-commit>^ -- lib/project-management-stack.ts \
        test/project-management-stack.test.ts
      npx cdk deploy Galaxy-dev-ProjectManagement --profile aws-toolkit
      # restore the branch state afterwards:
      git checkout HEAD -- lib/project-management-stack.ts \
        test/project-management-stack.test.ts
      ```

      **One route stops working after this step:** the pre-change template
      also removes the router's `project-documents/*` /
      `project-documents-staging/*` grants, so the document upload legs fail
      at runtime (S3 access denied → contained 500) until the change's
      service commits are reverted or the grants restored. The read-only
      `ssm:GetParameter` grant goes with the template too — the policy
      endpoints answer `503 PolicyUnavailable` (fail closed) once the
      parameter is gone. To remove the API surface too, revert the change's
      service commits and redeploy the stack.

  2. **Drop the four new DSQL tables.** They are DDL applied by the migration
     custom resource (migrations `0060`–`0073`), not CFN resources — they
     survive every destroy. Drop them with any DSQL client (`admin` role),
     children first:

     ```sql
     DROP TABLE IF EXISTS project_document_version;
     DROP TABLE IF EXISTS project_document;
     DROP TABLE IF EXISTS project_document_requirement;
     DROP TABLE IF EXISTS project_note;
     ```

     Clear their ledger rows too, so a later re-deploy re-applies them if the
     tables are wanted again:

     ```sql
     DELETE FROM schema_migrations WHERE version IN (
       '0060_project_document',
       '0061_idx_project_document_identity_uq',
       '0062_idx_project_document_project',
       '0063_idx_project_document_site',
       '0064_idx_project_document_order',
       '0065_idx_project_document_type',
       '0066_project_document_version',
       '0067_idx_project_document_version_document',
       '0068_project_document_requirement',
       '0069_idx_project_document_requirement_spec',
       '0070_project_note',
       '0071_idx_project_note_project_created',
       '0072_idx_project_note_site',
       '0073_idx_project_note_order');
     ```

  3. **Drop the S3 `project-documents/` prefix.** Moot if step 1 destroyed
     the bucket (it went with the stack — the bucket carries
     `autoDeleteObjects`). If the bucket survived, empty the prefix (the
     `project-documents-staging/` prefix expires itself via the lifecycle
     rule; if the rule was removed by the revert, empty it by hand too):

     ```bash
     aws s3 rm s3://galaxy-dev-project-management-documents/project-documents/ \
       --recursive --profile aws-toolkit --region us-east-2
     ```

  4. **Revert the contract additions.** The document / note /
     documentRequirement operations and the four event types were added to
     `contracts/openapi/project-management.yaml` and
     `contracts/asyncapi/project-management.yaml` by this change. Restore the
     previous contracts:

     ```bash
     git checkout <pre-change-commit>^ -- contracts/openapi/project-management.yaml \
       contracts/asyncapi/project-management.yaml
     ```

  **No existing component's data or behavior changes at any step:** the #6
  and #7 tables, the queues, the events, the Cedar policies and the outbox
  sweeper registry are untouched — the rollback only removes what this change
  added. No consumer depends on the four new events until the
  portal/notification-service changes land.

- **D16 inventory-sync seam flip (runbook; resolves board red-flag m-0345).**
  Once `Galaxy-dev-IntegrationHub` is deployed and the `hub_caller` seed is
  wired (task 10.3 — requires `change/add-inventory-sync` merged to main
  first, factory-scheduled), flip the inventory-sync seam from the
  test-scoped stub to the real hub. The flip is **one env pair** in
  `infra/lib/inventory-sync-stack.ts` (a file on the
  `change/add-inventory-sync` branch):

  1. Set `GALAXY_HUB_SEAM='http'` and `GALAXY_HUB_URL` = the IntegrationHub
     stack's `ApiUrl` output on the inventory-sync functions.
  2. Delete the inventory-sync test-scoped hub stub (its stack/construct and
     any `GALAXY_HUB_SEAM='stub'` wiring).
  3. Redeploy `Galaxy-dev-InventorySync`.

  Verify: an inventory-sync dispatch through the real hub completes via the
  signed callback at `POST /callbacks/inventory-sync` (the m-0345 dispatch
  legs — accepted→sent→confirmed, type events, reject→fallout,
  timeout/late-confirm, assignment-switch redirect — become runnable against
  dev), and `factory/deploy-report.md` records the resolution. **Trivially
  reversible:** flip `GALAXY_HUB_SEAM` back to `'stub'` and redeploy.

- **Change-8 retirement note (integration-hub-stub).** The stub target
  (`Galaxy-dev-IntegrationHubStub`, D15) is **retired or absorbed when the
  Cosmos/OSO simulators land** (change 8) — the simulators are registered as
  ordinary registry entries pointing at their own endpoints, and the stub
  stack is destroyed with the commands above. It must never become a
  de-facto simulator.

- **Orchestration stack teardown** (`Galaxy-dev-Orchestration`, added by
  `add-orchestration`; design › Migration Plan (Rollback)). Destroy it
  **before** `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-EventHub`,
  `Galaxy-dev-IntegrationHub`, `Galaxy-dev-Identity` and `Galaxy-dev-Foundation`
  — it consumes their outputs (the M2M client id, the hub endpoint, the
  policy store). Most resources are CFN-managed and go with the stack: the
  HTTP API + router/coordinator/plan-item/sweeper Lambdas, the THREE delivery
  queues `galaxy-eventhub-orchestration-so` / `-po` / `-self` (+ a DLQ each +
  ESM), the migration custom resource, the hub-registration custom resource
  and the five client-id-pinned Cedar policies (`name/orchestrationRegisterHub`,
  `name/orchestrationPublishBinding`, `name/orchestrationServiceOrderReport`,
  `name/orchestrationProductOrderReport`, `name/orchestrationHubLegacyCleanup`
  — `CfnPolicy` resources of this stack, in the Identity stack's store).

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** —
     `orchestration_plan`, `orchestration_plan_item`,
     `orchestration_fallout_task`, `orchestration_plan_revision`,
     `orchestration_order_status` (and their async indexes) and
     `orchestration_outbox` are DDL applied by
     `Custom::GalaxyOrchestrationMigrations`, not CFN resources. If you are
     also destroying `Galaxy-dev-Foundation` (full teardown), the shared
     cluster goes with it and this step is moot. If you keep the cluster, drop
     the tables with any DSQL client (`admin` role), children before parents:

       ```sql
       DROP TABLE IF EXISTS orchestration_fallout_task;
       DROP TABLE IF EXISTS orchestration_plan_revision;
       DROP TABLE IF EXISTS orchestration_plan_item;
       DROP TABLE IF EXISTS orchestration_order_status;
       DROP TABLE IF EXISTS orchestration_plan;
       DROP TABLE IF EXISTS orchestration_outbox;
       ```

  2. **The three hub listener registrations** (the `event_subscription` rows +
     bus rules the deploy-time registration created for
     `component=service-ordering` / `product-ordering` / `orchestration`, with
     distinct consumer_ids `orchestration-so` / `-po` / `-self` — the m-1253
     decision) — the registration custom resource's Delete
     is a **no-op** (the queues are owned by this stack and are removed with
     them), so unregister them **before** the destroy:

       ```bash
       API_URL=<EventHubApiUrl output>
       ADMIN_TOKEN=<admin access token>
       BASE="$API_URL/tmf-api/event/v4"
       curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/hub?state=active&limit=50"
       curl -s -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/hub/<subscription-id>"
       # repeat for each of the three registrations
       ```

  3. **The dedicated M2M client and its secret.** The provisioner's Delete is
     a **no-op** (ADR-0004) — the client `galaxy-dev-orchestration-m2m` and
     the secret `galaxy/dev/orchestration/m2m-client-secret` survive every
     destroy and the secret is **valid credentials** (~$0.40/month). Remove
     them explicitly after the stack destroys (the commands also work if the
     stack was already destroyed — look up the user pool id in the Cognito
     console):

       ```bash
       USER_POOL_ID=<UserPoolId from the Identity stack outputs>
       M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
         --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
         --query "UserPoolClients[?ClientName=='galaxy-dev-orchestration-m2m'].ClientId" --output text)
       aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
         --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
       aws secretsmanager delete-secret \
         --secret-id "galaxy/dev/orchestration/m2m-client-secret" \
         --force-delete-without-recovery --profile aws-toolkit --region us-east-2
       ```

  **Revert the additive entries** (design › Migration Plan 2–5 — all are
  config/registry changes applied by redeploying the owning stack; each is
  inert if unused, so this is only needed for a clean teardown):

  1. `Galaxy-dev-ComponentIdentities`: remove the `orchestration` entry
     (`{component: 'orchestration', clientName:
     'galaxy-dev-orchestration-m2m', secretName:
     'galaxy/dev/orchestration/m2m-client-secret'}`) from
     `infra/lib/component-identities-stack.ts` and redeploy — the client id
     then leaves the hub's `GALAXY_AUTH_AUDIENCE` automatically.
  2. `Galaxy-dev-Identity`: remove the `orchestrationCommand` /
     `viewOrchestrationData` action registrations (and their entity types) and
     the `orchestrationCommandAccess` / `orchestrationReadAccess` policies from
     `buildCedarSchema()` and redeploy.
  3. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` on the sweeper loses
     `orchestration_outbox` — redeploy.
  4. `Galaxy-dev-IntegrationHub`: the `hub_caller` **durable-mode row** for
     `orchestration` is a DSQL row the seed custom resource UPSERTs — removing
     the ComponentIdentities entry and redeploying IntegrationHub stops
     re-seeding it but does **not** delete an existing row, so delete it
     explicitly (any DSQL client, `admin` role):
     `DELETE FROM hub_caller WHERE component = 'orchestration';` — and the
     TM-ORCH-03 cross-stack grant (the hub execution role's
     `SendDurableExecutionCallback*` on the plan-item ARN) is an
     IntegrationHub-stack entry that goes away when the orchestration caller is
     no longer configured.

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-Orchestration --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-Orchestration \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets \
    --filters Key=name,Values=galaxy/dev/orchestration \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

  **Rollback of a failed deploy:** CloudFormation rolls back automatically —
  diagnose with the `describe-stack-events` command in §3p. The change is
  purely additive (new tables, a new stack, additive Cedar/identity/registry
  entries); **no delivered component's data or behavior changes** (orchestration
  only reads their APIs and events), so rolling back = redeploying the previous
  template per stack (or reverting the four additive entries above). To redeploy
  after a rollback, use the deploy order
  `Foundation → Identity → ComponentIdentities → EventHub → IntegrationHub →
  Orchestration` (§3p).

- **Notifications stack teardown** (`Galaxy-dev-Notifications` +
  `Galaxy-dev-EmailCaptureSimulator`, added by `add-notification-service`;
  design › Migration Plan (Rollback)). **Deleting the stacks suffices —
  nothing outside the component depends on its data** (the hub events are
  additive; the external messaging platform's listener is out of scope and
  unaffected; the additive audience/outbox entries admit a token nobody uses
  and find no rows). Destroy both **before** `Galaxy-dev-ComponentIdentities`,
  `Galaxy-dev-EventHub`, `Galaxy-dev-ProductOrdering`,
  `Galaxy-dev-ProjectManagement`, `Galaxy-dev-IdentityAccess` and
  `Galaxy-dev-Foundation` — they consume those outputs. Most resources are
  CFN-managed and go with the stacks: the HTTP API + the four Lambdas, the
  three delivery queues `galaxy-eventhub-notifications-{po,orch,pm}` (+ a DLQ
  each + ESM), `notifications-rule-commands` (+ DLQ), the two DynamoDB tables,
  the migrations/seed/listener-registration custom resources and the
  scheduler rules.

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **DSQL tables created by the migration custom resource** —
     `notification_rule`, `notification`, `notification_delivery_attempt`,
     `deadline_sweep_checkpoint`, `notification_unresolved_resolution` and
     `notification_outbox` (and their async indexes) are DDL applied by the
     migrations CR, not CFN resources. If you are also destroying
     `Galaxy-dev-Foundation` (full teardown), the shared cluster goes with it
     and this step is moot. If you keep the cluster, drop the tables with any
     DSQL client (`admin` role), children before parents:

       ```sql
       DROP TABLE IF EXISTS notification_delivery_attempt;
       DROP TABLE IF EXISTS notification_unresolved_resolution;
       DROP TABLE IF EXISTS deadline_sweep_checkpoint;
       DROP TABLE IF EXISTS notification_outbox;
       DROP TABLE IF EXISTS notification;
       DROP TABLE IF EXISTS notification_rule;
       ```

  2. **The three hub listener registrations** (the `event_subscription` rows +
     bus rules for `component=product-ordering` / `orchestration` /
     `project-management`, consumer_ids `notifications-po` / `-orch` / `-pm`) —
     the registration CR's Delete is a **no-op** (the queues are owned by this
     stack and are removed with them), so unregister them **before** the
     destroy (the orchestration teardown's unregister commands, repeated for
     the three registrations).

  3. **The dedicated M2M client, its secret, and the capture API key.** The
     provisioner's Delete is a **no-op** (ADR-0004) — the client
     `galaxy-dev-notifications-m2m`, the secret
     `galaxy/dev/notifications/m2m-client-secret` and the capture simulator's
     API-key secret `galaxy/dev/email-capture-simulator/api-key` survive every
     destroy, and the first two are **valid credentials** (~$0.40/month each).
     Remove them explicitly after the stacks destroy:

       ```bash
       USER_POOL_ID=<UserPoolId from the Identity stack outputs>
       M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
         --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
         --query "UserPoolClients[?ClientName=='galaxy-dev-notifications-m2m'].ClientId" --output text)
       aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
         --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
       aws secretsmanager delete-secret \
         --secret-id "galaxy/dev/notifications/m2m-client-secret" \
         --force-delete-without-recovery --profile aws-toolkit --region us-east-2
       aws secretsmanager delete-secret \
         --secret-id "galaxy/dev/email-capture-simulator/api-key" \
         --force-delete-without-recovery --profile aws-toolkit --region us-east-2
       ```

  **Revert the additive entries** (design › Migration Plan — all are
  config/registry changes applied by redeploying the owning stack; each is
  inert if unused, so this is only needed for a clean teardown):

  1. `Galaxy-dev-ComponentIdentities`: remove the `notifications` entry
     (`{component: 'notifications', clientName:
     'galaxy-dev-notifications-m2m', secretName:
     'galaxy/dev/notifications/m2m-client-secret'}`) from
     `infra/lib/component-identities-stack.ts` and redeploy — the client id
     then leaves the hub's `GALAXY_AUTH_AUDIENCE` automatically.
  2. `Galaxy-dev-Identity`: remove the `manageNotificationRules` /
     `operateNotifications` action registrations and their policies, and the
     M2M Client read grants bound to `sourceComponent == "notifications"`,
     from `buildCedarSchema()` and redeploy.
  3. `Galaxy-dev-ProductOrdering` / `Galaxy-dev-ProjectManagement` /
     `Galaxy-dev-IdentityAccess`: drop the `notificationsM2mClientId` audience
     props and redeploy each.
  4. `Galaxy-dev-EventHub`: `GALAXY_OUTBOX_TABLES` on the sweeper loses
     `notification_outbox` — redeploy.

  Then destroy the stacks (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-Notifications Galaxy-dev-EmailCaptureSimulator \
    --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-Notifications \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets \
    --filters Key=name,Values=galaxy/dev/notifications galaxy/dev/email-capture-simulator \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

  **Rollback of a failed deploy:** CloudFormation rolls back automatically —
  diagnose with the `describe-stack-events` command in §3q. The change is
  purely additive (new tables, two new stacks, additive
  Cedar/identity/registry entries); **no delivered component's data or
  behavior changes**, so rolling back = redeploying the previous template per
  stack (or reverting the four additive entries above). To redeploy after a
  rollback, use the deploy order
  `Foundation → Identity → ComponentIdentities → EventHub → ProductOrdering /
  ProjectManagement / IdentityAccess → EmailCaptureSimulator → Notifications`
  (§3q).

- **Fulfillment-simulator stacks teardown** (`Galaxy-dev-CosmosSimulator` +
  `Galaxy-dev-OsoSimulator`, added by `add-fulfillment-simulators`; design ›
  Migration Plan step 4; §3r). The two stacks are independent of each other
  and of every other stack at deploy time, so destroy them **before**
  `Galaxy-dev-Identity` and `Galaxy-dev-Foundation` (either order between
  them works):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-CosmosSimulator Galaxy-dev-OsoSimulator \
    --profile aws-toolkit
  ```

  Most resources are CFN-managed and go with the stacks: both HTTP APIs +
  router/dispatcher Lambdas, the two `<sys>-simulator-state` DynamoDB tables
  (DESTROY policy), the callback queues + DLQs, the Scheduler backstop rules,
  the seed custom resources and the four Secrets Manager secrets
  (`galaxy/dev/cosmos-simulator/api-key`, `galaxy/dev/oso-simulator/api-key`,
  `galaxy/dev/integration-hub/registry/cosmos/callback-hmac`,
  `galaxy/dev/integration-hub/registry/oso/callback-hmac`). **Verify after
  the destroy** — a retained secret is a valid signing credential:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-CosmosSimulator \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws cloudformation describe-stacks --stack-name Galaxy-dev-OsoSimulator \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets \
    --filters Key=name,Values=galaxy/dev/cosmos-simulator galaxy/dev/oso-simulator \
      galaxy/dev/integration-hub/registry/cosmos galaxy/dev/integration-hub/registry/oso \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

  If any of the **four secrets** survived (the provisioner's Delete is a
  no-op; CFN rollback can also leave them), remove them explicitly:

  ```bash
  for SID in galaxy/dev/cosmos-simulator/api-key \
             galaxy/dev/oso-simulator/api-key \
             galaxy/dev/integration-hub/registry/cosmos/callback-hmac \
             galaxy/dev/integration-hub/registry/oso/callback-hmac; do
    aws secretsmanager delete-secret --secret-id "$SID" \
      --force-delete-without-recovery --profile aws-toolkit --region us-east-2
  done
  ```

  No M2M client, no ComponentIdentities entry, no Cedar policies, no DSQL
  tables and no hub-event registrations belong to these stacks — nothing else
  needs explicit attention. If change 9 already registered the `cosmos` /
  `oso` registry entries (via the hub management API), remove them too
  (otherwise a later redeploy would resolve a dead `baseUrl`):

  ```bash
  HUB_MGMT=<IntegrationHub management base, /tmf-api/integrationHubManagement/v5>
  curl -si -X DELETE "$HUB_MGMT/integrationSystem/cosmos" \
    -H "Authorization: Bearer $ADMIN_TOKEN"
  curl -si -X DELETE "$HUB_MGMT/integrationSystem/oso" \
    -H "Authorization: Bearer $ADMIN_TOKEN"
  ```

  **Rollback of a failed deploy:** CloudFormation rolls back automatically —
  diagnose with the `describe-stack-events` command in §5 "Failed deploy".
  The change is purely additive (two new stacks); **no delivered component's
  data or behavior changes**, so rolling back = redeploying the previous
  template (or simply not deploying the two stacks). To redeploy after a
  rollback, use the deploy order `Foundation → Identity → … →
  CosmosSimulator · OsoSimulator` (§3r).

- **Component-identities stack teardown** (`Galaxy-dev-ComponentIdentities`,
  added by `add-product-catalog` deploy-fix; ADR-0004). Destroy it **before**
  `Galaxy-dev-Identity` and `Galaxy-dev-Foundation` (after
  `Galaxy-dev-Orchestration` — added by `add-orchestration`, consumes the
  orchestration publisher client id, and its own M2M client pair is removed by
  the orchestration teardown above — and after `Galaxy-dev-ProductOrdering`,
  `Galaxy-dev-ProductCatalog`, `Galaxy-dev-ServiceCatalog`,
  `Galaxy-dev-PartyAccount` and `Galaxy-dev-EventHub`, which consume its
  client ids — and after `Galaxy-dev-ServiceOrdering`, which consumes its
  publisher client id, and after `Galaxy-dev-CpqSimulator` /
  `Galaxy-dev-OrderIntakeStub`, which consume the simulator client id). The
  dedicated M2M clients — `galaxy-dev-product-catalog-m2m` + its secret
  `galaxy/dev/product-catalog/m2m-client-secret`, (added by
  `add-service-catalog`) `galaxy-dev-service-catalog-m2m` + its secret
  `galaxy/dev/service-catalog/m2m-client-secret`, (added by
  `add-cpq-simulator`, `SIMULATOR_REGISTRY`) `galaxy-dev-cpq-simulator-m2m` +
  its secret `galaxy/dev/cpq-simulator/m2m-client-secret`, (added by
  `add-product-ordering`, `PUBLISHER_REGISTRY`)
  `galaxy-dev-product-ordering-m2m` + its secret
  `galaxy/dev/product-ordering/m2m-client-secret`, (added by
  `add-service-ordering`, `PUBLISHER_REGISTRY`)
  `galaxy-dev-service-ordering-m2m` + its secret
  `galaxy/dev/service-ordering/m2m-client-secret`, (added by
  `add-party-account`, `PUBLISHER_REGISTRY`) `galaxy-dev-party-account-m2m` +
  its secret `galaxy/dev/party-account/m2m-client-secret`, and (added by
  `add-project-management-core`, `PUBLISHER_REGISTRY`)
  `galaxy-dev-project-management-m2m` + its secret
  `galaxy/dev/project-management/m2m-client-secret` — are owned by this
  stack and are **not** CFN-managed — the provisioner's delete is a no-op
  (TM-06/T-21, T-15, T-23, T-24), so delete all seven pairs explicitly after
  the destroy (each secret is valid credentials, ~$0.40/month):

  ```bash
  USER_POOL_ID=<UserPoolId from the Identity stack outputs>
  for CLIENT_NAME in galaxy-dev-product-catalog-m2m galaxy-dev-service-catalog-m2m \
                     galaxy-dev-cpq-simulator-m2m galaxy-dev-product-ordering-m2m \
                     galaxy-dev-service-ordering-m2m \
                     galaxy-dev-party-account-m2m \
                     galaxy-dev-project-management-m2m; do
    M2M_CLIENT_ID=$(aws cognito-idp list-user-pool-clients \
      --user-pool-id "$USER_POOL_ID" --profile aws-toolkit --region us-east-2 \
      --query "UserPoolClients[?ClientName=='$CLIENT_NAME'].ClientId" --output text)
    aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
      --client-id "$M2M_CLIENT_ID" --profile aws-toolkit --region us-east-2
  done
  for SECRET in galaxy/dev/product-catalog/m2m-client-secret \
                galaxy/dev/service-catalog/m2m-client-secret \
                galaxy/dev/cpq-simulator/m2m-client-secret \
                galaxy/dev/product-ordering/m2m-client-secret \
                galaxy/dev/service-ordering/m2m-client-secret \
                galaxy/dev/party-account/m2m-client-secret \
                galaxy/dev/project-management/m2m-client-secret; do
    aws secretsmanager delete-secret \
      --secret-id "$SECRET" \
      --force-delete-without-recovery --profile aws-toolkit --region us-east-2
  done
  ```

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-ComponentIdentities --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-ComponentIdentities \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/product-catalog \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/service-catalog \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/cpq-simulator \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/product-ordering \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/service-ordering \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/party-account \
    --profile aws-toolkit --region us-east-2   # expect no matches
  aws secretsmanager list-secrets --filters Key=name,Values=galaxy/dev/project-management \
    --profile aws-toolkit --region us-east-2   # expect no matches
  ```

- **Event-hub stack teardown** (`Galaxy-dev-EventHub`, added by
  `add-event-hub`; design › Migration Plan; threat-model T-17). Destroy it
  **before** `Galaxy-dev-Identity` and `Galaxy-dev-Foundation` — it consumes
  their outputs and imports the Identity user pool. Most resources are
  CFN-managed and go with the stack: the bus `galaxy-events`, the hub API +
  Lambda, the sweeper + its Scheduler schedule, the demo publisher/consumer
  Lambdas, the demo consumer's pre-provisioned queue + DLQ + ESM, the shared
  activation probe queue `galaxy-eventhub-_probe` (added by
  `fix-event-hub-followups`), the
  `galaxy-event-dedupe` / `galaxy-event-demo-faults` DynamoDB tables
  (DESTROY policy), the CloudWatch alarm
  `galaxy-dev-eventhub-sweeper-publish-failures`, the two additive Cedar
  policies (`name/eventOperatorHubAccess`, `name/demoPublishBinding` —
  CfnPolicy resources of this stack, in the Identity stack's store) and the
  `eventOperator` Cognito group.

  Three things are **not** CFN-managed and survive `cdk destroy`:

  1. **Runtime-created delivery pipelines** — the queues
     `galaxy-eventhub-<consumerId>` (+ `-dlq`) and bus rule
     `galaxy-eventhub-<consumerId>` the hub API creates at listener
     registration. Cleanest: unregister active listeners **before** the
     destroy (the hub deletes its own queues on unregister). Since
     `fix-event-hub-followups` the unregister path **removes** the bus rule
     (not disables it — ADR-0014), and the sweeper's per-minute reconciliation
     deletes any orphaned `galaxy-eventhub-*` rule whose consumer has no
     active row — so residue should be near zero even without the unregister
     pass. Note: the CFN-managed probe queue `galaxy-eventhub-_probe` matches
     the `galaxy-eventhub-` prefix listings below **while the stack is still
     alive** — it is not an orphan; it goes with the stack (never delete it
     manually):

     ```bash
     API_URL=<EventHubApiUrl output>
     ADMIN_TOKEN=<admin access token>
     BASE="$API_URL/tmf-api/event/v4"
     curl -s -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/hub?state=active&limit=50"
     curl -s -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/hub/<subscription-id>"
     ```

     After the destroy, sweep for orphans (expect none):

     ```bash
     aws events list-rules --name-prefix galaxy-eventhub- \
       --profile aws-toolkit --region us-east-2 --query 'Rules[].Name' --output text
     aws sqs list-queues --queue-name-prefix galaxy-eventhub- \
       --profile aws-toolkit --region us-east-2 --query 'QueueUrls' --output text

     # For each orphaned rule: remove its target(s), then delete the rule:
     RULE=<rule-name>
     aws events list-targets-by-rule --rule "$RULE" \
       --profile aws-toolkit --region us-east-2 --query 'Targets[].Id' --output text
     aws events remove-targets --rule "$RULE" --ids <id-from-above> \
       --profile aws-toolkit --region us-east-2
     aws events delete-rule --rule "$RULE" --profile aws-toolkit --region us-east-2

     # For each orphaned queue (DLQ first, then the source queue):
     aws sqs delete-queue --queue-url <queue-url> \
       --profile aws-toolkit --region us-east-2
     ```

  2. **DSQL tables created by the migration custom resource** —
     `event_subscription`, `event_redrive_audit`, `event_sweep_state` (and
     their async indexes) and `demo_outbox` are DDL applied by
     `Custom::GalaxyEventHubMigrations`, not CFN resources. If you are also
     destroying `Galaxy-dev-Foundation` (full teardown), the shared cluster
     goes with it and this step is moot. If you keep the cluster, drop the
     tables with any DSQL client (`admin` role):

     ```sql
     DROP TABLE IF EXISTS demo_outbox;
     DROP TABLE IF EXISTS event_sweep_state;
     DROP TABLE IF EXISTS event_redrive_audit;
     DROP TABLE IF EXISTS event_subscription;
     ```

  3. **The `eventOperator` seed row** (DML by `Custom::GalaxyEventHubSeed` in
     `identity_role`, `is_system = true`) — survives the destroy; harmless
     (a re-deploy re-seeds it idempotently). Optional cleanup:
     `DELETE FROM identity_role WHERE name = 'eventOperator';`

  Then destroy the stack (human-approval prompt):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-EventHub --profile aws-toolkit
  ```

  Confirm nothing is retained:

  ```bash
  aws cloudformation describe-stacks --stack-name Galaxy-dev-EventHub \
    --profile aws-toolkit --region us-east-2   # expect "does not exist"
  aws cloudwatch describe-alarms --alarm-name-prefix galaxy-dev-eventhub- \
    --profile aws-toolkit --region us-east-2 \
    --query 'MetricAlarms[].AlarmName' --output text   # expect empty
  # The shared activation probe queue is CFN-managed — expect "does not exist":
  aws sqs get-queue-url --queue-name galaxy-eventhub-_probe \
    --profile aws-toolkit --region us-east-2
  ```

- **Model-registry stack teardown** (`Galaxy-dev-ModelRegistry`, added by
  `add-model-registry`):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-ModelRegistry --profile aws-toolkit
  ```

  Two things survive the destroy (dev-only, listed for the human's cleanup
  decision): the four `model_registry_*` DSQL tables (owned by the migration
  custom resource's DDL, not CFN resources — drop manually if desired; they
  hold no data in dev) and any `galaxy-model-*` model secrets created for
  demos (the M2M client secret `galaxy/dev/model-registry/m2m-client-secret`
  is CDK-owned by ComponentIdentities — destroyed with that stack, not this
  one). The three shared-stack changes (ComponentIdentities publisher entry,
  Identity Cedar actions, EventHub `GALAXY_OUTBOX_TABLES` entry) are additive
  and can be left in place (harmless) or reverted by redeploying the previous
  branch's templates.

- **Foundation stack teardown** (`Galaxy-dev-Foundation`, added by
  `add-identity-access`). The DSQL cluster (created with
  `deletionProtectionEnabled: false`) and the `galaxy-idempotency` DynamoDB
  table are CFN-managed, so `cdk destroy` removes them with the stack — no
  manual cleanup. Destroy it **after** `Galaxy-dev-Identity` and
  `Galaxy-dev-EventHub` (both consume the Foundation outputs):

  ```bash
  cd infra
  npx cdk destroy Galaxy-dev-Notifications --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-EmailCaptureSimulator --profile aws-toolkit
  npx cdk destroy Galaxy-dev-ProjectManagement --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-BillingBridge --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-NrmSimulator --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-ProductOrdering --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-ServiceOrdering --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-PartyAccount --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-ModelRegistry --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-PartySimulator --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-ServiceCatalog --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-ProductCatalog --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-OrderIntakeStub --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-CpqSimulator --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-EventHub --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-ComponentIdentities --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-Identity --profile aws-toolkit   # + the cleanup above
  npx cdk destroy Galaxy-dev-Foundation --profile aws-toolkit
  ```

  ⚠️ Destroying Foundation deletes the shared DSQL cluster — **every
  component's `identity_*` and future domain tables go with it**. Only do this
  on an explicit human decision (AGENTS.md §4.4).

- **Demo state after Act 3.** The Act-3 demo flips the PM's assignment from
  customer-a to customer-b, and the seed is get-or-create — a re-deploy does
  **not** restore it, so a second demo run fails at its first assertion (the
  PM would see customer-b). Restore the seed state before re-demoing, with an
  admin access token (sign in as `galaxy-admin` at the hosted UI and copy the
  token) and the `IdentityApiUrl` output:

  ```bash
  API_URL=<IdentityApiUrl output>
  ADMIN_TOKEN=<admin access token>
  BASE="$API_URL/tmf-api/identityAccessManagement/v1"

  # Find the PM's current assignment (user id = the PM token's `sub` claim).
  curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
    "$BASE/customerAssignment?user=<pm-sub>"
  # Delete the PM→customer-b assignment, then re-create PM→customer-a:
  curl -s -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" \
    "$BASE/customerAssignment/<assignment-id>"
  curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
    -d '{"user": {"id": "<pm-sub>"}, "customer": {"id": "customer-a"}}' \
    "$BASE/customerAssignment"
  ```

  (Both commands are audited like any admin change; the flip takes effect for
  the very next policy decision — no redeploy.)

## Record

Write the results to `openspec/changes/<change-id>/factory/deploy-report.md`:
stacks, outputs (URL), smoke results, idempotency re-run, tag and idle-cost
checks, rollback notes, and the cleanup command.