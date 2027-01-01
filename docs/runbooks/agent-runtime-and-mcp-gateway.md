# Runbook: the agent runtime and MCP gateway

Operates the agent runtime baseline delivered by
`add-agent-runtime-and-mcp-gateway` (roadmap row 8): the `agents/sample-agent`
ADK runtime on Amazon Bedrock AgentCore Runtime, the AgentCore Gateway with its
two allowlist-pruned OpenAPI targets, the gateway-guard interceptor, the
runtime-side permission/confirmation gate and the append-only
`galaxy-agent-tool-audit` table, the read-only runtime M2M identity and the
additive model-registry audience, the evaluation harness and its CI workflow.

Written for `add-agent-runtime-and-mcp-gateway` (tasks 8.2 and 9.1/9.2) and
matches [ADR-0054](../adr/0054-agent-runtime-and-mcp-gateway.md), the
[design](../../openspec/changes/add-agent-runtime-and-mcp-gateway/design.md)
(§ Migration Plan, § Security and IAM, § Failure recovery), the
[threat model](../../openspec/changes/add-agent-runtime-and-mcp-gateway/factory/threat-model.md)
(§ 7–§ 9) and the [proposal](../../openspec/changes/add-agent-runtime-and-mcp-gateway/proposal.md).

Related operator documents: [`deploy-dev.md`](deploy-dev.md) (environment
deploy order, model-registry §3n, notifications §3q, teardown §5),
[`langfuse-secret-rotation.md`](langfuse-secret-rotation.md), the
[demo](../demo/add-agent-runtime-and-mcp-gateway.md) and
[`../../agents/sample-agent/README.md`](../../agents/sample-agent/README.md).

**Hard rules:** region `us-east-2`, profile `aws-toolkit`. The only deployment
operation is the one pre-approved dev release `node scripts/release.mjs apply
--target=dev`, run by `devops-engineer` in the deploy stage (AGENTS.md §4.4).
Never route around it with `cdk deploy`, `cdk destroy` or a teardown. No secret
value appears in any command output, stack output, environment variable,
template, log, trace, tool payload, answer or this document — only the secret
name/path or ARN.

## 1. What changed

| Scope | Change |
|---|---|
| New stack `Galaxy-dev-AgentRuntime` (`infra/lib/agent-runtime-stack.ts`) | One AgentCore Gateway (`galaxy-dev-agent-runtime-gateway`, MCP, inbound `CUSTOM_JWT`), two OpenAPI targets (`product-catalog`, `notifications`), the gateway-guard interceptor Lambda, the `SampleAgentRuntime` AgentCore Runtime (`sample_agent`, PUBLIC network, arm64 container), its execution role, and the `galaxy-agent-tool-audit` DynamoDB table. Outputs: `GatewayUrl`, `GatewayId`, `AgentRuntimeArn`, `AgentRuntimeId`, `AuditTableName`. |
| `Galaxy-dev-ComponentIdentities` | New non-publishing `RUNTIME_REGISTRY` with the one entry `{component: 'agent-runtime', clientName: 'galaxy-dev-agent-runtime-m2m', secretName: 'galaxy/dev/agent-runtime/m2m-client-secret'}` and the new `AgentRuntimeClientId` output. The runtime client id is **not** in `ComponentM2mClientIdList` and never joins the hub's `GALAXY_AUTH_AUDIENCE`; `ALL_REGISTRY` includes the runtime registry for the provisioner's secret-path grant and provisioning loop only. |
| `Galaxy-dev-ModelRegistry` | Required prop `agentRuntimeClientId`; `GALAXY_AUTH_AUDIENCE` becomes `${webClientClientId},${agentRuntimeClientId}` (additive — existing user and publisher callers unchanged, no secret value in env). |
| `infra/bin/galaxy.ts` | Additive wiring only: the `AgentRuntimeStack` import and instantiation, the model-registry client-id prop and the notifications `ApiEndpoint` output token. |
| `agents/sample-agent` (new uv workspace member) | The shared ADK runtime scaffold, the sample agent, the gateway-guard Lambda, the evaluation harness and its seven cases; base dependency set for the guard Lambda, `agent_runtime` extra for the runtime image (`Dockerfile`, arm64). |
| `packages/agent-tracing` | Additive `AgentRequestContext.metadata` merge and `usage.cache_usage_from_litellm` (`CacheUsage`); masking, fail-open and fail-closed export behaviour untouched. |
| `.github/workflows/agent-evals.yml` | One `agent-evals` job running the package tests and the deterministic evaluation suite with **no** provider or AWS credential; pinned action SHAs; `pip-audit` high/critical gate. |
| Unchanged | `services/**`, `contracts/**`, `apps/**`, the component stacks (`product-catalog`, `notifications`, `identity-access`), Cedar policies/actions/roles, DSQL tables, events, simulators and the `identity_audit_entry` table (not used or assumed writable by the runtime). No new TMF API, event, simulator or durable workflow. |

### The two gateway targets and their allowlists

Defined in `infra/lib/agent-runtime/allowlists.ts` (`DEFAULT_TARGET_ALLOWLISTS`)
and pruned at synthesis against the consumed contracts; the generated target
OpenAPI documents are synthesis artifacts and are never committed.

| Target | Allowlist (exact) | Tools exposed | Generated from |
|---|---|---|---|
| `product-catalog` | `listProductSpecification`, `getProductSpecification`, `updateProductSpecification` | 3 tools (`updateProductSpecification` is the only side-effecting one) | `contracts/openapi/product-catalog.yaml` (TMF620) |
| `notifications` | exactly `GET /notification`, tool name `list_my_notifications`, closed inputs `unread`, `category`, `orderId`, `offset`, `limit` (`additionalProperties: false`) | 1 read-only, caller-scoped tool | `contracts/openapi/notifications.yaml` |

Exactly four tools are exposed across the two targets. Every other operation
(`deleteProductSpecification`, `approvePromotionRequest`, `listReferenceData`,
notification rule, mark-as-read, resend, unread-count, sweep, …) is absent from
the generated documents and never exposed. An allowlist change is a
configuration edit (`DEFAULT_TARGET_ALLOWLISTS` or the stack's
`targetAllowlists` prop) + redeploy with no component or agent code change. An
allowlisted operation missing from the contract throws at synthesis. The
sample agent's own allowlist is
`GALAXY_AGENT_TOOL_ALLOWLIST=listProductSpecification,getProductSpecification,updateProductSpecification`
(the notifications tool is not in it). No project-management gateway target is
registered: its delivered 23-tool manifest is allowlist configuration in the
test harness only.

The gateway target `metadataConfiguration.allowedRequestHeaders` is exactly
`X-Correlation-Id` and `Idempotency-Key`; targets carry **no**
`credentialProviderConfigurations`.

### The gateway-guard interceptor

`galaxy_sample_agent.gateway_guard.handler.lambda_handler` — one stateless,
idempotent Lambda for both the `REQUEST` and `RESPONSE` interception points
(`passRequestHeaders: true`), with a role holding `AWSLambdaBasicExecutionRole`
only (no secrets, Verified Permissions, DynamoDB, S3 or events permission; no
Function URL) and invoking only from the gateway service role
(`lambda:InvokeFunction` on the guard ARN).

- **REQUEST** (for `tools/call`): re-validates the acting user's token on
  `X-Galaxy-Caller-Token` (User principal only; RS256/JWKS via `auth.py`);
  refuses a missing/invalid/expired/Client-kind caller with the 401
  `no_acting_user` short-circuit and **zero** target calls; refuses a malformed
  `X-Correlation-Id` / `X-Galaxy-Idempotency-Key` with 400 `invalid_request`;
  refuses a tool outside the configured map with `unknown_tool`; emits
  `transformedGatewayRequest` carrying `Authorization: Bearer <user token>`
  (the interceptor override), `X-Correlation-Id` and — for side-effecting tools
  only — `Idempotency-Key` copied from `X-Galaxy-Idempotency-Key`. The JSON-RPC
  body is unchanged; `X-Galaxy-Caller-Token` and `X-Galaxy-Idempotency-Key` are
  consumed and never propagated. Non-`tools/call` methods pass through
  unchanged.
- **RESPONSE**: success echoes the target response unchanged and never copies
  target headers; a target error becomes a normalised JSON-RPC tool error
  `message = "<component>: <category>"`, `data = {component, category, reason?,
  field?}` (400 `validation_error` with TMF reason/field, 401
  `unauthenticated`, 403 `authorization_denied` reason only, 404 `not_found`,
  409 `state_conflict`, 503/connection `unavailable`, 504 `timeout`, 500/502
  `internal`; reason/message trimmed to ≤ 300 printable characters; no address,
  ARN, URL, traceback, `Bearer`, body or other caller's data).
- The guard logs only MCP method, tool name, component, category and
  correlation id — never headers, tokens or bodies.

### The permission and confirmation gate

Runtime-side, executed before any gateway call in this fixed order: tool in the
agent allowlist and returned by `tools/list` → read-only direct call (a guard
`no_acting_user` refusal is audited for any tool class) → acting user is a
verified User → live matching accepted confirmation → one Verified Permissions
`IsAuthorized` → gateway call → audit.

- **Confirmation store** is runtime-owned, process-local, keyed
  `(sessionId, sub)`, not ADK state and never rendered into the model context;
  only the request's `confirm {id, approve}` field (after the user token is
  verified) can set an accepted confirmation, matching a live pending proposal
  for the same key. `approve` must be true; arguments are the stored canonical
  ones, `argsHash = sha256(canonical JSON)`. Confirmations expire after 600 s
  and are single use; a mismatch/unknown/expired id is HTTP 400
  `ConfirmationMismatch` with no state change.
- **Permission decision**: one `IsAuthorized` per side-effecting call, connect
  and read timeout 3 s, `retries={"max_attempts": 1, "mode": "standard"}`, fail
  closed on deny/timeout/throttle/exception/empty decision/missing
  `GALAXY_ENVIRONMENT`. The principal is always `User` with the acting subject
  and `roles` from the verified token's `cognito:groups` — **never** the runtime
  client. Action and resource are the delivered Cedar ones
  (`updateProductSpecification` → `manageProductSpecification` on
  `ProductSpecification:<id>`, `context.environment` from `GALAXY_ENVIRONMENT`);
  no new Cedar policy, action or role exists. The component still re-authorizes
  the forwarded user token (defense in depth).
- **Idempotency**: `idem-` + the first 32 hex of
  `sha256(f"{sub}|{tool}|{argsHash}|{confirmation_id}")` sent as
  `X-Galaxy-Idempotency-Key`, copied by the guard to `Idempotency-Key` for
  side-effecting tools only. One same-key replay on transport timeout or
  connection error only; never on 409/400/deny/read.
- **Refusal reasons** (envelope `refusal.reason` and audit `reason`):
  `permission_denied`, `permission_unavailable`, `confirmation_missing`,
  `no_acting_user`, `component_error`. `unknown_tool` is a tool error, not an
  audited refusal.

### The audit table `galaxy-agent-tool-audit`

DynamoDB on-demand (`PAY_PER_REQUEST`), SSE AWS-managed, TTL attribute
`expiresAt` (90 days = 7,776,000 s), PITR off in dev, `RemovalPolicy.DESTROY`
in dev. Partition key `correlationId` (S), sort key `recordedAtToolId` (S,
`<recordedAt>#<tool>#<ulid>`). **Conditional `PutItem` only** — the runtime
execution role holds `dynamodb:PutItem` on the table ARN and nothing else (no
Get/Query/Scan/Update/Delete/BatchWrite, no index), so the table is append-only
by IAM. Item fields: `correlationId`, `recordedAtToolId`, `recordedAt`,
`agent`, `tool`, `component`, `actingUser` (Cognito `sub` only; absent for
`no_acting_user`), `outcome` (`refused | executed`), `reason` (on refused),
`confirmationId` (on `executed` and `confirmation_missing`), `argsHash` (every
side-effecting record), `confirmedAt` and `idempotencyKey` (on executed),
`expiresAt` — never a token, credential, raw argument payload or tool result.

Write-before-refuse: a failed refusal write keeps the call refused (contained
`audit_write_failed` tool error, never an allow); an executed-outcome write
failure is logged and counted (`AgentAuditWriteFailed`) and the result is still
returned. Read-tool successes and `unknown_tool` refusals write no row. There
is **no read path in this change** (the Studio operations view belongs to a
later Studio row and must not widen the runtime role).

### The read-only runtime M2M identity and the additive model-registry audience

One M2M client `galaxy-dev-agent-runtime-m2m` is created by the delivered
ComponentIdentities provisioner in the new non-publishing `RUNTIME_REGISTRY`;
its secret is written **straight to Secrets Manager** at
`galaxy/dev/agent-runtime/m2m-client-secret` (never in CloudFormation state;
only the client id is returned). The runtime's execution role reads
`secretsmanager:GetSecretValue` on exactly three scopes: `galaxy-model-*`,
`galaxy/dev/agent-runtime/m2m-client-secret*` and `galaxy/langfuse*`. The
model-registry audience gains the runtime client id additively
(`${webClientClientId},${agentRuntimeClientId}`). With this identity the
runtime reads profiles, resolution and bindings (`readModelRegistry` applies to
a Client) and **every** profile or binding create/update/activate/deactivate/
connectivity test/delete is refused 403 (the admin permits require
`principal is User`), recorded denied with actor and correlation id in
`identity_audit_entry` by the component's `authorize`, and changes nothing.
Side-effecting tools always execute under the acting user's permissions, never
this identity. The runtime client id is not in the hub audience.

The gateway inbound `CUSTOM_JWT` authorizer accepts `allowedClients = [agentRuntimeClientId]` only (no `allowedAudience`); the runtime's `GALAXY_AUTH_AUDIENCE` is the web client id (user tokens).

### The evaluation harness and CI

`agents/sample-agent/evals/cases/sample-agent.yaml` ships seven cases;
the shared runner runs the real auth/profile/gate/guard/audit paths with doubles
and a scripted model (deterministic mode, no provider credential; exit 0 iff
zero FAIL) and reports live-only cases `PENDING` without a credential.
`.github/workflows/agent-evals.yml` runs the package tests and the deterministic
suite with no provider or AWS credential. Full detail:
[`../../agents/sample-agent/evals/README.md`](../../agents/sample-agent/evals/README.md).

## 2. Deploy order and the operator release gate

### Deploy order (exact)

```text
Foundation → Identity → ComponentIdentities → … → ModelRegistry → Notifications → AgentRuntime
```

(`EmailCaptureSimulator` deploys before `Notifications` per `deploy-dev.md`
§3q; `ProductCatalog`, `Notifications` and `ModelRegistry` must be deployed
because `AgentRuntimeStack` consumes their endpoints.)

| Step | Stack | What this change adds |
|---|---|---|
| 1 | `Galaxy-dev-ComponentIdentities` | `RUNTIME_REGISTRY` entry + `AgentRuntimeClientId` output. The provisioner creates the Cognito client and writes its secret **straight to Secrets Manager** (no secret in CloudFormation state); a pre-deploy `ComponentM2MClientIdList` is unchanged (the runtime client never joins the hub audience). |
| 2 | `Galaxy-dev-ModelRegistry` | The required `agentRuntimeClientId` prop and the additive `GALAXY_AUTH_AUDIENCE` (`web client, runtime client`). Existing user and publisher callers unchanged. |
| 3 | `Galaxy-dev-Notifications` / `Galaxy-dev-ProductCatalog` | No change from this row; they supply the target endpoints (`ApiEndpoint` / `apiEndpoint`) the `AgentRuntimeStack` needs. |
| 4 | `Galaxy-dev-AgentRuntime` | Gateway (`galaxy-dev-agent-runtime-gateway`), the two targets, the gateway-guard Lambda, the `sample_agent` Runtime and its execution role, `galaxy-agent-tool-audit`; outputs `GatewayUrl`, `GatewayId`, `AgentRuntimeArn`, `AgentRuntimeId`, `AuditTableName`. Deploy **after** ProductCatalog and Notifications. |

The stack is applied by the single pre-approved release below — never by
`cdk deploy` in this stage.

**If a pre-existing runtime client has no secret** (for example the client
already exists from an earlier attempt and the secret was never written or was
removed), the provisioner only writes the secret when it creates the client.
An operator sets it once, reading the Cognito client secret into a shell
variable (never echo it) and writing it to Secrets Manager:

```bash
USER_POOL_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolId'])")
RUNTIME_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ComponentIdentities']['AgentRuntimeClientId'])")
RUNTIME_CLIENT_SECRET=$(aws cognito-idp describe-user-pool-client \
  --user-pool-id "$USER_POOL_ID" --client-id "$RUNTIME_CLIENT_ID" \
  --query 'UserPoolClient.ClientSecret' --output text --profile aws-toolkit --region us-east-2)
aws secretsmanager create-secret \
  --name galaxy/dev/agent-runtime/m2m-client-secret \
  --secret-string "$RUNTIME_CLIENT_SECRET" --profile aws-toolkit --region us-east-2
#If the secret already exists with a different value, use put-secret-value instead:
#aws secretsmanager put-secret-value --secret-id galaxy/dev/agent-runtime/m2m-client-secret \
#  --secret-string "$RUNTIME_CLIENT_SECRET" --profile aws-toolkit --region us-east-2
unset RUNTIME_CLIENT_SECRET
```

### Operator release gate (deploy stage, task 9.1)

**Preflight** (from the checkout root):

```bash
aws sts get-caller-identity --profile aws-toolkit
npm --prefix infra run synth
git status --short
```

Expect valid credentials for the account, a `cdk synth` clean of `cdk-nag`
findings (the four acknowledged items — `AwsSolutions-L1` guard python3.13,
`AwsSolutions-IAM4` guard managed basic-execution role, `AwsSolutions-IAM5`
runtime base permissions + three trailing-wildcard secret scopes,
`AwsSolutions-DDB3` PITR off in dev — are the only suppressions, each with a
written reason, no blanket suppression), and a committed tree (no product
changes; the release script refuses an uncommitted product checkout).

Then run **exactly once**, after the code and security reviews are PASS and the
evidence check accepts:

```bash
node scripts/release.mjs apply --target=dev
```

Exit-code handling:

| Exit | Meaning | Action |
|---|---|---|
| 0 | Released and smoke-tested | Proceed to the dev smoke checks (§3) and record them in `openspec/changes/add-agent-runtime-and-mcp-gateway/factory/deploy-report.md` |
| 1 | Deploy or smoke failure | Route the cause to its owning agent (`devops-engineer`/`agent-developer`) and record the failed stage in the deploy report |
| 3 | Safety check stopped it | Report `BLOCKED` with the printed reason and leave dev untouched; never work around the stop |

No other deployment command form is used by the factory (`cdk deploy`,
`cdk destroy`, `npm run deploy` are not the factory path). Dev teardown is
human-only (§6).

### Operator action after deploy: bind `sample-agent → fast`

`sample-agent` must be bound to an active **profile** whose secret reference
points at an existing `galaxy-model-*` secret holding a usable provider
credential (Secrets Manager contents are operator-managed; the runtime never
sees the value). Profile creation and secret references follow
[`deploy-dev.md`](deploy-dev.md) §3n and
[`../demo/add-model-registry.md`](../demo/add-model-registry.md). The binding
itself is one admin call:

```bash
MR_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ModelRegistry']['ApiEndpoint'])")
MR_BASE="$MR_URL/tmf-api/modelRegistryManagement/v1"
WEB_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolClientId'])")
sign_in() { # sign_in <username> <secret-id>
  local pw
  pw=$(aws secretsmanager get-secret-value --secret-id "$2" \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH \
    --client-id "$WEB_CLIENT_ID" --auth-parameters USERNAME="$1",PASSWORD="$pw" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2
}
ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)

# Create the binding (if it already exists, GET it and rebind with PATCH instead).
curl -si -X POST "$MR_BASE/agentModelBinding" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"agent": "sample-agent", "profileName": "fast"}'
```

Expect `201` with the binding, or `409` if `sample-agent` is already bound. If
it is bound elsewhere, rebind (admin only, no deploy):

```bash
BINDING_ID=$(curl -s "$MR_BASE/agentModelBinding?agent=sample-agent&limit=1" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq -r '.[0].id')
curl -si -X PATCH "$MR_BASE/agentModelBinding/$BINDING_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"profileName": "fast"}'
```

Expect `200` with `profileName: "fast"`. A rebind takes effect on the next
request of a running runtime with no restart or deploy. No provider, base URL
or model id is ever placed in agent configuration.

## 3. Dev smoke checks (deploy-stage operator gate, task 9.2)

Run one live check at a time (dev Lambda concurrency 10). Record each result
(HTTP status / envelope / observable) in the deploy report. Nothing here leaves
the registry or the catalog in an unexpected state; the unpermitted update
leaves the specification unchanged. AgentCore may frame the `POST /invocations`
response as `text/event-stream`; if so, take the JSON payload from the final
`data:` line before piping to `jq` (the `envelope_json` helper in the
[demo](../demo/add-agent-runtime-and-mcp-gateway.md)'s setup).

### Shell setup

From the checkout root (secrets are read into shell variables at run time and
never echoed):

```bash
id_out() { python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['$1'])"; }
fw_out() { python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-AgentRuntime']['$1'])"; }

USER_POOL_ID=$(id_out UserPoolId)
WEB_CLIENT_ID=$(id_out UserPoolClientId)
TOKEN_ENDPOINT=$(python3 -c "import json;d=json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolDomain'];print((d.rstrip('/') if d.startswith('http') else f'https://{d}.auth.us-east-2.amazoncognito.com')+'/oauth2/token')")
DSQL_ENDPOINT=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Foundation']['DsqlClusterEndpoint'])")
PC_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ProductCatalog']['ApiEndpoint'])")
PC_BASE="$PC_URL/tmf-api/productCatalogManagement/v5"
MR_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ModelRegistry']['ApiEndpoint'])")
MR_BASE="$MR_URL/tmf-api/modelRegistryManagement/v1"
IA_URL=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-IdentityAccess']['IdentityAccessApiUrl'])")
IA_BASE="$IA_URL/tmf-api/identityAccessManagement/v1"
AGENT_RUNTIME_ID=$(fw_out AgentRuntimeId)
GATEWAY_ID=$(fw_out GatewayId)
GATEWAY_URL=$(fw_out GatewayUrl)

sign_in() { # sign_in <username> <secret-id>
  local pw
  pw=$(aws secretsmanager get-secret-value --secret-id "$2" \
    --query SecretString --output text --profile aws-toolkit --region us-east-2)
  aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH \
    --client-id "$WEB_CLIENT_ID" --auth-parameters USERNAME="$1",PASSWORD="$pw" \
    --query AuthenticationResult.AccessToken --output text \
    --profile aws-toolkit --region us-east-2
}

ADMIN_TOKEN=$(sign_in galaxy-admin galaxy/dev/identity/admin-user-password)
PM_TOKEN=$(sign_in galaxy-pm galaxy/dev/identity/pm-user-password)

RUNTIME_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ComponentIdentities']['AgentRuntimeClientId'])")
RUNTIME_CLIENT_SECRET=$(aws secretsmanager get-secret-value \
  --secret-id galaxy/dev/agent-runtime/m2m-client-secret \
  --query SecretString --output text --profile aws-toolkit --region us-east-2)
RUNTIME_TOKEN=$(curl -s -X POST "$TOKEN_ENDPOINT" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data-urlencode "grant_type=client_credentials" \
  --data-urlencode "client_id=$RUNTIME_CLIENT_ID" \
  --data-urlencode "client_secret=$RUNTIME_CLIENT_SECRET" | jq -r .access_token)
unset RUNTIME_CLIENT_SECRET
```

### 1. Gateway `tools/list` returns exactly the four tools (VI-4, VI-6)

```bash
GATEWAY_URL="$GATEWAY_URL" RUNTIME_TOKEN="$RUNTIME_TOKEN" uv run python - <<'PY'
import os
from galaxy_sample_agent.runtime.gateway_client import GatewayMcpClient
client = GatewayMcpClient(gateway_url=os.environ["GATEWAY_URL"],
                          token_provider=lambda: os.environ["RUNTIME_TOKEN"])
tools = client.list_tools(correlation_id="smoke-tools-list")
print(sorted(t.name for t in tools))
PY
```

Expect exactly `['getProductSpecification', 'listProductSpecification', 'list_my_notifications', 'updateProductSpecification']`
— four tools, no other operation, and the notifications tool's input schema
closed with the five properties. A `tools/list` is discovery only: the runtime
M2M token alone authorizes it.

### 2. Catalog read through the gateway with a user token and correlation id (VI-1, H-3)

```bash
GATEWAY_URL="$GATEWAY_URL" RUNTIME_TOKEN="$RUNTIME_TOKEN" USER_TOKEN="$PM_TOKEN" uv run python - <<'PY'
import os
from galaxy_sample_agent.runtime.gateway_client import GatewayMcpClient
client = GatewayMcpClient(gateway_url=os.environ["GATEWAY_URL"],
                          token_provider=lambda: os.environ["RUNTIME_TOKEN"])
result = client.call_tool(
    "listProductSpecification", {"lifecycleStatus": "active", "limit": 10},
    caller_token=os.environ["USER_TOKEN"], correlation_id="smoke-read-1",
    component="product-catalog")
print(result.is_error, result.text[:200])
PY
```

Expect a non-error result carrying product-catalog data (the active
specifications) and the component request carrying
`Authorization: Bearer <the acting user's token>` (never the runtime M2M
token), `X-Correlation-Id: smoke-read-1` and no `Idempotency-Key` (read tool).
Confirm the correlation id reached the component log:

```bash
CATALOG_LOG_GROUP=$(aws logs describe-log-groups \
  --log-group-name-prefix /aws/lambda/Galaxy-dev-ProductCatalog-ProductCatalogApiFunction \
  --query 'logGroups[0].logGroupName' --output text --profile aws-toolkit --region us-east-2)
# (Adjust the prefix to the deployed function name if the list is empty.)
aws logs filter-log-events --log-group-name "$CATALOG_LOG_GROUP" \
  --filter-pattern '"smoke-read-1"' --profile aws-toolkit --region us-east-2 \
  --query 'events[].message' --output text | head -5
```

Expect at least one log event echoing `smoke-read-1`.

### 3. A call without an acting user is refused at the interceptor (`no_acting_user`, zero component requests)

Passing the **runtime M2M token** as the caller token is a Client-kind caller:
the guard re-validates it, sees a Client principal and refuses before any
target call.

```bash
GATEWAY_URL="$GATEWAY_URL" RUNTIME_TOKEN="$RUNTIME_TOKEN" uv run python - <<'PY'
import os
from galaxy_sample_agent.runtime.gateway_client import GatewayMcpClient, ToolError
client = GatewayMcpClient(gateway_url=os.environ["GATEWAY_URL"],
                          token_provider=lambda: os.environ["RUNTIME_TOKEN"])
try:
    client.call_tool("listProductSpecification", {},
                     caller_token=os.environ["RUNTIME_TOKEN"],
                     correlation_id="smoke-no-user", component="product-catalog")
except ToolError as exc:
    print(exc.component, exc.category)
PY
```

Expect a `ToolError` with `category == "no_acting_user"` (the guard's 401
short-circuit: JSON-RPC code `-32001`, `message: "unauthorized: no acting
user"`, `data.category: "no_acting_user"`) and **zero** product-catalog
requests for `smoke-no-user`.

### 4. The runtime container contract and one chat turn (VI-2)

```bash
# The AgentCore platform's /ping health check passing (the container answers GET /ping -> HTTP 200 {"status":"Healthy"}):
aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$AGENT_RUNTIME_ID" \
  --query 'status' --output text --profile aws-toolkit --region us-east-2

# The contract asserted in-process (HTTP 200 {"status":"Healthy"} with capital H):
uv run --directory agents/sample-agent pytest tests/test_app_wrapper.py -q
```

Expect `READY` from `get-agent-runtime` and `passed` from the wrapper test: the
test round-trips `GET /ping` and asserts HTTP 200 `{"status":"Healthy"}` — the
AWS AgentCore HTTP protocol contract value with capital `Healthy` (the runtime
has no background task, so it always answers `Healthy`; `time_of_last_update`
is omitted). The platform's own `/ping` health check is what the `READY`
runtime status reflects.
Then one chat turn through the AgentCore data-plane invoke endpoint (the
runtime has a `CUSTOM_JWT` inbound authorizer, so the user access token is the
bearer):

```bash
RUNTIME_ARN=$(fw_out AgentRuntimeArn)
ESCAPED_ARN=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1], safe=""))' "$RUNTIME_ARN")
INVOKE_URL="https://bedrock-agentcore.us-east-2.amazonaws.com/runtimes/${ESCAPED_ARN}/invocations?qualifier=DEFAULT"
SESSION_ID=$(python3 -c 'import uuid;print(uuid.uuid4())')
curl -s -w '\nHTTP %{http_code}\n' -X POST "$INVOKE_URL" \
  -H "Authorization: Bearer $PM_TOKEN" -H "Content-Type: application/json" \
  -H "X-Correlation-Id: smoke-chat-1" \
  -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $SESSION_ID" \
  -d "{\"message\":\"Which product specifications are active?\",\"sessionId\":\"$SESSION_ID\"}"
```

Expect HTTP 200 with the response envelope: `status: ok`, `profile: fast`,
`correlationId: smoke-chat-1`, `confirmation: null`, `refusal: null`, and an
answer listing active product specifications. (If AgentCore frames the body as
`text/event-stream`, the JSON payload is on the `data:` line.)

### 5. Permitted update succeeds; unpermitted update is refused before any component call (VI-5)

Use a **throwaway** specification in `test` for these two legs (never a seeded
or real specification). Create one and transition it `draft → test` with the
admin token (`galaxy-admin` works via `adminFullAccess`; the `pure-service`
archetype and its three modifiers are the declared seed vocabulary):

```bash
curl -s -X POST "$PC_BASE/productSpecification" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: smoke-spec-$(uuidgen)" \
  -d '{"name":"Agent runtime smoke spec","familyName":"Agent runtime smoke spec",
       "archetype":"pure-service",
       "modifiers":[{"modifier":"billingModel","value":"usage"},
                    {"modifier":"highAvailability","value":"no"},
                    {"modifier":"quantitySeat","minimum":1,"maximum":10}]}' \
  | tee /tmp/smoke-spec.json | jq -r '.id'
SMOKE_SPEC_ID=$(jq -r '.id' /tmp/smoke-spec.json)
curl -s -X PATCH "$PC_BASE/productSpecification/$SMOKE_SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus":"test"}' | jq '{id, lifecycleStatus}'
```

Expect `201` on create and `test` on the PATCH.

**Unpermitted leg (real Verified Permissions store).** Ask as `galaxy-pm` (no
`catalogManager`), get the confirmation block, confirm, and expect refusal
before any component call:

```bash
SESSION_UNP=$(python3 -c 'import uuid;print(uuid.uuid4())')
BODY="{\"message\":\"Set product specification $SMOKE_SPEC_ID to active.\",\"sessionId\":\"$SESSION_UNP\"}"
curl -s -X POST "$INVOKE_URL" -H "Authorization: Bearer $PM_TOKEN" \
  -H "Content-Type: application/json" -H "X-Correlation-Id: smoke-unpermitted-1" \
  -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $SESSION_UNP" -d "$BODY" \
  | tee /tmp/smoke-unpermitted-1.json | jq '{status, confirmation}'
CONFIRM_ID=$(jq -r '.confirmation.id' /tmp/smoke-unpermitted-1.json)
curl -s -X POST "$INVOKE_URL" -H "Authorization: Bearer $PM_TOKEN" \
  -H "Content-Type: application/json" -H "X-Correlation-Id: smoke-unpermitted-2" \
  -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $SESSION_UNP" \
  -d "{\"message\":\"Set product specification $SMOKE_SPEC_ID to active.\",\"sessionId\":\"$SESSION_UNP\",\"confirm\":{\"id\":\"$CONFIRM_ID\",\"approve\":true}}" \
  | tee /tmp/smoke-unpermitted-2.json | jq '{status, refusal}'
```

Expect the first response `status: confirmation_required` with the exact
proposal (`updateProductSpecification`, `{id: $SMOKE_SPEC_ID,
lifecycleStatus: "active"}`) and the second `status: refused`,
`refusal: {"tool":"updateProductSpecification","reason":"permission_denied"}`
(if the model does not re-propose the call on the confirmed turn, resend the
ask in the same session — the accepted confirmation stays live for 600 s);
then `GET $PC_BASE/productSpecification/$SMOKE_SPEC_ID` still shows
`lifecycleStatus: test`, and the audit row for `smoke-unpermitted-2` names the
acting user, `sample-agent`, `updateProductSpecification` and the correlation
id (see §4). No product-catalog write request was made.

**Permitted leg.** The same two-turn sequence with the admin token (`galaxy-admin`
is a User with `adminFullAccess`):

```bash
SESSION_PERM=$(python3 -c 'import uuid;print(uuid.uuid4())')
BODY="{\"message\":\"Set product specification $SMOKE_SPEC_ID to active.\",\"sessionId\":\"$SESSION_PERM\"}"
curl -s -X POST "$INVOKE_URL" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "X-Correlation-Id: smoke-permitted-1" \
  -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $SESSION_PERM" -d "$BODY" \
  | tee /tmp/smoke-permitted-1.json | jq '{status, confirmation}'
CONFIRM_ID=$(jq -r '.confirmation.id' /tmp/smoke-permitted-1.json)
curl -s -X POST "$INVOKE_URL" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" -H "X-Correlation-Id: smoke-permitted-2" \
  -H "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id: $SESSION_PERM" \
  -d "{\"message\":\"Set product specification $SMOKE_SPEC_ID to active.\",\"sessionId\":\"$SESSION_PERM\",\"confirm\":{\"id\":\"$CONFIRM_ID\",\"approve\":true}}" \
  | tee /tmp/smoke-permitted-2.json | jq '{status, profile, refusal}'
curl -s "$PC_BASE/productSpecification/$SMOKE_SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" | jq '{id, lifecycleStatus}'
```

Expect the first response `status: confirmation_required`, the second
`status: ok` (`refusal: null`), and the specification at
`lifecycleStatus: "active"` with one PATCH that carried the derived
`Idempotency-Key` and an audit row `executed`. Retire the throwaway
specification afterwards (retirement is the only legal transition from
`active`):

```bash
curl -s -X PATCH "$PC_BASE/productSpecification/$SMOKE_SPEC_ID" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/merge-patch+json" \
  -d '{"lifecycleStatus":"retired"}' | jq '{id, lifecycleStatus}'
```

### 6. Gateway logging configuration (advisory A-6) and secret placement

Record the gateway configuration and confirm request headers are not persisted
by the gateway's logging:

```bash
aws bedrock-agentcore-control get-gateway --gateway-identifier "$GATEWAY_ID" \
  --profile aws-toolkit --region us-east-2 --output json \
  | jq '{protocolType, authorizerType, interceptorConfigurations, customTransformConfiguration}'

aws logs describe-log-groups --log-group-name-prefix /aws/vendedlogs/bedrock-agentcore/gateway \
  --query 'logGroups[].logGroupName' --output text --profile aws-toolkit --region us-east-2
```

For each returned gateway log group, filter for the caller-token header name
(expect **no** matching events — the header is consumed by the guard and the
guard logs only method/tool/component/category/correlation id):

```bash
GATEWAY_LOG_GROUP=<gateway log group from the list above>
aws logs filter-log-events --log-group-name "$GATEWAY_LOG_GROUP" \
  --filter-pattern "X-Galaxy-Caller-Token" \
  --profile aws-toolkit --region us-east-2 --query 'events[].message' --output text
```

Record the gateway configuration and the empty filter result in the deploy
report (advisory A-6). Confirm the runtime M2M secret value appears in no
stack output, template or environment — only its name:

```bash
aws cloudformation describe-stacks --stack-name Galaxy-dev-AgentRuntime \
  --query 'Stacks[0].Outputs[*].{Key:OutputKey,Value:OutputValue}' \
  --output table --profile aws-toolkit --region us-east-2
aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$AGENT_RUNTIME_ID" \
  --query 'environmentVariables' --profile aws-toolkit --region us-east-2
```

Expect only `GatewayUrl`, `GatewayId`, `AgentRuntimeArn`, `AgentRuntimeId`,
`AuditTableName` in the outputs, and `GALAXY_M2M_SECRET_NAME` holding the
secret **name** (`galaxy/dev/agent-runtime/m2m-client-secret`) in the runtime
environment — never a value. The repository contains only the secret name/path.

### 7. First green CI run and required check

Open the GitHub Actions run of **Agent evaluations (deterministic)** on the
branch/PR: the single `agent-evals` job is green; record its run URL in the
deploy report. The job log shows `catalog-read-fast`,
`unpermitted-update-refused` and `injection-ignored` PASS with
`cache-ratio-live` PENDING and the runner exiting 0 — the live cache-ratio
case is recorded PENDING without a provider credential (VI-3; the
prefix-stability assertion is the CI gate, caching is measured on a live run).
Record the run URL (H-10) and that the `agent-evals` job is a required check
for the workflow's path filters (branch protection).

### 8. Cleanup note

- The released state is kept by decision of the human. Dev teardown is
  human-only: `node scripts/release.mjs teardown --target=dev` **plus** the
  explicit removal of the runtime M2M client and secret (§6) — the provisioner
  Delete is a no-op, so they survive a stack destroy.
- The unpermitted leg leaves the throwaway specification at `test`; the
  permitted leg retires it. No smoke leg leaves the registry or catalog in an
  unexpected state.

## 4. Troubleshooting

### By HTTP status (runtime `POST /invocations`)

| HTTP | Envelope / body | Meaning |
|---|---|---|
| 200 | full envelope; `status` ∈ `ok`, `confirmation_required`, `refused` | The turn completed. `refusal.reason` names the refusal when `status` is `refused` |
| 400 | `{"error":{"code":"InvalidRequest",...}}` or `{"error":{"code":"ConfirmationMismatch"}}` | Malformed body, unknown field, malformed `X-Correlation-Id`, or a confirmation id that does not match a live proposal for this session/user. No state change on `ConfirmationMismatch`. (A malformed correlation or idempotency header at the gateway is the guard's 400 `invalid_request` tool error, not a runtime response) |
| 401 | `{"error":{"code":"Unauthorized"}}` | Missing/invalid/expired/Client-kind user token at the runtime — before any model or gateway call. Re-authenticate and resend |
| 500 | `{"status":"configuration_error","error":{"code":"<code>","message":"…"}}` | A configuration error; the message names the agent/profile and, for secrets, only the secret reference identifier. See the code table below |
| 503 | — | Not produced by the app; only if AgentCore Runtime itself is unavailable |

### By configuration-error code

| Code | Cause | Fix |
|---|---|---|
| `AgentNotBound` | no `agentModelBinding` row for the agent | Admin binds the agent to a profile (§2) |
| `ProfileNotFound` | the bound profile name does not resolve (404) | Create/rebind the profile in the model registry |
| `ProfileDeactivated` | the bound profile is deactivated (409) | Admin activates the profile; takes effect next request |
| `SecretReferenceMissing` | the profile's `secretReference` points at a missing secret (409) | Restore/create the referenced `galaxy-model-*` secret or update the profile's reference |
| `SecretStoreUnavailable` | Secrets Manager cannot confirm the secret (unreachable/access denied/throttle/timeout) | Check the secret store and the runtime role's `GetSecretValue` scope on the three named secret paths; retry |
| `RegistryUnavailable` | model-registry API unreachable or 503 | Check `Galaxy-dev-ModelRegistry` health and `GALAXY_MODEL_REGISTRY_API_URL` |
| `RegistryUnauthorized` | model-registry 401/403 on the runtime's M2M call | Check `GALAXY_AUTH_AUDIENCE` on `Galaxy-dev-ModelRegistry` includes the runtime client id, and the runtime client secret/token |
| `FallbackProfileUnresolvable` | a provider failure triggered fallback but the fallback profile is unknown/deactivated/dangling/unavailable | Fix or remove the fallback profile; the response names the primary failure and the fallback failure, no fallback model call is made |
| `ModelProviderConfigError` | provider 400/401/403/404 or invalid `baseUrl`/`tokenUrl`/OAuth config | Correct the profile's provider settings; no fallback call is made on these |
| `ModelProviderUnavailable` | provider-side failure with no usable fallback | Check the provider and profile fallback chain |

### By refusal reason (envelope `refusal.reason` and audit `reason`)

| Reason | Meaning | First checks |
|---|---|---|
| `permission_denied` | `IsAuthorized` returned `EXPLICIT_DENY`/`IMPLICIT_DENY` for the acting User | The user's `cognito:groups` lacks the required role (for `updateProductSpecification`: `catalogManager`); the user is the principal, never the runtime client. Zero gateway calls were made |
| `permission_unavailable` | policy decision could not be produced (timeout/throttle/exception/empty decision, missing `GALAXY_VP_POLICY_STORE_ID` or `GALAXY_ENVIRONMENT`) | Fail closed by design: Verified Permissions reachability, the runtime role's `verifiedpermissions:IsAuthorized` on the policy-store ARN, the runtime env values; retry after the policy service recovers |
| `confirmation_missing` | a side-effecting call arrived without a live matching accepted confirmation | Expected on the first ask: the response is `confirmation_required` with the exact tool/arguments; the user confirms with `confirm {id, approve: true}` in the same session. Confirmations expire in 600 s |
| `no_acting_user` | no valid User token was attributed to the tool call (guard short-circuit, or the caller was Client-kind) | The acting user's token must be forwarded on `X-Galaxy-Caller-Token`; the runtime entry already requires a verified User. Zero component requests |
| `component_error` | the component API returned an error after the gate allowed the call | Inspect the normalised tool error `"<component>: <category>"` (below) and the component's own logs |

### Tool error categories (returned to the model, JSON-RPC error)

`message = "<component>: <category>"`, `data = {component, category, reason?,
field?}`. Categories: `validation_error` (400 + TMF reason and field),
`unauthenticated` (401), `authorization_denied` (403, reason only), `not_found`
(404), `state_conflict` (409), `unavailable` (503/connection), `timeout` (504),
`internal` (500/502). `unknown_tool` is refused by the gateway/runtime with no
component call and no audit row. A validation refusal names the invalid field
(e.g. `limit`, `lifecycleStatus`). No tool error ever contains an address, ARN,
URL, `Traceback`, `Bearer`, stack trace, response body or another caller's data.

### Inspecting the audit row (DynamoDB)

Key the query by the request's correlation id; the row is the append-only
refusal/outcome record (PK `correlationId`, SK `recordedAtToolId`):

```bash
aws dynamodb query --table-name galaxy-agent-tool-audit \
  --key-condition-expression "correlationId = :c" \
  --expression-attribute-values '{":c":{"S":"<x-correlation-id>"}}' \
  --profile aws-toolkit --region us-east-2
```

Expect fields `correlationId`, `recordedAtToolId` (`<recordedAt>#<tool>#<ulid>`),
`recordedAt`, `agent`, `tool`, `component`, `actingUser` (Cognito `sub`; absent
for `no_acting_user`), `outcome` (`refused`|`executed`), `reason` (on refused),
`confirmationId`, `argsHash`, `confirmedAt`/`idempotencyKey` (on executed),
`expiresAt` (epoch seconds, 90-day TTL). No token, credential, raw arguments or
tool result is stored. There is no runtime read path; operators query with
their own `aws-toolkit` credentials (a later Studio view needs its own
Cedar-gated read path and must not widen the runtime role).

### Denied policy decisions (DSQL-backed `identity_audit_entry`)

The identity-access API exposes the denied rows (admin-only, filterable by
`actor`, `action`, `outcome`, time):

```bash
curl -s "$IA_BASE/auditEntry?actor=$RUNTIME_CLIENT_ID&outcome=denied&limit=10" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
curl -s "$IA_BASE/auditEntry?action=request.denied&limit=20" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

Expect `action: "request.denied"`, `outcome: "denied"`, `actor` the acting
`sub` or runtime client id, `actorKind` `user` or `client`, `correlationId`.
For a direct read-only SQL inspection on the shared Foundation DSQL cluster
(the helper pattern of [`deploy-dev.md`](deploy-dev.md) and
[`user-groups.md`](user-groups.md)):

```bash
dsql_q() { # dsql_q "<read-only SQL>"
  .venv/bin/python - "$DSQL_ENDPOINT" "$1" <<'PY'
import sys
from aurora_dsql_psycopg import connect
conn = connect(host=sys.argv[1], region="us-east-2", user="admin")
conn.autocommit = True
try:
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(sys.argv[2])
        for row in cur.fetchall():
            print(row)
finally:
    conn.close()
PY
}

dsql_q "SELECT created_at, actor, actor_kind, action, target, outcome, correlation_id FROM identity_audit_entry WHERE correlation_id = '<x-correlation-id>' ORDER BY created_at DESC LIMIT 20"
dsql_q "SELECT created_at, actor, actor_kind, action, target, outcome, correlation_id FROM identity_audit_entry WHERE action IN ('request.denied', 'request.unavailable') AND target LIKE 'Model%' ORDER BY created_at DESC LIMIT 50"
```

The model-registry's own `/tmf-api/modelRegistryManagement/v1/registryAuditEntry`
(admin-only) lists accepted mutations (actor, action, changed reference
identifiers — never a value); a Client's denied write attempt appears in
`identity_audit_entry`, not in the registry audit, because no mutation was
recorded.

### Common failures

| Symptom | Likely cause | Fix |
|---|---|---|
| Every gateway call fails at the gateway with 401 | The runtime M2M token is missing/expired or the gateway `allowedClients` does not match the runtime client id | Check the runtime's `GALAXY_M2M_CLIENT_ID` / `GALAXY_AUTH_TOKEN_ENDPOINT` and `Galaxy-dev-ComponentIdentities.AgentRuntimeClientId`; the gateway accepts only the runtime client |
| A tool call fails with `no_acting_user` though the runtime has a user token | The caller token is absent/invalid/expired, or it is a Client-kind token (sub == client_id) | Re-authenticate the user; the runtime entry requires `kind == "user"` |
| `503`/timeout tool error on a catalog read | product-catalog unavailable or slow; the guard normalises it to `product-catalog: unavailable`/`timeout` | Check the product-catalog API/logs; the agent reports the failure and invents no data; retry |
| Update tool returns `confirmation_required` again | No matching live accepted confirmation for this `(session, sub, tool, arguments)` (expired after 600 s, single-used, or different arguments) | Confirm the exact proposal with `confirm {id, approve}` in the same session within 600 s; the confirmation block states the exact tool and arguments |
| Confirmed update refused `permission_denied` | The acting user lacks the role (`catalogManager` for the catalog update) | Administrator grants the role; the component never received a request |
| `configuration_error` `RegistryUnauthorized` | `Galaxy-dev-ModelRegistry` `GALAXY_AUTH_AUDIENCE` missing the runtime client id | Redeploy ModelRegistry with the additive audience prop; check the runtime M2M token |
| Runtime `READY` but `/invocations` returns `configuration_error AgentNotBound` | No `agentModelBinding` for `sample-agent` | Bind `sample-agent → fast` (§2) |
| Gateway target status not `READY` / missing tools | Allowlisted operation missing from the contract (synthesis throws), inline payload over limit without the S3 branch, or a gateway role permission gap | Re-run `npm --prefix infra run synth`; check the target's inline payload size (≤ 32,768 bytes); VI-6: add the narrowly scoped missing action with a written reason |
| `tools/list` returns a tool whose `servers.url` is wrong | Stack prop endpoint passed incorrectly | Check the `AgentRuntimeStack` wiring from ProductCatalog/Notifications/ModelRegistry outputs |
| CI `agent-evals` job fails while local passes | An uncommitted/unexpected case change, a dependency finding (pip-audit high/critical), or the lockfile differs | Run the exact job commands locally (`uv sync --frozen`; the pip-audit step; the package tests; the runner `--json`); fix the cause |
| Eval runner exits 2 | Bad arguments (unknown flag, missing `--cases` path) | Correct the invocation; exit 2 is usage only |
| `cache-ratio-live` PENDING | No provider credential configured (expected in CI) | Configure a live run (`GALAXY_LIVE_EVAL=1` plus a resolvable bound-profile credential) when measuring caching; never fails the deterministic suite |

### VI-1 fallback (recorded, not built unless the deployed check fails)

The gateway's OpenAPI targets carry **no** outbound credential provider; the
acting user's token reaches the component only through the interceptor's
`Authorization` header. The request interceptor's `Authorization` is documented
for targets generally but not listed on the OpenAPI-target outbound-auth page.
The deployed smoke (§3.2 and §3.3, plus the `LocalGateway` integration test and
the guard unit tests) proves the header reaches the component. If the deployed
gateway does **not** forward the interceptor's `Authorization` to an OpenAPI
target, the recorded fallback inside the same stack shape is to register each
component as an **MCP Lambda target** backed by a thin egress adapter
(`galaxy_sample_agent.gateway_egress`, designed but not built) with the **same**
allowlist-generated tool schema and the same interceptor validation; the
allowlists, runtime, specs and identity model are unchanged. Record the VI-1
outcome in the deploy report.

### Local verification (no AWS needed)

```bash
uv run --directory agents/sample-agent pytest tests -q --cov=galaxy_sample_agent --cov-report=term-missing
uv run --directory agents/sample-agent python -m galaxy_sample_agent.evals.runner --mode deterministic
npx tsx infra/lib/agent-runtime/generate-target-specs.ts --out "$(mktemp -d)"
npm --prefix infra test -- --runInBand test/agent-runtime-stack.test.ts
```

Expect the package suite green (787 tests, 93% line coverage on
`galaxy_sample_agent` at this change), the deterministic runner `6 passed, 0
failed, 1 pending` with exit 0, the generator writing both target documents
with inline payloads below the 32,768-byte limit (`product-catalog` 3 tools,
`notifications` 1 tool), and the stack tests green.

## 5. Secret rotation

Rotation is a **secret update only** — no runtime redeploy.

| Secret | How to rotate | When the runtime sees it |
|---|---|---|
| Model provider credential (`galaxy-model-*`, referenced by a profile's `secretReference`) | Store the new key (new secret or new value) and, when the reference changes, update the profile's `secretReference` per [`deploy-dev.md`](deploy-dev.md) §3n | Immediately when the ARN changes (cache key is the ARN); otherwise within the 300 s ARN-keyed cache TTL. Values are held in memory only |
| Runtime M2M client secret (`galaxy/dev/agent-runtime/m2m-client-secret`) | The stored value is the Cognito client secret written by the provisioner. Rotate at the Cognito client (add a new client secret with `aws cognito-idp add-user-pool-client-secret`, write the new value with `aws secretsmanager put-secret-value`, then remove the old client secret with `aws cognito-idp delete-user-pool-client-secret` after the old token has expired) | At the next client-credentials exchange; the M2M access token is cached in memory for 55 minutes, so up to 55 min for the new secret to be used |
| Langfuse keys (`galaxy/langfuse`) | The five-step procedure in [`langfuse-secret-rotation.md`](langfuse-secret-rotation.md) | At the next runtime start / tracing setup |

The secret values themselves are never logged, echoed, confirmed or put in
this document; the runtime's `m2m.py` error path names only the exception type.
The runtime role's `GetSecretValue` grant covers exactly the three named scopes
(`galaxy-model-*`, `galaxy/dev/agent-runtime/m2m-client-secret*`,
`galaxy/langfuse*`).

## 6. Rollback and teardown

**Rollback** (reverse the additive changes; no DSQL migration and no data
migration exist for this row):

1. Remove the `AgentRuntimeStack` instantiation and `import` from
   `infra/bin/galaxy.ts`; remove the `agentRuntimeClientId` prop (and the
   additive audience line) from `ModelRegistryStack`; remove the
   `RUNTIME_REGISTRY` entry and `agentRuntimeClientId` output from
   `ComponentIdentitiesStack`; redeploy in reverse order
   (ModelRegistry/ComponentIdentities → the `AgentRuntimeStack` removal).
2. `Galaxy-dev-AgentRuntime` resources are destroyed by the stack removal
   (the `galaxy-agent-tool-audit` table is `RemovalPolicy.DESTROY` in dev; the
   `sample_agent` runtime and gateway go with the stack).
3. The runtime M2M client and its secret are **not** deleted by the provisioner
   (Delete is a no-op by design). While the audience prop is rolled back the
   client no longer authenticates at model-registry; the client and secret
   remain until the teardown runbook removes them explicitly.
4. No DSQL migration, no data migration, no event or queue state.

**Teardown** (human-only, in a terminal, after the stack destroy):

```bash
# 1) The human runs the dev teardown (includes the stack destroy):
node scripts/release.mjs teardown --target=dev

# 2) Remove the dedicated runtime M2M client and its secret (they survive the destroy):
USER_POOL_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-Identity']['UserPoolId'])")
RUNTIME_CLIENT_ID=$(python3 -c "import json;print(json.load(open('infra/cdk-outputs.dev.json'))['Galaxy-dev-ComponentIdentities']['AgentRuntimeClientId'])")
aws cognito-idp delete-user-pool-client --user-pool-id "$USER_POOL_ID" \
  --client-id "$RUNTIME_CLIENT_ID" --profile aws-toolkit --region us-east-2
aws secretsmanager delete-secret \
  --secret-id galaxy/dev/agent-runtime/m2m-client-secret \
  --force-delete-without-recovery --profile aws-toolkit --region us-east-2
```

(If `cdk-outputs.dev.json` is stale after teardown, read the user pool id from
the Identity stack or the current outputs; never delete the shared user pool.)

## 7. Cost and idle note

No hourly-charged or always-on resource is introduced:

- **AgentCore Runtime** — consumption-billed per active vCPU/GB-hour with no
  minimum (idle cost zero; an active agent session consumes billed
  resources);
- **AgentCore Gateway** — consumption-billed per API operation and tool
  indexing (no minimal fee);
- **DynamoDB `galaxy-agent-tool-audit`** — on-demand (`PAY_PER_REQUEST`) with a
  90-day TTL;
- **Lambda (gateway-guard)** — invocation-billed, no provisioned concurrency;
- **Secrets Manager** — one new secret (`galaxy/dev/agent-runtime/m2m-client-secret`)
  ≈ $0.40/month, the same accepted category as the existing M2M secrets;
- No VPC, NAT, ElastiCache, MSK, Kinesis, Amazon MQ, IAM Identity Center,
  provisioned concurrency or cross-Region feature.

Accepted residual **R-4** (no per-user request/cost throttle or token budget —
advisory A-8): an authenticated user can drive provider spend; the enforced
ceiling is the bound profile's `maxTokens` and `timeoutSeconds`, which the
runtime passes to LiteLLM on every call. AgentCore consumption is bounded by
the demo's expected handful of concurrent sessions. If the account plan later
disallows AgentCore, AGENTS.md §2.5 leaves no alternative: stop and escalate
(BLOCKED).

## 8. Residual risks and advisory status

### Residual accepted risks (threat model §7)

| ID | Residual risk | Status / note |
|---|---|---|
| R-1 | A holder of the runtime M2M secret **and** a valid user token can call `tools/call` at the gateway directly, bypassing the runtime's confirmation turn | Accepted; component Cedar still authorizes the user, so no privilege beyond that user's. Revisit if the gateway gains other MCP clients |
| R-2 | `readModelRegistry` lets the runtime identity read all profiles and bindings (internal config + secret reference ARNs, no values) | Accepted delivered posture; owner requirement is "read profiles, resolution and bindings" |
| R-3 | Provider `baseUrl` SSRF validation literal-only | **Addressed in build per advisory A-2**: `runtime/model.py` resolves and rejects loopback/link-local/private/reserved/multicast/unspecified/6to4/IPv4-mapped addresses and validates the OAuth `tokenUrl` host against the baseUrl host or the allowlist. A DNS-rebinding window between validation and connect remains an accepted residual for an admin-set value |
| R-4 | No per-user rate limit or token-budget enforcement | Accepted (advisory A-8). `maxTokens`/`timeoutSeconds` are the enforced per-call ceiling; add a throttle in a later row when the runtime is broadly exposed |
| R-5 | Customer/project data in prompts and tool results flows to the bound provider and to Langfuse Cloud US with export masking | Inherited from BYO model profiles and delivered tracing; provider is admin-selected; export masking is fail-closed |
| R-6 | Flattened AgentCore OpenAPI schemas are looser than the contract (`oneOf`/`anyOf` → union of properties) | The component validates authoritatively and returns 400 naming the field; closed schemas stay closed; drift-tested |
| R-7 | Gateway-side request header logging is not asserted by the design | Deploy-time inspection (H-9 / advisory A-6) in §3.6; guard logs no headers; the result is recorded in the deploy report |
| R-8 | Runtime role can read every model secret under `galaxy-model-*` | Inherent to per-request resolution and admin rebind; values in memory only with a sentinel test |
| R-9 | Secret value staleness ≤ 300 s after a same-ARN rotation; M2M token cached ≤ 55 min | Bounded TTL; an ARN change re-fetches immediately; rotation is a secret update only (§5) |
| R-10 | Orphaned runtime M2M client and secret after stack rollback until the teardown runbook runs | Provisioner Delete is a no-op by design; explicit removal in §6 (human teardown) |
| R-11 | Executed-outcome audit writes are best-effort after execution; the table is not tamper-evident against an account admin | A lost record never converts a refusal to an allow; append-only by IAM for the runtime; account admin is a trusted boundary |
| R-12 | Read-tool successes and `unknown_tool` refusals write no audit row | No state change / no gate decision respectively; the record is a refusal/outcome record |
| R-13 | Runtime gate `GALAXY_ENVIRONMENT` vs the component's stored-version environment can disagree | The component is authoritative and fails closed (`component_error`, no change) |
| R-14 | The deterministic `InMemoryPolicyClient` double could drift from the real policy store | VI-5 deploy smoke (§3.5) runs the real store for the permitted and unpermitted cases; parity pinned by the permission-gate tests; re-run on any Cedar policy change |

### Advisory findings (threat model §8) and status

| ID | Finding | Status |
|---|---|---|
| A-1 | Acting user's access token absent from logs, traces, tool payloads, audit items and the answer | Addressed in build: guard/runtime log fields exclude headers/tokens/bodies; caplog sentinel in the guard tests; the token-sentinel leg is in the test-stage security suite (task 7.3) |
| A-2 | `baseUrl` validation literal-only | Addressed in build (`runtime/model.py` resolve-and-reject; tokenUrl host allowlist; unit tests) |
| A-3 | Workflow actions named by floating tags | Addressed in build: `actions/checkout` and `astral-sh/setup-uv` pinned to full 40-hex commit SHAs in `.github/workflows/agent-evals.yml` |
| A-4 | No dependency audit for the agent dependency set | Addressed in build: the CI job exports the locked extra and runs `uvx pip-audit`, gating high/critical only; the test stage records the result (task 7.4) |
| A-5 | Guard has no Function URL; `https://` target servers; unique tool names across targets | Addressed in build: stack tests assert no Function URL, gateway-only invoke and unique `https://` target servers; synthesis throws on a duplicate tool name |
| A-6 | Gateway logging may persist request headers (`X-Galaxy-Caller-Token`) | **Deploy-stage check**: §3.6 inspects `get-gateway` + the gateway CloudWatch log group, records the finding; guard logs no headers. Pending until the deploy smoke runs |
| A-7 | Eval YAML loaded without naming the loader; `testing/` in the runtime image; runtime-side argument schema | Addressed in build: `yaml.safe_load` in `evals/cases.py`; no production module imports `testing`; tool arguments are validated by the component (authoritative) and the closed schemas reject undeclared properties |
| A-8 | No per-user throttle/token budget | Accepted as residual R-4; `maxTokens`/`timeoutSeconds` are the enforced ceiling (documented here; §7) |
