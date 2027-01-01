# Deploy report: harden-studio-shell-and-admin

- **Change:** `harden-studio-shell-and-admin` (tasks 7.1 and 7.2)
- **Stage run:** `ac00a1ea-4282-46e1-b7db-494255f2904e` · attempt 1 · stage `deploy` (records the release below)
- **Agent:** `devops-engineer`
- **Workspace:** `/Users/sudhamanc/Desktop/Github/Galaxy2.0-worktrees/harden-studio-shell-and-admin`
- **Branch:** `change/harden-studio-shell-and-admin` · **HEAD / released commit:** `62e5c848` (contains merged-main `9d5920ba` and `origin/main` `61ba630d`)
- **Evidence at assignment:** digest `b3474a476954f5e6ea1e8515930bc739821207504c8cb4beb4c5d4cbdb2c58e5`, testRun `d54ab2df-ae69-49f2-8b5d-1249a1ad4301:1`, validationRun `e0954ba5-bb89-49d9-8de6-93b7a20c2e30:1`; `factory/review-code.md` and `factory/review-security.md` both PASS at this digest; `factory/test-report.md` PASS. Code and docs frozen.
- **Deploy status:** **RELEASED to dev** at `62e5c848` — `node scripts/release.mjs apply --target=dev` exited **0**; smoke test passed. Task 7.1 is satisfied; task 7.2 has the hosted HTTP checks **pass** (run below) and the admin sign-in checks **pending for the operator** with exact commands and click paths. No check is marked passed without a run.
- **Earlier stop:** the first attempt (`8bc519ab`, exit 3, expired `aws-toolkit` session) made no dev change and was resolved by the operator's `aws login --profile aws-toolkit`.

## 1. Preflight (not deployment)

| Check | Exact command | Result |
|---|---|---|
| Infra synth + cdk-nag | `npm run synth --workspace @galaxy/infra` | **PASS** — exit 0, `Successfully synthesized to …/infra/cdk.out`. `cdk-nag` `AwsSolutionsChecks` is a policy-validation plugin (`infra/bin/galaxy.ts:63`) whose errors fail synth; no nag findings. Only pre-existing construct annotation: `Galaxy-dev-Orchestration/PlanItemFunction` durability information (`Annotation::aws-lambda:Function.DurableConfig`). |
| AWS identity | `aws sts get-caller-identity --profile aws-toolkit --region us-east-2 --output json` | **PASS** — account `203407759531`, assumed role `AccountFullAccessRole`, region `us-east-2`. |
| Release source state | `release.mjs` `checkSource()` | **PASS** — no dirty product files, `origin/main` contained, installed packages match `package-lock.json` (0 drift), previous dev commit contained. |
| Shared release lock | `$GIT_COMMON/galaxy-dev-release.lock` | No lock held. |

## 2. Release command, exit code and released stacks (task 7.1)

Exact command (from the checkout root, no wrapper):

```bash
node scripts/release.mjs apply --target=dev
```

### Runs

| Run | Command | Exit | Result |
|---|---|---|---|
| `fca3b184` (release) | `node scripts/release.mjs apply --target=dev` | **0** | `Released 62e5c848 to dev. Smoke test passed.` All 29 stacks in the diff updated in place; `Galaxy-dev-Foundation` unchanged. |
| `ac00a1ea` (this stage, re-run at the same commit) | `node scripts/release.mjs apply --target=dev` | **0** | `Released 62e5c848 to dev. Smoke test passed.` Dev already matched `62e5c848`: of the 14 candidate stacks, 12 reported `nothing to change`; `Galaxy-dev-Baseline` updated `HealthFunction` in place (opaque build version) and `Galaxy-dev-PortalEvents` updated its AppSync `ApiKey` in place (key expiry rotation). No new resource, no replacement, no deletion. |

- **Commit released:** `62e5c848` on `change/harden-studio-shell-and-admin`; last dev release before it was `9102778c` (`change/bind-plan-items-to-their-site`, `2027-01-01T19:26:34Z`). Recorded in the shared `galaxy-dev-release.json` (`2027-01-01T20:40:28Z` for the re-run).
- **Bundles built first in the release flow:** `@galaxy/studio` and `@galaxy/project-portal` (`tsc --noEmit && vite build`); Studio emitted the new lazy chunks `RoleDefinitionsScreen`, `ModelRegistryScreen`, `AuditTrailScreen`, `adminCommand`, `adminResponse`.
- **Outputs refreshed:** `infra/cdk-outputs.dev.json` (30 stacks).
- **Stack statuses after release** (`aws cloudformation describe-stacks --profile aws-toolkit --region us-east-2 --query 'Stacks[?starts_with(StackName, \`Galaxy-dev-\`)].{Name:StackName,Status:StackStatus,Updated:LastUpdatedTime}'`): every released stack `UPDATE_COMPLETE`; `Galaxy-dev-Foundation` remains `CREATE_COMPLETE` (unchanged). No stack failed or rolled back.

### Stacks updated and release order (run `fca3b184`)

Dependency waves deploy in parallel, lowest dependency first; the 29 changed stacks and the order their updates completed (UTC, `LastUpdatedTime`):

| Wave / order | Stacks |
|---|---|
| 1 | `Galaxy-dev-Baseline` (20:18:05), `Galaxy-dev-Identity` (20:18:31 — **dev seed** custom resource re-run with the new `SeedFunction` bundle) |
| 2 | `Galaxy-dev-ComponentIdentities` (20:19:28), `Galaxy-dev-InventorySimulator` (20:19:45), `Galaxy-dev-NrmSimulator` (20:19:45), `Galaxy-dev-PartySimulator` (20:19:52), `Galaxy-dev-EmailCaptureSimulator` (20:20:08), `Galaxy-dev-CosmosSimulator` (20:20:34), `Galaxy-dev-OsoSimulator` (20:20:37) |
| 3 | `Galaxy-dev-EventHub` (20:22:02), `Galaxy-dev-IdentityAccess` (20:22:06), `Galaxy-dev-CpqSimulator` (20:21:52), `Galaxy-dev-OrderIntakeStub` (20:23:41), `Galaxy-dev-ProductCatalog` (20:23:47), `Galaxy-dev-IntegrationHub` (20:23:53), `Galaxy-dev-PartyAccount` (20:23:53) |
| 4 | `Galaxy-dev-ModelRegistry` (20:24:27 — adds `apiEndpoint` property only), `Galaxy-dev-IntegrationHubStub` (20:25:52) |
| 5 | `Galaxy-dev-BillingBridge` (20:26:09), `Galaxy-dev-InventorySync` (20:26:10), `Galaxy-dev-ServiceCatalog` (20:26:10), `Galaxy-dev-HubSeed` (20:26:45) |
| 6 | `Galaxy-dev-ProductOrdering` (20:27:04) |
| 7 | `Galaxy-dev-ServiceOrdering` (20:28:24), `Galaxy-dev-ProjectManagement` (20:28:32) |
| 8 | `Galaxy-dev-PortalEvents` (20:30:04), `Galaxy-dev-Orchestration` (20:30:15), `Galaxy-dev-Notifications` (20:30:15) |
| 9 | `Galaxy-dev-WebHosting` (20:31:49 — Studio bundle assets, the six forwarded Studio paths incl. `/tmf-api/modelRegistryManagement/*`, Studio runtime config `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`) |

Release ordering per `docs/runbooks/studio-shell-and-admin.md` §9 and `design.md` Migration Plan: Studio app bundle first (apps built before stack synthesis), then the dev seed (`Galaxy-dev-Identity`), then the deferred hosting lines (`Galaxy-dev-WebHosting`, fed by `Galaxy-dev-ModelRegistry.apiEndpoint`), then verification. Observed order matches: `Galaxy-dev-Identity` in wave 1, `Galaxy-dev-ModelRegistry` before `Galaxy-dev-WebHosting` (last wave).

### What this change carried

1. **Studio app bundle** (`Galaxy-dev-WebHosting`): grouped navigation, `/admin/roles`, `/admin/model-registry`, `/admin/audit`, model-registry client wiring, sign-out query-cache reset; the dev proxy is dev-only and not in the bundle.
2. **Dev seed** (`Galaxy-dev-Identity` seed custom resource, content-hash change): `store.ensure_system_role('admin', 'Platform administrator — sees all customers and all admin APIs.')` — inserts the `admin` `identity_role` row with `is_system = true` when absent and converges an existing non-system `admin` row with one parameterized `UPDATE … WHERE name = %s AND is_system = false`. No new Cognito group, user, `identity_user_role` row, resource, IAM or secret.
3. **Deferred hosting lines** (`Galaxy-dev-WebHosting`, `Galaxy-dev-ModelRegistry`): `PREFIX` adds only `modelRegistry: '/tmf-api/modelRegistryManagement/*'`, Studio API pick adds only `modelRegistry`, Studio runtime config adds `VITE_MODEL_REGISTRY_API_BASE_URL: '/'`, `bin/galaxy.ts` passes `modelRegistry.apiEndpoint`, `ModelRegistryStack.apiEndpoint` property. No new origin, CSP entry, IAM, secret or resource.
4. The other changed stacks in the run `fca3b184` diff are the current `main` state merged into the branch since dev last ran `9102778c`; the release safety check passed (no deletion, no replacement of a stateful resource) and every stack finished `UPDATE_COMPLETE`.

## 3. Smoke test (task 7.1)

The release flow ran `node scripts/smoke-test.mjs` after the deploy (exit 0) on both runs. A fresh standalone run in this stage:

```bash
node scripts/smoke-test.mjs
```

**Result: PASS (exit 0).**

- Health: `HTTP 200, status "ok", opaque version "0034fc943415dc8d"` at `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health` (opaque build id, no git fingerprint; version `2a4bcb0951b9ded7` during run `fca3b184`).
- Unauthenticated TMF 401 probes: event-hub, product-catalog, service-catalog → `401 MissingToken` TMF-shaped bodies.
- Web hosting checks (Studio + Portal): serve the app at a deep link, security headers (`frame-ancestors 'none'`), serve the script, sign-in settings present, pass API calls through (HTTP 401 without a token), addresses match `STUDIO_ORIGIN` / `PORTAL_ORIGIN` in `infra/lib/web-origins.ts`.
- Intake-routing and agreement checks: `kind=agreement` filter returns `agreement-system` (2 entries); mis-routed 12-site submission recorded rejected (`400 IntakeRoutingRejected`); agreement-path submission completed with `intakePath=agreement` and `agreementReference agr-1`; simulator target restored to the OrderIntakeStub; hub `/invoke getAgreement(agreementId=agr-1)` completed with the TMF651 agreement (path-parameter substitution).

## 4. Resources, cost / idle note

- **Resources created:** none. No new stack, no new resource, no new queue, secret, table or Lambda function; `Galaxy-dev-Foundation` unchanged. Both runs were in-place updates (Lambda code/version publication, CloudFront behavior and app assets, runtime-config value, the existing idempotent seed custom resource, AppSync API key expiry rotation on `Galaxy-dev-PortalEvents`).
- **Cost / idle:** no hourly-charged resource, no always-on compute, no new origin or WAF entry. Idle cost unchanged (≈ $0). No ADR needed.
- **Endpoints (from refreshed `infra/cdk-outputs.dev.json`):**
  - Studio: `https://d3ilccxboutahx.cloudfront.net`
  - Portal: `https://d1c89ifg7dyng9.cloudfront.net`
  - Model registry API: `https://2wo0c3uxif.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/modelRegistryManagement/v1`)
  - Identity access API: `https://19poan7n3k.execute-api.us-east-2.amazonaws.com` (base `/tmf-api/identityAccessManagement/v1`)
  - Health: `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health`

## 5. Task 7.2 — post-release dev verification

Environment note: the harness declines `aws` commands that need a person (Cognito sign-in / Secrets Manager reads) for this stage, so the checks that need an admin token or a local browser session are recorded **pending** with their exact operator steps. Checks runnable with plain HTTP, the release output and read-only CloudFormation describes were run. One live check at a time (never during a release). Shell setup and the `sign_in` helper are in `docs/runbooks/studio-shell-and-admin.md` §0 (passwords are read from Secrets Manager at run time and never printed; secret names only).

### Passed (run in this checkout)

| # | Check | What was run | Result |
|---|---|---|---|
| P1 | Release applied (task 7.1) | `node scripts/release.mjs apply --target=dev` | **PASS** — exit 0, `Released 62e5c848 to dev. Smoke test passed.` |
| P2 | Smoke test | `node scripts/smoke-test.mjs` | **PASS** — exit 0 (see §3) |
| P3 | Stack health after release | `aws cloudformation describe-stacks --profile aws-toolkit --region us-east-2 --query 'Stacks[?starts_with(StackName, \`Galaxy-dev-\`)].{Name:StackName,Status:StackStatus,Updated:LastUpdatedTime}'` | **PASS** — all released stacks `UPDATE_COMPLETE`; `Galaxy-dev-Foundation` `CREATE_COMPLETE` unchanged; no failed/rollback stack |
| P4 | Hosted Studio runtime config carries the same-origin model-registry address | Plain HTTP GET `https://d3ilccxboutahx.cloudfront.net/runtime-config.js` (runbook §6 equivalent: `curl -s "$STUDIO_URL/runtime-config.js" \| grep -o "VITE_MODEL_REGISTRY_API_BASE_URL[^,}]*"`) | **PASS** — `window.__GALAXY_CONFIG__` contains `"VITE_MODEL_REGISTRY_API_BASE_URL":"/"` (with `"VITE_IDENTITY_ACCESS_API_BASE_URL":"/"`) |
| P5 | Hosted Studio forwards the six Studio API paths including `/tmf-api/modelRegistryManagement/*` (task 4.2) | Plain HTTP GET on `https://d3ilccxboutahx.cloudfront.net` for each prefix: `/tmf-api/identityAccessManagement/v1/role?limit=1`, `/tmf-api/processFlowManagement/v4/processFlow?limit=1`, `/tmf-api/productOrderingManagement/v5/productOrder?limit=1`, `/tmf-api/productCatalogManagement/v5/productSpecification?limit=1`, `/tmf-api/serviceCatalogManagement/v5/serviceSpecification?limit=1`, `/tmf-api/modelRegistryManagement/v1/modelProfile?limit=200` (also `…/agentModelBinding?limit=200` and `…/registryAuditEntry?limit=200`) | **PASS** — all six prefixes and all three model-registry collection reads return `HTTP 401 application/json` TMF Error `code=401 reason=MissingToken` with echoed `X-Correlation-Id` — the API is reached through CloudFront, not the SPA `index.html` 200 fallback. Equivalent to the runbook §6 check `curl -s -o /dev/null -w '%{http_code}\n' "$STUDIO_URL/tmf-api/modelRegistryManagement/v1/modelProfile?limit=200"` |
| P6 | Hosted Studio serves the new admin routes as SPA deep links | Plain HTTP GET `https://d3ilccxboutahx.cloudfront.net/admin/roles`, `/admin/model-registry`, `/admin/audit` | **PASS** — each `HTTP 200`, body contains `<div id="root">`, `Content-Security-Policy` includes `frame-ancestors 'none'` |
| P7 | Seed revision re-ran on dev | Release output for `Galaxy-dev-Identity` in run `fca3b184` (applying 16 changes; new `SeedFunction/Code` bundle published; stack `UPDATE_COMPLETE`) | **PASS (deployment evidence only)** — the seed custom resource ran with the new bundle. The `identity_role` row value itself is verified in check O1 below (needs an admin token; pending) |

### Pending — operator-gated (need an admin sign-in or a local browser session)

Set `ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)` per runbook §0; read `$ID_URL`, `$MR_URL`, `$STUDIO_URL`, `$WEB_CLIENT_ID` from `infra/cdk-outputs.dev.json`. Never paste a token or password into this report.

| # | Check | Exact command or click path | Status |
|---|---|---|---|
| O1 | Seeded `admin` role is a system role on dev (task 4.1; TM-1) | `curl -s "$ID_BASE/role?limit=50" -H "Authorization: Bearer $ADMIN_TOKEN" \| jq -r '.[] \| select(.name == "admin") \| "\(.name) isSystem=\(.isSystem) description=\(.description)"'` — expect one line `admin isSystem=true description=Platform administrator — sees all customers and all admin APIs.` | **pending** |
| O2 | Local Studio starts through the dev proxy | From the checkout root: `VITE_COGNITO_DOMAIN=https://galaxy-dev-users.auth.us-east-2.amazoncognito.com VITE_COGNITO_CLIENT_ID=$WEB_CLIENT_ID VITE_COGNITO_REDIRECT_URI=http://localhost:5174/ VITE_IDENTITY_ACCESS_API_BASE_URL=$ID_URL VITE_MODEL_REGISTRY_API_BASE_URL=/ GALAXY_MODEL_REGISTRY_PROXY_TARGET=$MR_URL npm run dev -w apps/studio`; open `http://localhost:5174/` and sign in as `galaxy-admin` | **pending** |
| O3 | `/admin/roles` shows `admin` as `System role`, name read-only, canonical description | Local Studio → Admin area → Role definitions; `role-row-<admin-id>` shows `System role` and description `Platform administrator — sees all customers and all admin APIs.`; click `role-edit-<admin-id>` → `role-form-name-readonly` with label `Role name (system role — not editable)` and no input control; Escape closes with no request and returns focus to the Edit button | **pending** |
| O4 | Profiles `reasoning`/`fast` and the `order-intake` → `reasoning` binding present (precondition) | Local Studio `/admin/model-registry` (or the API per `docs/demo/harden-studio-shell-and-admin.md` Setup precondition 2 — the model-registry stack has no seed, so create them if absent; secret references only, e.g. `galaxy-model-anthropic-fast` / `galaxy-model-openai-primary`) | **pending** |
| O5 | Act 5 rebind `order-intake` `reasoning` → `fast`, one command request with `Idempotency-Key` | Local Studio `/admin/model-registry` → `agent-binding-rebind-<binding-id>` → Agent read-only `order-intake`, Profile select `fast` (`agent-binding-form-profile`) → `agent-binding-form-save`. Expect one `PATCH /agentModelBinding/<binding-id>` with body `{"profileName":"fast"}`, `Content-Type: application/merge-patch+json`, `Idempotency-Key`, `X-Correlation-Id`, response 200 and the bindings list re-read shows `order-intake` → `fast` | **pending** |
| O6 | Connectivity test sends no `Idempotency-Key` and no body; result `healthy` or the platform reason | Local Studio `/admin/model-registry` → `model-profile-test-<fast-id>`. Expect one `POST /modelProfile/<fast-id>/test` with no `Idempotency-Key` and no body; result region `model-registry-connectivity` shows `fast`, `healthy` or `unhealthy` with the platform `reason`, and `testedAt`; profiles list unchanged | **pending** |
| O7 | Registry audit shows the rebind old → new | Local Studio `/admin/audit` → `audit-trail-registry`; `registry-audit-row-<id>` shows `binding.rebind`, `order-intake`, `profileName: reasoning → fast` (`registry-audit-change-<rowId>-<index>`), actor, correlation id, timestamp. CLI: `curl -s "$MR_BASE/registryAuditEntry?limit=200" -H "Authorization: Bearer $ADMIN_TOKEN" \| jq -r '.[] \| select(.action == "binding.rebind") \| "\(.actor) \(.action) \(.targetName): \(.changedFields[] \| "\(.field) \(.oldValue) -> \(.newValue)") \(.correlationId)"'` — expect one line with `order-intake` and `profileName reasoning -> fast` | **pending** |
| O8 | Non-admin refused at `/admin/roles`, `/admin/model-registry`, `/admin/audit` with zero admin API requests | Second browser profile: sign in as `galaxy-pm`; navigation shows only Reference data and Users and groups; open each of the three addresses with the network panel open → `AccessRefused` (`access-refused`, `This screen requires one of these roles: admin.`), zero requests to `/role`, `/modelProfile`, `/agentModelBinding`, `/auditEntry`, `/registryAuditEntry`; CLI: `curl -si "$ID_BASE/role?limit=50" -H "Authorization: Bearer $PM_TOKEN"` → 403 TMF Error, `reason` `Forbidden`, echoed `X-Correlation-Id` | **pending** |
| O9 | Delivered screens behave as delivered | Local Studio as `galaxy-admin`: open `/operations/reference-data`, `/operations/orders`, `/operations/dead-letter`, `/admin/users-and-groups` | **pending** |
| O10 | Hosted Studio: sign in as `galaxy-admin` at `https://d3ilccxboutahx.cloudfront.net`, open `/admin/model-registry`, profiles and bindings list **same-origin** (network panel calls `/tmf-api/modelRegistryManagement/v1/*` on the CloudFront host) | Browser at `$STUDIO_URL` → sign in as `galaxy-admin` → `/admin/model-registry`; confirm `model-registry-screen` lists `reasoning`/`fast` and the `order-intake` binding | **pending** |
| O11 | Hosted Studio: Act 5 rebind `order-intake` `reasoning` → `fast` and `/admin/audit` shows `profileName reasoning → fast`, **with no deployment** | Hosted Studio → `/admin/model-registry` → `agent-binding-rebind-<binding-id>` → choose `fast` → `agent-binding-form-save`; then `/admin/audit` → `audit-trail-registry` shows the `binding.rebind` row with `profileName: reasoning → fast`; confirm no release ran between the rebind and the audit read (`$GIT_COMMON/galaxy-dev-release.json` timestamp unchanged). Repeat the non-admin refusal walk (O8) and the delivered-screens walk (O9) on the hosted Studio | **pending** |

No defect and no parity issue was observed in the seed or hosting verification; nothing is routed to a developer.

## 6. Rollback guidance

- **App:** redeploy the previous Studio bundle release (a release from the previous commit). The change is additive routes, navigation entries and screens; no API, contract or data changes.
- **Infrastructure:** the deferred hosting lines are additive distribution rules (one forwarding prefix, one API-pick entry, one runtime-config value) plus the read-only `apiEndpoint` property; the previous infrastructure release removes them. No origin, CSP entry, IAM role, secret or resource was added.
- **Seed:** the `admin` `identity_role` row is a get-or-create/`ensure_system_role` row; re-running the seed is idempotent and inserts nothing twice. Do not delete or rename the row by hand.
- **Data:** no data rollback exists — no table, migration or data is rewritten by this change; role/profile/binding changes are ordinary platform writes undone through the screen/API. Removing the forwarding lines only makes hosted model-registry reads fail closed into the retryable error state; never widen a Cedar permit to make it work.
- The release recorded `62e5c848` as the commit dev runs (`$GIT_COMMON/galaxy-dev-release.json`); releasing an older commit requires it to be contained in the releasing branch per `release.mjs` `checkSource()`.

## 7. Cleanup

The dev environment is deployed and stays until the human decides. Nothing was created that needs targeted removal; the project's dev teardown command is human-only (a person, in a terminal, fresh explicit approval):

```bash
node scripts/release.mjs teardown --target=dev
```

(Stack-level equivalent: `npx cdk destroy --all --force --profile aws-toolkit` from `infra/` with `AWS_REGION=us-east-2`.) Teardown was not requested or run.

## 8. Board thread m-5830 (seed tests `mypy --strict`, advisory)

Previously answered (reply m-5909) and recorded. No new action: `uv run --directory infra/lambda/seed mypy --strict src tests` still reports the two pre-existing `dict-item` errors at `infra/lambda/seed/tests/test_seed.py:92` and `:176` (lines exist on base `9ec87ce1`); `mypy src` is clean and `pytest tests -q` passes 21. Left **advisory** — code and docs are frozen for this deploy and this stage writes only this report; the fix belongs in a later infra seed-test build task.

No secret, token or password value appears in this report (only stack/secret names and variable placeholders).
