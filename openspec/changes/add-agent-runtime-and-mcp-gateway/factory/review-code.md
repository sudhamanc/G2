# Code review: add-agent-runtime-and-mcp-gateway (cycle 2)

**Verdict: CHANGES_REQUESTED**

- Change: `add-agent-runtime-and-mcp-gateway` (stage `review-code`, cycle 2, attempt 1)
- Implementation digest: `d130cc71007565dd0db31aa303e7134a2888106983b740d29ddb8303b997873e` (equal before and after this review)
- Test receipt: `testRun eda2994c-135f-4c63-8b8f-10a53be9665f:1`, validation receipt `aa388b77-4c95-4d9c-bcc6-e5ec399dba41:1`
- Reviewed delta: commit `e1c687ff` (fix round 1: runtime `app.py`, `audit.py`, `entrypoint.py`, `errors.py`, `model.py`, their tests, the integration/security regression tests, `design.md` error table, `factory/test-report.md`) plus the whole change re-verified on the new digest.

Cycle 1 findings F1 (EMF metrics never emitted; dimension leak) and F2 (unhandled gateway/auth failures as plain 500 without correlation header) are **verified fixed**, and advisory F10 (Powertools warning noise) is **addressed**. One **new major** finding (F12) blocks PASS: the three module-level Powertools `Metrics` objects share class-level metric/dimension state (Powertools 3.41.0), and the new per-event flush/clear sequence has no lock, so concurrent requests in the FastAPI threadpool can merge, mis-attribute or lose metric sets; the same shared state makes the new F1 security regression test **order-dependent** — it fails when `tests/integration` runs before `tests/security` in one pytest process (reproduced: `1 failed, 66 passed, 1 skipped`), while each suite passes alone. Remaining cycle-1 advisories F3–F9 and F11 stay non-blocking and are carried forward.

## Cycle 1 findings — status in cycle 2

| Id | Severity | Status | Verification |
|---|---|---|---|
| F1 | major | **Fixed** | `model.py`, `entrypoint.py`, `audit.py` now publish through `_publish_metrics`: `add_dimension` → `add_metric` → `flush_metrics()` with `clear_metrics()` in `finally`; `Metrics(namespace="Galaxy", service="sample-agent")` in all three. Real-Powertools tests parse captured stdout EMF: `unit:test_model.py::test_model__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak`, `unit:test_audit.py::test_audit__write_failure_metric_is_emitted_as_emf_and_dimensions_do_not_leak`, `unit:test_entrypoint.py::test_entrypoint__model_usage_metrics_are_emitted_as_emf_without_dimension_leak`, `int::test_model_registry__fallback_profile_is_used_on_primary_failure__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak`, and `sec::...audit_write_failure_keeps_a_refusal_refused` verify one EMF document per event, correct namespace/dimensions/values, empty provider state, and no `PowertoolsUserWarning` for sequential emissions. Recording fakes gained `flush_metrics`/`clear_metrics` and `test_entrypoint` isolates `entrypoint`/`model`/`audit` `_metrics` per test. However, the shared class-level state breaks under concurrency and across suites — see new **F12**. |
| F2 | major | **Fixed** | `entrypoint.py`: `AuthConfig` resolved once at `Runtime` construction (`_load_auth_config`, cached; incomplete → contained 500 `AuthConfigurationInvalid` before token verification); `list_tools` failure → `GatewayUnauthorized` (category `unauthenticated`, covers gateway 401/403 and M2M bearer failure) or `GatewayUnavailable` (other `ToolError`s); `TypeError`/`ValueError` from allowlist/static-prefix building → `GatewayUnavailable`; `Runtime.handle` wraps `_handle` and returns contained `InternalError` (naming only the agent) for any escape other than 400/401, logging correlation id + error type only. `app.py`: `_invoke_handler` split out and `/invocations` wrapped in a catch-all returning JSON 500 `configuration_error` `InternalError` with `X-Correlation-Id` echoed and a structured log record; no plain-text 500 escapes. `errors.py` and `design.md` carry the four new codes (14 total). Tests: `unit:test_entrypoint.py::test_entrypoint__gateway_tools_list_failure_is_a_contained_configuration_error` (parametrized gateway 503/401/malformed/timeout/schema-reject), `...schema_rejecting_tools_list...`, `...m2m_token_failure_at_gateway_discovery_is_gateway_unauthorized`, `...missing_auth_configuration_is_a_contained_configuration_error` (3 env vars), `...auth_configuration_is_resolved_once_and_not_reread_per_request`, `unit:test_app_wrapper.py` unhandled handler / unsupported status / malformed configuration_error body, and `sec::test_security__runtime_error_containment__gateway_and_auth_configuration_failures_are_contained_500_with_correlation_header` (outage, M2M token failure, missing `GALAXY_AUTH_ISSUER`, handler `RuntimeError`; JSON body, header echo, no leak, zero model/component calls). Verified in code and by a fresh 29-test security run. |
| F10 | minor (advisory) | **Addressed** | Sample-agent suite now runs 803 passed with **0 warnings** (no warnings summary; previously two `PowertoolsUserWarning`); `recwarn` assertions in the F1 tests. |
| F3–F9, F11 | minor/nit (advisory) | Open, unchanged | Not touched by fix round 1; remain advisory as recorded below (live eval via seeded fake registry; replay predicate includes component 503/504; unbounded botocore/JWKS timeouts; stdlib loggers; cosmetic `auditRetentionDays`; dead `model.run_with_fallback`; eval-double provider literals; unbounded `sessionId`). |

## New findings

### Major (actionable)

#### F12 — Shared Powertools `Metrics` class-level state: concurrent emissions race, and the new F1 regression test is order-dependent
- **Severity:** major
- **Owner:** `agent-developer` (production emitter and the F1 test); re-test coverage by `test-engineer`
- **Files:** `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:590-628`, `runtime/entrypoint.py:329-362`, `runtime/audit.py:308-333`; `tests/security/test_agent_runtime_and_mcp_gateway.py:1537-1610`; `tests/integration/test_agent_runtime_and_mcp_gateway.py:1249-1335`
- **Problem:** In the installed `aws-lambda-powertools` 3.41.0, `Metrics.__init__` binds every instance to **class-level** dicts (`self.metric_set = self._metrics`, `self.dimension_set = self._dimensions`, etc.; verified: `Metrics().metric_set is Metrics().metric_set` is `True`). The three runtime modules therefore share one metric set and dimension set, and so does any other `Metrics()` in the process (e.g. `galaxy_common.observability.Observability` used by the delivered model-registry handler, which adds `HandlerInvocation`). `_publish_metrics` runs `add_dimension` → `add_metric` → `flush_metrics` → `clear_metrics` with **no lock**; `runtime/app.py:243` calls the sync handler through `run_in_threadpool`, so two concurrent `/invocations` requests (design allows up to 10 concurrent sessions) can interleave: one request's dimensions overwrite/attribute another's metrics, one `flush_metrics()` can emit a partially assembled set, and one `clear_metrics()` can wipe a concurrent request's buffered metrics. The `clear_metrics()` in `finally` can also discard another emitter's pending set.
- **Observed test failure (reproduced in this checkout):**
  - `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` → **1 failed, 66 passed, 1 skipped**: `tests/security/test_agent_runtime_and_mcp_gateway.py::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__audit_write_failure_keeps_a_refusal_refused` fails with `AssertionError: assert ['HandlerInvocation', 'AgentAuditWriteFailed'] == ['AgentAuditWriteFailed']`. The integration runtime-identity tests drive the real model-registry handler, whose `galaxy_common.handler` adds `HandlerInvocation` into the shared class-level metric set; the security test's `audit._metrics.flush_metrics()` then emits that leftover metric alongside its own in the same EMF document (namespace/service taken from the flushing instance — the captured log even shows `service: galaxy-model-registry-contract`).
  - `uv run pytest tests/security/... -q` alone → 29 passed; `tests/security` then `tests/integration` → 67 passed, 1 skipped; `tests/integration` alone → 38 passed, 1 skipped.
- **Why it matters:** the F1 fix's claim ("one EMF metric set per event … nothing leaks into the next emission in a warm container") holds only for sequential emissions from a clean buffer. In the deployed multi-threaded container, metrics can be mis-attributed (wrong `Agent`/`ModelProfile`/`PrimaryProfile`/`FallbackProfile`) or dropped, so the required counts (`ModelFallbackUsed`, `ModelFallbackFailed`, `ModelInputTokens`, `ModelCacheReadTokens`, `AgentAuditWriteFailed`) are not reliable under the design's concurrency. Separately, a new regression test in this change is non-deterministic across the change's own suites and fails in a plausible combined invocation — it must not pass review as "deterministic, isolated" (review criterion 6).
- **Suggested fix:**
  1. Replace the three duplicated `_publish_metrics` copies (see F13) with one shared emitter that does **not** rely on the class-level shared state: either construct a fresh provider per emission with its own dicts (`Metrics(provider=AmazonCloudWatchEMFProvider(namespace="Galaxy", service="sample-agent", metric_set={}, dimension_set={}, metadata_set={}, default_dimensions={}))`) or hold a process-wide `threading.Lock` across the whole add-dimensions → add-metrics → flush → clear sequence (fresh per-emission provider is the cleaner fix because it also stops a foreign `Metrics()` in the process from being flushed/wiped).
  2. Add a concurrency test: two threads calling the emitter concurrently produce two complete, correctly-dimensioned EMF documents with no lost metrics and no warning.
  3. Make the security F1 regression test order-independent: isolate the shared buffer before the scenario (e.g. a fixture that uses an injected fresh provider at the `audit._metrics` seam or clears `Metrics().clear_metrics()`), and assert on the test's own emitted document(s) rather than on the exact global buffer contents. Re-run `pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` as one command and record the result in `factory/test-report.md`.
- **Board:** challenge posted (`@agent-developer`), refs `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py,agents/sample-agent/src/galaxy_sample_agent/runtime/entrypoint.py,agents/sample-agent/src/galaxy_sample_agent/runtime/audit.py,tests/security/test_agent_runtime_and_mcp_gateway.py,tests/integration/test_agent_runtime_and_mcp_gateway.py`.

### Minor (advisory)

#### F13 — `_publish_metrics` is duplicated verbatim in three modules (nit, introduced by the F1 fix)
- **Severity:** nit (advisory)
- **Owner:** `agent-developer`
- **Files:** `runtime/model.py:590-628`, `runtime/entrypoint.py:329-362`, `runtime/audit.py:308-333`
- **Problem:** the same ~25-line emitter with the same `getattr`/`flush`/`clear`/warning logic is copied into three modules (audit's lacks the dimensions argument). The fix for F12 should consolidate it into one shared helper in the runtime package so the lock/fresh-provider semantics exist in exactly one place.
- **Board:** advisory message posted.

### Carried-forward advisories (unchanged from cycle 1, non-blocking)

- **F3** (minor, `agent-developer`): live evaluation mode resolves through the seeded `FakeModelRegistry` and requires a case-file profile override; it does not read the deployed agent's binding, so with the shipped case set `GALAXY_LIVE_EVAL=1` still reports `cache-ratio-live` PENDING (re-verified in cycle 1). Reconcile implementation or design/spec wording.
- **F4** (minor, `agent-developer`): `_REPLAYABLE_CATEGORIES = {"timeout", "unavailable"}` replays a confirmed side-effecting call after component 503/504 and gateway 503/429 too, not only transport timeout/connection error. Tag transport-origin errors.
- **F5** (minor, `agent-developer`): no bounded `botocore` `Config` on Secrets Manager (`secrets_cache.py`, `m2m.py`) or DynamoDB (`audit.py`) clients; `secrets_cache` holds its lock across the fetch; `PyJWKClient` defaults to a 30 s timeout.
- **F6** (minor, `agent-developer`): stdlib `logging.getLogger` in `gateway_client.py`, `m2m.py`, `permission.py` instead of the Powertools structured logger (AGENTS.md §8.5); permission denial/unavailable warnings lack the correlation id.
- **F7** (minor, `devops-engineer`): `auditRetentionDays` stack prop only changes the output description/nag reason; the runtime TTL is fixed at `7_776_000` s in `audit.py`.
- **F8** (minor, `agent-developer`): `model.run_with_fallback` remains dead production code duplicating `entrypoint._run_fallback`.
- **F9** (minor, `agent-developer`): `evals/doubles.py` `FakeProfile` defaults still carry `provider="anthropic"`, a public base-URL literal and `model_id="eval-model-haiku"`, unlike `evals/cases.py`'s neutral placeholders; the no-literal test scans only a narrow token list.
- **F11** (nit, `agent-developer`): `RequestEnvelope.sessionId` and the AgentCore session header copied into the session key have no maximum length.

## What was done well in fix round 1

- F2 is cleanly implemented: static `AuthConfig` resolved once and cached (per-request re-read only while unresolved), four new error codes closed in `errors.CONFIGURATION_ERROR_CODES` (14) and reconciled in `design.md` with triggers and 500 status, contained JSON 500 with `X-Correlation-Id` echoed from both `Runtime.handle` and the route catch-all, messages naming only the agent, logs carrying correlation id and exception type only, and thorough unit + security coverage for gateway outage, M2M bearer failure, schema-rejecting tool list, missing `GALAXY_AUTH_*`, unsupported handler status and a handler `RuntimeError`. No plain-text 500 escapes and no internal detail leaks.
- F1's sequential behaviour is genuinely fixed: metrics are flushed as EMF per event with `clear_metrics` in `finally`, namespace/service set, real-Powertools stdout tests parse the EMF documents, provider state is empty after each emission, and the previous Powertools warning noise is gone (803 passed, 0 warnings).
- The fix did not disturb the security-critical core: two-credential split, guard token consumption/`Authorization` override, gate order with User-only `IsAuthorized` fail-closed, runtime-owned confirmation store, write-before-refuse conditional-`PutItem` audit, least-privilege stack, generated allowlist targets, CI workflow and docs are unchanged and still correct; 39 + 19 scenario traceability remains complete (every referenced test exists and passes).
- Duplicated emitter aside (F13), the fix is small and focused, and the regression tests added by the test engineer are independent of the developer unit tests.

## Checks performed (cycle 2, in this checkout)

| Check | Result |
|---|---|
| `node … evidence digest add-agent-runtime-and-mcp-gateway` before and after review | `d130cc71007565dd0db31aa303e7134a2888106983b740d29ddb8303b997873e` both times (matches assignment) |
| `uv run --directory agents/sample-agent pytest tests -q` | 803 passed, 0 warnings |
| `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | 29 passed |
| `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q` | 38 passed, 1 skipped (`@pytest.mark.cloud`) |
| `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **1 failed, 66 passed, 1 skipped** (F12: `audit_write_failure_keeps_a_refusal_refused`, `['HandlerInvocation', 'AgentAuditWriteFailed'] != ['AgentAuditWriteFailed']`) |
| same files in reverse order (`security` then `integration`) | 67 passed, 1 skipped (confirms order dependence) |
| `uv run --with schemathesis pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` | 23 passed |
| `uv run --directory packages/agent-tracing pytest tests -q` | 98 passed |
| `npm --prefix infra test -- --runInBand` targeted 4 suites | 4 suites, 109 passed |
| `npm --prefix infra run typecheck` and `npm --prefix infra run lint` | exit 0 |
| `uv run --directory agents/sample-agent ruff check . && ruff format --check . && mypy --strict src` | clean |
| `uv run --directory packages/agent-tracing ruff check . && mypy --strict src` | clean |
| `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | 6 passed, 0 failed, 1 pending, exit 0 |
| `npx openspec validate add-agent-runtime-and-mcp-gateway --strict` | valid |
| Traceability re-check: 39 + 19 scenario rows, all names present, 67 ctr/int/sec refs and 76 unit refs exist | 0 missing |
| Powertools 3.41.0 `Metrics` class-level shared state and cross-instance flush behaviour verified empirically | finding F12 confirmed |

Not re-run this cycle: full 37-suite infra Jest (infra unchanged since cycle 1; targeted 4 suites re-run, 109 passed), cdk synth (unchanged), coverage percentages (reported 93%/97% in the re-test), consumed-contract Schemathesis modules (contracts/services unchanged), deployed smoke (deploy stage 9.2). VI-1..VI-7 and advisories A-1..A-8 remain as recorded in the updated `factory/test-report.md`; F10 is now evidenced as 0 warnings.

## Residual risk carried to the director

- F12 must be fixed (and the combined integration+security run re-executed) before PASS. F1/F2's original defects are fixed; no blocker or security regression was found in fix round 1.
- Carried-forward accepted residuals: R-1 (gateway confirmation-gate bypass by a holder of the runtime M2M secret plus a user token; component Cedar still enforces the user), R-4/A-8 (no per-user throttle or token budget), and deploy-stage items VI-1/VI-4/VI-5/VI-6, A-6/H-9, live cache-ratio measurement; the gateway MCP session has no auto-reinitialize on an expiry response.
- Advisory F3 (live evaluation against the deployed bound profile) remains the only substantive advisory; the rest are quality/observability improvements.
