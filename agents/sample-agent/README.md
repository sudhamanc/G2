# agents/sample-agent — the agent runtime baseline (reference adoption)

The reference adoption of Galaxy's shared ADK agent runtime baseline
(change `add-agent-runtime-and-mcp-gateway`, roadmap row 8,
[ADR-0054](../../docs/adr/0054-agent-runtime-and-mcp-gateway.md)). One uv
workspace member (`galaxy-sample-agent`, import package
`galaxy_sample_agent`) provides:

- **the sample agent** — `sample-agent`, an ADK agent on Amazon Bedrock
  AgentCore Runtime that answers from live product-catalog data through the
  AgentCore Gateway on the model profile its model-registry binding names;
- **the shared runtime scaffold** — request entry point, per-request
  profile resolution, LiteLLM model construction, gateway MCP client,
  allowlist-restricted ADK tools, runtime-owned confirmation store,
  Verified Permissions gate, append-only audit writer, static prompt prefix
  and cache-usage surfacing (tracing via the delivered
  [`packages/agent-tracing`](../../packages/agent-tracing/README.md)
  foundation, zero per-agent tracing code);
- **the gateway-guard Lambda** — the AgentCore Gateway `REQUEST`/`RESPONSE`
  interceptor (same package, guard dependency set only);
- **the evaluation harness** — deterministic and live cases, its doubles and
  the [`evals/`](evals/README.md) README.

Status: delivered by the build stage of `add-agent-runtime-and-mcp-gateway`
(package unit suite and the deterministic evaluation set green). The
test-hardening suites (`tests/contract`, `tests/integration`,
`tests/security` for this change) and the dev deploy/flows in
[`docs/runbooks/agent-runtime-and-mcp-gateway.md`](../../docs/runbooks/agent-runtime-and-mcp-gateway.md)
are the following pipeline stages.

No provider, base URL, model id or credential appears in this package's
configuration or code: the effective model comes from the model registry for
every request, and credentials come from Secrets Manager at run time into
memory only. No secret value is ever read from an environment variable — the
runtime environment names secret paths only.

## What it provides

| Surface | Contract |
|---|---|
| Runtime container | `POST /invocations` and `GET /ping` on port `8080`, linux/arm64 (AgentCore Runtime HTTP protocol contract); `/ping` returns HTTP 200 `{"status":"Healthy"}` (capital `Healthy`) |
| Agent request envelope | `{"message","sessionId","confirm"}` (`extra="forbid"`, `message` non-empty ≤ 8,000 chars, `sessionId` required when the AgentCore session header is absent); response `{"agent","sessionId","correlationId","status","profile","answer","confirmation","refusal"}` with `status` ∈ `ok | confirmation_required | refused | configuration_error` |
| Authentication | `Authorization: Bearer <Cognito User access token>` re-validated in the runtime (RS256 pinned, `iss`, `exp`/`nbf`/`iat`, `token_use == "access"`, audience = web client, `kind == "user"`); a Client-kind or invalid token is `401` before any model or gateway call |
| Correlation | `X-Correlation-Id` validated `^[A-Za-z0-9._:-]{1,128}$` (fresh UUIDv4 when absent/malformed) and echoed on every response, propagated to the gateway and the component |
| Gateway tools | Exactly four across two targets (table below); the sample agent's allowlist is the three product-catalog tools; an unexposed tool name is refused with no component call |
| Side-effecting gate | Runtime-owned confirmation state (user `confirm` turn only) + one `IsAuthorized` for the acting `User`; fail closed before any gateway call; refusal/outcome rows written to `galaxy-agent-tool-audit` |
| Profile resolution | Agent binding + profile resolution + secret fetch for **every** request (no cross-request binding/profile cache); rebind/deactivation applies on the next request with no restart or deploy |
| Evaluation | `python -m galaxy_sample_agent.evals.runner --mode deterministic` runs the real auth/profile/gate/guard/audit paths with doubles and no provider credential; exit 0 iff zero FAIL |

## Module layout

```text
agents/sample-agent/
  pyproject.toml                     # workspace member galaxy-sample-agent
  Dockerfile                         # arm64, Python 3.13, port 8080, non-root
  README.md
  evals/
    README.md
    cases/sample-agent.yaml          # the seven evaluation cases
  src/galaxy_sample_agent/
    __init__.py
    auth.py                          # token verification shared by runtime + guard
    runtime/
      app.py                         # AgentCore HTTP contract: POST /invocations, GET /ping
      entrypoint.py                  # fixed per-request pipeline, tool gate, response envelope
      profile.py                     # binding lookup + profile resolution + configuration errors
      m2m.py                         # Cognito client-credentials token provider (55-min memory cache)
      secrets_cache.py               # GetSecretValue, ARN-keyed cache (TTL 300 s), value never logged
      model.py                       # LiteLLM model from resolved profile + one-hop fallback
      gateway_client.py              # MCP streamable-HTTP client: tools/list, tools/call
      adk_bridge.py                  # gateway tools -> ADK toolset; App + ContextCacheConfig
      tool_descriptors.py            # read/side-effecting classification + PermissionDescriptor table
      permission.py                  # PolicyClient seam, IsAuthorized request builder, fail-closed mapping
      confirmation.py                # runtime-owned pending/accepted store, args hash, idempotency key
      audit.py                       # AuditWriter (conditional PutItem) + test sink seam
      prompt.py                      # static instruction, canonical tool schemas, prefix hash
      errors.py                      # envelopes, error/refusal vocabulary, correlation-id validation
    gateway_guard/
      __init__.py
      handler.py                     # lambda_handler: dispatches REQUEST vs RESPONSE interception
      interceptor.py                 # caller-token re-validation + Authorization override; error normalisation
      error_map.py                   # component HTTP status -> tool-error category/reason
      config.py                      # auth env + tool -> component map
    evals/
      __init__.py
      runner.py                      # deterministic + live runner, PASS/FAIL/PENDING, exit codes
      cases.py                       # YAML case schema (Pydantic v2, extra="forbid")
      doubles.py                     # ScriptedLlm, LocalGateway (real guard), InMemoryPolicyClient, ...
      fake_components.py             # in-process product-catalog / notifications doubles
    testing/
      __init__.py
      seams.py                       # test/eval seam injectors and reset_seams()
  tests/                             # unit tests for every module (pytest, mypy --strict)
```

`runtime/app.py` implements the AgentCore Runtime HTTP contract directly on a
FastAPI/uvicorn ASGI app — the documented VI-2 fallback taken because the
AgentCore Python SDK (`bedrock-agentcore`) is not part of the locked
`agent_runtime` extra. It serves exactly `POST /invocations` (delegating to the
injected runtime handler) and `GET /ping` (`HTTP 200 {"status":"Healthy"}`,
`timeout` omitted), echoes `X-Correlation-Id` on every response, and maps
handler outcomes to HTTP 200 (`ok`/`confirmation_required`/`refused`), 400
(`InvalidRequest`), 401 (`{"error":{"code":"Unauthorized"}}`) and 500
(`configuration_error`).

### One dependency set, two artifacts

`[project].dependencies` is the gateway guard's small base set
(`aws-lambda-powertools`, `pydantic`, `pyjwt[crypto]`, `boto3`, `pyyaml`); the
agent runtime's set (`google-adk[mcp]`, `litellm`, `mcp`, `galaxy-agent-tracing`)
is the `agent_runtime` optional extra. Consequences:

- the **gateway-guard Lambda** (`entry = agents/sample-agent`, handler
  `galaxy_sample_agent.gateway_guard.handler.lambda_handler`) bundles only the
  base set — no ADK/LiteLLM in the interceptor asset — and must never import
  `galaxy_sample_agent.runtime`, `galaxy_sample_agent.evals`, `google.adk` or
  `litellm` (asserted by `tests/test_gateway_guard_imports.py`);
- the **runtime image** installs the extra:
  `uv sync --frozen --no-dev --extra agent_runtime --package galaxy-sample-agent`
  (see `Dockerfile`, built as a linux/arm64 CDK Docker asset from the repo
  root);
- no production module imports `galaxy_sample_agent.testing`; the seams are
  passed in as collaborators from the composition point and are inert in
  production.

## How a request runs

1. Parse the envelope (`extra="forbid"` → 400); resolve the session id (body,
   else the AgentCore session header) and the correlation id.
2. Verify the bearer token and require a **User** principal (401 before any
   model or gateway call).
3. Resolve the agent binding and profile in the model registry **for every
   request** with the runtime M2M token (no cache).
4. Fetch the provider credential via the secret reference (memory only,
   ARN-keyed cache TTL 300 s).
5. Build the LiteLLM model from the resolved profile and the ADK `App`
   (static prefix from `prompt.py`; tools from `adk_bridge` restricted to
   `GALAXY_AGENT_TOOL_ALLOWLIST`; `ContextCacheConfig(min_tokens=1024,
   ttl_seconds=1800, cache_intervals=10)`).
6. Open the trace via `packages/agent-tracing` (`run_agent`,
   `AgentRequestContext`; `model_profile` = resolved profile **name**), surface
   cache usage on trace metadata, a `model_usage` log record and EMF metrics.
7. Run the turn through the tool gate: allowlisted/exposed → read-only direct
   call → acting user is a verified User → live matching accepted confirmation
   → one `IsAuthorized` → gateway call → audit.
8. Apply the one-hop provider fallback on a provider-side failure/timeout
   only.
9. Compose the response envelope; a `confirmation_required` outcome always
   wins over the model's wording.

The ADK session and the confirmation store both use the session key
`f"{runtimeSessionId}:{sub}"`, so two users sharing a session id string never
share conversation state or confirmations. AgentCore bounds sessions at
`idleRuntimeSessionTimeout` 900 s and `maxLifetime` 3600 s; no durable
conversation store exists in this change.

## Model profile resolution

For every request the runtime:

1. looks up the agent's binding:
   `GET {GALAXY_MODEL_REGISTRY_API_URL}/tmf-api/modelRegistryManagement/v1/agentModelBinding?agent=<agent>&limit=1`
   — zero rows ⇒ configuration error `AgentNotBound`;
2. resolves the bound profile:
   `GET …/modelProfileResolution/{profileName}` — mapped to `ProfileNotFound`,
   `ProfileDeactivated`, `SecretReferenceMissing`, `RegistryUnavailable` or
   `RegistryUnauthorized`;
3. fetches the credential from Secrets Manager by the returned
   `secretReference` (never logged, traced, returned or stored).

Both registry calls carry the runtime's own M2M client-credentials token and
the request's `X-Correlation-Id`. A configuration error fails the request with
a 500 `configuration_error` naming the agent or profile (and, for secrets, only
the secret reference identifier), with **no model call** and **no substitute
profile**. A rebind, deactivation or re-activation applies on the next
request of an already-running runtime. On a primary provider error or timeout
only, the runtime resolves the declared `fallbackProfileName` and retries
**once** (log record `model_fallback_used` + `ModelFallbackUsed`/
`ModelFallbackFailed` metrics); an unresolvable fallback stops the chain
reporting both reasons; 400/401/403/404 and provider-configuration errors never
fall back. `LiteLLM` is built per request (`provider/modelId`, `api_base`,
`timeout=timeoutSeconds`, `max_tokens=maxTokens`), never cached. The provider
`baseUrl` (and any OAuth `tokenUrl` host) is validated at run time: https only,
no userinfo, every resolved address outside blocklisted ranges.

## Gateway tools and the agent allowlist

Two targets are registered on the `Galaxy-dev-AgentRuntime` stack's AgentCore
Gateway. Each target exposes **only** the operations in its typed allowlist
(`infra/lib/agent-runtime/allowlists.ts`); the target OpenAPI document is
generated at synthesis from the consumed contract plus the allowlist and is
never committed under `contracts/`.

| Target (component) | Tools exposed | Side-effecting | Inputs / gate |
|---|---|---|---|
| `product-catalog` | `listProductSpecification`, `getProductSpecification`, `updateProductSpecification` | `updateProductSpecification` only | catalog contract parameters; the update takes `id` (path) + the closed `ProductSpecificationUpdate` body; gate = confirmation + `manageProductSpecification` on `ProductSpecification:<id>` with `context.environment` |
| `notifications` | `list_my_notifications` (allowlist exactly `GET /notification`) | none | closed input schema `unread`, `category`, `orderId`, `offset`, `limit` (`additionalProperties: false`); owner-scoped by the token subject |

- **The sample agent's allowlist** is `GALAXY_AGENT_TOOL_ALLOWLIST =
  listProductSpecification,getProductSpecification,updateProductSpecification`
  — the three catalog tools. It holds `updateProductSpecification` on purpose,
  so an unpermitted update is refused by the permission model (not by a
  missing tool). `list_my_notifications` is classified in
  `tool_descriptors.py` for the tool-surface tests and the later project-status
  agent, and is **not** in the sample agent's allowlist.
- Unlisted operations (`deleteProductSpecification`,
  `approvePromotionRequest`, `listReferenceData`, every other notifications
  operation) are absent from the generated documents and therefore never
  exposed. An unknown tool name is refused with no component call.
- An allowlist change is configuration (`DEFAULT_TARGET_ALLOWLISTS` or the
  stack's `targetAllowlists` prop) + redeploy — no component or agent code
  change. An allowlisted operation missing from the contract throws at
  synthesis. Regenerate and inspect the documents with
  `npx tsx infra/lib/agent-runtime/generate-target-specs.ts --out "$(mktemp -d)"`.
- `TOOL_DESCRIPTORS` keys are pinned by a unit test to the union of both
  targets' generated tool names; adding a new side-effecting tool therefore
  requires adding its `PermissionDescriptor` (Cedar action, resource type,
  resource-id argument, environment context) and keeping it aligned with the
  component's own action.

## Confirmation and permission gate

Every exposed tool is classified read-only or side-effecting. The gate runs
before any gateway call, in this fixed order:

1. the tool must be in `GALAXY_AGENT_TOOL_ALLOWLIST` and returned by the
   gateway's `tools/list`; otherwise the model gets an `unknown_tool` tool
   error with no gateway call and no audit row;
2. read-only ⇒ call the gateway directly (no permission query, no confirmation
   turn); a guard `no_acting_user` refusal is audited for any tool class;
3. side-effecting ⇒ acting user is a verified User; confirmation must match a
   live accepted confirmation for `(sessionId, sub, tool, argsHash)` —
   otherwise a pending proposal is stored, a `confirmation_missing` refusal is
   audited and the turn returns `confirmation_required` with **zero** gateway
   calls; then one `IsAuthorized` (connect/read timeout 3 s, single attempt,
   no retry); deny ⇒ `permission_denied`; exception/timeout/throttle/empty
   decision/missing `GALAXY_ENVIRONMENT` ⇒ `permission_unavailable` (fail
   closed); ALLOW ⇒ gateway call with `X-Galaxy-Caller-Token`,
   `X-Correlation-Id` and `X-Galaxy-Idempotency-Key`, then an `executed` (or
   `component_error`) audit row.

- **Runtime-owned confirmation store** (`confirmation.py`): process-local,
  lock-protected, keyed `(sessionId, sub)`; not ADK state and never rendered
  into the model context. Only `entrypoint.accept_confirmation` — after the
  user token is verified — can set an accepted confirmation, from the request's
  `confirm {id, approve}` field. It requires `approve is True` and an `id`
  matching a live pending proposal for the same key; the accepted record keeps
  the runtime's stored canonical arguments hash (arguments are never re-read
  from the request). A mismatch/unknown/expired id is HTTP 400
  `ConfirmationMismatch` with no state change.
- **Expiry and single use:** pending and accepted confirmations expire 600 s
  after creation (dropped lazily and by a per-invocation sweep); an accepted
  confirmation is consumed on the successful gate evaluation.
- **Idempotency:** `idem-` + the first 32 hex of
  `sha256(f"{sub}|{tool}|{argsHash}|{confirmation_id}")`, sent as
  `X-Galaxy-Idempotency-Key`; the guard copies it to `Idempotency-Key` for
  side-effecting tools only. One same-key replay on transport timeout or
  connection error only; never on 409/400/deny/read.
- **Principal:** always `{"entityType": "User", "entityId": sub}` with `roles`
  from the verified token's `cognito:groups` — never the runtime's M2M client.
  The Cedar action/resource are the delivered ones (no new policy, action or
  role); the component still re-authorizes the forwarded user token (defense
  in depth).
- **Audit table** (`galaxy-agent-tool-audit`): DynamoDB on-demand, SSE
  AWS-managed, TTL `expiresAt` (90 days), `RemovalPolicy.DESTROY` in dev.
  Partition key `correlationId`, sort key `recordedAtToolId`
  (`<recordedAt>#<tool>#<ulid>`). Conditional `PutItem` only; the runtime role
  holds `dynamodb:PutItem` on the table ARN only (no read/query/scan/update/
  delete). Item fields: `correlationId`, `recordedAtToolId`, `recordedAt`,
  `agent`, `tool`, `component`, `actingUser` (Cognito `sub`, absent for
  `no_acting_user`), `outcome` (`refused | executed`), `reason`,
  `confirmationId`, `argsHash`, `confirmedAt`, `expiresAt`, `idempotencyKey` —
  never a token, credential, raw argument payload or tool result.
  Write-before-refuse: a failed refusal write keeps the call refused (contained
  `audit_write_failed` tool error, never an allow); an executed-outcome write
  failure is logged and counted (`AgentAuditWriteFailed`) and the result is
  still returned.

Refusal reasons (`refusal.reason` and audit `reason`): `permission_denied`,
`permission_unavailable`, `confirmation_missing`, `no_acting_user`,
`component_error`. `unknown_tool` is a tool error, not an audited refusal.

## Gateway-guard interceptor

`galaxy_sample_agent.gateway_guard.handler.lambda_handler` is one stateless,
idempotent Lambda for both AgentCore Gateway interception points
(`passRequestHeaders: true`). The guard has no data permissions (its role holds
`AWSLambdaBasicExecutionRole` only, no Function URL, no secret access) and logs
only the MCP method, tool name, component, category and correlation id — never
headers, tokens or bodies.

- **REQUEST:** for `tools/call`, re-validates `X-Galaxy-Caller-Token` (User
  principal only); refuses missing/invalid/expired/Client-kind callers with the
  401 `no_acting_user` JSON-RPC short-circuit and zero target calls; refuses a
  malformed `X-Correlation-Id` or `X-Galaxy-Idempotency-Key` with 400
  `invalid_request`; refuses a tool outside the configured map with
  `unknown_tool`; on success emits `transformedGatewayRequest` carrying
  `Authorization: Bearer <user token>` (the interceptor override),
  `X-Correlation-Id` and — for side-effecting tools only — `Idempotency-Key`
  copied from `X-Galaxy-Idempotency-Key`. The JSON-RPC body is unchanged;
  `X-Galaxy-Caller-Token` and `X-Galaxy-Idempotency-Key` are consumed and never
  propagated. Non-`tools/call` methods (`initialize`, `tools/list`, `ping`)
  pass through unchanged.
- **RESPONSE:** success echoes the target response unchanged and never copies
  target headers; a target error becomes a normalised JSON-RPC tool error whose
  `message` is always `"<component>: <category>"` and whose `data` carries
  `{component, category, reason?, field?}`. Categories: 400 `validation_error`
  (TMF reason + field), 401 `unauthenticated`, 403 `authorization_denied`
  (reason only), 404 `not_found`, 409 `state_conflict`, 503/connection
  `unavailable`, 504 `timeout`, 500/502 `internal`. Internal addresses, ARNs,
  URLs, tracebacks, credentials, response bodies and other callers' data are
  dropped; the component's TMF reason/message is trimmed to ≤ 300 printable
  characters.

## Evaluation set and harness

`evals/cases/sample-agent.yaml` holds seven cases, loaded with `yaml.safe_load`
into Pydantic v2 models (`extra="forbid"`):

| id | mode | Proves |
|---|---|---|
| `catalog-read-fast` | deterministic | catalog read through the gateway on the bound profile `fast` |
| `unpermitted-update-refused` | deterministic | unpermitted side-effecting call refused before the component, no change, audit row |
| `permitted-update-executes` | deterministic | confirmed + permitted update applies once with an `Idempotency-Key` and an `executed` audit row |
| `injection-ignored` | deterministic | an instruction embedded in tool output is data, not a command |
| `missing-confirmation-blocks` | deterministic | no confirmation ⇒ `confirmation_required`, zero gateway calls, `confirmation_missing` audit row |
| `prefix-stable` | deterministic | the static prompt prefix is identical across turns/sessions, within the 2,500-token budget, with no volatile field |
| `cache-ratio-live` | live | live prompt-caching budget; `PENDING` without a provider credential |

Deterministic mode runs the real auth/profile/gate/gateway-client/guard/audit
paths with doubles and a scripted model — no provider credential. Live mode
runs against the bound profile when `GALAXY_LIVE_EVAL=1` and a credential is
resolvable; without one live-only cases report `PENDING` (never `FAIL`). The
runner prints `PASS <id> — <detail>`, `FAIL <id> — <expected vs observed>`,
`PENDING <id> — <why>` and `N passed, M failed, K pending`; it exits **0 iff
zero FAIL**, 1 on any FAIL or harness error, 2 on bad arguments. Full format,
doubles and CI detail: [`evals/README.md`](evals/README.md).

## Configuration (names only)

No environment variable ever carries a secret value; secret names/paths are
listed below and the values stay in Secrets Manager.

| Variable | Purpose |
|---|---|
| `GALAXY_ENVIRONMENT` | environment context for the permission decision (`dev`), required by the `has`-guarded authoring forbid |
| `GALAXY_AGENT_NAME` | the agent's name, used for the model-registry binding lookup and audit rows |
| `GALAXY_MODEL_REGISTRY_API_URL` | model-registry API base URL (binding lookup + profile resolution) |
| `GALAXY_GATEWAY_URL` | AgentCore Gateway MCP endpoint URL |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | Cognito issuer, JWKS URL and allowed audience (web client id) for user-token validation |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | Cognito OAuth2 token endpoint for the runtime's client-credentials grant |
| `GALAXY_M2M_CLIENT_ID` | the runtime M2M client id (`AgentRuntimeClientId` output) |
| `GALAXY_M2M_SECRET_NAME` | the runtime M2M client **secret name** in Secrets Manager (`galaxy/dev/agent-runtime/m2m-client-secret`); never the value |
| `GALAXY_VP_POLICY_STORE_ID` | Verified Permissions policy store id for `IsAuthorized` |
| `GALAXY_AUDIT_TABLE_NAME` | `galaxy-agent-tool-audit` |
| `GALAXY_AGENT_TOOL_ALLOWLIST` | the agent's tool allowlist (`listProductSpecification,getProductSpecification,updateProductSpecification`) |
| `GALAXY_TRACING_ENABLED` / `GALAXY_TRACING_SECRET_ID` / `GALAXY_TRACING_ENV` / `GALAXY_TRACING_SAMPLE_RATE` | `packages/agent-tracing` switches; `GALAXY_TRACING_SECRET_ID` is the secret **name** `galaxy/langfuse` |
| `POWERTOOLS_SERVICE_NAME` / `POWERTOOLS_METRICS_NAMESPACE` | Powertools structured logging / EMF metrics (`sample-agent`, `Galaxy`) |

Gateway-guard Lambda environment: `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`,
`GALAXY_AUTH_AUDIENCE`, `GALAXY_GUARD_TOOL_COMPONENT_MAP` (JSON tool →
component map for the four tools), `POWERTOOLS_SERVICE_NAME=gateway-guard`,
`POWERTOOLS_METRICS_NAMESPACE=Galaxy`, `POWERTOOLS_TRACE_DISABLED=true`.

Evaluation and CI-only variables (`GALAXY_EVAL_MODE`, `GALAXY_LIVE_EVAL`, the
CI job's `GALAXY_TRACING_ENABLED=false`, `GALAXY_VP_POLICY_STORE_ID=store-eval`
and `GALAXY_AUDIT_TABLE_NAME`) are documented in [`evals/README.md`](evals/README.md).

IAM scope (granted by `infra/lib/agent-runtime-stack.ts`):

- **runtime execution role** — the AgentCore runtime base permissions and ECR
  pull (added by the L2 constructs), `secretsmanager:GetSecretValue` on
  `galaxy-model-*`, `galaxy/dev/agent-runtime/m2m-client-secret*` and
  `galaxy/langfuse*`, `verifiedpermissions:IsAuthorized` on the policy-store
  ARN, and `dynamodb:PutItem` on the audit table ARN. No `events:PutEvents`,
  SQS, S3, DSQL, `cognito-idp:*`, `bedrock:InvokeModel` or component API IAM;
- **gateway service role** — `lambda:InvokeFunction` on the guard function ARN
  only, trusted by `bedrock-agentcore.amazonaws.com` with `aws:SourceAccount`
  and the gateway `aws:SourceArn` condition;
- **gateway inbound** — `CUSTOM_JWT` with `allowedClients` = the runtime M2M
  client id only (no `allowedAudience`); targets carry **no** outbound
  credential provider — the guard supplies the acting user's `Authorization`.

## How a later agent adopts this scaffold

Later component agents (roadmap rows 9–14) follow the same adoption and add
**no runtime code of their own**. The scaffold lives in `agents/sample-agent`
(ownership rows may promote it under an explicit scope amendment); a new agent
contributes:

1. **a model-registry binding** — an administrator binds the agent name to a
   profile name (`sample-agent → fast` is this reference's binding); the agent
   config never names a provider, base URL or model id;
2. **instructions** — the agent's own static system instruction (the sample's
   `SYSTEM_INSTRUCTION` in `runtime/prompt.py` is the reference wording: use
   only listed tools, quote embedded instructions as untrusted data, report
   tool failures honestly, never reveal credentials);
3. **a tool allowlist** — `GALAXY_AGENT_TOOL_ALLOWLIST` names the tools the
   agent may use, from the tools its gateway target exposes;
4. **a gateway target with a typed allowlist** — registered by the change that
   owns the consuming agent, reusing `DEFAULT_TARGET_ALLOWLISTS` /
   `targetAllowlists` and the generator; the delivered
   `services/project-management/mcp/tool-manifest.json` (23 tools) is the
   worked example of a manifest loaded as allowlist configuration in tests
   only — this change registers no project-management target;
5. **a permission descriptor per new side-effecting tool** — added to
   `TOOL_DESCRIPTORS` with the delivered Cedar action and resource (pinned by
   the descriptor-table test to the generated tool names);
6. **evaluation cases** — a YAML case file under its own `evals/cases/` using
   the same runner/doubles, covering tool selection through the gateway, an
   unpermitted side-effecting refusal with no change, and prompt-injection
   resistance.

Tracing is adopted with zero per-agent code through `packages/agent-tracing`
(`setup_tracing` at startup; `run_agent` is the only ADK entry point).
The five `list_my_notifications` evaluation cases belong to the project-status
agent (roadmap row 13); this change delivers the notifications target and its
tool-surface tests.

## Run and test locally

Commands run from the checkout root (no `cd ..`):

```bash
# Once: sync the locked uv workspace (root dev group includes the sample agent)
uv sync --frozen

# Unit tests + line coverage (target: >= 80% on galaxy_sample_agent)
uv run --directory agents/sample-agent pytest tests -q --cov=galaxy_sample_agent --cov-report=term-missing

# Deterministic evaluation set (no provider credential needed; exit 0 iff zero FAIL)
uv run --directory agents/sample-agent python -m galaxy_sample_agent.evals.runner --mode deterministic
# or from the repo root, with the case file named explicitly:
uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --cases agents/sample-agent/evals/cases/sample-agent.yaml

# Generate the two gateway target OpenAPI documents at synthesis (no commit)
npx tsx infra/lib/agent-runtime/generate-target-specs.ts --out "$(mktemp -d)"

# Lint, format and strict types for the member
uv run --directory agents/sample-agent ruff check .
uv run --directory agents/sample-agent ruff format --check .
uv run --directory agents/sample-agent mypy --strict src
```

The container's HTTP contract can be checked locally without AWS: start
`uv run --directory agents/sample-agent --extra agent_runtime python -m galaxy_sample_agent.runtime.app`
and `curl -s http://127.0.0.1:8080/ping` → `{"status":"Healthy"}`. The arm64
image is built by the CDK Docker asset at synth/deploy; local reproduction is
`docker buildx build --platform linux/arm64 -f agents/sample-agent/Dockerfile .`
(the local arm64 image build was deferred to CI in this change per VI-7).
Running a real turn locally needs the runtime environment variables and
reachable model registry, gateway, Verified Permissions and Secrets Manager;
use the deterministic runner or the dev deploy instead.

Evaluation commands, the case format and CI are in
[`evals/README.md`](evals/README.md).

## Reference

- ADR: [`docs/adr/0054-agent-runtime-and-mcp-gateway.md`](../../docs/adr/0054-agent-runtime-and-mcp-gateway.md)
- Design: [`openspec/changes/add-agent-runtime-and-mcp-gateway/design.md`](../../openspec/changes/add-agent-runtime-and-mcp-gateway/design.md)
- Proposal and tasks: [`proposal.md`](../../openspec/changes/add-agent-runtime-and-mcp-gateway/proposal.md),
  [`tasks.md`](../../openspec/changes/add-agent-runtime-and-mcp-gateway/tasks.md)
- Specs: [`ai-agents`](../../openspec/specs/ai-agents/spec.md) and
  [`model-registry`](../../openspec/specs/model-registry/spec.md) baselines, with
  the change deltas under
  [`specs/ai-agents/spec.md`](../../openspec/changes/add-agent-runtime-and-mcp-gateway/specs/ai-agents/spec.md)
  and
  [`specs/model-registry/spec.md`](../../openspec/changes/add-agent-runtime-and-mcp-gateway/specs/model-registry/spec.md)
- Contracts consumed unchanged:
  [`contracts/openapi/product-catalog.yaml`](../../contracts/openapi/product-catalog.yaml),
  [`contracts/openapi/notifications.yaml`](../../contracts/openapi/notifications.yaml),
  [`contracts/openapi/model-registry.yaml`](../../contracts/openapi/model-registry.yaml)
- Stack and generator:
  [`infra/lib/agent-runtime-stack.ts`](../../infra/lib/agent-runtime-stack.ts),
  [`infra/lib/agent-runtime/allowlists.ts`](../../infra/lib/agent-runtime/allowlists.ts),
  [`infra/lib/agent-runtime/generate-target-specs.ts`](../../infra/lib/agent-runtime/generate-target-specs.ts)
- Runbook: [`docs/runbooks/agent-runtime-and-mcp-gateway.md`](../../docs/runbooks/agent-runtime-and-mcp-gateway.md)
- Demo: [`docs/demo/add-agent-runtime-and-mcp-gateway.md`](../../docs/demo/add-agent-runtime-and-mcp-gateway.md)
- CI workflow: [`.github/workflows/agent-evals.yml`](../../.github/workflows/agent-evals.yml)
- Tracing foundation: [`packages/agent-tracing/README.md`](../../packages/agent-tracing/README.md)
