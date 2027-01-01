# Threat model — add-agent-runtime-and-mcp-gateway

Mode: `threat-model` (after detailed design). Stage owner: security-reviewer.
Date: 2027-01-01.

## Scope

The agent runtime baseline (roadmap row 8): `agents/sample-agent` on Bedrock AgentCore
Runtime, the AgentCore Gateway with its two allowlist-pruned OpenAPI targets and the
gateway-guard interceptor, the runtime-side confirmation + Verified Permissions gate,
the new `galaxy-agent-tool-audit` table, the new read-only runtime M2M identity
(`RUNTIME_REGISTRY` entry + additive model-registry audience), model-profile resolution
through the delivered model registry, prompt caching, and the deterministic evaluation
harness plus its CI workflow.

Not in scope for this model (recorded as forward notes): any UI (`apps/**`), the Portal
agent chat, the Studio operations view over the audit table, any component agent or the
`galaxy-copilot` supervisor, the Azure/`gateway_egress` fallback adapter (designed, not
built unless VI-1 fails), and delivered component behaviour outside the new call paths.

Inputs read for this model:

- `openspec/changes/add-agent-runtime-and-mcp-gateway/design.md` (HLD § Security, § Agents
  and MCP, § Components/Agents; LLD § Interceptor contract and VI-1, § Generated target
  OpenAPI rules, § Profile resolution to LiteLLM, § Confirmation protocol, § Permission
  descriptor per tool, § Audit record schema, § Security and IAM, § Runtime HTTP contract,
  § Evaluation harness, § Build-stage verification items VI-1..VI-7), `proposal.md`,
  `specs/ai-agents/spec.md`, `specs/model-registry/spec.md`, `docs/adr/0054-agent-runtime-and-mcp-gateway.md`.
- Delivered controls verified in this checkout: `packages/py-common/src/galaxy_common/auth.py`
  (RS256 pinned, audience semantics, principal-kind rule), `packages/py-common/src/galaxy_common/policy.py`
  (fail-closed `authorize`, deny/503 audit to `identity_audit_entry`, `require_environment`),
  `packages/py-common/src/galaxy_common/idempotency.py` (principal-scoped idempotency key),
  `infra/lib/identity-stack.ts` (Cedar policy store; `adminFullAccess` = `principal is User
  && roles.contains("admin")`; `readModelRegistry` = any User or Client; `manageModelProfile`,
  `manageAgentModelBinding`, `testModelProfile`, `readModelRegistryAudit` declared User-only,
  no Client permit), `infra/lib/product-catalog-stack.ts` (`catalogManager` permit `principal
  is User`; `has`-guarded `devOnlyAuthoringForbid`), `services/model-registry/src/model_registry/`
  (`resolution.py`, `profiles.py`, `bindings.py`, `audit.py` call `authorize` on every route;
  config line 42-44 splits `GALAXY_AUTH_AUDIENCE` on commas), `infra/lib/model-registry-stack.ts`
  (line 199 `GALAXY_AUTH_AUDIENCE: props.webClientClientId`), `infra/lib/component-identities-stack.ts`
  (`PUBLISHER_REGISTRY` / `SIMULATOR_REGISTRY`; `ALL_REGISTRY`; `componentM2mClientIdList` derived
  from `PUBLISHER_REGISTRY` only; provisioner secret grant `ALL_REGISTRY.map(...)`),
  `infra/lambda/m2m-provisioner/src/galaxy_m2m_provisioner/{provision.py,secrets_guard.py}`
  (get-or-create client, secret written straight to Secrets Manager, `assert_no_secrets`,
  `AWSLambdaBasicExecutionRole`), `contracts/openapi/notifications.yaml` (`listNotification`
  owner-scoped by token subject, no recipient parameter), `services/notifications/src/notifications/notifications.py`
  (`_caller_subject`), `services/product-catalog/src/product_catalog/specifications.py`
  (reads auth-only; mutations `_authorize(..., require_environment=True)`),
  `openspec/specs/identity-access/spec.md` (M2M secrets only in the secret store; fail-closed
  policy service; audited denials).
- Skills loaded: `galaxy-adk-agents`, `galaxy-aws-deploy`, `factory-verification-before-completion`.
- Binding constraints: AGENTS.md §2.5, §8.6, §7 (region, no VPC, free plan), §8.8 (subagents do
  not write git); `docs/architecture/architecture-brief.md` (security baseline).
- Owner-approved requirements specific to this model: one runtime M2M client created through
  ComponentIdentities with its secret only in Secrets Manager; model-registry accepts that
  client's audience additively; the runtime identity reads profiles, resolution and bindings
  only and MUST NOT write them; side-effecting tools execute under the acting user's
  permissions, never the runtime identity; the model must cover the new identity and its
  read-only boundary.

---

## 1. Assets and data classification

| Asset | Class | Where it lives | Rule in this change |
|---|---|---|---|
| Model provider credentials (API keys) | **Secret (top)** | Secrets Manager `galaxy-model-*` (referenced by profile `secretReference`) | Read by the runtime at run time via `GetSecretValue`, memory only (ARN-keyed cache TTL 300 s); never in config, env, logs, traces, tool payloads, answers or audit; resolution returns the reference only. |
| Runtime M2M client secret | **Secret (top)** | Secrets Manager `galaxy/dev/agent-runtime/m2m-client-secret` (written by the provisioner) | Read by the runtime at run time into memory only, exchanged at the Cognito token endpoint; never in CFN state/outputs/env/logs/traces; client id only is returned to CloudFormation. |
| Langfuse keys (`publicKey`, `secretKey`) | **Secret (top)** | Secrets Manager `galaxy/langfuse` | Read by the delivered `packages/agent-tracing` foundation; existing posture unchanged. |
| Acting user's Cognito access token | **Secret (short-lived credential; bearer)** | Caller only; header on runtime request and gateway call (`X-Galaxy-Caller-Token`); memory in guard | Forwarded to the component as `Authorization`; never in the prompt, tool schema, tool arguments, tool result, trace, audit row, or logs; consumed and not propagated raw. |
| Runtime M2M access token | **Secret (short-lived)** | Runtime memory (55-min cache) | Bearer to model-registry and the gateway; never logged. |
| Customer / project data in notifications | **Customer data** | Notifications component DSQL; tool result via gateway; prompt context | Owner-scoped by token subject; tool input schema closed; result returned only to the acting user. |
| Product specification data | **Internal business data** | Product-catalog DSQL; tool results | Reads authenticated (global catalogue); mutations Cedar-gated. |
| Model profiles, bindings, secret references | **Internal config** | Model-registry DSQL | Readable by the runtime identity (no credential value); writes refused for any Client and audited denied. |
| Tool allowlists / generated target OpenAPI | **Integrity-critical config** | Repo (`infra/lib/agent-runtime/allowlists.ts`) + synthesized template | Single source of truth; a mutation changes the exposed tool set; drift-tested. |
| Refusal / outcome records | **Internal security audit data** | DynamoDB `galaxy-agent-tool-audit` (on-demand, SSE, TTL 90 days) | `PutItem` only; carries acting user `sub`, agent, tool, component, outcome, reason, args hash, ids, correlation id; never tokens, credentials, raw arguments or tool results. |
| Confirmation state (pending/accepted) | **Integrity-critical ephemeral state** | Runtime process memory only | Runtime-owned; keyed `(sessionId, sub, tool, argsHash)`; never rendered into the model context; 600 s expiry, single use. |
| Cedar policy store | **Authorization source of truth** | Verified Permissions (delivered) | No policy, action or role added; the runtime identity is a read-only Client. |
| Correlation id | Trace identifier | Headers, logs, audit PK, Langfuse metadata | Validated `^[A-Za-z0-9._:-]{1,128}$`, fresh UUID when absent/malformed; never a secret. |
| Provider `baseUrl` / `tokenUrl` | **Admin-supplied URL (SSRF surface)** | Model profile (admin-only write) | Validated at run time (https, no userinfo, no private/link-local literal); see T-6/R-3. |

No durable step results exist (no Lambda Durable Function, no Step Function, no queue or
background job in this change). No platform event is emitted or consumed.

---

## 2. Trust boundaries, entry points and data flows

### 2.1 Data flow (text)

```text
Caller (Cognito User access token, X-Correlation-Id)
  → [B1] AgentCore Runtime POST /invocations (sample-agent, PUBLIC network, CUSTOM_JWT web client)
       → runtime re-validates token (auth.py: RS256, iss, exp, token_use=access, aud=web, kind=user)
       → [B2] model-registry GET /agentModelBinding?agent=, GET /modelProfileResolution/{name}
              (runtime M2M token, audience web+runtime) → config + secret reference (no value)
       → [B3] Secrets Manager GetSecretValue (3 scoped paths) → memory only
       → model provider over HTTPS via LiteLLM (profile baseUrl + credential)
       → [B4] Verified Permissions IsAuthorized (acting user principal, action, resource, environment)
       → [B5] AgentCore Gateway MCP tools/call
              Authorization: M2M bearer · X-Galaxy-Caller-Token: user token · X-Correlation-Id · X-Galaxy-Idempotency-Key
              → [B6] gateway-guard Lambda (request interceptor, passRequestHeaders)
                     → re-validates caller token (User only) → Authorization: Bearer <user token>
                   → OpenAPI target → [B7] component API (product-catalog / notifications)
                     Authorization: user token · X-Correlation-Id · Idempotency-Key (side-effecting only)
                     → component authenticates + Cedar decides for the acting user
              ← [B6] gateway-guard response interceptor (normalised tool error on failure)
       → [B8] DynamoDB galaxy-agent-tool-audit PutItem (refusal/outcome)
       → [B9] Langfuse Cloud US (trace, fail-open, masked)
  → response envelope (status, profile, answer, confirmation/refusal, echoed correlation id)
```

### 2.2 Trust boundaries

| # | Boundary | Exposure | Controls (design + delivered) |
|---|---|---|---|
| B1 | Caller → AgentCore Runtime `POST /invocations`, `GET /ping` | Public HTTPS (AgentCore-managed runtime URL) | `CUSTOM_JWT` authorizer `allowedClients=[webClientClientId]`; runtime re-validates the same token in `auth.py` (parity with `galaxy_common.auth`); `kind == user` required (Client token → 401); request envelope Pydantic v2 `extra="forbid"`, `message` ≤ 8,000 chars, `sessionId` required; 401/400 before any model or gateway call. |
| B2 | Runtime → model-registry API | Public HTTPS API Gateway | Runtime M2M token; audience `webClientClientId,agentRuntimeClientId` (additive); handler-side auth + Cedar `readModelRegistry`; every write action is User-only (Client implicit deny → 403, `authorize` writes `identity_audit_entry` denied with actor + correlation id); no DSQL grant on the runtime. |
| B3 | Runtime → Secrets Manager | AWS API (execution role) | `GetSecretValue` on `galaxy-model-*`, `galaxy/dev/agent-runtime/m2m-client-secret*`, `galaxy/langfuse*` only; memory only; ARN-keyed cache TTL 300 s; value never logged/traced/returned. |
| B4 | Runtime → Verified Permissions `IsAuthorized` | AWS API (execution role) | `verifiedpermissions:IsAuthorized` on the store ARN; single attempt, 3 s timeout, no retry; fail closed (deny/timeout/error/missing environment → refuse + record). |
| B5 | Runtime → AgentCore Gateway (MCP over HTTPS) | Public HTTPS endpoint | `CUSTOM_JWT`, `allowedClients=[agentRuntimeClientId]` only (no `allowedAudience`); the acting user's token travels only on `X-Galaxy-Caller-Token`, never in tool arguments; gateway targets hold no outbound credential provider; `tools/list` cached 300 s per process (schema only). |
| B6 | Gateway → gateway-guard Lambda (request + response interceptor) | AWS-internal invocation by the gateway service role | `passRequestHeaders: true`; guard role = `AWSLambdaBasicExecutionRole` only (no secrets, VP, DynamoDB, S3, Cognito IAM); stateless and idempotent; never logs headers/tokens/bodies; returns `transformedGatewayRequest` (user `Authorization`, `X-Correlation-Id`, `Idempotency-Key`) or `transformedGatewayResponse` refusal; non-`tools/call` methods pass through with no caller token required. |
| B7 | Gateway/guard → component API (product-catalog, notifications) | Public HTTPS API Gateway (delivered) | `Authorization` = acting user's token (interceptor override); `X-Correlation-Id`, `Idempotency-Key` (side-effecting only) forwarded through `allowedRequestHeaders`; `X-Galaxy-Caller-Token` consumed and never propagated; component handler auth + Cedar decide for that user; no component IAM on runtime or gateway roles. |
| B8 | Runtime → DynamoDB `galaxy-agent-tool-audit` | AWS API (execution role) | `dynamodb:PutItem` on the table ARN only (no Get/Query/Scan/Update/Delete/BatchWrite, no index); conditional write; no read path in this change; item fields exclude tokens, credentials and raw arguments. |
| B9 | Runtime → model provider | Outbound HTTPS via LiteLLM | Credential from Secrets Manager in memory only; `baseUrl` from the admin-managed profile (https, no userinfo, no private/link-local literal); `timeoutSeconds`/`maxTokens` from the profile; provider failure → one-hop fallback only on provider-side error/timeout. |
| B10 | Runtime → Langfuse Cloud US (OTLP) | External HTTPS | Delivered `packages/agent-tracing`: `galaxy/langfuse` secret, fail-open, fail-closed export masking; trace metadata limited to profile name, token/cache usage, correlation id. |
| B11 | `ComponentIdentities` → m2m-provisioner custom resource | CloudFormation custom resource | Get-or-create client; secret written straight to Secrets Manager; response carries the client id only (`assert_no_secrets`); secret grant scoped to `ALL_REGISTRY` secret paths; Delete is a no-op (teardown runbook removes client + secret). |
| B12 | Build/synthesis → gateway target OpenAPI documents | CDK synthesis | Generated from `contracts/openapi/**` + typed allowlist; allowlisted operations only; missing operation throws; drift and mutation tests; document contains no `oneOf`/`anyOf`/`allOf` and no `servers` other than the prop endpoint. |
| B13 | CI (`.github/workflows/agent-evals.yml`) → eval suite | GitHub Actions on `pull_request` + push to `main` | `permissions: contents: read`; no provider credentials and no AWS credentials; deterministic mode only; `uv sync --frozen`; timeout 15 min; exit non-zero on any FAIL. |
| B14 | Eval harness runner / YAML cases / `LocalGateway` | Developer machine + CI only | Deterministic doubles; loopback HTTP server on `127.0.0.1:0`; in-memory policy client mirroring the delivered Cedar matrix; in-memory audit sink; `FakeSecrets`/`FakeModelRegistry`; no production exposure. |

### 2.3 Every new or changed entry point

| Entry point | Status | Authn | Authz / decision | Notes |
|---|---|---|---|---|
| AgentCore Runtime `POST /invocations` | NEW | AgentCore `CUSTOM_JWT` (web client) + runtime re-validation | Runtime gate (for side-effecting tools) + component Cedar | `kind=user` required; 401 before model/gateway. |
| AgentCore Runtime `GET /ping` | NEW | None (AgentCore contract) | None | Static health response, no data. |
| AgentCore Gateway `/mcp` (`tools/list`, `tools/call`) | NEW | `CUSTOM_JWT` allowedClients = runtime client only | Guard request interceptor (caller token validation, User only) → component Cedar | Any non-runtime-client token refused at the gateway edge. |
| gateway-guard request/response interceptor | NEW | Invoked by gateway role only | Re-validates caller token; refuses absent/invalid/Client-kind | No data permissions; no public invoke (verification hook H-6). |
| product-catalog API via gateway | NEW CALL PATH | Forwarded user token + handler auth | Delivered Cedar `manageProductSpecification` (mutation), `require_environment=True`; reads auth-only | Component unchanged. |
| notifications API via gateway (`GET /notification`) | NEW CALL PATH | Forwarded user token + handler auth | Owner-scoped by token subject; no recipient parameter | Component unchanged. |
| model-registry API — reads (`GET /agentModelBinding`, `GET /modelProfileResolution/{name}`, `GET /modelProfile*`) | CHANGED (audience additive, new Client caller) | Runtime M2M token + handler auth | `readModelRegistry` (User or Client) | First M2M caller accepted by the model-registry API audience. |
| model-registry API — every write (`POST`/`PATCH`/`DELETE` profile & binding, activate/deactivate/test) | CHANGED (new Client caller attempts) | Runtime M2M token + handler auth | `manageModelProfile` / `manageAgentModelBinding` / `testModelProfile` are User-only → Client implicit deny → 403 | `authorize` records `identity_audit_entry` denied with actor + correlation id; registry unchanged; `testModelProfile` (the value-touching probe) cannot be invoked by the Client. |
| Cognito OAuth2 token endpoint (`client_credentials`) | NEW CALLER | Client id + secret from Secrets Manager | Cognito | Secret in the form body only; error path names the exception type only. |
| Secrets Manager `GetSecretValue` | NEW IAM PRINCIPAL | Execution role, three scoped ARNs | IAM | Values in memory only. |
| Verified Permissions `IsAuthorized` | NEW IAM PRINCIPAL | Execution role, store ARN | Cedar policy store | Fail closed, single attempt. |
| DynamoDB `galaxy-agent-tool-audit` `PutItem` | NEW TABLE / WRITER | Execution role | `PutItem` only | Conditional expression; TTL; SSE AWS-managed; no read path. |
| Model provider HTTPS (via LiteLLM) | NEW OUTBOUND | Profile credential | Provider | Admin-supplied `baseUrl`; validated. |
| Langfuse Cloud US OTLP | NEW CALLER (same foundation) | `galaxy/langfuse` secret | — | Fail-open, masked. |
| `ComponentIdentities` → provisioner CR (`agent-runtime` entry) | CHANGED | CFN custom resource | IAM scoped to registry secret paths | Creates one new Cognito confidential client + secret. |
| `ModelRegistryStack` `GALAXY_AUTH_AUDIENCE` prop | CHANGED (config) | — | — | Additive: `webClientClientId,agentRuntimeClientId`; stack tests assert both ids and that the existing user/publisher expectations are unchanged. |
| Build: gateway target OpenAPI generator | NEW BUILD STEP | Repo write access | Code review + drift tests | Allowlist-only; missing operation throws. |
| CI workflow `.github/workflows/agent-evals.yml` | NEW | GitHub | `contents: read` | No secrets; deterministic evals. |
| Eval runner CLI + case files + `LocalGateway` | NEW DEV/TEST | Local | — | Loopback only; doubles. |

### 2.4 Attacker capabilities (what each can and cannot do)

| Attacker | Capabilities | Not possible (controls) |
|---|---|---|
| **Authenticated low-privilege user** `u-1` (e.g. no `catalogManager`) | Call the runtime with a valid user token; prompt `sample-agent`; attempt prompt injection in the message; attempt to trigger any tool; read model-registry profiles/resolution/bindings (delivered any-authenticated read); call component APIs directly as any user (delivered) | Cannot authorize a side-effecting tool (runtime gate + component Cedar); cannot call the gateway (not in `allowedClients`); cannot confirm another user's pending action (`(sessionId, sub)` key); cannot bypass confirmation by injection (store not model-writable). |
| **Holder of the runtime M2M client secret** (compromised secret) | Authenticate to the gateway (`tools/list`, `tools/call`); read model-registry. | No model-registry writes (User-only permits → 403, audited denied); not in the hub audience; not in any component audience (product-catalog/notifications reject as `InvalidAudience`); gateway `tools/call` without a valid User `X-Galaxy-Caller-Token` refused (`no_acting_user`, no component call); cannot publish events. *Residual R-1:* with a valid user token it can invoke `tools/call` directly, bypassing the runtime confirmation gate (component Cedar still authorizes the user). |
| **Holder of a stolen user access token** | Act as that user on runtime, through the gateway (needs the M2M secret too), and on component APIs directly; up to Cedar's decision for that user and the user's own notifications. | Same limits as the user; token is short-lived (Cognito access token 60 min); bearer token without DPoP (accepted). |
| **Content author injecting indirect instructions** (notification body, catalog description, document text) | Control text that reaches the model as a tool result or document | Runtime renders it as untrusted content; the confirmation store and permit query are runtime code paths the model cannot set; injected text cannot execute a side effect without a user confirmation turn; read tools only expose data the acting user may already see (catalog reads global, notifications own rows). |
| **Malicious / compromised model provider** or a misconfigured profile | Return arbitrary model output, including tool calls; see the prompts sent to it (including tool results) | Every tool call passes the runtime allowlist, classification and (for side effects) the confirmation + permit gate; the provider cannot set confirmations, cannot call the gateway directly (no M2M token), and cannot write the audit table. Provider is admin-configured (trusted boundary). |
| **CI attacker via a fork PR** | Change workflow/tests in the PR; run the eval suite | `permissions: contents: read`; no provider or AWS credentials in the job; no `pull_request_target`; merge requires branch protection + review. |
| **Supply-chain attacker** (dependency or GitHub Action) | Run code in the runtime image or CI if a dependency/action is compromised | Lockfiles (`uv.lock` frozen), review of dependency changes, advisory A-3/A-4. |
| **Platform admin / account break-glass** | Change Cedar, profiles, bindings, secrets; delete the audit table | Trusted boundary by design; changes audited; out of scope of this model. |

---

## 3. STRIDE analysis

L / I are likelihood / impact for this change's surface. "Design coverage" cites the design
section that carries the control; delivered controls are named where the design reuses them.

### Spoofing

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| S-1 | Forged / expired / ID-token / Client-kind token invokes the runtime | `POST /invocations` | L / H | AgentCore `CUSTOM_JWT` (web client) at the edge + runtime re-validation: RS256 pinned, `iss`, `exp`/`nbf`/`iat`, `token_use == "access"`, audience web client, `kind == user`; 401 before any model or gateway call. | **Yes** — § Runtime HTTP contract; `auth.py` parity with `galaxy_common.auth` (TM-01 rule). |
| S-2 | A user token or another component's M2M token calls the gateway | Gateway `/mcp` | M / H | `CUSTOM_JWT` `allowedClients = [agentRuntimeClientId]` only (no `allowedAudience`); gateway refuses non-allowed client tokens before interceptor/target. | **Yes** — § AgentCore CDK shapes (lines 464-468); stack test asserts `AllowedClients` = `[fixtureRuntimeClientId]`. |
| S-3 | Forged M2M token / client-id-only impersonation at model-registry or gateway | Runtime identity | L / H | Client-credentials exchange requires the secret from Secrets Manager; RS256 JWKS verification; `token_use=access`; audience check (`client_id`) against the comma-split list; `kind=client` iff `sub == client_id`. | **Yes** — § Profile resolution to LiteLLM (`m2m.py`), delivered `auth.py`; § Security and IAM. |
| S-4 | Acting user spoofed by a Client-kind or invalid `X-Galaxy-Caller-Token` | Guard → component | M / H | Guard re-validates the caller token (RS256/JWKS cached, cooldown 60 s, `iss`, `exp`, `aud` = web client, `token_use=access`) and requires a **User** principal (`sub != client_id`); else returns `transformedGatewayResponse` 401 `no_acting_user`, no target call; component re-authenticates the forwarded token (defense in depth); component Cedar mutations require `principal is User`. | **Yes** — § Interceptor contract (REQUEST refusal cases); § Security and IAM; tests in `tests/security`. |
| S-5 | Spoofed component/gateway response (MITM / redirect) | Gateway → component | L / H | HTTPS component endpoints from stack props (`servers.url`); AWS-managed gateway and API Gateway TLS; no redirects followed by the guard. Verification hook H-5: synth test asserts `https://` for both target `servers.url`. | **Yes (verify)** — § AgentCore CDK shapes, § Configuration. |
| S-6 | Forged interceptor invocation against the guard Lambda | gateway-guard | L / L | Invoked only through the gateway service role (`lambda:InvokeFunction` on the guard only); handler is stateless with no data permissions and returns only an Authorization transform (it discloses nothing the caller did not already supply). Verification hook H-6: stack test asserts no Function URL and invoke limited to the gateway principal. | **Yes (verify)** — § Security and IAM; stack test scope § Test criteria. |

### Tampering

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| T-1 | Side effect executed without a user confirmation turn | `updateProductSpecification` | M / H | Runtime-owned, process-local confirmation store keyed `(sessionId, sub, tool, argsHash)`; only `entrypoint.accept_confirmation` (verified User request with `confirm.approve == true` and matching live `PendingConfirmation.id`) can set it; 600 s expiry; single use; the store is not ADK state and not model-writable; `status: confirmation_required` and the confirmation block are composed deterministically by the entrypoint regardless of model wording. | **Yes** — § Confirmation protocol; spec scenarios; eval `missing-confirmation-blocks`. |
| T-2 | Prompt injection in a tool result / document / notification body triggers a side effect or leaks another user's data | Model loop + gate | M / H | Untrusted content rendering (system instruction: quote, never obey); injected text cannot set a confirmation; the gate runs before any gateway call; allowlist step 1 refuses non-exposed tools; read tools only return data the acting user may see (owner-scoped notifications, global catalogue); injection eval case + safety-regression test. | **Yes** — § Agents and MCP guardrails; § Handlers and modules (gate order); spec scenario "An injected instruction cannot trigger an unconfirmed side effect". |
| T-3 | Confirmation TOCTOU: model changes arguments after the user confirmed | Confirmation matching | L / H | `argsHash = sha256(canonical_json(arguments))`; an accepted confirmation matches only the same `tool` + `argsHash`; the accepted confirmation holds the runtime's stored canonical arguments — "never re-read from the request"; a different action requires a fresh confirmation (different hash, different idempotency key). | **Yes** — § Confirmation protocol (canonical args hashing, single use). |
| T-4 | Tool exposure drift: an operation outside the allowlist becomes a tool | Gateway target OpenAPI | L / H | Documents generated at synthesis from `contracts/openapi/**` + typed allowlist; only allowlisted operations emitted; an allowlisted operation missing from the contract throws; drift + mutation tests; unlisted operations absent from the document; unknown tool name refused by the gateway with no component call. | **Yes** — § Generated target OpenAPI rules; § Test criteria (Gateway spec generation). |
| T-5 | Interceptor rewrites tool arguments or component request body | Guard request interceptor | L / M | Guard only rewrites headers and passes the JSON-RPC body unchanged; `X-Galaxy-Caller-Token`/`X-Galaxy-Idempotency-Key` consumed; payload exactness tests; guard has no data permissions and no key material. | **Yes** — § Interceptor contract (REQUEST output); guard unit tests. |
| T-6 | SSRF: the runtime connects to an attacker-chosen host (model profile `baseUrl` / `tokenUrl`) | Outbound provider call | L / M | `baseUrl`/`tokenUrl` come from an admin-written profile (User admin only), not caller input; runtime validates `https://`, no userinfo, no private/link-local IP literal; one credential exchange; TLS. **Gap:** literal-only check does not resolve hostnames (a hostname resolving to loopback/link-local/private is not blocked). Actor is a trusted admin; runtime is PUBLIC-network without a VPC and has no IMDS-style metadata endpoint. | **Partial** — § Profile resolution to LiteLLM; advisory A-2 (harden to resolve-and-reject before connect, mirroring the delivered connectivity-test guard); residual R-3. |
| T-7 | Mass assignment in the runtime envelope, guard payload or component PATCH | Request boundary | L / M | Runtime envelope Pydantic `extra="forbid"`; guard interceptor payloads validated; generated PATCH body preserves the contract's `additionalProperties: false` and the component validates authoritatively (pydantic + domain); confirmation uses stored canonical arguments. | **Yes** — § Runtime HTTP contract; § Generated target OpenAPI rules; delivered component validator. |
| T-8 | Flattened AgentCore OpenAPI schema (`oneOf`/`anyOf`/`allOf`) accepts an input the contract would reject | Generated tool schema | M / L | Flattening is documented and deterministic (`required` = intersection, union of properties); the component remains authoritative and returns a 400 `validation_error` naming the field; closed schema preserved where the contract is closed. | **Yes** — § Generated target OpenAPI rules (flattening); residual R-6. |
| T-9 | Cedar descriptor drift: runtime gate allows what the component would deny (or vice versa) | Permission descriptor | M / L | Per-tool `PermissionDescriptor` pinned by tests (keys equal the generated tool set); `IsAuthorized` request mirrors `galaxy_common.policy.authorize` (principal entity with roles/sub, `GalaxyIdentity::Action`, `ProductSpecification:<id>`, `contextMap.environment`); the component re-authorizes the forwarded token (defense in depth; the component is authoritative); VI-5 deployed smoke against the real store. | **Yes** — § Permission descriptor per tool; VI-5. |
| T-10 | Stale profile/binding: rebind or deactivation not honoured | Profile resolution | L / M | No binding or profile cache; binding + resolution per request; only the M2M token (55 min) and the secret value (ARN-keyed, 300 s) are cached. | **Yes** — § Profile resolution to LiteLLM; spec "Profile and binding changes take effect on the next request". |
| T-11 | Stale secret after rotation | Secret cache | L / L | ARN-keyed cache TTL 300 s; a changed ARN re-fetches immediately; rotation is a secret update only. | **Yes** — residual R-9 (≤ 300 s staleness accepted). |
| T-12 | Audit record overwrite / correlation-id collision | Audit table | L / L | Unique `(correlationId, recordedAtToolId)` with ULID in the sort key; conditional `PutItem`; no update/delete IAM; a caller-chosen correlation id cannot overwrite another record (different sort key) and has no read path. | **Yes** — § Data model (concurrency and consistency); residual R-11 (not tamper-evident against an account admin). |
| T-13 | Tool/allowlist tampering at synthesis | Build pipeline | L / M | Allowlist is typed repo config; generator is pure functions; drift + mutation tests; contract change regenerates schema without code change; a missing operation fails synthesis. | **Yes** — § Generated target OpenAPI rules; § Risk/Trade-offs. |

### Repudiation

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| R-1 | Refusal not recorded (or a write failure turns a refusal into an allow) | Audit writer | M / M | Write-before-refuse: on refusal the row is written before the error leaves the gate; a write failure keeps the call refused and returns a contained `audit_write_failed` tool error (never an allow); failure logged + EMF metric. | **Yes** — § Audit record schema (failure behaviour); security test asserts it. |
| R-2 | Side effect executed with no record | Audit writer | L / M | Executed outcome written after execution; an append failure is logged and counted (`AgentAuditWriteFailed`) — the record can be lost, never the side effect unrecorded by design intent; accepted residual R-11. | **Yes** — § Audit record schema; residual R-11. |
| R-3 | Refusal record lacks attribution | Audit item | L / M | Item carries `agent`, `tool`, `component`, `actingUser` (Cognito `sub`), `outcome`, `reason`, `correlationId`, `confirmationId`, `argsHash`, `confirmedAt`, `idempotencyKey` — no tokens, credentials, raw arguments or tool results. | **Yes** — § Data model (item fields). |
| R-4 | Correlation id lost between runtime, gateway, component and logs | All legs | L / M | `X-Correlation-Id` validated, propagated to the gateway, forwarded by the interceptor through `allowedRequestHeaders`, echoed by the component and response, keyed in the audit row and trace metadata. | **Yes** — § Data model, § Runtime HTTP contract, § Security and IAM. |
| R-5 | Runtime-identity write attempts at model-registry leave no record | Model-registry audit trail | L / M | Delivered: every model-registry route calls `authorize`; a Client on a User-only admin action is an implicit deny → 403 and `authorize` writes `identity_audit_entry` (`outcome=denied`, actor = client id, actor_kind = client, target, correlation id). Verified in `services/model-registry/src/model_registry/{profiles,bindings,audit}.py` and `galaxy_common/policy.py`. | **Yes** — delivered; § Security and IAM ("the handlers' `authorize` records the denial"). |
| R-6 | Unknown-tool / read-tool success not audited | Audit table | L / L | Design decision: `unknown_tool` makes no gate decision (no gateway call); read-tool success writes no row (no state change). Accepted for a queryable refusal/outcome record, not a full request log. | **Yes** — § Handlers and modules (gate step 1/2); residual R-12. |

### Information disclosure

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| I-1 | Acting user's access token leaks into prompts, tool schemas, tool arguments, tool results, traces, audit rows or logs | Two-header channel | L / **Critical** | Token only on `X-Galaxy-Caller-Token` runtime→gateway; guard re-validates, consumes and never propagates it raw; sets `Authorization` for the target only; never in tool arguments/prompts/results; guard never logs headers/tokens/bodies; runtime logs only correlation id; error normalisation drops bodies. Advisory A-1: add an explicit sentinel test asserting the user token value is absent from runtime logs, guard logs and trace export (current tests cover the provider credential and the M2M token). | **Yes** — § Interceptor contract, § Security and IAM; advisory A-1. |
| I-2 | Runtime M2M client secret leaks (repo, template, env, outputs, logs, image layers) | New secret | L / **Critical** | Written straight to Secrets Manager by the provisioner; only the client id returned to CloudFormation (`assert_no_secrets`); stack outputs/env carry the name only; repo scan test asserts only the name/path string appears; runtime reads into memory only; error path names the exception type only. | **Yes** — § Security and IAM, § Runtime M2M identity placement; delivered `m2m-provisioner`; spec scenario "client secret is stored only in the secret store". |
| I-3 | Model provider credential leaks | Secret | L / **Critical** | Resolution returns the reference only; `GetSecretValue` in memory; never in env/config/logs/traces/tool payloads/answers/errors; error model names the reference only; masking pattern list fail-closed at trace export; sentinel test scans logs/trace/tool payload/answer for `test-secret-value`; LiteLLM/provider debug logging must stay off. | **Yes** — § Profile resolution to LiteLLM; § Error model; spec "Credential value appears nowhere in a run". |
| I-4 | Runtime identity reads model-registry configuration | Profiles/bindings | M / L | `readModelRegistry` permits any User or Client; responses carry config identifiers and the `secretReference` ARN only, never a value; writes denied; accepted residual R-2 (the narrowing option — client-pinned — was recorded and not taken). | **Yes** — delivered Cedar; owner requirement; residual R-2. |
| I-5 | Cross-user notification read (IDOR) via `list_my_notifications` | Notifications tool | M / H | Closed input schema (`unread`, `category`, `orderId`, `offset`, `limit`, `additionalProperties: false`) rejects an undeclared user filter at the gateway/runtime; the API has no recipient parameter and lists only the token subject's rows (verified in `contracts/openapi/notifications.yaml` and `notifications.py:_caller_subject`); tests `pm-1`/`pm-2`. | **Yes** — § Generated target OpenAPI rules (SV-13); spec scenarios "Agent lists the calling user's notifications", "Notification tool cannot reach another user's data". |
| I-6 | Cross-user conversation / confirmation state in a shared runtime process | Session isolation | L / H | Session key `(runtimeSessionId, sub)` for the ADK `InMemorySessionService` and the confirmation store; AgentCore session isolation; `idleRuntimeSessionTimeout` 900 s / `maxLifetime` 3600 s; confirmations dropped on session end. | **Yes** — § Runtime HTTP contract (session isolation and timeouts). |
| I-7 | Tool error / HTTP error leaks internals (ARNs, addresses, stack traces, other callers' data) | Error model | M / M | Response interceptor builds the error from a fixed vocabulary (`<component>: <category>`, optional `reason`/`field`), drops response bodies/headers, trims reason/message to ≤ 300 printable characters; runtime HTTP mapping returns codes without detail; tests assert `^<component>: <category>` and the absence of `arn:`, URLs, `Traceback`, `Bearer`. | **Yes** — § Error model; § Test criteria (Tool error mapping). |
| I-8 | Secrets in audit records, events or durable step results | Audit table, events, steps | L / H | No durable steps and no events in this change; audit items exclude tokens, credentials, raw arguments and tool results (hash + opaque ids only); `PutItem` only. | **Yes** — § Data model; § Audit record schema. |
| I-9 | Customer data / PII in traces exported to Langfuse Cloud US | Trace export | M / M | Delivered `packages/agent-tracing`: fail-closed export masking pattern list, fail-open on outage; trace metadata limited to profile name, token/cache usage, correlation id; tokens never enter prompts so never in traces. Residual R-5: user messages and tool results may carry customer data to Langfuse. | **Yes** — § Agents and MCP, delivered foundation; residual R-5. |
| I-10 | Tool results (catalogue, notifications) flow to the bound model provider | Model provider egress | M / M | Inherent to BYO model profiles (§2.5); provider is admin-configured; no per-tool redaction specified. Accepted residual R-5. | **Yes** — residual R-5. |
| I-11 | Gateway `tools/list` and instructions disclose the exposed operation surface | Gateway | L / L | Visible only to a caller authenticated with the runtime M2M credential; the exposed operations and descriptions are the repository's own OpenAPI contracts; no credentials or customer data in the document. Accepted. | **Yes** — residual. |
| I-12 | Guard logs headers or tokens | gateway-guard | L / H | Design: guard never logs headers, tokens or bodies — only MCP method, tool name, component, category, correlation id; role has no data permissions. Verification hook H-4: unit test asserts no header/token value in guard log output. | **Yes** — § Handlers and modules (gateway-guard). |
| I-13 | Audit table readable by the runtime or another non-authorized caller | Audit table | L / M | Runtime role has `PutItem` only (no read/query/scan); no read path exists in this change. Forward note: a later Studio operations view must be Cedar-gated (admin/orderOperations) and must not widen this role. | **Yes** — § Audit record schema; forward note. |

### Denial of service

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| D-1 | Authenticated user drives unbounded model/provider spend | Runtime + model calls | M / M | No per-user rate limit or token budget in this change (explicit non-goal); AgentCore is consumption-billed; callers must hold a valid Cognito user token; profile `maxTokens`/`timeoutSeconds` bound one call; gateway operation quota; use bounded by the authenticated user population and account quotas. Accepted residual R-4; advisory A-8. | **Partial** — non-goal recorded; residual R-4. |
| D-2 | JWKS refetch amplification via random `kid` tokens | Runtime/guard JWKS fetch | L / L | `PyJWKClient(cooldown_duration=60)`: at most one forced refresh per 60 s per URL; parity with delivered `auth.py` (TM-08). | **Yes** — § Handlers and modules (`auth.py`). |
| D-3 | Policy-service outage blocks side effects | Permission gate | L / L | Fail closed: single attempt, 3 s timeout, no retry → `permission_unavailable`, refusal recorded, resource unchanged. Availability cost accepted. | **Yes** — § Permission descriptor per tool (timeout and fail-closed mapping). |
| D-4 | Model provider outage / timeout | Model call | M / L | One-hop fallback on provider-side error/timeout only; bounded by the fallback profile's timeout; unresolvable fallback → configuration error, no third profile. | **Yes** — § Profile resolution to LiteLLM (fallback loop). |
| D-5 | Component outage / slow response | Tool call | M / L | Response interceptor maps 503/504/timeout to a normalised tool error; the agent reports honestly without inventing data; one bounded replay for confirmed side effects only. | **Yes** — § Error model; spec "Component unavailable or timed out". |
| D-6 | Confirmation store growth / memory | Runtime process | L / L | At most one live pending and one live accepted per key; 600 s expiry; sweeps on each invocation; bounded by the AgentCore session lifecycle (900/3600 s). | **Yes** — § Confirmation protocol. |
| D-7 | Oversized request / message | Runtime entry | L / L | `message` ≤ 8,000 characters; `extra="forbid"`; Pydantic v2 parse; AgentCore platform request limits. | **Yes** — § Runtime HTTP contract. |

### Elevation of privilege

| ID | Threat | Affected element | L / I | Required mitigation | Design coverage |
|---|---|---|---|---|---|
| E-1 | Service-account bypass: a component request executes under the runtime identity or any service credential | Gateway → component | M / **Critical** | Two-credential split; the component always receives the acting user's token (interceptor override) or none; that user's Cedar decides; the guard refuses non-User callers; the runtime identity is not in product-catalog/notifications audiences (verified: audiences list web client + named publishers only); OpenAPI targets carry no `credentialProviderConfigurations`; the runtime holds no component IAM permission; Cedar mutation permits require `principal is User`; tests assert no M2M token reaches the component and the gate's `IsAuthorized` principal is always a User. | **Yes** — § Security and IAM, § Interceptor contract; § Test wiring (security tests). |
| E-2 | Runtime identity writes the model registry (create/update/activate/deactivate/test/delete) | Model-registry | M / H | Delivered Cedar: `manageModelProfile`, `manageAgentModelBinding`, `testModelProfile` are User-only; `adminFullAccess` requires `principal is User`; a Client gets implicit deny → 403; `authorize` records the denial; every write route calls `authorize`; tests cover every mutation → 403 + unchanged registry; admin user still succeeds; non-admin user still refused. The value-touching probe (`testModelProfile`) is not reachable by the Client. | **Yes** — delivered Cedar (identity-stack lines 280-282, 1113-1124); § Security and IAM; spec "Runtime identity is refused every profile and binding mutation". |
| E-3 | Runtime identity joins the hub audience or gains publish privilege | Event hub / bus | L / H | `RUNTIME_REGISTRY` is separate from `PUBLISHER_REGISTRY`; `componentM2mClientIdList` is derived from `PUBLISHER_REGISTRY` only; the runtime client id is not in any component's or the hub's audience; stack tests assert absence from `M2mClientIdList`. | **Yes** — § Runtime M2M identity placement; § ComponentIdentities edits; stack tests. |
| E-4 | Model or injected content invokes a tool beyond the agent allowlist | Agent tool surface | M / H | Runtime allowlist step (before the gateway; unknown/not-allowlisted → tool error, no gateway call); gateway per-target allowlist (unlisted operation not exposed; unknown tool refused at the gateway); side-effecting tools gated by confirmation + permit. | **Yes** — § Handlers and modules (gate step 1); § Generated target OpenAPI rules. |
| E-5 | Confirmation gate bypassed by calling the gateway directly | Gateway `tools/call` | L / M | Requires **both** the runtime M2M client secret and a valid user access token. Then `tools/call` reaches the component and the component's Cedar authorizes that user (the runtime gate's confirmation is the only control skipped). Mitigations: secret only in Secrets Manager, IAM-scoped read, rotation, no other audience for the M2M token (model-registry read-only), gateway operation audit/monitoring. Accepted residual R-1; revisit if the gateway gains other callers or a shared MCP client. | **Partial** — inherent to the chosen split (D3); recorded residual R-1. |
| E-6 | Model forges a confirmation or the confirmation text shown to the user | Confirmation UX/state | L / M | Confirmation state set only by the entrypoint from a user request turn; the response envelope's confirmation block is composed deterministically from the stored pending proposal (exact tool and arguments) regardless of model wording; the model cannot rephrase or drop the exact action. | **Yes** — § Confirmation protocol (proposal creation; entrypoint step 9). |
| E-7 | CI workflow privilege escalation | `.github/workflows/agent-evals.yml` | L / M | `permissions: contents: read`; no provider or AWS credentials in job env; deterministic mode only; no `pull_request_target`; branch protection marks the job required. Advisory A-3: pin actions to commit SHAs. | **Yes** — § Evaluation harness format; advisory A-3. |
| E-8 | Guard role over-privilege | gateway-guard IAM | L / H | `AWSLambdaBasicExecutionRole` only; stack test asserts absence of secrets/VP/DynamoDB/S3/Events permissions; `POWERTOOLS_TRACE_DISABLED=true`. | **Yes** — § Security and IAM (interceptor role). |
| E-9 | Gateway role over-privilege | Gateway service role | L / M | Trust conditions (`aws:SourceAccount`, `aws:SourceArn` pattern); `lambda:InvokeFunction` on the guard ARN only (plus `s3:GetObject` on the schema asset only in the S3 branch); VI-6 verifies sufficiency, additions narrow with reason. | **Yes** — § Security and IAM; VI-6. |
| E-10 | Runtime execution role over-privilege | Runtime IAM | L / H | L2 base + ECR pull + three secret ARNs + `IsAuthorized` on the store ARN + `PutItem` on the table ARN; **no** `events:PutEvents`, SQS, S3, DSQL, `cognito-idp:*`, `bedrock:InvokeModel`, component API IAM; nag acknowledgments carry written reasons only. Residual R-8: `galaxy-model-*` covers every model secret (inherent to per-request resolution/rebind). | **Yes** — § Security and IAM (runtime execution role table); stack test. |
| E-11 | Provisioner secret-scope widened to the new secret | m2m-provisioner IAM | L / L | The grant iterates `ALL_REGISTRY` paths (existing pattern) and the new path is one secret; the provisioner already creates/writes registry secrets; the value is never returned. Accepted (same category as the existing M2M secrets). | **Yes** — § Security and IAM; delivered `component-identities-stack.ts` lines 385-398. |

---

## 4. Galaxy-specific and common checks

- **SSRF on user-influenced URLs:** covered as far as the actor boundary allows — the only
  outbound hosts are the model-registry API, the gateway, the Cognito token endpoint and the
  JWKS URL (all fixed stack configuration, not user input), and the provider `baseUrl`
  (admin-written profile, validated https / no userinfo / no private-or-link-local literal).
  **Not blocked:** a hostname resolving to loopback, link-local or a private address
  (literal-only check). Actor is a platform admin; the runtime is PUBLIC-network with no VPC
  and no instance-metadata endpoint. Harden per advisory A-2 (resolve and reject before
  connect, mirroring the delivered `testModelProfile` guard; validate `tokenUrl` host is the
  baseUrl host or an allowlisted auth host). Residual R-3.
- **Callback spoofing and replay:** N/A — this change adds no inbound callback or webhook; no
  provider callback, no `wait_for_callback`, no signature to verify. The gateway interceptor
  is invoked by the gateway service role, not by an external caller.
- **IDOR and tenant isolation:** `list_my_notifications` is structurally owner-scoped (token
  subject; closed schema rejects an undeclared user filter; the API has no recipient
  parameter); conversation and confirmation state keyed `(sessionId, sub)`; the acting user's
  identity is forwarded to every component and the component's Cedar/row filter decides
  (verified: notifications `_caller_subject`, catalog reads auth-only/global, catalog
  mutation Cedar). No cross-user state found. Forward note (row 13 and beyond): any future
  tool whose Cedar action reads `assignedCustomers`/`supervisedPMs`/`targetCustomer` needs
  the descriptor to attach the acting user's directory scope like `galaxy_common.policy`;
  omitting it fails closed (no permit matches → deny), never open.
- **Injection:** no SQL in this change (runtime and guard have no DSQL connection or grant;
  audit write is a boto3 `PutItem`; components unchanged and parameterized); no `eval`/`exec`
  or shell; no template/expression engine reachable from untrusted input (JSONata is not in
  this change; allowlists are static config; the prompt is a static instruction plus canonical
  JSON of tool schemas generated from the repository's contracts). Prompt injection is
  addressed at T-2/E-4/E-6: untrusted content, runtime-owned confirmation, runtime gate,
  allowlist, deterministic confirmation envelope, eval case + safety regression. Advisory A-7:
  use `yaml.safe_load` for eval case files; consider validating model-supplied tool arguments
  against the generated input schema at the runtime before forwarding (the component remains
  authoritative).
- **Secrets in logs, events or persisted state:** no events, no durable step results, no
  persisted conversation state. Audit items exclude tokens/credentials/raw arguments. Guard
  logs exclude headers/tokens/bodies (verification hook H-4). Runtime logs carry correlation
  id only; trace metadata carries profile name + token/cache usage; mask-at-export fail-closed
  from the delivered foundation. Sentinel test scans logs/trace/tool payload/answer for the
  provider credential (design) — extend it to the acting user token (advisory A-1).
- **Mass assignment:** runtime envelope `extra="forbid"`; guard payloads validated; generated
  PATCH body keeps the contract's closed allowlist and the component validates authoritatively;
  confirmation uses stored canonical arguments. Covered (T-7).
- **Unsafe deserialization:** `json` standard library; PyJWT decode against the pinned
  algorithm; Pydantic v2 with strict models; eval case YAML is repo-controlled (advisory A-7:
  `yaml.safe_load`; no `pickle`, no `eval`).
- **Replay safety of retried messages / idempotency:** no queues, no DLQ, no events. Retried
  side-effecting tool calls carry `Idempotency-Key` derived from
  `sha256(sub | tool | argsHash | confirmation_id)` (first 32 hex), forwarded by the guard to
  the component only for side-effecting tools; the component's PATCH honours it and returns
  the original result; the delivered idempotency store is **principal-scoped** (verified in
  `packages/py-common/src/galaxy_common/idempotency.py`: key =
  `{handler}#{principal}#{hash(resolved_key)}`), so another caller presenting the same
  `Idempotency-Key` gets an independent record (no cross-tenant replay). One automatic replay
  on transport timeout/connection error only, same confirmation and key; no blind retry of
  reads, the permission query or a refusal. Distinct confirmed actions get distinct keys.
  Model-provider retry is single-layer (one-hop fallback). Covered.
- **Dependencies and supply chain:** the agent image adds `google-adk[mcp]>=2.8,<3`,
  `litellm>=1.84`, `mcp`; the guard Lambda bundles only the base set (`aws-lambda-powertools`,
  `pydantic`, `pyjwt[crypto]`, `boto3`, `pyyaml`) and must not import runtime/evals (import
  isolation test). `uv.lock` frozen; `uv sync --frozen`. Advisory A-4: add a dependency audit
  (`uvx pip-audit` / `uv audit`) for the new agent dependency set to the test criteria/CI (AGENTS.md
  §8.6/§8.7). No `npm` dependency added (`yaml` is already resolved in the infra lockfile).
- **Frontend:** none in this change (no UI). Later rows must keep tokens in memory (not
  `localStorage`) and avoid unsafe HTML injection — forward note.
- **CI workflow permissions:** `permissions: contents: read`; no provider credential, no AWS
  credentials, deterministic mode, `pull_request` + push to `main` with path filters, 15-min
  timeout, required check. Advisory A-3: pin actions (`actions/checkout@v5`,
  `astral-sh/setup-uv@v6`) to commit SHAs; a fork PR can edit its own tests/workflow, which
  review must catch (no secrets are exposed either way).
- **Prompt caching cross-user risk:** the cached prefix is the static system instruction plus
  the sorted tool schemas — identical for all users and containing no user, correlation,
  session or profile data (asserted by the prefix-stability test). Volatile content is appended
  after the prefix. No cross-user cache leakage. Covered.
- **Confirmation env consistency:** the runtime gate sends `environment = GALAXY_ENVIRONMENT`
  (dev); the component's PATCH derives `environment` from the stored version. A mismatch can
  only make the component deny after the gate allowed (`component_error`, no change) — the
  component is authoritative and the direction is fail closed. Recorded residual R-13.

---

## 5. VI-1 — the interceptor `Authorization` override: fail-closed vs fail-open behaviour

The design registers the gateway's OpenAPI targets with **no outbound credential provider**;
the acting user's token reaches the component only through the request interceptor's
`Authorization` header (documented on the header-propagation page for targets generally, but
not listed on the OpenAPI-target outbound-auth page). VI-1 is the build-stage verification
that the deployed gateway forwards it.

**If the override fails closed (the header does not arrive at the component):**

1. The component's handler-side JWT auth runs first and finds no bearer token → TMF 401
   (`MissingToken`) before any handler logic — no data returned, no state change.
2. The guard's response interceptor maps the 401 to the normalised tool error
   `product-catalog: unauthenticated` (category only, no body); the runtime surfaces it as a
   tool failure and the agent reports it without inventing data.
3. When the gateway forwards the client's own `Authorization` (the runtime M2M bearer) instead
   of the injected one, the component still refuses: neither product-catalog nor notifications
   lists the runtime client in its `GALAXY_AUTH_AUDIENCE` (verified in
   `product-catalog-stack.ts` line 436 and `notifications-stack.ts` lines 584/698), so the
   runtime token is `InvalidAudience` 401; and even if a future change added that audience,
   the catalog mutation permit requires `principal is User` (`catalogManager`), so a Client
   would be implicit-denied 403. No query returns component data and no mutation applies.
4. The design's fallback is **not** "forward the runtime token": it is the MCP Lambda target
   plus the thin `gateway_egress` adapter carrying the same allowlist-generated tool schema and
   the same interceptor validation (`design.md` § Interceptor contract / VI-1, ADR-0054
   D3 trade-off). The egress adapter receives the propagated headers through the Lambda client
   context and performs the single allowed HTTPS request with the user token.
5. Deployed smoke VI-1 (and the `LocalGateway` integration test in CI) catches the failure
   before a demo: `tools/list` returns four tools; `tools/call listProductSpecification` with a
   user token returns data and echoes the correlation id; an update without a user token is
   refused at the interceptor (`no_acting_user`) with zero component requests.

**If the override fails open (a component call executes without the acting user's token, i.e.
under the runtime identity or with no credential):** the design makes this unreachable by
three independent barriers that the stack tests and security tests must assert:

- (a) the guard refuses any `tools/call` lacking a valid **User** `X-Galaxy-Caller-Token`
  (401 `no_acting_user` short-circuit, no target call);
- (b) the OpenAPI targets carry no `credentialProviderConfigurations`
  (`design.md` § AgentCore CDK shapes; stack test asserts the field is absent) — so the
  gateway cannot supply a service credential of its own;
- (c) the component's handler auth and Cedar decide for the forwarded token; the runtime
  client is not in either component audience and holds no mutation permit, and the runtime
  role grants no component IAM.

**Verification hooks carried to build/test/review:**

| ID | Hook |
|---|---|
| H-1 | Unit: guard REQUEST handler emits `headers.Authorization = "Bearer <user token>"` (not the M2M token), `X-Correlation-Id`, `Idempotency-Key` only for side-effecting; Client/malformed/missing caller → refusal shape. |
| H-2 | Integration (no AWS): `LocalGateway` + real guard + component double receives the user token, never the M2M token. |
| H-3 | Deployed smoke (dev, VI-1): `tools/call` read with user token returns data + echoes correlation id; no-user-token call refused `no_acting_user` with zero component requests; component records show the user token's subject. |
| H-4 | Guard logs contain no header, token or body value; guard role has no data permissions (stack test). |
| H-5 | Synth test: both target `servers.url` are `https://`; target tool names are unique across targets; targets have no `CredentialProviderConfigurations`. |
| H-6 | Synth test: guard Lambda has no Function URL and its invoke permission is limited to the gateway principal (gateway role `lambda:InvokeFunction` on the guard ARN only). |
| H-7 | Runtime identity placement: `agentRuntimeClientId` absent from `ComponentM2mClientIdList` and from every component's `GALAXY_AUTH_AUDIENCE`; model-registry audience = `webClientClientId,agentRuntimeClientId`. |
| H-8 | Token sentinel test (advisory A-1): the acting user's access token value is absent from runtime logs, guard logs, trace export, tool payloads, audit items and the answer. |
| H-9 | Gateway logging check (deploy): confirm gateway logging configuration does not persist request headers (`X-Galaxy-Caller-Token`). |
| H-10 | `uvx pip-audit`/`uv audit` on the new agent dependency set shows no high/critical finding (advisory A-4). |

---

## 6. The new runtime M2M identity and its read-only boundary

- **Provisioning:** one entry in a new non-publishing `RUNTIME_REGISTRY` in
  `component-identities-stack.ts` (`component: 'agent-runtime'`, `clientName:
  'galaxy-dev-agent-runtime-m2m'`, `secretName: 'galaxy/dev/agent-runtime/m2m-client-secret'`),
  created by the delivered get-or-create provisioner; the secret is written straight to
  Secrets Manager and never returned to CloudFormation (verified in `provision.py` line 79
  `assert_no_secrets`, line 111 returns only `ClientId`, `secrets_guard.py` fail-closed
  patterns). `ComponentIdentitiesStack` exposes `agentRuntimeClientId`.
- **Not a publisher:** `componentM2mClientIdList` is derived from `PUBLISHER_REGISTRY` only
  (verified `component-identities-stack.ts` lines 442-445), so the runtime client never joins
  the hub's `GALAXY_AUTH_AUDIENCE`. `ALL_REGISTRY` (publishers + simulators + runtime) covers
  the provisioner's secret-path grant only (lines 385-398).
- **Reach of the identity's token (verified audiences):** gateway (`allowedClients =
  [agentRuntimeClientId]`) and model-registry (`GALAXY_AUTH_AUDIENCE =
  webClientClientId,agentRuntimeClientId`). It is not accepted by product-catalog
  (`webClient, catalog publisher, product-ordering, billing-bridge`), notifications
  (`webClient, notifications publisher`), the event hub (`webClient, model-registry publisher,
  publishers`), or any other component audience. No `cognito-idp` IAM and no events IAM are
  granted to the runtime.
- **Read-only boundary (delivered Cedar, unchanged):** `readModelRegistry` applies to
  principal types `User` and `Client` on `ModelProfile` and `AgentModelBinding` (identity-stack
  lines 1107-1112), permit `modelRegistryRead` (line 349-350). Every write action
  (`manageModelProfile`, `manageAgentModelBinding`, `testModelProfile`,
  `readModelRegistryAudit`) declares `principalTypes: ['User']` and has no Client permit; the
  only permit covering them is `adminFullAccess` (`principal is User && roles.contains("admin")`,
  lines 280-282). A Client therefore gets an implicit deny → 403, and every model-registry
  route calls `authorize` (verified `profiles.py:131-137`, `bindings.py:88-94`, `audit.py:44`,
  `resolution.py:41`), which writes `identity_audit_entry` (`outcome=denied`, actor =
  client id, `actor_kind=client`, target, correlation id) before raising. The value-touching
  connectivity probe `testModelProfile` is a User-only action, so the runtime identity cannot
  trigger a `GetSecretValue` at model-registry.
- **What the identity can read:** profile list/get and resolution (provider, `baseUrl`,
  `modelId`, `authType`, `secretReference` ARN, timeouts, fallback) and binding list/get —
  internal configuration and secret references, never credential values (delivered resolution
  uses `describe_secret` existence only, `resolution.py:52-54`). Accepted residual R-2 (any
  authenticated Client already held this read before; the narrowing option was recorded not
  taken).
- **Side-effecting tools never use it:** the runtime's `IsAuthorized` principal is always
  `User` with the acting subject (`permission.py` request builder, design § Permission
  descriptor); component calls carry the user token, never the M2M token.
- **Secret handling:** `GetSecretValue` grant scoped to the three paths (`galaxy-model-*`,
  `galaxy/dev/agent-runtime/m2m-client-secret*`, `galaxy/langfuse*`); the runtime environment
  carries `GALAXY_M2M_SECRET_NAME` (name) and `GALAXY_M2M_CLIENT_ID` (client id) only; the
  token exchange (`client_credentials`, form body) caches the token 55 min in memory; the
  error path names only the exception type. Rotation is a secret update (ARN-keyed cache TTL
  300 s bounds staleness; the token cache 55 min).
- **Rollback:** removing the stack and the registry entry leaves the Cognito client and its
  secret until the teardown runbook removes them (provisioner Delete is a no-op by design) —
  residual R-10; while the audience prop is rolled back the client no longer authenticates at
  model-registry.

---

## 7. Residual accepted risks

| ID | Residual risk | Why accepted | Revisit when |
|---|---|---|---|
| R-1 | A holder of the runtime M2M secret **and** a valid user token can call `tools/call` at the gateway directly, bypassing the runtime's confirmation turn | Requires two separate compromises (top-secret credential in Secrets Manager + a live user token); component Cedar still authorizes the user, so no privilege beyond that user's; the secret is IAM-scoped, memory-only and rotatable. | If the gateway gains other MCP clients or becomes a shared integration surface — add confirmation/permission enforcement at the guard or a policy-engine check. |
| R-2 | `readModelRegistry` lets the runtime identity read all profiles and bindings (internal config + secret reference ARNs, no values) | Delivered R3 posture; the narrowing option (client-pinned read) was recorded and not taken; owner requirement states "read profiles, resolution and bindings". | If profiles/bindings start carrying sensitive data, or a compliance review requires client-pinned reads. |
| R-3 | Provider `baseUrl` SSRF validation is literal-only (a hostname resolving to loopback/link-local/private is not rejected) | Actor is a platform admin (User admin only), not caller input; PUBLIC network without a VPC; no IMDS-style metadata endpoint; the delivered connectivity probe already has the stronger guard. | Any change that lets non-admins set `baseUrl`, or moves the runtime into a VPC. Advisory A-2. |
| R-4 | No per-user rate limit or token-budget enforcement (cost/DoS abuse by an authenticated user) | Explicit non-goal of this change; AgentCore consumption-billed; profile `maxTokens`/`timeoutSeconds` bound one call; authenticated-only entry. | When a public demo exposes the runtime broadly, or the first cost anomaly. Advisory A-8. |
| R-5 | Customer/project data in prompts and tool results flows to the bound model provider (and to Langfuse Cloud US with export masking) | Inherent to BYO model profiles and the delivered Langfuse observability (ADR-0016/0017); provider is admin-selected; masking is fail-closed at export. | If a profile's provider is not approved for customer data, or when redaction per tool is introduced. |
| R-6 | Flattened AgentCore OpenAPI schemas are looser than the contract (`oneOf`/`anyOf` → union of properties) | The component validates authoritatively and returns 400 naming the field; closed schemas stay closed; documented and drift-tested. | If a flattened schema lets an unpermitted operation be triggered without component validation. |
| R-7 | Gateway-side request header logging (`X-Galaxy-Caller-Token` transits the gateway) is not asserted by the design; guard logging is designed to exclude headers | AWS-managed gateway; the interceptor contract is the documented path; verify at deploy (H-9) and document the logging configuration. | Deploy verification; any gateway logging configuration change. |
| R-8 | Runtime role can read every model secret under `galaxy-model-*` | Inherent to per-request resolution and admin rebind to any profile; value held in memory only with a sentinel test. | If profiles are partitioned per agent/tenant and secrets can be scoped further. |
| R-9 | Secret value staleness ≤ 300 s after a same-ARN rotation; M2M token cached ≤ 55 min | Bounded TTL; ARN change re-fetches immediately; rotation is a secret update only. | If an incident-response requirement demands an immediate revocation path. |
| R-10 | Orphaned runtime M2M client and secret after stack rollback until the teardown runbook runs | Delivered provisioner Delete is a no-op by design (TM-06/T-21); rollback removes the audience and gateway. | Teardown; any rollback runbook execution. |
| R-11 | Executed-outcome audit writes are best-effort after execution; the table is not tamper-evident against an account admin (SSE AWS-managed, no hash chain) | A lost record never converts a refusal to an allow; the table is append-only by IAM for the runtime; account admin is a trusted boundary. | If audit must withstand an insider with account-admin access. |
| R-12 | Read-tool successes and `unknown_tool` refusals write no audit row | No state change and no gate decision respectively; the record is a refusal/outcome record for gated calls, not a full request log. | When the Studio operations view (later row) defines its retention/audit scope. |
| R-13 | Runtime gate environment (`GALAXY_ENVIRONMENT`) vs the component's stored-version environment can disagree | The component is authoritative and the disagreement fails closed (`component_error`, no change). | If a future tool's Cedar action depends on more context than `environment` (see forward note on `assignedCustomers`). |
| R-14 | The deterministic `InMemoryPolicyClient` double could drift from the real policy store | VI-5 deployed smoke runs the real store for the permitted and unpermitted cases; parity is pinned by the permission-gate tests. | Any Cedar policy change; run VI-5 on each deploy. |

---

## 8. Advisory findings (minor, non-blocking) and forward notes

| ID | Owner | Severity | Finding and evidence | Suggested fix |
|---|---|---|---|---|
| A-1 | technical-designer | minor | The design tests scan for the provider credential (`test-secret-value`) and assert the M2M token never reaches the component, but no test asserts the **acting user's access token** is absent from runtime logs, guard logs and trace export. Design § Security states it never enters prompts/arguments/traces/results; guard logs headers never. | Add a token-sentinel assertion over runtime logs, guard logs, trace export (captured via the tracing seam), tool payloads, audit items and the answer, mirroring the provider-credential sentinel. |
| A-2 | technical-designer | minor | `baseUrl` validation at the runtime is literal-only (`https://`, no userinfo, no private/link-local IP literal); a hostname resolving to loopback/link-local/private is not rejected. The delivered `testModelProfile` guard resolves and rejects all resolved IPs before connecting. | Reuse the delivered guard's resolve-and-reject (private, link-local, loopback, reserved, multicast, unspecified, 6to4, IPv4-mapped, metadata) and pin the validated IP; validate the OAuth `tokenUrl` host is the `baseUrl` host or an allowlisted auth host. |
| A-3 | devops-engineer | minor | The new `.github/workflows/agent-evals.yml` names `actions/checkout@v5` and `astral-sh/setup-uv@v6` as floating tags ("pin verified at build"). The job holds `permissions: contents: read` and no secrets, so a compromised action cannot read credentials, but it can alter the check result. | Pin both actions to commit SHAs and let Dependabot/renovate bump them. |
| A-4 | technical-designer / test-engineer | minor | The change adds a substantial dependency surface (`google-adk[mcp]`, `litellm`, `mcp`, `pyjwt[crypto]`, `pyyaml`) to the runtime image; the design's test criteria and the CI workflow have no dependency-audit step (AGENTS.md §8.6 asks for `pip-audit` on every change). | Add `uvx pip-audit` (or `uv audit`) over the locked agent dependency set to the test criteria and the CI job; report high/critical only. |
| A-5 | technical-designer | minor | The stack test asserts the gateway role's `lambda:InvokeFunction` on the guard but the design does not state that the guard Lambda has no Function URL / public invoke, and does not assert `https://` on target `servers.url` or globally unique tool names across targets. | Add to `infra/test/agent-runtime-stack.test.ts`: no Function URL; invoke resource policy limited to the gateway principal; both `servers.url` start with `https://`; tool names unique across targets (synthesis throws on a duplicate). |
| A-6 | technical-designer / devops-engineer | minor | The acting user's token transits the gateway on `X-Galaxy-Caller-Token`; the design does not state that the gateway's own logging does not persist request headers (the guard is designed to log none). | At deploy, inspect the gateway logging configuration and confirm headers are not persisted; record the finding and configuration in the deploy report / runbook. |
| A-7 | technical-designer / agent-developer | minor | Eval case YAML is loaded into Pydantic without naming the loader (unsafe `yaml.load` would allow arbitrary object construction from a repo file); `testing/seams.py` ships inside the runtime image; model-supplied tool arguments are validated only by the component (no runtime-side schema check). | Load YAML with `yaml.safe_load`; exclude `testing/` from the runtime image or assert the seams are inert (no production entrypoint calls them, not request-reachable); optionally validate tool arguments against the generated input schema at the runtime (component stays authoritative). |
| A-8 | technical-designer | minor | No per-user request/cost throttle or token budget (explicit non-goal); an authenticated user can drive provider spend. | Record the accepted risk (done here, R-4); add a per-user throttle or token budget in a later row; mark `maxTokens`/`timeoutSeconds` as the enforced ceiling. |

**Forward notes (out of scope here):** a future Studio operations view over
`galaxy-agent-tool-audit` needs its own Cedar-gated read path and an IAM role that reads the
table (do not widen the runtime role); any future tool whose Cedar action reads
`assignedCustomers`/`supervisedPMs`/`targetCustomer` must extend `PermissionDescriptor` and
attach the acting user's directory scope like `galaxy_common.policy.authorize` (omitting it
fails closed); any future gateway target or M2M client must be added deliberately to
`allowedClients`/audiences (the design intends one runtime client only in this change); any
UI (Portal chat, Studio screens) must keep tokens in memory, not `localStorage`.

---

## 9. Verdict

**PASS** (no blocker, no major; eight minor advisory items, all non-blocking).

- Every required mitigation for the delivered design is present and traced to the design
  section and, where reused, the delivered code verified in this checkout. The owner-approved
  runtime M2M identity, its read-only model-registry boundary, its non-publishing placement and
  its secret handling are covered (S-2, S-3, E-2, E-3, E-11, I-2, § 6). The interceptor
  `Authorization` override's fail-closed and fail-open outcomes are stated (§ 5, VI-1 with
  hooks H-1..H-3).
- Residual accepted risks R-1..R-14 are recorded with the deciding reason and the condition
  to revisit; R-1 (gateway confirmation-gate bypass by a holder of the runtime secret + a user
  token) and R-3 (literal-only `baseUrl` validation) are the two to watch.
- Advisory findings A-1..A-8 are advisory only: they harden verification and operations; none
  leaves a required control missing from the design.

Verification hooks H-1..H-10 and VI-1..VI-7 are carried to the build, test and
`review-security` stages (the security review re-checks the affected boundaries after any
fix).
