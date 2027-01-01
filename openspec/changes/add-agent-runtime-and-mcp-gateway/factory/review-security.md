# Security review — add-agent-runtime-and-mcp-gateway (cycle 3)

Mode: `code` (implementation security review, third and final cycle after
rework round 2).
Stage owner: security-reviewer.
Date: 2027-01-01.
Run: `d9357bc9-6b99-4213-b9f7-e1cdeabd5537`, attempt 1.
Checkout: `change/add-agent-runtime-and-mcp-gateway`, workspace
`add-agent-runtime-and-mcp-gateway`.

- Evidence digest before review: `3e575956a8af077f7d8d0922a78cee9f3f7a883f37e6818a766e5bc9cbb798a9`
- Evidence digest after review: `3e575956a8af077f7d8d0922a78cee9f3f7a883f37e6818a766e5bc9cbb798a9`
  (matches the assigned digest — implementation unchanged during review).
- Test receipt: `dc4c8d56-8c0c-4d64-9f41-23ae6aa004ba:1`.
- Previous cycles: cycle 1 PASS `be17e778…` (advisories ADV-1..ADV-5),
  cycle 2 PASS `d130cc71…` (F1/F2 fix verified).

## 1. Verdict

**PASS**.

No blocker and no major finding. Rework round 2 (review-code F12 major and F13
nit) is fixed and verified: all three runtime metric call sites now route
through one shared emitter that uses a fresh isolated Powertools
`EphemeralMetrics` per event under one process-wide lock with `clear_metrics()`
in `finally`. This adds no sensitive dimension or log field, does not change
grading (dimensions remain `Agent`, `ModelProfile`, `PrimaryProfile`,
`FallbackProfile`; metric names and values unchanged), leaves the contained
error behaviour from cycle 2 intact, and leaves every threat-model control
unchanged. The security suite is now 30 tests, the combined integration +
security run passes in both orders (69 passed, 1 skipped each), and the
sample-agent suite is 809 passed with 0 warnings. Five minor advisories from
cycle 1 remain open and non-blocking (section 6).

## 2. Scope of this cycle

Rework commit reviewed: `9039a8b2` ("fix(agents): isolate runtime EMF metric
emission with one shared locked emitter") against the cycle-2 baseline
`e1c687ff`.

Changed implementation and test files:

- new `agents/sample-agent/src/galaxy_sample_agent/runtime/metrics.py`
  (`publish_metric_set`, `EphemeralMetrics` per event, process-wide lock)
- `agents/sample-agent/src/galaxy_sample_agent/runtime/{model.py,entrypoint.py,audit.py}`
  (three duplicated `_publish_metrics` helpers removed; call sites route
  through the shared emitter; `_metrics` module seam default is now `None`)
- new `agents/sample-agent/tests/test_metrics.py`; updated
  `agents/sample-agent/tests/test_model.py`
- `tests/integration/test_agent_runtime_and_mcp_gateway.py` (two-thread
  concurrent emission test), `tests/security/test_agent_runtime_and_mcp_gateway.py`
  (foreign `Metrics` buffer isolation test)
- `factory/{log,review-code,review-security,test-report}.md` (records only)

Unchanged since cycle 2: all infra stacks, gateway guard, `auth.py`,
`permission.py`, `confirmation.py`, `gateway_client.py`, `m2m.py`, `profile.py`,
`secrets_cache.py`, `prompt.py`, `adk_bridge.py`, `errors.py`, `tool_descriptors.py`,
`packages/agent-tracing`, evals, CI workflow, contracts, dependency manifests
(`git diff e1c687ff 9039a8b2 -- pyproject.toml uv.lock agents/sample-agent/pyproject.toml infra/package.json`
is empty). `git show --stat 9039a8b2 -- agents tests openspec` confirms no infra,
guard, contract, workflow or lockfile edit.

## 3. Evidence run in this checkout (fresh, cycle 3)

All commands ran from the checkout root; output read in full; nothing edited by
this review.

| Check | Command | Result |
|---|---|---|
| Security suite | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **30 passed** (44.88 s) — includes the new foreign-buffer isolation test and the F2 containment test |
| Combined integration + security (integration first) | `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | **69 passed, 1 skipped** (51.17 s) |
| Combined integration + security (security first) | `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py tests/integration/test_agent_runtime_and_mcp_gateway.py -q` | **69 passed, 1 skipped** (47.20 s) |
| Agent unit suite + coverage | `uv run pytest agents/sample-agent/tests -q --cov=galaxy_sample_agent --cov-report=term` | **809 passed, 0 warnings**, **94%** total; `runtime/metrics.py` **100%**, `audit.py` 100%, `confirmation.py` 100%, `errors.py` 100%, `permission.py` 100%, `prompt.py` 100%, `auth.py` 100%, `app.py` 98%, `entrypoint.py` 96%, `model.py` 92%, `gateway_guard` 92–98% |
| Contract suite | `uv run pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` | **23 passed** |
| Infra stack tests (change stacks) | `npm --prefix infra test -- --runInBand test/agent-runtime-stack.test.ts test/component-identities-stack.test.ts test/model-registry-stack.test.ts` | **3 suites, 94 passed** (unchanged code) |
| Deterministic eval suite | `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | exit **0**: 6 passed, 0 failed, 1 pending (`cache-ratio-live`) |
| pip-audit (locked agent set) | `uvx pip-audit==2.10.1 --requirement <exported agent_runtime requirements> --no-deps --disable-pip --format json` | **104 deps, 0 vulnerabilities**, exit 0 |
| npm audit (production set) | `npm audit --omit=dev --json` | **0 vulnerabilities** |
| Secret-shape scan | grep over `runtime/metrics.py`, `tests/test_metrics.py`, the security and integration suites for private keys / `sk-*` / `AKIA*` / `aws_secret_access_key =` | **no hits** |
| Guard runtime isolation | grep `gateway_guard/**` for imports of `galaxy_sample_agent.runtime` | **no matches** (the emitter adds nothing to the guard bundle) |
| Powertools isolation semantics | inspected installed Powertools 3.41.0: two `EphemeralMetrics(namespace, service)` instances have distinct per-instance `metric_set`; two `Metrics()` instances share class-level dicts; `EphemeralMetrics` is not a subclass of `Metrics` | confirms the fix targets the class-level state and the seam check is sound |
| Evidence digest (before / after) | `node .factory/node_modules/software-factory/bin/software-factory.mjs evidence digest add-agent-runtime-and-mcp-gateway` | `3e575956…` before and after — **match** |

## 4. Verification of rework round 2 (F12 / F13) — security properties

| Property | Verification |
|---|---|
| One shared emitter, no class-level Powertools buffer (F12/F13) | `runtime/metrics.py:74-106` `publish_metric_set` is the single emitter; `runtime/audit.py:314-316`, `runtime/entrypoint.py:1213-1217`, `runtime/model.py:612-617` route through it (no `_publish_metrics` remains in the three modules). `runtime/metrics.py:57-71` `_emission_target` returns a fresh `EphemeralMetrics(namespace="Galaxy", service="sample-agent")` when the seam is `None` or a shared `Metrics` wrapper; production default seam is `None` (`_metrics: Any = None` in all three modules), so no module-level `Metrics` buffer is used. |
| Concurrent emissions cannot merge, mis-attribute or drop a set | The add-dimensions → add-metric → flush → clear sequence runs inside one process-wide `threading.Lock` (`runtime/metrics.py:53,88-98`), with `clear_metrics()` in `finally`. Integration test `two_concurrent_emissions_produce_complete_emf_documents_without_loss` (two threads at a barrier; `reasoning→fast` and `slow→tiny`) asserts exactly two complete EMF documents, each with only its own dimensions/values and no cross-contamination; unit `test_metrics.py::test_metrics__two_threads_emit_two_complete_correctly_dimensioned_documents` passes. |
| Foreign `Metrics()` buffer is neither merged into nor cleared by runtime emission | `EphemeralMetrics` has its own per-instance dicts (verified against installed Powertools) and the runtime never calls a foreign `Metrics` instance. Security test `foreign_metrics_buffer_does_not_merge_or_get_cleared_by_audit_emf` (foreign `Metrics(namespace="OtherNamespace")` preloaded with `HandlerInvocation`) asserts two clean `AgentAuditWriteFailed` documents and a later flush of the foreign buffer emitting its own untouched `OtherNamespace` document; unit `test_metrics__emission_ignores_a_foreign_metrics_buffer_and_emits_its_own_document` passes. |
| Order-independent combined suite | Combined integration + security run in both orders: **69 passed, 1 skipped** each on this digest (section 3). The cycle-2 order-dependent failure is gone. |
| No sensitive dimension | Dimensions passed at the only three call sites are `Agent` + `ModelProfile` (`entrypoint.py:1213-1217`), `Agent` + `PrimaryProfile` + `FallbackProfile` (`model.py:612-617`), and none for the audit metric (`audit.py:314-316`). `runtime/metrics.py` adds only the namespace/service constants. No caller token, secret, email, subject id or other caller identifier appears in any dimension. `test_metrics.py` and the integration concurrency test assert the emitted documents carry only those keys. |
| No sensitive log field; emission failure contained | `runtime/metrics.py:99-106` logs only `metric_namespace` and `error_type` on failure, outside the emission lock (so logging cannot deadlock with the lock). Metric emission is best-effort: an exception is caught and never fails the request or the audit path (`test_metrics__emission_failure_is_contained_and_always_clears`). Existing log extras in the changed modules remain `correlation_id`, `agent`, profile names, token counts, tool/component/outcome, `error_type` — unchanged from cycle 2. |
| Grading unchanged | Namespace `Galaxy`, service `sample-agent`, metric names `ModelInputTokens`, `ModelCacheReadTokens`, `ModelFallbackUsed`, `ModelFallbackFailed`, `AgentAuditWriteFailed`, units `Count`, values unchanged; `flush_metrics` still emits one EMF document per event (verified by the EMF-parsing tests). |
| Contained-error behaviour still holds (F2) | `runtime/entrypoint.py:754-783` (`handle` catch-all, `unhandled_runtime_error` in the same fixed-shape `InternalError` body), `runtime/app.py:203-222` (`_internal_error_response`), `:289-296` (route catch-all), `:264` (`_gateway_configuration_error`), `:704-711` (`_load_auth_config`/`_authentication_config`) are unchanged since cycle 2. Security test `test_security__runtime_error_containment__gateway_and_auth_configuration_failures_are_contained_500_with_correlation_header` passed in the 30-test run (and in both combined runs): JSON 500 `configuration_error`, `X-Correlation-Id` echoed, no URL/traceback/token/exception text, no model call or component request on each leg. |
| No new dependency or bundle surface | Dependency manifests unchanged (`git diff e1c687ff 9039a8b2` empty for `pyproject.toml`/`uv.lock`/`infra/package.json`); `EphemeralMetrics` is exported by the already-installed `aws_lambda_powertools`; `gateway_guard/**` imports no runtime module, so the guard bundle (VI-7 base set) is unchanged. |

## 5. Threat-model controls still holding (re-verified on digest 3e575956)

The cycle-1/cycle-2 control matrix was re-checked; none of the controls changed
by rework round 2 (only metric plumbing in three runtime modules).

- **Caller-token forwarding / no service-account bypass** — guard override and
  target header allowlist unchanged; security
  `component_double_receives_user_token_never_m2m_token` and contract
  `component_request_carries_user_token_correlation_and_idempotency_only_for_side_effecting`
  passed in the 30/23-test runs; integration `credential_value_appears_nowhere_in_a_run`
  passed.
- **Fail-closed permission gate / confirmed intent** — `permission.py`,
  `confirmation.py` unchanged; security RF-1/RF-5, confirmation, fail-closed
  matrix tests passed.
- **Refusal/outcome audit, PutItem-only** — `audit.py` only routes the metric
  through the shared emitter; conditional `PutItem`, field validation and
  write-before-refuse unchanged; AST PutItem-only test and audit-items test
  passed.
- **Read-only runtime M2M identity, additive model-registry audience, no hub
  audience** — infra unchanged; component-identities/model-registry stack tests
  (94) and the runtime-identity placement security test passed.
- **Gateway `CUSTOM_JWT` allowedClients / guard `no_acting_user` short-circuit /
  guard logging** — unchanged; security guard refusal tests and the
  acting-user-token sentinel passed (the sentinel still scans runtime logs,
  guard logs, trace, tool payloads, audit items and answer).
- **No secrets in logs, traces, env, error bodies** — acting-user-token and
  provider-credential sentinels passed; the new metric emitter and its failure
  log carry no secret; no secret-shaped string in the rework diff.
- **CI workflow and dependency audits** — workflow unchanged; pip-audit
  104 deps / 0 vulns; `npm audit --omit=dev` 0 vulns.

## 6. Findings

### 6.1 Blocker / major

None. Review-code F12 (shared Powertools `Metrics` state / order-dependent
test) and F13 (duplicated emitter) are fixed (section 4); F1 and F2 remain
fixed from cycle 2; advisory F10 remains addressed.

### 6.2 Minor / nit (advisory, non-blocking)

Carried from cycle 1 (still open; code unchanged; board messages from cycle 1
remain the record: m-5985..m-5989):

| ID | Severity | Owner | File:line | Finding | Suggested fix |
|---|---|---|---|---|---|
| ADV-1 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:188-251` | `validate_provider_url` resolves and rejects blocked ranges before the call but does not pin the validated IP; LiteLLM/urllib re-resolve at connect time (DNS-rebinding TOCTOU). Actor is platform admin (profile `baseUrl`); runtime is PUBLIC-network without VPC or metadata endpoint. | Pin the validated resolved address for the connection (or connect by validated IP preserving SNI/Host). |
| ADV-2 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/model.py:350-373` | `_default_token_transport` uses `urllib.request.urlopen` with default redirect handling for the OAuth client-credentials exchange (client secret in the form body); the LiteLLM provider client follows redirects for `baseUrl`. Low likelihood (admin-written endpoints; credential already sent to the configured endpoint on the first leg). | Disable redirects on both transports (`follow_redirects=False` / non-redirecting opener) or reject 3xx. |
| ADV-3 | minor (advisory) | agent-developer | `agents/sample-agent/src/galaxy_sample_agent/runtime/errors.py:226` | `RequestEnvelope.sessionId` still has `min_length=1` with no `max_length` (same as review-code F11); it becomes a confirmation-store key, ADK session id, trace `session_id` and the echoed response field. | Cap `sessionId` (e.g. 128–256 characters) and reject oversize with 400. |
| ADV-4 | minor (advisory) | devops-engineer | `infra/lib/agent-runtime-stack.ts:411-419` | Runtime execution role trust uses `aws:SourceArn` `runtime/sample_agent*`; a future runtime in this account whose name starts with `sample_agent` would be trusted by the role's secret/VP/PutItem grants. Matches the stated design pattern. | Narrow to the exact runtime ARN once the runtime name is settled. |
| ADV-5 | minor (advisory) | agent-developer | `agents/sample-agent/Dockerfile:27` | The image copies the whole `agents/sample-agent/` package, including `tests/`, `evals/` and `testing/` seams. A-7 resolved by asserting the seams are inert (no production import; import-isolation tests pass) and no route reaches them; image hygiene only. | Exclude `tests/`, `evals/` and `testing/` from the image in a later change. |

No new advisory was raised by rework round 2. Review-code advisories F3–F9,
F11 and the new test-hygiene nit F14 (round-1 seam tests assert provider state
on a provider the isolated emitter never touches; the stdout EMF assertions
still exercise the production path) remain recorded in `factory/review-code.md`
with their owners; none is a security blocker.

No challenge or red-flag thread was raised this cycle (no blocker or major
finding).

## 7. Checks that could not run in this checkout

Unchanged from the prior cycles (assignment residuals):

- **Deployed-boundary integration test** (`@pytest.mark.cloud`,
  `test_model_registry__runtime_identity_and_gateway_tools_list_cloud`) —
  skipped (1 skipped in the combined runs), AWS session expired. Covers H-3 and
  VI-1 at the deployed boundary.
- **Live Langfuse secret-scan gate** — skipped (expired AWS session); offline
  gate unit tests and local sentinel tests pass.
- **`cache-ratio-live` eval case** — PENDING without a provider credential
  (deterministic runner: 6 passed, 0 failed, 1 pending, exit 0).
- **VI-1 deployed gateway `Authorization` override, VI-5 deployed
  `IsAuthorized` parity, H-9 gateway logging configuration** — local
  equivalents pass; deploy smoke and logging inspection scheduled for the
  deploy stage.

## 8. Conclusion

The third and final security-review cycle passes on digest `3e575956…` with
testRun `dc4c8d56-8c0c-4d64-9f41-23ae6aa004ba:1`. Rework round 2 resolves the
metrics concurrency/isolation defect without introducing sensitive dimensions
or log fields, keeps grading unchanged, leaves the contained-error and
auth-configuration behaviour intact, and adds no dependency, bundle or secret
surface. The full set of threat-model controls verified in cycles 1–2 still
holds, the combined integration + security suites pass in both orders, the
sample-agent suite is green with zero warnings at 94% (new module 100%), and
dependency audits remain clean. The five carried minor advisories and the
deferred deploy-stage checks carry no blocking risk.

**Verdict: PASS.**
