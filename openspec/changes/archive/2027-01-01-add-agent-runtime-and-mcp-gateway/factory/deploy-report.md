# Deploy report: `add-agent-runtime-and-mcp-gateway`

- **Stage:** deploy — task 9.1 (operator release gate) and task 9.2 (post-release dev verification)
- **Target:** `dev` — profile `aws-toolkit`, region `us-east-2`, account `203407759531`
- **Checkout:** `change/add-agent-runtime-and-mcp-gateway` at
  `2597de819be3a36c8073c1d4818ed14f782de088` (contains `cbd5cb23`, the DOCKER-CMD fix,
  and the earlier merge of `main`); `origin/main` contained
- **Verdict:** **PASS for 9.1** — `node scripts/release.mjs apply --target=dev`
  exited 0 on the granted retry (attempt 2) after a dropped connection during the
  image push on attempt 1; the new stack `Galaxy-dev-AgentRuntime` was created
  with 13 changes and the shared smoke test passed. **9.2 live smoke legs are
  recorded as operator-pending** (they require an `aws` CLI sign-in / secret
  read), with the offline verification performed below.
- **Recorded at:** 2027-01-02T00:57:34Z
- No secret value was read or recorded; only secret names/paths, client ids and
  resource identifiers appear below.

## 1. Preflight

| Check | Command | Result |
|---|---|---|
| Synth (cdk-nag) | `npm --prefix infra run synth` | **PASS** — `Successfully synthesized to …/infra/cdk.out`, 31 stacks including `Galaxy-dev-AgentRuntime`; no cdk-nag findings. Only the two acknowledged `INFO` annotations (`Annotation::aws-lambda:Function.DurableConfig` on `Galaxy-dev-Orchestration/PlanItemFunction`, `Annotation::aws-cdk-lib.aws-bedrockagentcore:containerUriValidationSkipped` on `Galaxy-dev-AgentRuntime/SampleAgentRuntime`). |
| Tree committed | `git status --short` | **PASS** — only factory records dirty (`.opencode/agents/*.md`, `.opencode/board/messages/*.json`, excluded by `scripts/release.mjs`); no product file uncommitted. |
| Read-only plan | `node scripts/release.mjs preview --target=dev` | **PASS (exit 0)** — `Stacks to release:` 14 existing stacks + `Galaxy-dev-AgentRuntime (new)`; `No safety check would stop this release.` No deletion, replacement or standing-charge resource reported. |

## 2. Release runs

The only deployment command form used: `node scripts/release.mjs apply --target=dev`.

### Attempt 1 — exit 1 (dropped connection during the image push)

- **Command:** `node scripts/release.mjs apply --target=dev`
- **Exit code:** `1` (`FAILED — cdk deploy exited with 1`)
- **Successful before the failure:**
  - `Galaxy-dev-Baseline`: applied 3 changes — `HealthApiGEThealthHealthIntegration68769333`
    (`AWS::ApiGatewayV2::Integration`, Modify), `HealthFunction19D7724A`
    (`AWS::Lambda::Function`, Modify), `HealthApiGEThealthHealthIntegrationPermissionF26EBC67`
    (`AWS::Lambda::Permission`, Modify, Replacement Conditional — not a stateful type).
  - `Galaxy-dev-PortalEvents`: applied 2 changes — `EventsApiKeySecretCAD945E8`
    (`AWS::SecretsManager::Secret`, Modify, Replacement False) and
    `PortalEventsApiPortalBridgePublishKeyApiKey80A4C607` (`AWS::AppSync::ApiKey`, Modify, Replacement False).
  - 12 further stacks re-verified as `nothing to change` (`ComponentIdentities`,
    `IdentityAccess`, `EventHub`, `CpqSimulator`, `InventorySync`, `BillingBridge`,
    `InventorySimulator`, `NrmSimulator`, `EmailCaptureSimulator`, `Notifications`,
    `CosmosSimulator`, `OsoSimulator`).
- **Failed stage:** `Galaxy-dev-AgentRuntime` (new stack), while publishing the
  arm64 runtime image to ECR, **before a change set was created**:
  - `docker push 203407759531.dkr.ecr.us-east-2.amazonaws.com/cdk-hnb659fds-container-assets-203407759531-us-east-2:7ddc0cae64f01010bf2d68b7db3e78633ced0e7d52c855a8709dc7336aa6e1ac exited with error code 1: unexpected EOF`
  - `Failed to publish asset SampleAgentRuntime/AgentRuntimeArtifact (203407759531-us-east-2-1dd79be7)`
  - `cdk deploy exited with 1`
  - The image was built locally and present (`cdkasset-7ddc0cae…` 1.52 GB); some layers
    were already in ECR and the final layer upload dropped with `unexpected EOF`.
    No change set was created for `Galaxy-dev-AgentRuntime`, the stack did not
    exist afterwards (`aws cloudformation describe-stacks --stack-name Galaxy-dev-AgentRuntime`
    → `Stack with id Galaxy-dev-AgentRuntime does not exist`), and no code or
    template change was involved.
- **Resolution:** the supervisor granted exactly one retry after checking ECR
  read-only (repository exists, holds the earlier image only) and dev state
  (no failed or in-progress stack). Attempt 2 was run unchanged.

### Attempt 2 — exit 0 (released and smoke-tested)

- **Command:** `node scripts/release.mjs apply --target=dev` (unchanged, no pipe or redirect)
- **Exit code:** `0`
- **Final line:** `Released 2597de81 to dev. Smoke test passed.`
- **Stacks released (14 in the plan):** `Galaxy-dev-ComponentIdentities`,
  `Galaxy-dev-IdentityAccess`, `Galaxy-dev-EventHub`, `Galaxy-dev-CpqSimulator`,
  `Galaxy-dev-InventorySync`, `Galaxy-dev-PortalEvents`, `Galaxy-dev-BillingBridge`,
  `Galaxy-dev-InventorySimulator`, `Galaxy-dev-NrmSimulator`,
  `Galaxy-dev-EmailCaptureSimulator`, `Galaxy-dev-Notifications`,
  `Galaxy-dev-CosmosSimulator`, `Galaxy-dev-OsoSimulator`,
  `Galaxy-dev-AgentRuntime (new)`. Twelve of the existing stacks reported
  `nothing to change`; `Galaxy-dev-PortalEvents` applied its 2 changes again
  (AppSync API key + API key secret modify, no replacement); `Galaxy-dev-Baseline`
  was not in the plan (its 3 changes were applied in attempt 1).
- **`Galaxy-dev-AgentRuntime`:** image built and published (digest
  `sha256:f7249e9e02155cd479bada16ec749ab9f982a6d1230e59951dc82ffd9d0fabe2`),
  change set `galaxy-release-Galaxy-dev-AgentRuntime-1798851013484/aec8ecf7-99c9-41b1-89fb-a9079fed6e44`
  created, **13 changes applied**, stack `CREATE_COMPLETE`.
- **Outputs refreshed:** `infra/cdk-outputs.dev.json` written (31 stacks).

### Release order and what the change adds (all verified present)

1. `Galaxy-dev-ComponentIdentities` — `RUNTIME_REGISTRY` entry
   `galaxy-dev-agent-runtime-m2m`; provisioner created the client and wrote its
   secret directly to Secrets Manager at
   `galaxy/dev/agent-runtime/m2m-client-secret` (client id `2v431ht2a2dqmfib4gkvm48p4`,
   `AgentRuntimeClientId` output present; **absent** from `ComponentM2mClientIdList`,
   which lists the 12 publisher ids only). Verified as already deployed at
   `bc5bf8bd`; `nothing to change` in this release.
2. `Galaxy-dev-ModelRegistry` — additive `GALAXY_AUTH_AUDIENCE`
   `${webClientClientId},${agentRuntimeClientId}` in the template (imports
   `WebClient` + `M2MClientagentruntimeClientId`); already deployed;
   `nothing to change` in this release.
3. `Galaxy-dev-ProductCatalog` / `Galaxy-dev-Notifications` — unchanged; supply
   the target endpoints (`ApiEndpoint` `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com`
   and `https://8a3y5wt3r4.execute-api.us-east-2.amazonaws.com`).
4. `Galaxy-dev-AgentRuntime` — new stack, 13 changes: `AWS::BedrockAgentCore::Gateway` 1
   (`galaxy-dev-agent-runtime-gateway`), `AWS::BedrockAgentCore::GatewayTarget` 2
   (`product-catalog`, `notifications`), `AWS::BedrockAgentCore::Runtime` 1
   (`SampleAgentRuntime39B9AD7B`), `AWS::Lambda::Function` 1 (gateway-guard),
   `AWS::DynamoDB::Table` 1 (`AgentToolAuditTable4AB796F0`),
   `AWS::Logs::LogGroup` 1, `AWS::IAM::Role` 3, `AWS::IAM::Policy` 2,
   `AWS::CDK::Metadata` 1.

**History (from the earlier deploy round):** the previous attempt at `bc5bf8bd`
failed with `Galaxy-dev-AgentRuntime` `CREATE_FAILED` (runtime process exited
unexpectedly; Dockerfile `CMD` used `uv run`), was fixed by `cbd5cb23`, re-tested
and re-reviewed (code and security PASS). The empty `ROLLBACK_COMPLETE` stack
was deleted by the supervising session, with the user's approval (`DELETE_COMPLETE` confirmed);
this release created the stack cleanly. Board red flag **m-6177** raised by
`devops-engineer` is answered and verified.

## 3. Deploy safety, cost and rollback

- **Safety checks:** `scripts/release.mjs` compared every live template and
  passed its `unsafeChanges` guard for every executed change set (Baseline,
  PortalEvents, AgentRuntime). **No resource was deleted or replaced**; the only
  `Replacement: Conditional` change was `AWS::Lambda::Permission` in Baseline
  (not a stateful type, Modify-only, applied). No whole stack was deleted; no
  stack was missing from the checkout.
- **Standing charge:** none. The released `Galaxy-dev-AgentRuntime` template
  contains no resource matching the standing-charge list (no EC2/NAT/EIP,
  RDS/ElastiCache/MemoryDB/Neptune/MSK/Kinesis/OpenSearch, ECS/ASG, KMS key,
  Route 53 hosted zone, WAFv2). No VPC, NAT or ElastiCache.
- **Cost / idle note:** AgentCore Runtime and Gateway are consumption-billed with
  no minimum (an active agent session consumes billed resources; no session is
  running now); `galaxy-agent-tool-audit` is DynamoDB `PAY_PER_REQUEST` with TTL
  `expiresAt` (90 days) and PITR off in dev; the gateway-guard Lambda has no
  provisioned concurrency. The one new Secrets Manager secret
  `galaxy/dev/agent-runtime/m2m-client-secret` costs ≈ $0.40/month. No
  hourly-charged or always-on resource was added. (`AwsSolutions-DDB3` PITR off
  is acknowledged in dev with a written reason.)
- **Rollback guidance:** remove the `Galaxy-dev-AgentRuntime` stack, the
  `RUNTIME_REGISTRY` entry in `ComponentIdentities` and the
  `agentRuntimeClientId` audience prop in `ModelRegistry`; no DSQL migration
  and no data migration; the audit table is `RemovalPolicy.DESTROY` in dev; the
  runtime M2M client and its secret are removed by the human teardown because
  the provisioner Delete is a no-op.
- **Cleanup / teardown command (human-only, terminal — not run by an agent):**
  `node scripts/release.mjs teardown --target=dev`
  plus explicit removal of the runtime M2M client (`galaxy-dev-agent-runtime-m2m`)
  and the secret `galaxy/dev/agent-runtime/m2m-client-secret`.

## 4. Smoke tests (shared, run by the release)

`scripts/smoke-test.mjs` ran after the outputs refresh and **passed**:

- health: `https://8f2fqw6wx6.execute-api.us-east-2.amazonaws.com/health` → HTTP 200,
  `status: "ok"`, opaque version `71c779f78265b145`;
- unauthenticated probes → TMF 401 `MissingToken` on event-hub, product-catalog
  and service-catalog (`✓`);
- add-intake-routing-and-agreement checks (Studio/Portal deep links, security
  headers, scripts, sign-in settings, API pass-through 401, origin match,
  agreement filter, mis-routed 12-site submission rejected, agreement-path
  submission completed with agreement `agr-1`, hub `getAgreement` TMF651, simulator
  targetUrl restored) — all `✓`; `all add-intake-routing-and-agreement checks passed`;
- release line: `Released 2597de81 to dev. Smoke test passed.`

The shared smoke test has **no agent-runtime leg**; the agent-runtime checks are
task 9.2 below.

## 5. Task 9.2 post-release dev verification (performed offline)

Verified from the release output, `infra/cdk-outputs.dev.json` and the release
synth assembly (`infra/cdk.out/release-apply/Galaxy-dev-AgentRuntime.template.json`),
plus two unauthenticated HTTP probes. No `aws` CLI command and no admin sign-in
was used for these checks.

### 5.1 Outputs present in `infra/cdk-outputs.dev.json` (31 stacks)

| Stack | Output | Value |
|---|---|---|
| `Galaxy-dev-AgentRuntime` | `GatewayUrl` | `https://galaxy-dev-agent-runtime-gateway-hamwf90z1k.gateway.bedrockagentcore.us-east-2.amazonaws.com/mcp` |
| | `GatewayId` | `galaxy-dev-agent-runtime-gateway-hamwf90z1k` |
| | `AgentRuntimeArn` | `arn:aws:bedrock-agentcore:us-east-2:203407759531:runtime/sample_agent-BkisT1EzvG` |
| | `AgentRuntimeId` | `sample_agent-BkisT1EzvG` |
| | `AuditTableName` | `galaxy-agent-tool-audit` |
| `Galaxy-dev-ComponentIdentities` | `AgentRuntimeClientId` | `2v431ht2a2dqmfib4gkvm48p4` (not in `ComponentM2mClientIdList`) |
| `Galaxy-dev-ModelRegistry` | `ApiEndpoint` | `https://2wo0c3uxif.execute-api.us-east-2.amazonaws.com` |
| `Galaxy-dev-ProductCatalog` | `ApiEndpoint` | `https://k7ya8kysg5.execute-api.us-east-2.amazonaws.com` |
| `Galaxy-dev-Notifications` | `ApiEndpoint` | `https://8a3y5wt3r4.execute-api.us-east-2.amazonaws.com` |

### 5.2 Template / configuration checks (all PASS)

| Check | Result |
|---|---|
| Gestalt of `Galaxy-dev-AgentRuntime` | 13 resources as listed in §2; only the 5 documented outputs; no standing-charge resource. |
| Runtime environment | `GALAXY_M2M_SECRET_NAME` holds the **name** `galaxy/dev/agent-runtime/m2m-client-secret`; `GALAXY_TRACING_SECRET_ID=galaxy/langfuse`; no secret value, provider, base URL or model id anywhere; `GALAXY_AGENT_TOOL_ALLOWLIST=listProductSpecification,getProductSpecification,updateProductSpecification`; `GALAXY_ENVIRONMENT=dev`; `POWERTOOLS_SERVICE_NAME=sample-agent`. |
| Runtime lifecycle/network | `NetworkMode: PUBLIC` (no VPC), `IdleRuntimeSessionTimeout: 900`, `MaxLifetime: 3600`, `LifecycleConfiguration` present. |
| Gateway authorizer | `AuthorizerType: CUSTOM_JWT`, `AllowedClients` = the runtime client id import only (no `AllowedAudience`), `DiscoveryUrl` = Cognito issuer. |
| Interceptor | `PassRequestHeaders: true` for `REQUEST` and `RESPONSE`, `Lambda: GatewayGuardFunction` ARN. |
| Targets | `ProductCatalogTarget` and `NotificationsTarget`: `MetadataConfiguration.AllowedRequestHeaders: ["X-Correlation-Id","Idempotency-Key"]`; no `CredentialProviderConfigurations` on either target. |
| Guard Lambda | `python3.13`, `arm64`, handler `galaxy_sample_agent.gateway_guard.handler.lambda_handler`, `POWERTOOLS_TRACE_DISABLED=true`, log group retention **14 days**; `GALAXY_GUARD_TOOL_COMPONENT_MAP` maps the four tools to their components (no caller-token logging configured). |
| Audit table | `BillingMode: PAY_PER_REQUEST`, PK `correlationId` (S), SK `recordedAtToolId` (S), TTL `expiresAt` enabled, PITR disabled (dev), SSE enabled; tags `project=galaxy, env=dev, component=agent-runtime`. |
| Tags | Stack-level CDK tags `project=galaxy, env=dev, component=agent-runtime` applied at deploy; IAM roles, guard function, log group and audit table also declare the three tags in the template. |
| Model-registry audience | `GALAXY_AUTH_AUDIENCE` join = `WebClient` + `…agentruntimeClientId` (additive). |
| Secret in outputs | `infra/cdk-outputs.dev.json` and the five outputs contain names, ids, ARNs and URLs only — no secret value; the M2M secret value was never read. |
| No new hourly resource | Verified against the standing-charge list on the released `Galaxy-dev-AgentRuntime` template — zero matches. |

### 5.3 Live unauthenticated HTTP probes (no token, no AWS CLI)

| Probe | Observable |
|---|---|
| `POST <GatewayUrl>` `/mcp`, no Authorization | **HTTP 401** `{"jsonrpc":"2.0","id":0,"error":{"code":-32001,"message":"Missing Bearer token"}}` — the gateway exists and enforces its CUSTOM_JWT authorizer. |
| `GET <GatewayUrl>` | **HTTP 405** `Method Not Allowed` (MCP endpoint). |
| `POST https://bedrock-agentcore.us-east-2.amazonaws.com/runtimes/<escaped AgentRuntimeArn>/invocations?qualifier=DEFAULT`, no bearer | **HTTP 401** `{"jsonrpc":"2.0","error":{"code":-32001,"message":"Missing Authentication Token"}}` — the runtime data plane exists and requires auth. |

### 5.4 CI eval workflow (H-10)

- `.github/workflows/agent-evals.yml` is present in the tree.
- `gh run list --repo sudhamanc/G2 --branch change/add-agent-runtime-and-mcp-gateway`
  returned `[]`; `gh api repos/sudhamanc/G2/actions/workflows` lists only the
  Copilot workflow (the workflow file is not on the default branch). **No
  `agent-evals` run exists yet**, so there is no green run to archive and no
  verified required-check setting. Recorded as operator-pending (§6, item 10).

## 6. Operator-pending steps (task 9.2 live legs)

Each item below needs a person at a terminal with an `aws-toolkit` session
(`aws login --profile aws-toolkit` when expired), Cognito sign-in and Secrets
Manager reads; exact commands are in
`docs/runbooks/agent-runtime-and-mcp-gateway.md` (§2 binding, §3 shell setup and
legs 1–7). Run one live check at a time (dev Lambda concurrency 10). Secrets are
read into shell variables at run time and never echoed; no secret value is
recorded in this report.

1. **Bind `sample-agent` → profile `fast`** if the seed has not (runbook §2,
   admin token via `sign_in galaxy-admin galaxy/dev/identity/admin-user-password`):
   `POST $MR_BASE/agentModelBinding` with
   `{"agent":"sample-agent","profileName":"fast"}` (expect 201, or 409 if bound;
   rebind with PATCH `/agentModelBinding/$BINDING_ID`). Profile `fast` must have
   an active provider secret (`galaxy-model-*`).
2. **VI-4 / VI-6 — gateway `tools/list` returns exactly four tools:** shell setup
   from runbook §3 (`GATEWAY_URL`, `RUNTIME_TOKEN` via the runtime M2M client
   secret `galaxy/dev/agent-runtime/m2m-client-secret` and the Cognito token
   endpoint), then the `GatewayMcpClient.list_tools(correlation_id="smoke-tools-list")`
   snippet; expect `['getProductSpecification','listProductSpecification','list_my_notifications','updateProductSpecification']`
   with the notifications input schema closed on the five properties.
   *(VI-6 fallback: if a tool is missing, re-run `npm --prefix infra run synth`
   and check inline payload sizes; add the narrowly scoped action only with a
   written reason.)*
3. **VI-1 / H-3 — catalog read through the gateway with a user token and
   correlation id:** `call_tool("listProductSpecification", {"lifecycleStatus":"active","limit":10}, caller_token=PM_TOKEN, correlation_id="smoke-read-1", component="product-catalog")`;
   expect a non-error result with active specifications, then
   `aws logs filter-log-events --filter-pattern '"smoke-read-1"'` on the
   product-catalog Lambda log group echoing `smoke-read-1`.
   *(VI-1 fallback recorded in the runbook: if the gateway does not forward the
   interceptor `Authorization` header to an OpenAPI target, register each
   component as an MCP Lambda target through `galaxy_sample_agent.gateway_egress`
   in the same stack shape — allowlists, runtime, specs and identity unchanged.
   Outcome to be recorded here once observed.)*
4. **Interception without an acting user (`no_acting_user`, zero component
   requests):** `call_tool("listProductSpecification", {}, caller_token=<runtime
   M2M token>, correlation_id="smoke-no-user", component="product-catalog")`;
   expect a `ToolError` with `category == "no_acting_user"` (guard 401, JSON-RPC
   `-32001`), and zero product-catalog requests.
5. **VI-2 — runtime container contract and one chat turn:**
   `aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id sample_agent-BkisT1EzvG --query status`
   expects `READY`; `uv run --directory agents/sample-agent pytest tests/test_app_wrapper.py -q`
   asserts HTTP 200 `{"status":"Healthy"}`; then one `POST /invocations` turn
   with the PM token and `X-Correlation-Id: smoke-chat-1` expects HTTP 200 with
   `status: ok`, `profile: fast`, `correlationId: smoke-chat-1`, `confirmation: null`,
   `refusal: null`. Record `cache-ratio-live` as **PENDING** without a provider
   credential (VI-3).
6. **VI-5 — permitted vs unpermitted update against the real Verified
   Permissions store:** create a throwaway specification (`pure-service`
   archetype + the three modifiers) and PATCH it `lifecycleStatus: test`; then
   the two-turn confirmation sequence for the unpermitted leg with `PM_TOKEN`
   (`galaxy-pm`, no `catalogManager`) expecting `confirmation_required` then
   `status: refused`, `refusal.reason: permission_denied` with zero product-catalog
   writes and the spec still `test`; then the permitted leg with `ADMIN_TOKEN`
   expecting `status: ok` and `lifecycleStatus: active`, then retire the throwaway
   spec. Record result; a mismatch is a runtime request-construction defect routed
   to `agent-developer` (never a design change).
7. **Advisory A-6 / H-9 — gateway logging configuration and header persistence:**
   `aws bedrock-agentcore-control get-gateway --gateway-identifier galaxy-dev-agent-runtime-gateway-hamwf90z1k`
   → record `protocolType`, `authorizerType`, `interceptorConfigurations`,
   `customTransformConfiguration`; list gateway log groups under
   `/aws/vendedlogs/bedrock-agentcore/gateway` and filter each for
   `X-Galaxy-Caller-Token` — expect **no** matching events.
8. **Secret placement (live confirmation):**
   `aws cloudformation describe-stacks --stack-name Galaxy-dev-AgentRuntime`
   outputs (expect the five documented outputs) and `get-agent-runtime --query environmentVariables`
   (expect `GALAXY_M2M_SECRET_NAME` = the secret name only). The offline half of
   this check (§5.2) is already PASS.
9. **Runtime M2M client and secret sanity:** confirm the client
   `galaxy-dev-agent-runtime-m2m` has its secret at
   `galaxy/dev/agent-runtime/m2m-client-secret` (name only) and the client id is
   absent from the hub's `ComponentM2mClientIdList` (offline check PASS, §2).
10. **CI H-10:** push/PR the branch so the `agent-evals` workflow starts; archive
    the URL of its first green run (single `agent-evals` job, `cache-ratio-live`
    reported PENDING) and set `agent-evals` as a required check for the workflow's
    path filters in branch protection.
11. **Cleanup decision:** the released dev state is kept by decision of the human
    (cost note §3). Dev teardown is human-only (§3) plus the runtime M2M client
    and secret removal.

No smoke leg leaves the registry or catalog in an unexpected state: the
unpermitted leg leaves the throwaway specification at `test`; the permitted leg
retires it.

## 7. Release / verification evidence summary

| Evidence | Value |
|---|---|
| Preflight synth | exit 0, 31 stacks, cdk-nag clean (two acknowledged INFO annotations) |
| Preview | exit 0, 15 stacks (14 existing + `Galaxy-dev-AgentRuntime` new), "No safety check would stop this release" |
| `node scripts/release.mjs apply --target=dev` attempt 1 | **exit 1** — `docker push … unexpected EOF` publishing `SampleAgentRuntime/AgentRuntimeArtifact`; no change set for `Galaxy-dev-AgentRuntime`; Baseline (3 changes) and PortalEvents (2 changes) applied; no deletion/replacement |
| `node scripts/release.mjs apply --target=dev` attempt 2 (supervisor-granted retry) | **exit 0** — `Released 2597de81 to dev. Smoke test passed.`; `Galaxy-dev-AgentRuntime` `CREATE_COMPLETE`, 13 changes; outputs refreshed |
| Released commit | `2597de819be3a36c8073c1d4818ed14f782de088` (`change/add-agent-runtime-and-mcp-gateway`) |
| Shared smoke test | **PASS** (health 200 `ok` version `71c779f78265b145`, three TMF 401 probes, Studio/Portal and intake-routing/agreement checks) |
| `infra/cdk-outputs.dev.json` | written, 31 stacks, 5 `Galaxy-dev-AgentRuntime` outputs (§5.1) |
| 9.2 offline verification | PASS (§5.2, §5.3); 10 live/CI items operator-pending (§6) |
| Shared release state | `…/Galaxy2.0/.git/galaxy-dev-release.json` — commit `2597de81`, 14 stacks of attempt 2 |
| Secret values | none read, none recorded; names/paths/client ids only |
