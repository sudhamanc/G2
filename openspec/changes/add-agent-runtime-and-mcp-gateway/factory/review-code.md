# Code review: add-agent-runtime-and-mcp-gateway

**Verdict: CHANGES_REQUESTED**

- Change: `add-agent-runtime-and-mcp-gateway` (stage `review-code`, attempt 1)
- Implementation digest: `be17e7780df986b7c8fcbcbcd5ce8997d8d6890aee445d9328398ddd9b86c233` (equal before and after review)
- Test receipt: `testRun da6df564-3eef-4717-82b8-55aadf75c1a9:1`, validation receipt `aa388b77-4c95-4d9c-bcc6-e5ec399dba41:1`
- Reviewed diff: `main...change/add-agent-runtime-and-mcp-gateway` (75 files, 40,135 insertions; all 239 change files inspected at the level listed under Checks)
- Scope reviewed: `packages/agent-tracing`, `agents/sample-agent/**`, `infra/lib/agent-runtime/**`, `infra/lib/agent-runtime-stack.ts`, `infra/lib/component-identities-stack.ts`, `infra/lib/model-registry-stack.ts`, `infra/bin/galaxy.ts` (additive only), `.github/workflows/agent-evals.yml`, `pyproject.toml`/`uv.lock`, contract/integration/security suites, runbook, demo, READMEs, `factory/test-report.md`, `factory/log.md`.

Two **major** findings stop PASS. Every blocker/major finding has a board challenge owned by the agent that owns the file; the remaining findings are advisory minors/nits, listed with owners and posted as non-actionable board messages.

## Summary

The delivered change matches the approved design in its security-critical core: the two-credential split is correct (runtime M2M bearer at the gateway, acting user token on `X-Galaxy-Caller-Token` consumed by the guard and injected as `Authorization` for the component), the gate order is exactly allowlist/exposure → read-only → verified User → live accepted confirmation → one `IsAuthorized` (always `User` principal) → gateway → audit, refusals are written before they leave the gate with fail-closed audit-write semantics, the confirmation store is runtime-owned and never enters ADK state or the model context, the audit table is append-only by IAM (conditional `PutItem` only), secrets stay names/paths only, and the stack is least-privilege and cdk-nag clean. The generator, the stack and the tests are of high quality and the traceability matrix is complete (39 + 19 scenarios, all names verified against the test files).

Two defects prevent PASS:

1. **The required metrics are dead in production.** `ModelFallbackUsed`, `ModelFallbackFailed`, `ModelInputTokens`, `ModelCacheReadTokens` and `AgentAuditWriteFailed` are recorded on Powertools `Metrics` singletons that are never flushed (`log_metrics`/`flush_metrics` are never called in the container or the Lambda handler). Powertools emits EMF only on flush; verified empirically. In addition, `clear_default_dimensions()` does not clear the metric set's `dimension_set`, so dimensions leak across requests in a warm container (the leaked state is visible as the two `PetertoolsUserWarning` messages in the test run). Tests replace `_metrics` with a recording fake and assert the calls, so the suite is green while nothing reaches CloudWatch. The model-registry spec requires fallback usage to be "logged and counted" and the design names these EMF metrics; the "counted" half is absent.
2. **A gateway `tools/list` or auth-configuration failure escapes the runtime as an unhandled 500.** `Runtime.handle` calls `self._gateway.list_tools(...)` (and `verify_user_access_token` → `AuthConfig.from_env`, and `prompt.build_static_prefix`) outside any handler; `runtime/app.py` catches only `InvalidRequestError` and `UnauthorizedError`. A gateway outage, a failed M2M token exchange or a bad gateway credential therefore returns the framework's plain-text 500 with **no `X-Correlation-Id` header** and no defined error envelope, contradicting the runtime HTTP contract ("`X-Correlation-Id` echoed on every response", 500 `configuration_error`) and the reliability requirements. No test covers this path.

## Findings

### Major (actionable)

#### F1 — EMF metrics are never emitted; metric dimensions leak across requests
- **Severity:** major
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:120-121,590-612`, `agents/sample-agent/src/galaxy_sample_agent/runtime/entrypoint.py:115-116,1095-1118`, `agents/sample-agent/src/galaxy_sample_agent/runtime/audit.py:100-101,308-321`, `agents/sample-agent/tests/test_model.py:162-164`, `agents/sample-agent/tests/test_entrypoint.py:567-587,926`
- **Problem:** `_metrics = Metrics(...)` is used with `add_dimension` / `add_metric` only. No code path calls `log_metrics`, `flush_metrics` or `logger.inject_lambda_context` (verified by grep across `agents/sample-agent/src` and `packages/agent-tracing/src`, and empirically: `add_metric` produces no stdout/EMF until `flush_metrics()`). The runtime is a FastAPI/uvicorn container, not a decorated Lambda handler, and the guard Lambda handler is a plain function; therefore `ModelFallbackUsed`, `ModelFallbackFailed`, `ModelInputTokens`, `ModelCacheReadTokens` and `AgentAuditWriteFailed` never reach CloudWatch. In addition, `Metrics.clear_default_dimensions()` clears `provider.default_dimensions`/`metrics.default_dimensions`, not the EMF provider's `dimension_set` (verified against the installed Powertools code and at runtime); `add_dimension` therefore leaves `Agent`, `ModelProfile`, `PrimaryProfile` and `FallbackProfile` in the metric set across requests in a warm container, so later `ModelInputTokens` metrics carry a previous request's `PrimaryProfile`/`FallbackProfile` and overwrite warnings fire. The unit tests inject a `RecordingMetrics` fake, assert calls on the fake, and cannot detect that no metric is emitted.
- **Why it matters:** design › Profile resolution to LiteLLM › fallback observability and › cache-usage surfacing require these EMF metrics; model-registry spec › Fallback profile is used on primary failure requires fallback usage to be "observable (logged and counted)"; AGENTS.md §2.5/§8.5 and review criterion 4 require metrics for key events. As delivered, fallback usage, model token usage and audit-write failures are uncounted in production, and the warm-container dimension leakage would mis-attribute metrics even after a flush is added. The green suite does not evidence the claimed behavior.
- **Suggested fix:** emit one metric set per event: either call `flush_metrics()` after each emission (inside a `try/finally` that clears/resets the provider's `dimension_set`, e.g. `add_dimensions(...)` per set or `clear_metrics()`), or route metric emission through a single small helper that uses `add_dimensions(**dims)` + `flush_metrics()` and is unit-tested against a real Powertools provider capturing stdout (assert the parsed EMF JSON contains the expected namespace, dimensions and values). Do the same in `audit.py` and `entrypoint.py`; add a test that two sequential emissions do not carry dimensions from the previous one and that no `PetertoolsUserWarning` is raised. Keep the injected seam for unit ergonomics only if one real-emission test exists per call site.
- **Board:** challenge posted (`@agent-developer`), refs `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py,agents/sample-agent/src/galaxy_sample_agent/runtime/entrypoint.py,agents/sample-agent/src/galaxy_sample_agent/runtime/audit.py`.

#### F2 — Gateway/configuration failures at the start of the pipeline return an unhandled plain 500 without the correlation header
- **Severity:** major
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/runtime/entrypoint.py:753-763,822-830`, `agents/sample-agent/src/galaxy_sample_agent/runtime/app.py:186-241`
- **Problem:** `Runtime.handle` calls `self._gateway.list_tools(correlation_id=...)` (line 753), `prompt.build_static_prefix(...)` (line 760) and, in `_verify_caller`, `verify_user_access_token(token)` (line 827, which calls `AuthConfig.from_env()` and can raise `ValueError`) without any `try/except`. `GatewayMcpClient.list_tools` raises `ToolError` for every failure (unavailable gateway, gateway 503, M2M token-obtain failure → `unauthenticated`, malformed response → `internal`). `runtime/app.py`'s `/invocations` route catches only `InvalidRequestError` and `UnauthorizedError` (lines 219-228), and `create_app` registers no exception handler. A `ToolError`, `ValueError` or schema `ValueError` therefore leaves the route and Starlette returns its default plain-text 500 **without** `X-Correlation-Id` and without the defined `configuration_error`/`{"error":{...}}` body; the container also logs an unhandled traceback.
- **Why it matters:** design › Runtime HTTP contract requires `X-Correlation-Id` echoed on every response and the error model to carry any 500 as `configuration_error` with only a code and the agent/profile name. Gateway unavailability or a runtime M2M token failure (a routine configuration/outage path listed in the runbook as affecting every gateway call) breaks the API contract and the correlation trail; AGENTS.md §8.5 (correlation propagated end to end) and reliability criterion 4 fail. No test exercises `list_tools` failure through the app.
- **Suggested fix:** wrap the request pipeline so no exception escapes `handle_request`: map `GatewayMcpClient` errors at `tools/list` to a contained configuration failure (define the code in `errors.CONFIGURATION_ERROR_CODES` and the design error table — e.g. `GatewayUnavailable`/`GatewayUnauthorized` — or return a fixed `503`/`500` body carrying no internal detail), validate auth configuration at startup/process init instead of per request, and add a catch-all handler in `create_app` that returns a contained JSON 500 echoing `X-Correlation-Id` and logs the correlation id. Add tests for: gateway returning 503/401 during `tools/list`, M2M token provider raising, missing `GALAXY_AUTH_*` env, and a schema-rejecting `tools/list` result — each asserting status, body shape, `X-Correlation-Id` echo and zero model/gateway tool calls beyond the failed discovery.
- **Board:** challenge posted (`@agent-developer`), refs `agents/sample-agent/src/galaxy_sample_agent/runtime/entrypoint.py,agents/sample-agent/src/galaxy_sample_agent/runtime/app.py`.

### Minor (advisory)

#### F3 — Live evaluation mode resolves through the seeded fake registry, not the deployed binding
- **Severity:** minor (advisory)
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/evals/runner.py:537-560,601-650,686-707`, `agents/sample-agent/src/galaxy_sample_agent/evals/cases.py:90-112`
- **Problem:** `_case_stack` always builds `FakeModelRegistry` from `_registry_from_defaults` and wires it as the HTTP transport, including when `live=True`; `_live_credential_available` resolves the seed profile through that same fake registry and then calls `secrets_cache.get_secret_value` on the seed's placeholder ARN (`arn:aws:secretsmanager:us-east-2:123456789012:...`). With the shipped case set, `GALAXY_LIVE_EVAL=1` still reports `cache-ratio-live` PENDING (reproduced) even when a provider credential is configured for the deployed `sample-agent → fast` binding, because the runner never reads the deployed model registry. A live run works only after an operator copies the bound profile's provider/baseUrl/modelId and real secret ARN into a separate case file (`evals/README.md` states this). The spec requirement says the same cases "SHALL run against the agent's bound profile when a provider credential is configured".
- **Why it matters:** the live capability is unreachable against the real binding without duplicating registry data into eval files; the docs and proposal phrase it as running against the agent's bound profile.
- **Suggested fix:** either resolve the profile through the configured real model registry in live mode (production HTTP transport, `GALAXY_MODEL_REGISTRY_API_URL`, runtime M2M token) with the seeded registry kept only for deterministic mode, or record a design/spec change narrowing "live" to a case-supplied profile and document the exact operator override procedure in the evals README and runbook; add a test that live mode reaches the registry transport (seam) rather than the seed.
- **Board:** advisory message posted.

#### F4 — Replay predicate covers component 503/504 and gateway 503/429, not only transport failures
- **Severity:** minor (advisory)
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/runtime/entrypoint.py:130,497-513`, `agents/sample-agent/src/galaxy_sample_agent/gateway_guard/error_map.py:59-69`
- **Problem:** `_REPLAYABLE_CATEGORIES = frozenset({"timeout", "unavailable"})` is matched against the normalised tool-error category. `timeout`/`unavailable` are also produced for a component 504/503 response (response interceptor) and gateway 503/429, not only for `GatewayTimeoutError`/`GatewayConnectionError`. A confirmed side-effecting call that receives a component 503 is therefore retried once more with the same idempotency key. Design › Retries says one replay "on transport timeout/connection error with the same Idempotency-Key", and component unavailability is documented as "component recovers; user retries". Existing tests assert no replay only for `state_conflict`/`validation_error`.
- **Why it matters:** behaviour differs from the stated single-layer retry rule; safe by idempotency but sends an extra write attempt to an unavailable component.
- **Suggested fix:** tag transport-origin tool errors (e.g. an `origin`/`transport` flag on `ToolError` set by `GatewayMcpClient._post` for `GatewayTimeoutError`/`GatewayConnectionError` only) and replay only on that flag; add a test asserting no replay on component `unavailable`/`timeout`.
- **Board:** advisory message posted.

#### F5 — No bounded botocore timeouts/retries on Secrets Manager, DynamoDB and JWKS clients
- **Severity:** minor (advisory)
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/runtime/secrets_cache.py:60-68`, `runtime/m2m.py:65-74`, `runtime/audit.py:188-193`, `auth.py:142-147`
- **Problem:** `boto3.client("secretsmanager")` and `boto3.client("dynamodb")` use botocore defaults (long connect/read timeouts and multiple attempts); `secrets_cache` holds `self._lock` while fetching, so one slow call serialises and stalls every request in the warm container; the DynamoDB `PutItem` on every side-effecting call and `m2m`'s secret read have the same unbounded latency. `PyJWKClient` is constructed without `timeout` (default 30 s), far above the 2.5 s p95 request budget; the guard's own per-invocation budget is 40 ms p95. `permission.py` already configures 3 s/single attempt, so the inconsistency is evident.
- **Why it matters:** reliability criterion (timeouts/retries) and the design NFRs: an AWS fault turns into a minutes-long request rather than a contained failure; the secrets cache lock amplifies it.
- **Suggested fix:** pass `botocore.config.Config(connect_timeout=..., read_timeout=..., retries=...)` to all three production clients (e.g. 2–3 s, single attempt) and set `timeout=` on `PyJWKClient`; cover with a client-factory seam test.
- **Board:** advisory message posted.

#### F6 — Stdlib loggers instead of Powertools structured logging; permission refusal logs lack correlation id
- **Severity:** minor (advisory)
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/runtime/gateway_client.py:70`, `runtime/m2m.py:40`, `runtime/permission.py:91,277-300,353-370,394-402`
- **Problem:** AGENTS.md §8.5 requires the Powertools structured logger for Python. These three modules use `logging.getLogger(__name__)`: in the container/Lambda without a configured handler, INFO records (e.g. `obtained runtime M2M access token`) are dropped and warnings print unstructured text via Python's last-resort handler; none of the records carry the structured `correlation_id` field, and `PermissionGate.check` does not receive the correlation id so its authorization-denied / unavailable warnings cannot be correlated.
- **Why it matters:** key security events (authorization denials, fail-closed decisions, gateway failures) should be queryable structured records with the correlation id (design › Observability, AGENTS.md §8.5).
- **Suggested fix:** use Powertools `Logger` in these modules and thread `correlation_id` into `PermissionGate.check` / gateway client logs as structured `extra` fields.
- **Board:** advisory message posted.

#### F7 — `auditRetentionDays` stack prop has no runtime effect
- **Severity:** minor (advisory)
- **Owner:** `devops-engineer` (with `agent-developer` if wired through)
- **Files:** `infra/lib/agent-runtime-stack.ts:163-164,196,519`, `agents/sample-agent/src/galaxy_sample_agent/runtime/audit.py:71`
- **Problem:** the stack accepts `auditRetentionDays` (default 90) and uses it only in the `AuditTableName` output description and the DDB3 nag reason; the runtime writes `expiresAt = recordedAt + 7_776_000` from `AUDIT_TTL_SECONDS`, fixed in Python. Changing the prop misleads the operator into believing retention changed.
- **Why it matters:** misleading configuration surface; dead knob.
- **Suggested fix:** either pass the retention window to the runtime (e.g. `GALAXY_AUDIT_TTL_SECONDS` env consumed by `audit.py`, with a test) or remove the prop and keep 90 days fixed per ADR-0054 D4.
- **Board:** advisory message posted.

#### F8 — Dead duplicated fallback implementation (`model.run_with_fallback`)
- **Severity:** minor (advisory)
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:627-805`, `runtime/entrypoint.py:902-1020`
- **Problem:** `model.run_with_fallback` has no production caller (only `tests/test_model.py`); the runtime executes `Runtime._run_fallback`, a second implementation of the same classification/fallback/observability/error mapping with different default resolution wiring (the former's default resolver omits the agent, token provider and HTTP transport). Two divergent implementations of one rule make later fixes error-prone.
- **Why it matters:** maintainability criterion (no dead code, no duplicate shared functionality); a fix applied to one path can miss the other.
- **Suggested fix:** keep one implementation (e.g. have `Runtime._run_fallback` delegate to `model.run_with_fallback` with injected resolve/secrets/token seams) and delete the other; keep the tests on the surviving path.
- **Board:** advisory message posted.

#### F9 — Eval-double defaults still carry provider/model/base-URL literals; the "no literal" scan is narrower than the claim
- **Severity:** minor (advisory)
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/evals/doubles.py:466-489`, `evals/cases.py:90-112`, `agents/sample-agent/tests/test_model.py:1796-1818`
- **Problem:** `FakeProfile` defaults are `provider="anthropic"`, `base_url="https://93.184.216.34"`, `model_id="eval-model-haiku"` (and `FAST_SECRET_ARN` contains `galaxy-model-anthropic-...`), while `cases.py` deliberately uses neutral placeholders (`eval-provider`, `https://eval.invalid`, `eval-model`) and the build handoff claims neutral placeholders. `test_model__no_provider_base_url_or_model_id_literal_in_agent_configuration` only scans for a short list of vendor hostnames/model prefixes and does not catch these defaults. No runtime path imports `evals`, so this is not a live model call.
- **Why it matters:** the spec scenario "the agent's configuration and repository contain no provider, base URL, model id or credential" is claimed as pinned by a test that does not cover the agent's own source fixtures; misleading claim.
- **Suggested fix:** align `FakeProfile` defaults with the neutral `cases.py` placeholders (or make them required), and either broaden the scan to the neutral-token contract or explicitly exclude `evals/` doubles in the test's docstring and assertion.
- **Board:** advisory message posted.

#### F10 — Test noise and isolation: two Powertools warnings and un-isolated metrics singleton
- **Severity:** minor (advisory)
- **Owner:** `agent-developer` / `test-engineer`
- **Files:** `agents/sample-agent/tests/test_entrypoint.py:926,1799-1825,2003-2030`, `agents/sample-agent/tests/test_model.py:162-164`
- **Problem:** the sample-agent suite (787 passed) emits two `PetertoolsUserWarning: Dimension 'FallbackProfile' has already been added` warnings from `test_entrypoint__unresolvable_fallback_profile_reports_both_profiles` and `test_entrypoint__failed_fallback_reports_both_profiles`. `test_entrypoint.py` monkeypatches only `entrypoint._metrics`; `model._metrics` remains the process singleton and leaks state between tests. The test report's suite table records the run without mentioning the warnings.
- **Why it matters:** review criterion 6 (no warnings or noise in reported test output) and deterministic, isolated tests; a warning on the real metrics singleton is also the symptom of F1.
- **Suggested fix:** patch/clear `model._metrics` (and `audit._metrics`) in the shared fixture or reset metrics between tests; rerun and record the warning count in `factory/test-report.md`.
- **Board:** advisory message posted.

#### F11 — Unbounded `sessionId` / session-header length (nit)
- **Severity:** nit (advisory)
- **Owner:** `agent-developer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/runtime/errors.py:212-219`, `runtime/entrypoint.py:211-237`
- **Problem:** `RequestEnvelope.sessionId` has `min_length=1` but no maximum, and the AgentCore session header is copied unboundedly into the session key, ADK session id and confirmation-store key.
- **Suggested fix:** bound both to a sensible maximum (e.g. 256 characters) and reject longer values with 400; add a boundary test.
- **Board:** advisory message posted.

## What was done well

- **Two-credential split and token handling (D3):** the guard re-validates the caller token with RS256-pinned JWKS and User-only rule, consumes `X-Galaxy-Caller-Token` and never returns or logs it, injects `Authorization` and forwards only `X-Correlation-Id` and `Idempotency-Key` (side-effecting only); the component `Authorization` is the user token and the M2M token never reaches the component. Sentinel tests cover logs, traces, payloads, audit items and answers.
- **Gate order and fail-closed behaviour:** allowlist/exposure → read-only → verified User → live accepted confirmation (stored canonical args only, 600 s expiry, single use) → one `IsAuthorized` with the acting `User` principal (roles from `cognito:groups`, `environment` context, 3 s/single attempt) → gateway → audit. Refusal audit writes happen before the refusal; a failed write keeps the call refused with a contained `audit_write_failed`.
- **Audit table least privilege:** conditional `PutItem` only, `TypeSerializer` marshalling, presence rules validated, no raw arguments/tokens/results, `dynamodb:PutItem` on the table ARN only, no read path.
- **Secrets and configuration:** names/paths only everywhere; `GetSecretValue` scoped to the three named prefixes; M2M and provider credentials held in memory only; `SecretStr` for the cached credential; error messages name only agent/profile/reference; no provider, base URL or model id in runtime configuration.
- **Infra:** prop-driven `AgentRuntimeStack`, gateway targets generated at synthesis from the consumed contracts and typed allowlists (allowlisted operations only, deterministic, closed notifications schema), inline payloads well under the limit, `CUSTOM_JWT` with `allowedClients = [agentRuntimeClientId]` only, one interceptor with `passRequestHeaders`, no credential-provider config, guard role `AWSLambdaBasicExecutionRole` only and no Function URL, runtime role exactly the design grants, four acknowledged nag items with written reasons, no VPC/NAT/hourly-charged resource. `RUNTIME_REGISTRY` is correctly non-publishing and `componentM2mClientIdList` remains publisher-only. `infra/bin/galaxy.ts` is additive only.
- **Tests and traceability:** contract (23), integration (37 + 1 cloud skip), security (28), sample-agent (787), agent-tracing (98), infra (876) all re-run green; ruff/mypy/typecheck/eslint clean; deterministic eval runner 6 PASS / 1 PENDING / exit 0; every one of the 39 ai-agents and 19 model-registry scenarios maps to a named, existing test in `factory/test-report.md`; `openspec validate --strict` valid; repository/output link is clean.

## Checks performed (this assignment, in this checkout)

| Check | Result |
|---|---|
| `node … evidence digest add-agent-runtime-and-mcp-gateway` before and after review | `be17e7780df986b7c8fcbcbcd5ce8997d8d6890aee445d9328398ddd9b86c233` both times (matches assignment) |
| `npx openspec validate add-agent-runtime-and-mcp-gateway --strict` | valid |
| `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | 6 passed, 0 failed, 1 pending, exit 0 |
| `GALAXY_LIVE_EVAL=1 … runner --mode live --json` | `cache-ratio-live` PENDING with shipped case set (basis of F3) |
| `uv run --directory agents/sample-agent pytest tests -q` | 787 passed, 2 warnings (`PetertoolsUserWarning`, F10) |
| `uv run --directory packages/agent-tracing pytest tests -q` | 98 passed |
| `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` (with schemathesis) | 23 passed |
| `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q` | 37 passed, 1 skipped (`@pytest.mark.cloud`) |
| `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | 28 passed |
| `npm --prefix infra test -- --runInBand test/agent-runtime-stack.test.ts test/component-identities-stack.test.ts test/model-registry-stack.test.ts test/capability-routing-stack.test.ts` | 4 suites, 109 passed |
| `npm --prefix infra run typecheck`, `npm --prefix infra run lint` | exit 0 |
| `uv run --directory agents/sample-agent ruff check . && ruff format --check . && mypy --strict src` | clean |
| `uv run --directory packages/agent-tracing ruff check . && mypy --strict src` | clean |
| Traceability spot-check: 39 + 19 scenario names vs report and test files; unit/infra references | 0 missing, all PASS rows |
| Inspection: runtime/guard/generator/stack/workflow/docs source, replay predicate, Powertools metrics emission (empirical), installed Powertools `clear_default_dimensions` semantics | findings F1–F11 recorded |

Not re-run: coverage percentages (reported 93%/97% in the test report), full 37-suite infra Jest run (targeted 4 suites run, 109 tests), cdk synth (reported nag-clean; typecheck/lint re-run), AWS/deployed smoke checks (deploy stage 9.2). VI-1..VI-7 and advisories A-1..A-8 statuses in the test report match the code evidence inspected: VI-2 FastAPI fallback taken (no `bedrock-agentcore` in the lock), VI-3 pinned (google-adk 2.17.1 / litellm 1.116.0), VI-4 local budget verified, VI-7 guard base-set split and Dockerfile contract pinned; VI-1 and deployed legs remain pending 9.2 as recorded.

## Residual risk carried to the director

- F1/F2 require code and test changes before PASS; the security review should re-check the affected boundaries only if the error-handling change alters responses.
- Residuals already accepted by the threat model remain: R-1 (a holder of the runtime M2M secret plus a valid user token can call `tools/call` at the gateway bypassing the runtime confirmation turn; component Cedar still enforces the user), R-4/A-8 (no per-user throttle or token budget), and the deploy-stage items VI-1/VI-4/VI-5/VI-6, A-6/H-9, live cache-ratio measurement.
- Known builder residuals confirmed by inspection: the gateway MCP session has no auto-reinitialize on an expired-session response (`reset_session()` exists but is only called in tests); worth a follow-up advisory once F2 is fixed.
