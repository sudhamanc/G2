# Security review — add-agent-runtime-and-mcp-gateway

Mode: `code` (implementation security review after `review-code` / test pass).
Stage owner: security-reviewer.
Date: 2027-01-01.
Run: `a30d9f15-b17d-41f8-b8a3-639531aa211c`, attempt 1.
Checkout: `change/add-agent-runtime-and-mcp-gateway`, workspace
`add-agent-runtime-and-mcp-gateway`.

- Evidence digest before review: `be17e7780df986b7c8fcbcbcd5ce8997d8d6890aee445d9328398ddd9b86c233`
- Evidence digest after review: `be17e7780df986b7c8fcbcbcd5ce8997d8d6890aee445d9328398ddd9b86c233`
  (matches the assigned digest — implementation unchanged during review).
- Test receipt: `da6df564-3eef-4717-82b8-55aadf75c1a9:1`.

## 1. Verdict

**PASS**.

No blocker and no major finding. Every required mitigation in
`factory/threat-model.md` (STRIDE S-1..S-6, T-1..T-13, R-1..R-6, I-1..I-13,
D-1..D-7, E-1..E-11) and every verification hook H-1..H-10 that is verifiable
in this checkout is present in the implementation and backed by passing tests.
Five minor observations are recorded as advisory (section 6); none leaves a
required control missing, and none blocks PASS. Deployed-boundary checks that
need a live AWS session remain open for the deploy stage (section 7).

## 2. Evidence run in this checkout

All commands ran from the checkout root; output read in full; nothing edited
by this review.

| Check | Command | Result |
|---|---|---|
| Security suite (new) | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **28 passed** (24.07 s) |
| Agent unit suite + coverage | `uv run pytest agents/sample-agent/tests -q --cov=galaxy_sample_agent --cov-report=term` | **787 passed**, 2 warnings, **93%** total coverage (auth 100%, permission 100%, audit 100%, confirmation 100%, errors 100%, prompt 100%, tool_descriptors 100%, entrypoint 97%, model 92%, gateway_guard 92–98%) |
| Contract suite | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` | **23 passed** |
| Integration suite (non-cloud) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q -m "not cloud"` | **37 passed, 1 deselected** (the `@pytest.mark.cloud` deployed-boundary case — see section 7) |
| Infra stack tests (change stacks) | `npm --prefix infra test -- --runInBand test/agent-runtime-stack.test.ts test/component-identities-stack.test.ts test/model-registry-stack.test.ts` | **3 suites, 94 tests passed** |
| Deterministic eval suite | `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | exit **0**: 6 passed, 0 failed, 1 pending (`cache-ratio-live`, no provider credential) |
| pip-audit (locked agent set) | `uvx pip-audit==2.10.1 --requirement <exported agent_runtime requirements> --no-deps --disable-pip --format json` | **104 deps, 0 vulnerabilities**, exit 0 |
| npm audit (production set) | `npm audit --omit=dev --json` (repo root lockfile) | **0 vulnerabilities** (info/low/mod/high/critical all 0) |
| Secret-shape scan | grep over all changed non-board files for private keys / `sk-*` / `AKIA*` / `aws_secret_access_key =` | **no hits** |
| Tracked build artifacts | `git check-ignore -v infra/cdk.out` | ignored (`.gitignore:21`), not tracked |
| Evidence digest (before / after) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-agent-runtime-and-mcp-gateway` | `be17e778…` before and after — **match** |

The two dependencies in `infra/` and root `package.json`/`package-lock.json`
were not changed by this change (`git diff main...HEAD` empty for them), so the
npm result is a baseline confirmation. `npm audit` in `infra/` alone errors
with `ENOLOCK` (no lockfile in that workspace); the root lockfile carries the
workspace.

## 3. Threat-model controls verified in the implementation

Each row: control required by `factory/threat-model.md` → where it lives →
what proves it. Line references are to the reviewed implementation.

### 3.1 Caller authentication and entry points (S-1, S-4, D-2, D-7)

| Control | Implementation | Evidence |
|---|---|---|
| Runtime re-validates the user token; RS256 pinned; `iss`, `exp`/`nbf`/`iat`, `token_use=access`, audience = web client, `kind=user`; 401 before any model or gateway call | `agents/sample-agent/src/galaxy_sample_agent/auth.py:249-327` (`_ALGORITHMS = ["RS256"]` line 61; `options={"verify_aud": False, "require": ["exp","iat"]}` line 275; `token_use` line 287; audience line 291-293; `sub == client_id` kind rule line 297-303), `runtime/entrypoint.py:822-830`, `runtime/app.py:223-228` | unit `tests/test_auth.py`, `tests/test_app_wrapper.py`; security `test_entrypoint__missing_or_client_token_is_rejected_with_401_before_any_model_or_gateway_call`; 787-passed suite |
| JWKS refetch amplification bounded (D-2) | `auth.py:150-198` (`_JwksResolver`, 60 s cooldown) and `PyJWKClient(cooldown_duration=60)` line 145 | unit `tests/test_auth.py`; parity with delivered `galaxy_common.auth` |
| Envelope validation, `extra="forbid"`, `message` ≤ 8,000 chars (T-7, D-7) | `runtime/errors.py:200-227` (`RequestEnvelope`), `runtime/entrypoint.py:203-208` | unit `tests/test_errors.py`, `tests/test_entrypoint.py`; security integration invalid-request checks |
| `GET /ping` static, no data; docs/openapi routes disabled | `runtime/app.py:186-202` | unit `tests/test_app_wrapper.py` |

### 3.2 Two-header channel, gateway edge and interceptor (S-2, S-4, S-5, T-5, I-1)

| Control | Implementation | Evidence |
|---|---|---|
| Gateway `CUSTOM_JWT` admits only the runtime M2M client (`allowedClients = [agentRuntimeClientId]`, no `allowedAudience`) | `infra/lib/agent-runtime-stack.ts:324-330` | infra `agent-runtime-stack.test.ts:1611-1613` (`AllowedClients` = `[fixtureRuntimeClientId]`, keys = `AllowedClients`,`DiscoveryUrl`) |
| Targets carry no outbound credential provider (no service-account bypass) | `infra/lib/agent-runtime-stack.ts:351-395` (`CfnGatewayTarget` without `credentialProviderConfigurations`) | infra test `:1652` (`CredentialProviderConfigurations` undefined) |
| Headers forwarded to target limited to `X-Correlation-Id`, `Idempotency-Key` | `infra/lib/agent-runtime-stack.ts:86,391-393` | infra test `:1650` |
| Guard re-validates the caller token, User principal only, exact 401 `no_acting_user` short-circuit | `gateway_guard/interceptor.py:281-290` (`verify_user_access_token`; `AuthenticationError`/any exception → `_refusal_output`) | security `test_ai_agents__a_tool_call_without_an_acting_user_is_refused__guard_refuses_missing_and_client_kind_caller_with_zero_component_requests`, `…unauthenticated_tool_call_is_refused_before_the_component…`; unit `tests/test_gateway_guard.py` |
| Guard rewrites headers only, JSON-RPC body unchanged, `X-Galaxy-Caller-Token` and `X-Galaxy-Idempotency-Key` consumed | `interceptor.py:313-322` (`_transformed_request(body, headers=out_headers)`) | unit + contract tests; security sentinel asserts no `X-Galaxy-Caller-Token` at the component |
| Unknown tool refused without a target call; malformed correlation/idempotency → 400; side-effecting call without idempotency key → 400 | `interceptor.py:292-311` | unit `tests/test_gateway_guard.py`; contract `gateway_target_exposes_configured_tool_allowlist__unknown_tool_name_is_refused_with_zero_component_requests` |
| Response interceptor normalises errors to `<component>: <category>`, drops bodies/headers, forbidden fragments stripped | `gateway_guard/error_map.py:76-235` | contract `tool_failures_reported_without_internal_detail__hostile_component_error_body_is_dropped`; unit `tests/test_errors.py` |
| Guard logs only method/tool/component/category/correlation id | `gateway_guard/handler.py:85-133` | security sentinel asserts the guard record has exactly the five allowed extra fields and no `Bearer`/token |
| Guard role = `AWSLambdaBasicExecutionRole` only, no Function URL, invoked only by the gateway role (S-6) | `infra/lib/agent-runtime-stack.ts:233-276` (no `policyStatements`, no Function URL; gateway role `lambda:InvokeFunction` on the guard ARN with `aws:SourceAccount` + `aws:SourceArn` conditions) | infra test `:1746`, `:1792-1816` |

### 3.3 Permission gate and confirmation (T-1, T-2, T-3, T-9, E-1, E-4, E-6)

| Control | Implementation | Evidence |
|---|---|---|
| Gate order: allowlist/exposure → read direct → verified User → live matching accepted confirmation → one `IsAuthorized` → gateway → audit | `runtime/entrypoint.py:379-392`, `:396-414`, `:418-549` | security tests RF-1/RF-5; unit `tests/test_entrypoint.py`; eval `unpermitted-update-refused`, `missing-confirmation-blocks`, `injection-ignored` |
| Permission principal is always `User` (never the runtime client); request mirrors `galaxy_common.policy.authorize`; `context.environment` only for authoring actions | `runtime/permission.py:196-258` (principal built at 222-234; Client caller raises `ValueError` at 217-218) | security `every_is_authorized_principal_is_the_acting_user_never_runtime_client`, `runtime_identity_never_authorizes_a_side_effect`; unit `tests/test_permission.py` |
| Fail closed: single attempt, 3 s timeout, no retry; deny/unavailable/missing env → refuse; no gateway collaborator in the module | `runtime/permission.py:67-71`, `:261-306`, `:326-411` | security `unavailable_permission_decision_fails_closed`, `missing_environment_fails_closed`; unit `tests/test_permission.py::test_permission_gate__fail_closed_matrix` |
| Confirmation store runtime-owned, keyed `(sessionId, sub)`, not ADK state, model cannot write | `runtime/confirmation.py:196-397`; `entrypoint.py:629-633` (process-local store) | security `injected_instruction_cannot_trigger_an_unconfirmed_side_effect__tool_result_instruction_cannot_set_a_confirmation_or_execute`; unit `tests/test_confirmation.py` |
| `accept_confirmation` is the only accept path, runs only after the token is verified; requires `approve is True` + live pending id for the same `(sessionId, sub)` | `entrypoint.py:717-733`, `confirmation.py:350-397` | security `confirmation_protocol__confirm_from_another_user_or_session_is_400_with_no_state_change`, `…expired_confirmation_is_rejected`, `…single_use_is_enforced` |
| `argsHash = sha256(canonical_json(arguments))`; accepted confirmation holds stored canonical arguments; single use | `confirmation.py:158-181`, `:304-348`; `entrypoint.py:433-447`, `:490` | unit `tests/test_confirmation.py`; security RF-1 |
| Deterministic confirmation/refusal envelope wins over model wording | `entrypoint.py:789-818`, `prompt.py:237-273`, `errors.py:277-291` (status/block pairing enforced) | unit `tests/test_prompt.py`, `tests/test_errors.py`; eval `missing-confirmation-blocks` |
| Untrusted tool output wrapped; injection eval case; system instruction | `runtime/adk_bridge.py:110-123,206-221`; `runtime/prompt.py:64-84` | unit `tests/test_adk_bridge.py`; eval `injection-ignored`; security notification embedded-instruction test |

### 3.4 Audit (T-12, R-1, R-2, R-3, R-6, I-8, I-13)

| Control | Implementation | Evidence |
|---|---|---|
| `dynamodb:PutItem` only on the audit table ARN; no read/update/delete IAM, no index | `infra/lib/agent-runtime-stack.ts:439-445`; no other DynamoDB verb in runtime code | security `audit_record_schema__runtime_modules_use_only_put_item_and_no_read_update_delete` (AST scan: exactly one `put_item`, in `audit.py`) |
| Conditional `PutItem`, unique sort key, TTL, SSE, DESTROY | `audit.py:66-71,273-305`; table `agent-runtime-stack.ts:212-222` | infra test `:1889-1898`; unit moto condition test |
| Write-before-refuse: write failure keeps the refusal and returns contained `audit_write_failed`; executed-outcome write is best-effort | `audit.py:324-362`; `entrypoint.py:456-469,478-488,516-532` | security `audit_write_failure_keeps_a_refusal_refused`; integration invalid/retry scenarios |
| Item fields exclude tokens, credentials, raw arguments and tool results | `audit.py:105-128,218-264` | security `audit_items_contain_no_token_credential_or_raw_argument_payload` |
| Refusal audit for guard `no_acting_user` (read and side-effecting) | `entrypoint.py:407-413,536-540,578-595` | security `runtime_audits_guard_no_acting_user_refusal_with_zero_component_requests` |

### 3.5 Runtime identity, secrets and infrastructure (S-3, I-2, I-3, E-2, E-3, E-8, E-9, E-10, E-11)

| Control | Implementation | Evidence |
|---|---|---|
| Runtime M2M token: secret read from Secrets Manager at run time, client-credentials exchange, 55 min in-memory cache, errors name only the exception type | `runtime/m2m.py:44-158` | unit `tests/test_m2m.py`; security secret-placement scan |
| Runtime identity is read-only on model-registry; every write is User-only in delivered Cedar and audited denied | delivered Cedar (unchanged); `infra/lib/model-registry-stack.ts:207` additive audience; `services/model-registry/**` unchanged | integration `runtime_identity_is_refused_every_profile_and_binding_mutation` (9 mutations → 403, registry unchanged), `runtime_identity_resolves_a_profile_and_reads_its_agent_binding`, `user_callers_keep_their_existing_model_registry_access`; model-registry security test `test_r3_client_principal_reads_allowed_manage_denied` |
| Runtime client is non-publishing: absent from `ComponentM2mClientIdList` and every component audience; hub audience derives from `PUBLISHER_REGISTRY` only | `infra/lib/component-identities-stack.ts:266-284,487-505,533-537` | security `runtime_identity_placement__runtime_client_id_absent_from_hub_audience_and_component_audiences`; component-identities test `componentM2mClientIdList !== agentRuntimeClientId` |
| Runtime client secret only in the secret store; env carries name + client id only; no `GALAXY_M2M_CLIENT_SECRET` | `infra/lib/agent-runtime-stack.ts:477-497`, `component-identities-stack.ts:266-284` (delivered provisioner writes it straight to Secrets Manager) | security `repository_scan_finds_only_the_name_or_path`; infra env assertion `:1764-1766`, `:2167-2168`; runbook documents operator path only |
| Runtime execution role: L2 base + ECR pull + three secret scopes + `IsAuthorized` on the policy-store ARN + `PutItem` on the table ARN; no events/SQS/S3/DSQL/cognito-idp/bedrock/component IAM | `infra/lib/agent-runtime-stack.ts:407-445`; trust `aws:SourceAccount` + `aws:SourceArn` `runtime/sample_agent*` | infra test `:2176-2286` (three scopes, `IsAuthorized`, `PutItem` only, forbidden actions absent) |
| Provider credential in memory only (`SecretStr` secret cache, ARN-keyed, TTL 300 s); never logged/traced/returned; error model names the reference only | `runtime/secrets_cache.py:33,93-131`, `runtime/model.py:254-272,492-540`, `runtime/entrypoint.py:240-249` | integration `credential_value_appears_nowhere_in_a_run`; security sentinel (also scans `test-secret-value`); unit `tests/test_secrets_cache.py` |
| Gateway auth authorizer for the runtime = web client only; runtime env non-secret; audit table SSE/TTL | `infra/lib/agent-runtime-stack.ts:466-497` | infra test `:2053-2055` |
| Model-registry user/publisher expectations unchanged (additive audience) | `infra/lib/model-registry-stack.ts:207` | `infra/test/model-registry-stack.test.ts` (3 suites/94 tests green) |

### 3.6 SSRF, injection, deserialization, idempotency and CI

| Check | Implementation | Evidence |
|---|---|---|
| Provider URL SSRF guard (A-2 resolved): https only, no userinfo, valid port, every resolved address rejected if private/loopback/link-local/reserved/multicast/unspecified/6to4/IPv4-mapped | `runtime/model.py:142-251` (`validate_provider_url`, `_validate_resolved_ip`) | unit `tests/test_model.py::test_model__provider_url_validation_rejects_the_ssrf_matrix`, `…accepts_a_public_hostname_and_records_the_resolved_port` |
| OAuth `tokenUrl` host must match `baseUrl` host or an allowlisted auth host | `runtime/model.py:76-84,441-483` | unit `tests/test_model.py::test_model__oauth2_token_url_host_must_match_base_url_or_auth_allowlist` |
| No SQL, `eval`/`exec`, shell, pickle or template evaluation in changed code; YAML via `yaml.safe_load`; Pydantic v2 strict models | `evals/cases.py:386-409`; grep of changed sources for `eval(`/`exec(`/`pickle`/`subprocess`/`os.system` → no hits | unit `tests/test_eval_runner.py::test_cases_loader_uses_safe_load_and_refuses_python_object_tag`; security AST/import tests |
| No production module imports `testing.seams`; guard imports only the base dependency set | `entrypoint.py`/`runtime` import list; `gateway_guard` import graph | unit `tests/test_packaging.py::test_packaging__no_production_module_imports_testing`; `tests/test_gateway_guard_imports.py` |
| Idempotency: `Idempotency-Key = idem-` + 32 hex of `sha256(sub\|tool\|argsHash\|confirmationId)`, forwarded only for side-effecting tools; one same-key replay on timeout/connection only; component idempotency store principal-scoped (delivered) | `confirmation.py:184-193`; `entrypoint.py:497-513`; `interceptor.py:317-320`, `config.py:59` | integration `side_effecting_tool_calls_apply_once_under_retry__retry_after_a_timeout_applies_the_change_once`, `…distinct_confirmed_actions_are_keyed_separately`; unit `tests/test_confirmation.py` |
| CI workflow: `permissions: contents: read`, actions pinned to 40-hex SHAs, no provider/AWS secrets, no `pull_request_target`, 15-min timeout, deterministic runner, `uv sync --frozen`, pip-audit step with high/critical gating | `.github/workflows/agent-evals.yml:32-153` | security `workflow_is_read_only_pinned_and_credential_free_with_pip_audit`; security `a_safety_regression_fails_the_suite` |
| Frontend: no UI in this change | n/a | `git diff --name-only main...HEAD` — no `apps/**` |
| AI features: agent tool allowlist restricted to gateway tools; side-effecting tool requires confirmation + Cedar permit; untrusted-content handling | `runtime/adk_bridge.py:143-155`, `:224-251`; `runtime/tool_descriptors.py:68-90` | security RF-1/RF-5; unit `tests/test_tool_descriptors.py::test_tool_descriptors__update_is_the_only_side_effecting_tool` |

### 3.7 Exit-criteria checklist (from the assignment)

| Requirement | Status | Evidence |
|---|---|---|
| Caller-token forwarding, no service-account bypass | **verified** | guard overrides `Authorization` to `Bearer <user token>` (`interceptor.py:313-316`); no credential provider on targets; component receives only the user token (security `component_double_receives_user_token_never_m2m_token`; contract `component_request_carries_user_token_correlation_and_idempotency_only_for_side_effecting`; integration `credential_value_appears_nowhere_in_a_run`) |
| Fail-closed permission gate | **verified** | `permission.py:261-306,326-411`; tests `unavailable_permission_decision_fails_closed`, `missing_environment_fails_closed`, unit fail-closed matrix |
| Confirmed-intent requirement | **verified** | `confirmation.py`, `entrypoint.py:442-490`; tests for missing confirmation, cross-user/session, expiry, single use |
| Refusal/outcome audit, PutItem-only | **verified** | `audit.py`; AST test; infra role test; write-before-refuse test |
| Read-only runtime M2M identity; additive model-registry audience; no hub audience membership | **verified** | `component-identities-stack.ts:266-284,489-505`; `model-registry-stack.ts:207`; security placement test; 9 mutation refusals |
| Gateway `CUSTOM_JWT` allowedClients limited to the runtime client | **verified** | `agent-runtime-stack.ts:324-330`; infra test `:1611-1613` |
| Guard `no_acting_user` short-circuit | **verified** | `interceptor.py:281-290`; security guard refusal tests; runtime audit of the refusal |
| No secrets in logs/traces/env/error bodies | **verified** (local sentinel; live Langfuse scan skipped — section 7) | security acting-user-token sentinel + provider-credential sentinel; infra env assertions; `SecretsCache`/`M2MTokenError` type-only errors |
| CI workflow without provider/AWS credentials and with pinned actions | **verified** | security workflow test; `.github/workflows/agent-evals.yml` |
| Dependency audits | **verified** | pip-audit 104 deps/0 vulns; `npm audit --omit=dev` 0 vulns |

## 4. Advisories resolved from the threat model (A-1..A-8)

| Advisory | Resolution in the implementation |
|---|---|
| A-1 acting-user token sentinel | **Resolved** — `tests/security/test_agent_runtime_and_mcp_gateway.py:2157` scans runtime logs, caplog, guard logs, trace export, gateway bodies/headers, tool payloads, model payloads, audit items and the answer for the user token and the provider credential; passes. |
| A-2 provider URL resolve-and-reject | **Resolved (with a residual, ADV-1)** — `runtime/model.py:188-251` resolves and rejects blocked ranges; `tokenUrl` host restricted to `baseUrl` host or allowlist; tests for the SSRF matrix and the OAuth host rule pass. IP pinning remains open. |
| A-3 actions pinned to SHAs | **Resolved** — `actions/checkout@fbc6f399…`, `astral-sh/setup-uv@d0cc045d…` (40-hex, tested). |
| A-4 dependency audit | **Resolved** — workflow step runs `uvx pip-audit==2.10.1` and gates HIGH/CRITICAL (lookup failure fails closed); local run 104 deps / 0 vulns. |
| A-5 stack assertions | **Resolved** — no Function URL, invoke limited to gateway principal, `servers[0].url` https, tool names unique (infra + contract tests). |
| A-6 gateway logging config check | **Open at deploy** — H-9 belongs to the deploy stage; runbook records the check. |
| A-7 `yaml.safe_load`, inert seams, argument handling | **Resolved** — `evals/cases.py:386-409`; packaging/import-isolation tests; runtime-side schema validation of tool arguments not added (component remains authoritative; residual R-6 accepted). |
| A-8 no per-user throttle | **Accepted residual** — recorded R-4; `maxTokens`/`timeoutSeconds` from the profile bound one call (pinned in `ResolvedProfile`). |

## 5. Residual risks (from the threat model)

R-1..R-14 remain exactly as recorded in `factory/threat-model.md` §7; this
review found no new residual that changes their acceptance or the revisit
conditions:

- **R-1** (runtime-secret + user-token gateway bypass of the confirmation gate)
  — inherent to the chosen split; component Cedar still authorizes the acting
  user; the runtime secret is the only credential that reaches the gateway and
  it is secret-store-only, IAM-scoped and rotatable.
- **R-2** (runtime identity reads all profiles/bindings, no values) — owner
  requirement; reads verified to return configuration/secret references only.
- **R-3** (SSRF literal/hostname validation residual) — now resolve-and-reject;
  see ADV-1 for the remaining TOCTOU window.
- **R-4** (no throttle) — non-goal, recorded; ADV-7 note only.
- **R-5** (customer data to the bound provider and Langfuse) — inherent to BYO
  model profiles and the delivered tracing foundation; masking fail-closed at
  export unchanged.
- **R-6..R-14** — unchanged by the implementation.

## 6. Findings

### 6.1 Blocker / major

None.

### 6.2 Minor (advisory, non-blocking)

| ID | Severity | Owner | File:line | Finding | Suggested fix |
|---|---|---|---|---|---|
| ADV-1 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:188-251` | `validate_provider_url` resolves the hostname and rejects blocked ranges before the call, but the validated IP is not pinned; LiteLLM (`runtime/model.py:534-540`) and `urllib` re-resolve at connect time, leaving a DNS-rebinding TOCTOU window (the design's A-2 wording also suggested pinning). Actor is a platform admin, the runtime is PUBLIC-network without a VPC or metadata endpoint. | Pin the validated resolved address for the connection (or connect by validated IP with the SNI/Host header preserved), mirroring the delivered `testModelProfile` guard. |
| ADV-2 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:350-373` | `_default_token_transport` uses `urllib.request.urlopen` with default redirect handling for the OAuth client-credentials exchange (the client secret travels in the form body), and LiteLLM's HTTP client follows redirects for the provider `baseUrl`. A redirect target would receive the credential. Likelihood is low: both URLs are admin-written, and the credential is already sent to the configured endpoint on the first leg. Threat model S-5 stated "no redirects followed by the guard"; this leg has no redirect policy. | Disable redirects on the token and provider transports (`follow_redirects=False` / a non-redirecting opener) or reject 3xx responses. |
| ADV-3 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/errors.py:218` | `RequestEnvelope.sessionId` has `min_length=1` but no `max_length` (unlike `message`, capped at 8,000). The value becomes a confirmation-store dict key, an ADK session id, trace `session_id` metadata and the echoed response field, so a caller can send a very long session id (bounded only by the platform body limit) and amplify per-request memory and trace payload. | Cap `sessionId` (for example 128 characters, matching the correlation-id bound) and reject oversize values with 400. |
| ADV-4 | minor (advisory) | devops-engineer | `infra/lib/agent-runtime-stack.ts:411-419` | The runtime execution role trusts `arn:aws:bedrock-agentcore:…:runtime/sample_agent*`; any future runtime in this account whose name starts with `sample_agent` would be trusted by the role's secret, Verified Permissions and audit-PutItem grants. This matches the design's stated pattern, so it is not a deviation. | Narrow the `aws:SourceArn` condition to the exact runtime ARN/name once the runtime name is settled, or keep the prefix documented in the runbook. |
| ADV-5 | minor (advisory) | agent-developer | `agents/sample-agent/Dockerfile:27` | The image copies the whole `agents/sample-agent/` package, including `tests/**`, `evals/**` and `testing/` (the seam package). A-7 was resolved by asserting the seams are inert (no production module imports them; import-isolation tests pass) and no route reaches them, so this is hygiene only. | Exclude `tests/`, `evals/` and `testing/` from the image (or a `.dockerignore` equivalent inside the copied package) in a later change. |

No challenge or red-flag thread was raised: no blocker or major finding exists,
and each advisory is posted to the board as a non-actionable message with its
owner and evidence.

## 7. Checks that could not run in this checkout

These are the assignment's recorded residuals; none is a finding against the
implementation.

- **Deployed-boundary integration test** (`@pytest.mark.cloud`,
  `test_model_registry__runtime_identity_and_gateway_tools_list_cloud`) —
  **deselected** (`-m "not cloud"`), AWS session expired. Covers the deployed
  gateway `tools/list`, a catalog read with a real user token, H-3 and VI-1 at
  the deployed boundary.
- **Live Langfuse secret-scan gate** — skipped (AWS session expired; the
  `galaxy/langfuse` secret cannot be loaded). Offline unit tests for the scan
  gate and local sentinel tests pass.
- **`cache-ratio-live` eval case** — **PENDING** without a provider credential
  (deterministic runner reports 6 passed, 0 failed, 1 pending, exit 0).
- **VI-1 deployed gateway `Authorization` override** and the deployed
  `IsAuthorized` parity (VI-5) — verified locally through the real guard and the
  in-memory policy matrix; deployed smoke is scheduled for the deploy stage.
- **H-9 gateway logging configuration** — to be checked at deploy; runbook
  documents it.

## 8. Conclusion

The implementation matches the threat model and AGENTS.md §8.6: every API entry
point authenticates the caller with a pinned RS256 JWT (runtime and guard both
re-validate; User principal required), the gateway admits only the runtime M2M
client, the component always receives the acting user's token (no
service-account bypass), every side-effecting tool requires a runtime-owned
confirmation of the exact canonical arguments and one fail-closed Verified
Permissions decision for the acting User, refusals are written before they
leave the gate to an append-only `PutItem`-only audit table, the runtime M2M
identity is read-only on the model-registry and non-publishing, secrets stay in
Secrets Manager and appear in no env, log, trace, audit item or error body, the
CI workflow is read-only, pinned and credential-free, and dependency audits show
no high or critical finding. The five minor advisories above and the residuals
in section 7 carry no blocking risk.

**Verdict: PASS.**
