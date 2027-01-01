# Deploy report: `add-agent-runtime-and-mcp-gateway`

- **Stage:** deploy (task 9.1 operator gate; task 9.2 checks pending)
- **Target:** `dev` — profile `aws-toolkit`, region `us-east-2`, account `203407759531`
- **Checkout:** `change/add-agent-runtime-and-mcp-gateway` at `bc5bf8bdd2ffb2e93ca099c96888b00625b1c4b2`
  (main `805d9582908f4fe7f05a53f0f6d53ad42236d9ab` contained; merge of main `547e0c58` at `8028f67c`)
- **Verdict:** **FAIL — release command exit 1.** `Galaxy-dev-AgentRuntime` failed
  to create and rolled back to an empty `ROLLBACK_COMPLETE` stack. Smoke tests
  did not run. Root cause is in the runtime image's container command
  (`agents/sample-agent/Dockerfile`), owned by `agent-developer`; the empty
  failed stack's removal needs a person.
- **Recorded at:** 2027-01-01T22:07:05Z
- No secret value was read or recorded; only secret names/paths, client ids and
  resource identifiers appear below.

## 1. Preflight

| Check | Command | Result |
|---|---|---|
| Synth (cdk-nag) | `npm --prefix infra run synth` | **PASS** — `Successfully synthesized to …/infra/cdk.out`, 31 stacks including `Galaxy-dev-AgentRuntime`; no cdk-nag findings. Only two acknowledged `INFO` annotations: `Annotation::aws-lambda:Function.DurableConfig` on `Galaxy-dev-Orchestration/PlanItemFunction` and `Annotation::aws-cdk-lib.aws-bedrockagentcore:containerUriValidationSkipped` on `Galaxy-dev-AgentRuntime/SampleAgentRuntime`. |
| Tree committed | `git status --short` | **PASS** — only factory records dirty (`.opencode/agents/*.md`, `.opencode/board/messages/*.json`, which `scripts/release.mjs` excludes); no product file uncommitted. |
| Branch contains `origin/main` | `git merge-base --is-ancestor origin/main HEAD` | **PASS** (`origin/main` `805d9582`; HEAD `bc5bf8bd`). |
| Installed packages vs lock | `package-lock.json` vs `node_modules/.package-lock.json` | **PASS** — no drift. |
| Read-only plan | `node scripts/release.mjs preview --target=dev` | **PASS (exit 0)** — `Stacks to release: 30 existing stacks + Galaxy-dev-AgentRuntime (new)`; `No safety check would stop this release.` No deletion, replacement or standing-charge resource reported. |

**Why all 30 existing stacks appeared changed (informational).** This change's
`uv.lock` regeneration downgraded shared `opentelemetry-*` packages
(`opentelemetry-api`/`sdk`/`proto`/`exporter-*` 1.46.1 → 1.45.2,
`opentelemetry-instrumentation`/exporters 0.67b1 → 0.66b2). The Python Lambda
asset hash covers the exported locked requirements, so every Python function
bundle changed and all stacks that contain one showed as changed. This is a
code/asset update only — no resource removal, replacement or standing charge
was reported by the plan or seen in the executed change sets.

## 2. Release runs

The only deployment command form used: `node scripts/release.mjs apply --target=dev`.

### Attempt 1 — exit 1 (Docker daemon unavailable)

- **Command:** `node scripts/release.mjs apply --target=dev`
- **Exit code:** `1` (`FAILED — cdk deploy exited with 1`)
- **Failed stage:** `Galaxy-dev-AgentRuntime` (new stack), while building its
  container asset:
  `docker build --tag cdkasset-b9f4673de6345f6b4d1c8148b057201e502b6da2acc23b44aacb904c6b14bc9d --file agents/sample-agent/Dockerfile --platform linux/arm64 .`
  failed with `ERROR: failed to connect to the docker API at unix:///Users/sudhamanc/.docker/run/docker.sock; check if the path is correct and if the daemon is running … no such file or directory`.
  The accompanying `Failed to publish asset GatewayGuardFunction/Code (… AggregateError)` line was a cascade of the same asset-build failure; the guard code and template published cleanly on attempt 2.
- **Stacks updated before the failure (29, all succeeded):** `Galaxy-dev-Baseline`, `Galaxy-dev-Identity`, `Galaxy-dev-ComponentIdentities`, `Galaxy-dev-InventorySimulator`, `Galaxy-dev-NrmSimulator`, `Galaxy-dev-PartySimulator`, `Galaxy-dev-EmailCaptureSimulator`, `Galaxy-dev-CosmosSimulator`, `Galaxy-dev-OsoSimulator`, `Galaxy-dev-CpqSimulator`, `Galaxy-dev-IdentityAccess`, `Galaxy-dev-EventHub`, `Galaxy-dev-OrderIntakeStub`, `Galaxy-dev-IntegrationHub`, `Galaxy-dev-ProductCatalog`, `Galaxy-dev-PartyAccount`, `Galaxy-dev-ModelRegistry`, `Galaxy-dev-IntegrationHubStub`, `Galaxy-dev-InventorySync`, `Galaxy-dev-ServiceCatalog`, `Galaxy-dev-BillingBridge`, `Galaxy-dev-HubSeed`, `Galaxy-dev-ProductOrdering`, `Galaxy-dev-ServiceOrdering`, `Galaxy-dev-ProjectManagement`, `Galaxy-dev-PortalEvents`, `Galaxy-dev-Orchestration`, `Galaxy-dev-Notifications`, `Galaxy-dev-WebHosting`.
- **Environment action between attempts:** Docker Desktop was installed but not
  running. `open -a Docker` started it; the daemon became reachable (Docker
  server `29.7.2`).
- The release wrote the shared state file
  `…/Galaxy2.0/.git/galaxy-dev-release.json` with commit `bc5bf8bd`, branch
  `change/add-agent-runtime-and-mcp-gateway`, and the 30 stack names.

### Attempt 2 — exit 1 (`Galaxy-dev-AgentRuntime` create failed, rolled back)

- **Command:** `node scripts/release.mjs apply --target=dev`
- **Exit code:** `1` (`FAILED — cdk deploy exited with 1`)
- **Plan re-evaluated:** 14 stacks listed; 12 had nothing to change
  (`ComponentIdentities`, `IdentityAccess`, `EventHub`, `InventorySimulator`,
  `NrmSimulator`, `EmailCaptureSimulator`, `CosmosSimulator`, `OsoSimulator`,
  `CpqSimulator`, `InventorySync`, `BillingBridge`, `Notifications`).
  `Galaxy-dev-PortalEvents` applied 2 changes. `Galaxy-dev-AgentRuntime` was new.
- **AgentRuntime deployment progress:** the arm64 image built (Docker
  `desktop-linux`, 106 packages installed, `SampleAgentRuntime/AgentRuntimeArtifact`)
  and was published to ECR; CloudFormation change set
  `galaxy-release-Galaxy-dev-AgentRuntime-1798840350203` was created and
  executed (`applying 13 changes`).
- **Failure:** stack ended `ROLLBACK_COMPLETE`.
  - CloudFormation stack event (read-only describe-stack-events):
    `SampleAgentRuntime39B9AD7B` · `AWS::BedrockAgentCore::Runtime` · `CREATE_FAILED` ·
    `Resource handler returned message: "Agent runtime creation failed with status: CREATE_FAILED for runtime: sample_agent-f5oniR654I. Reason: The runtime process exited unexpectedly." (HandlerErrorCode: NotStabilized)`.
  - The new `Galaxy-dev-AgentRuntime` stack is therefore an **empty
    `ROLLBACK_COMPLETE` stack**: gateway, targets, guard Lambda, runtime and
    `galaxy-agent-tool-audit` table were rolled back and do not exist in dev.

## 3. Root cause (routed to `agent-developer`)

- **File:** `agents/sample-agent/Dockerfile` line 37 (outside `devops-engineer` write scope).
- **Mechanism:** the container command is
  `CMD ["uv","run","--no-dev","--extra","agent_runtime","--package","galaxy-sample-agent","python","-m","galaxy_sample_agent.runtime.app"]`.
  `uv run` without `--frozen`/`--no-sync` re-resolves and syncs the workspace at
  container start. The image copies only the root `pyproject.toml` and
  `uv.lock`, `packages/agent-tracing` and `agents/sample-agent`; the root
  `pyproject.toml` declares workspace members across `services/*`,
  `packages/*`, `simulators/*`, etc. and a `dev` group whose entries (for
  example `galaxy-common`) have `tool.uv.sources` workspace references. `uv run`
  fails to parse the `dev` group (`galaxy-common references a workspace in
  tool.uv.sources, but is not a workspace member`), the process exits
  immediately, and AgentCore marks the runtime `CREATE_FAILED` ("The runtime
  process exited unexpectedly"). The build-time
  `uv sync --frozen --no-dev --extra agent_runtime --package galaxy-sample-agent`
  succeeded because `--frozen` skips re-resolution.
- **Fix direction for the owner:** start the app without re-syncing the
  workspace, for example `/app/.venv/bin/python -m galaxy_sample_agent.runtime.app`
  as the container command (or `uv run --frozen --no-sync …`); verify the image
  answers `GET /ping` with HTTP 200 `{"status":"Healthy"}` on port 8080,
  rebuild, and pass tests/reviews before a further release.

## 4. Current dev state after the failed release

- 30 existing stacks are at commit `bc5bf8bd` (29 applied in attempt 1;
  `Galaxy-dev-PortalEvents` applied its remaining 2 changes in attempt 2, the
  rest re-verified as no-op). No safety stop occurred; no live resource was
  deleted or replaced.
- New resources already in dev from this change:
  - `Galaxy-dev-ComponentIdentities`: the non-publishing runtime M2M client
    `galaxy-dev-agent-runtime-m2m` (client id `2v431ht2a2dqmfib4gkvm48p4`,
    `AgentRuntimeClientId` output present; absent from `ComponentM2mClientIdList`);
    the provisioner wrote its secret to `galaxy/dev/agent-runtime/m2m-client-secret`
    (name only — value never read or printed here).
  - `Galaxy-dev-ModelRegistry`: additive `GALAXY_AUTH_AUDIENCE` includes the
    runtime client id.
- **Not in dev:** `Galaxy-dev-AgentRuntime` resources (gateway
  `galaxy-dev-agent-runtime-gateway`, the two OpenAPI targets, the gateway-guard
  interceptor, the `SampleAgentRuntime` runtime and its execution role, the
  `galaxy-agent-tool-audit` table) — rolled back.
- `Galaxy-dev-AgentRuntime` is live in state `ROLLBACK_COMPLETE`, which
  `scripts/release.mjs` treats as a busy stack, so **every future release is
  stopped until the stack is removed by a person**.
- `infra/cdk-outputs.dev.json` was not refreshed (the release stopped before
  `scripts/merge-cdk-outputs.mjs`); the file does not exist in this checkout.

## 5. Smoke tests

- **Not run.** The release exits at the deploy failure before
  `Refreshing outputs and running the smoke test`; `scripts/smoke-test.mjs` did
  not execute.
- The shared smoke test (`scripts/smoke-test.mjs`) covers health, unauthenticated
  401 probes (event-hub, product-catalog, service-catalog), intake routing and
  web hosting; it contains no agent-runtime leg.
- Every task 9.2 live check is therefore **pending** (see §7).

## 6. Cost / standing-charge assessment and rollback

- **Change set cost assessment:** no standing-charge resource was reported by
  the plan; the AgentCore Runtime continuation is the sample-agent container
  only. AgentCore Runtime and Gateway are consumption-billed with no minimum;
  the `galaxy-agent-tool-audit` table is DynamoDB on-demand with TTL and was not
  created (rolled back in this attempt); no VPC/NAT/ElastiCache/provisioned
  concurrency/hourly-charged resource. The one new Secrets Manager secret
  `galaxy/dev/agent-runtime/m2m-client-secret` exists and costs ≈ $0.40/month.
  An active agent session consumes billed resources; no session ran.
- **Rollback guidance:** remove the `Galaxy-dev-AgentRuntime` stack (already
  rolled back and empty), the `RUNTIME_REGISTRY` entry in
  `ComponentIdentities` and the `agentRuntimeClientId` audience prop in
  `ModelRegistry`; no DSQL migration and no data migration; the audit table is
  `DESTROY` in dev; the runtime M2M client and secret are removed by the human
  teardown because the provisioner Delete is a no-op.
- **Cleanup / teardown command (human-only, terminal):**
  `node scripts/release.mjs teardown --target=dev`
  plus explicit removal of the runtime M2M client (`galaxy-dev-agent-runtime-m2m`)
  and the secret `galaxy/dev/agent-runtime/m2m-client-secret`.

## 7. Operator-pending steps (all pending)

1. **Fix the runtime image command** — owner `agent-developer`, file
   `agents/sample-agent/Dockerfile` (see §3), then rebuild and re-run tests and
   reviews.
2. **Remove the empty failed stack** (needs a person; it blocks every release):
   `aws cloudformation delete-stack --stack-name Galaxy-dev-AgentRuntime --profile aws-toolkit --region us-east-2`,
   then confirm the stack is gone before any release re-attempt. Do not run this
   from an agent.
3. **Re-run the release once** after the fix is merged and the human approves a
   new deploy turn: `node scripts/release.mjs apply --target=dev`.
4. **Bind `sample-agent` to profile `fast`** with an active provider secret
   (runbook §2, admin action, no secret in any report) if the seed has not.
5. **Task 9.2 live smoke legs (runbook §3)** — pending; require a signed-in
   operator (`aws login --profile aws-toolkit`, Secrets Manager/Cognito/AgentCore
   access), one check at a time:
   - gateway `tools/list` returns exactly `getProductSpecification`,
     `listProductSpecification`, `list_my_notifications`, `updateProductSpecification`
     (four tools, closed notifications input schema) — VI-4/VI-6;
   - `tools/call listProductSpecification` with a user token and `X-Correlation-Id`
     returns catalog data and the component logs echo the correlation id — VI-1/H-3;
   - a call with the runtime M2M token as caller is refused `no_acting_user` with
     zero component requests;
   - runtime container `GET /ping` → HTTP 200 `{"status":"Healthy"}` and one chat
     turn returns an envelope with `profile: "fast"` — VI-2; record
     `cache-ratio-live` as PENDING without a provider credential;
   - confirmed permitted update succeeds and confirmed unpermitted update is
     refused `permission_denied` before any component call against the real
     Verified Permissions store — VI-5 (use a throwaway `test` specification and
     retire it afterwards);
   - gateway logging configuration checked and `X-Galaxy-Caller-Token` not
     persisted (A-6/H-9); runtime M2M secret value appears in no stack output,
     template or environment (name only);
   - archive the first green CI `agent-evals` run URL and that `agent-evals` is
     a required check.
6. **Cleanup note:** the released state is kept by decision of the human; dev
   teardown is human-only (§6) plus the runtime M2M client and secret removal.

## 8. Release / verification evidence summary

| Evidence | Value |
|---|---|
| Preflight synth | exit 0, 31 stacks, cdk-nag clean |
| Preview | exit 0, "No safety check would stop this release" |
| `node scripts/release.mjs apply --target=dev` attempt 1 | **exit 1** — Docker daemon unavailable at `Galaxy-dev-AgentRuntime` container build; 29 stacks applied before the failure |
| `node scripts/release.mjs apply --target=dev` attempt 2 | **exit 1** — `Galaxy-dev-AgentRuntime` `SampleAgentRuntime39B9AD7B` (`AWS::BedrockAgentCore::Runtime`) `CREATE_FAILED`, "The runtime process exited unexpectedly"; stack `ROLLBACK_COMPLETE` |
| Release commit attempted | `bc5bf8bdd2ffb2e93ca099c96888b00625b1c4b2` (`change/add-agent-runtime-and-mcp-gateway`) |
| Smoke test | not run (release failed before smoke) |
| `infra/cdk-outputs.dev.json` | not written (file absent) |
| Shared release state | `…/Galaxy2.0/.git/galaxy-dev-release.json` (commit `bc5bf8bd`, 30 stacks) |
