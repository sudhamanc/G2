# Security review — add-agent-runtime-and-mcp-gateway (cycle 2)

Mode: `code` (implementation security review, second cycle after review-code fix
round 1).
Stage owner: security-reviewer.
Date: 2027-01-01.
Run: `81a21356-98a4-4715-9d5a-7015501ce7ea`, attempt 1.
Checkout: `change/add-agent-runtime-and-mcp-gateway`, workspace
`add-agent-runtime-and-mcp-gateway`.

- Evidence digest before review: `d130cc71007565dd0db31aa303e7134a2888106983b740d29ddb8303b997873e`
- Evidence digest after review: `d130cc71007565dd0db31aa303e7134a2888106983b740d29ddb8303b997873e`
  (matches the assigned digest — implementation unchanged during review).
- Test receipt: `eda2994c-135f-4c63-8b8f-10a53be9665f:1`.
- Previous cycle: PASS with advisories ADV-1..ADV-5 (digest `be17e778…`,
  testRun `da6df564-3eef-4717-82b8-55aadf75c1a9:1`).

## 1. Verdict

**PASS**.

No blocker and no major finding. The two review-code majors (F1 metrics never
emitted with dimension leak; F2 gateway/auth failures escaping as an
unhandled plain 500 without `X-Correlation-Id`) are fixed and the security
properties of both fixes verify against the code and fresh tests. Every
threat-model mitigation from the cycle-1 matrix still holds (unchanged
components re-verified by test), and no new finding was introduced. Five minor
advisories from cycle 1 remain open and non-blocking (section 6); the
review-code advisories F3–F9 and F11 remain as recorded in
`factory/review-code.md`.

## 2. Scope of this cycle

Fix commit reviewed: `e1c687ff` ("fix(agents): flush EMF metrics per event and
contain gateway/auth failures with correlation header") against the cycle-1
baseline `d9fc103e`.

Changed implementation and test files in scope for this cycle:

- `agents/sample-agent/src/galaxy_sample_agent/runtime/{model.py,entrypoint.py,audit.py,errors.py,app.py}`
- `agents/sample-agent/tests/{test_model.py,test_entrypoint.py,test_audit.py,test_errors.py,test_app_wrapper.py}`
- `tests/integration/test_agent_runtime_and_mcp_gateway.py` (new F1
  real-Powertools EMF test), `tests/security/test_agent_runtime_and_mcp_gateway.py`
  (new F1 audit-metric EMF test and F2 containment regression test)
- `openspec/changes/add-agent-runtime-and-mcp-gateway/design.md` (error model
  reconciled with the four containment codes — documentation only)

Everything else (infra stacks, gateway guard, `packages/agent-tracing`,
`agents/sample-agent/src/.../{auth,permission,confirmation,gateway_client,m2m,profile,secrets_cache,prompt,adk_bridge,tool_descriptors}.py`,
`gateway_guard/**`, evals, CI workflow, contracts) is unchanged from cycle 1
and was re-verified by re-running the suites (section 3). `git show --stat
e1c687ff` confirms no infra, guard, contract, workflow or lockfile edit.

## 3. Evidence run in this checkout (fresh, cycle 2)

All commands ran from the checkout root; output read in full; nothing edited
by this review.

| Check | Command | Result |
|---|---|---|
| Security suite | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **29 passed** (38.63 s) — includes the new F2 containment test and the F1 audit EMF test |
| Agent unit suite + coverage | `uv run pytest agents/sample-agent/tests -q --cov=galaxy_sample_agent --cov-report=term` | **803 passed, 0 warnings**, **93%** total (auth 100%, permission 100%, confirmation 100%, errors 100%, prompt 100%, tool_descriptors 100%, app 98%, audit 99%, entrypoint 96%, model 92%, gateway_guard 92–98%) |
| Contract suite | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` | **23 passed** |
| Integration suite (non-cloud) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q -m "not cloud"` | **38 passed, 1 deselected** (`@pytest.mark.cloud`) |
| Infra stack tests (change stacks) | `npm --prefix infra test -- --runInBand test/agent-runtime-stack.test.ts test/component-identities-stack.test.ts test/model-registry-stack.test.ts` | **3 suites, 94 passed** (unchanged code) |
| Deterministic eval suite | `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | exit **0**: 6 passed, 0 failed, 1 pending (`cache-ratio-live`) |
| pip-audit (locked agent set) | `uvx pip-audit==2.10.1 --requirement <exported agent_runtime requirements> --no-deps --disable-pip --format json` | **104 deps, 0 vulnerabilities**, exit 0 |
| npm audit (production set) | `npm audit --omit=dev --json` | **0 vulnerabilities** |
| Metric dimension / log field scan | grep `add_dimension`/`add_metric`/`extra=` across `agents/sample-agent/src/galaxy_sample_agent` | only `Agent`, `ModelProfile`, `PrimaryProfile`, `FallbackProfile` dimensions; logs carry agent, profile names, correlation id, token counts, error type — no token, secret, email or caller identifier |
| Powertools `clear_metrics` semantics | inspected installed `aws_lambda_powertools/metrics/provider/cloudwatch_emf/cloudwatch.py:464-490` | `clear_metrics()` clears `metric_set`, `dimension_set`, `dimension_sets`, `metadata_set` and restores defaults; `flush_metrics()` emits and then calls `clear_metrics()` |
| Evidence digest (before / after) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-agent-runtime-and-mcp-gateway` | `d130cc71…` before and after — **match** |

## 4. Verification of the F1 and F2 fixes (security properties)

### 4.1 F1 — EMF metrics emitted, no dimension leak, no sensitive field

| Property | Verification |
|---|---|
| One EMF metric set per event, flushed (metrics reach CloudWatch; not dead code) | `runtime/entrypoint.py:329-359`, `runtime/model.py:590-621`, `runtime/audit.py:308-335` call `add_dimension`/`add_metric` then `flush_metrics()`, with `clear_metrics()` in `finally`. `flush_metrics` emits the EMF JSON to stdout (installed Powertools, `cloudwatch.py:472-489`). Integration test `test_model_registry__fallback_profile_is_used_on_primary_failure__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak` asserts the emitted EMF document (namespace `Galaxy`, `ModelFallbackUsed` value 1.0, dimensions `Agent`/`PrimaryProfile`/`FallbackProfile`); security test asserts two separate `AgentAuditWriteFailed` documents with value 1.0. |
| No dimension leak across requests in a warm container | `clear_metrics()` clears `dimension_set` and `dimension_sets` (installed source inspected). Integration test asserts `provider.metric_set`, `dimension_set`, `dimension_sets` are empty after each emission and a second emission for different profiles carries only its own `PrimaryProfile`/`FallbackProfile` (the first pair's names are absent from the second document). Sample-agent suite now runs with **0 warnings** (no `PowertoolsUserWarning`). |
| No token, secret, email or caller identifier as a metric dimension or log field | Dimensions are only `Agent`, `ModelProfile`, `PrimaryProfile`, `FallbackProfile` (agent config name and profile names — not secrets; `runtime/entrypoint.py:1242-1247`, `runtime/model.py:646-654`). `audit.py` emits `AgentAuditWriteFailed` with no dimensions. Log extras are `agent`, `correlation_id`, `model_profile`/`primary_profile`/`fallback_profile`, token counts, `error_type`, `metric_namespace` — no user subject, email, token or credential. Metric emission is wrapped in `try/finally` and best-effort: a metrics failure logs `metric_emission_failed` with the exception type only and never fails the audit/request path. |

### 4.2 F2 — contained failures: no internal detail, correlation header echoed, no model or component call

| Property | Verification |
|---|---|
| Contained JSON 500 bodies do not leak exception text, stack traces, URLs or tokens | `runtime/app.py:203-222` (`_internal_error_response`) returns a fixed body: `{"status":"configuration_error","error":{"code":"InternalError","message":"agent <name>: the request could not be processed"}}`; `runtime/entrypoint.py:783-817` (`handle` catch-all) returns the same fixed shape with `InternalError`; `runtime/entrypoint.py:259-275` (`_gateway_configuration_error`) names only the agent (`GatewayUnauthorized` for `unauthenticated`, else `GatewayUnavailable`); the auth-config branch (`entrypoint.py:833-840`) names only the agent. Security regression `test_security__runtime_error_containment__gateway_and_auth_configuration_failures_are_contained_500_with_correlation_header` asserts status 500, `configuration_error`, the exact codes and that `http://`, `https://`, `traceback`, `bearer`, `connection refused`, `urlopen`, `token`, `GALAXY_AUTH_ISSUER`, `RuntimeError` and the injected "internal detail" string are absent from the response text. |
| `X-Correlation-Id` echoed on every contained failure | `app.py:224-263` (`_invoke_handler`) and the `/invocations` catch-all (`app.py:284-296`) build responses through `_response_headers(correlation_id)`; the security test asserts the echoed header on every leg (gateway outage, M2M token failure, missing `GALAXY_AUTH_ISSUER`, unhandled handler `RuntimeError`). The correlation id is validated by `errors.resolve_correlation_id` (pattern or fresh UUIDv4). |
| No model call and no component request on contained failures | Gateway discovery (`list_tools`) happens before the model turn in `_handle`; on failure the handler returns before `_run_turn_with_fallback`. The security test asserts `stack.factory.models` have no requests / zero model builds, `stack.gateway.requests == []` where applicable, and `catalog.requests == []`, `notifications.requests == []` on each contained leg. The secrets cache is marked `stack.gateway.requests == []` for the token-failure leg, so the gateway is never called after the token provider fails. |
| Startup auth-config errors reported safely | `AuthConfig` is resolved once at `Runtime` construction (`entrypoint.py:733-744`), cached, and an incomplete `GALAXY_AUTH_*` environment returns `AuthConfigurationInvalid` (500) before token verification, naming only the agent (`entrypoint.py:833-840`; design.md error model). The test asserts the variable name and `://` are absent from the body and that no model/gateway/component call occurs. `verify_user_access_token(token, config)` now receives the cached config (`entrypoint.py:950-962`). |
| Exceptions are logged without their message | `entrypoint.py:803-808` and `app.py:289-294` log `correlation_id`, `agent` (entrypoint only) and `error_type=type(exc).__name__` only — no `str(exc)`, no `exc_info`. Grep of runtime/guard confirms the only `exc_info=` is the pre-existing permission-gate warning (policy/service failure, no token or credential in that exception). |
| No regression on 400/401 mapping | `_invoke_handler` keeps the exact prior handling: `InvalidRequestError` → 400, `UnauthorizedError` → 401, 200 envelope, configuration_error → 500. `app.py` tests cover unsupported status and malformed configuration_error bodies mapping to the contained 500. |
| No refusal converted to an allow | The catch-all returns a configuration-error body; it never reaches the tool gate, never grants a confirmation and never calls the gateway. `Runtime.handle` re-raises only `InvalidRequestError`/`UnauthorizedError` and contains everything else. |

## 5. Threat-model controls still holding (unchanged parts, re-verified)

Re-run evidence for the cycle-1 matrix (all green on this digest):

- **Caller token forwarding / no service-account bypass** — guard override and
  target header allowlist unchanged (`gateway_guard/interceptor.py`,
  `infra/lib/agent-runtime-stack.ts`); security `component_double_receives_user_token_never_m2m_token`
  and contract `component_request_carries_user_token_correlation_and_idempotency_only_for_side_effecting`
  passed in the 29/23-test runs.
- **Fail-closed permission gate / confirmed intent** — `permission.py` and
  `confirmation.py` unchanged; security RF-1/RF-5 and confirmation tests passed.
- **Refusal/outcome audit, PutItem-only** — `audit.py` only gained `_publish_metrics`;
  the conditional `PutItem` and field validation are unchanged; the AST
  PutItem-only test and the audit items/no-raw-payload test passed.
- **Read-only runtime M2M identity, additive model-registry audience, no hub
  audience** — infra unchanged; component-identities/model-registry stack tests
  and the runtime-identity placement security test passed; integration
  `runtime_identity_is_refused_every_profile_and_binding_mutation` passed.
- **Gateway `CUSTOM_JWT` allowedClients / guard `no_acting_user` short-circuit /
  guard logging** — unchanged; guard tests, security guard refusal tests and
  the token sentinel passed.
- **No secrets in logs, traces, env, error bodies** — security acting-user-token
  sentinel and integration provider-credential sentinel passed on the new code;
  the new containment logs carry only `error_type`; the new metric dimensions
  carry only agent/profile names; no new secret-shaped string in the fix diff.
- **CI workflow and dependency audits** — workflow unchanged; contract/security
  workflow test passed; pip-audit 104 deps / 0 vulns; `npm audit --omit=dev`
  0 vulns.

## 6. Findings

### 6.1 Blocker / major

None. Review-code F1 and F2 are resolved (section 4).

### 6.2 Minor / nit (advisory, non-blocking)

Carried from cycle 1 (still open; code unchanged in this fix round; board
messages from cycle 1 remain the record):

| ID | Severity | Owner | File:line | Finding | Suggested fix |
|---|---|---|---|---|---|
| ADV-1 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:188-251` | `validate_provider_url` resolves and rejects blocked ranges before the call but does not pin the validated IP; LiteLLM/urllib re-resolve at connect time (DNS-rebinding TOCTOU). Actor is a platform admin (profile `baseUrl`); runtime is PUBLIC-network without VPC or metadata endpoint. | Pin the validated resolved address for the connection (or connect by validated IP preserving SNI/Host). |
| ADV-2 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:350-373` | `_default_token_transport` uses `urllib.request.urlopen` with default redirect handling for the OAuth client-credentials exchange (client secret in the form body); the LiteLLM provider client follows redirects for `baseUrl`. Low likelihood (admin-written endpoints; credential already sent to the configured endpoint on the first leg). | Disable redirects on both transports (`follow_redirects=False` / non-redirecting opener) or reject 3xx. |
| ADV-3 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/errors.py:226` | `RequestEnvelope.sessionId` still has `min_length=1` with no `max_length` (same as review-code F11); it becomes a confirmation-store key, ADK session id, trace `session_id` and the echoed response field. | Cap `sessionId` (e.g. 128–256 characters) and reject oversize with 400. |
| ADV-4 | minor (advisory) | devops-engineer | `infra/lib/agent-runtime-stack.ts:411-419` | Runtime execution role trust uses `aws:SourceArn` `runtime/sample_agent*`; a future runtime in this account whose name starts with `sample_agent` would be trusted by the role's secret/VP/PutItem grants. Matches the stated design pattern. | Narrow to the exact runtime ARN once the runtime name is settled. |
| ADV-5 | minor (advisory) | agent-developer | `agents/sample-agent/Dockerfile:27` | The image copies the whole `agents/sample-agent/` package, including `tests/`, `evals/` and `testing/` seams. A-7 resolved by asserting the seams are inert (no production import; import-isolation tests pass) and no route reaches them; image hygiene only. | Exclude `tests/`, `evals/` and `testing/` from the image in a later change. |

No new advisory was raised by the fix round. Review-code advisories F3–F9 and
F11 (plus F10, addressed) remain recorded in `factory/review-code.md` with
their owners; none is a security blocker.

No challenge or red-flag thread was raised this cycle (no blocker or major
finding; the five carried advisories were already posted as non-actionable
board messages in cycle 1).

## 7. Checks that could not run in this checkout

Unchanged from cycle 1 (assignment residuals):

- **Deployed-boundary integration test** (`@pytest.mark.cloud`,
  `test_model_registry__runtime_identity_and_gateway_tools_list_cloud`) —
  deselected (`-m "not cloud"`), AWS session expired. Covers H-3 and VI-1 at
  the deployed boundary.
- **Live Langfuse secret-scan gate** — skipped (expired AWS session); offline
  gate unit tests (19) and local sentinel tests pass.
- **`cache-ratio-live` eval case** — PENDING without a provider credential
  (deterministic runner: 6 passed, 0 failed, 1 pending, exit 0).
- **VI-1 deployed gateway `Authorization` override, VI-5 deployed `IsAuthorized`
  parity, H-9 gateway logging configuration** — local equivalents pass; deploy
  smoke and logging inspection scheduled for the deploy stage.

## 8. Conclusion

The implementation security posture is unchanged and improved by the fix
round: metrics now really emit (one EMF set per event, cleared per emission, no
sensitive dimension or log field), and every runtime failure that previously
escaped as a framework plain 500 is now a contained `configuration_error` JSON
body naming only the agent and a defined code, echoing `X-Correlation-Id`,
logging only the correlation id and exception type, and making no model call or
component request. The request-set of threat-model controls (caller-token
forwarding without service-account bypass, fail-closed permission gate,
confirmed-intent requirement, PutItem-only audit, read-only runtime identity,
gateway `allowedClients` restriction, guard refusal short-circuit, no secrets in
logs/traces/env/error bodies, credential-free pinned CI, clean dependency
audits) all verify on digest `d130cc71…` with testRun
`eda2994c-135f-4c63-8b8f-10a53be9665f:1`.

**Verdict: PASS.**
