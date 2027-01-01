# Code review: add-agent-runtime-and-mcp-gateway (cycle 3 — final)

**Verdict: PASS**

- Change: `add-agent-runtime-and-mcp-gateway` (stage `review-code`, cycle 3, attempt 1)
- Implementation digest: `3e575956a8af077f7d8d0922a78cee9f3f7a883f37e6818a766e5bc9cbb798a9` (equal before and after this review)
- Test receipt: `testRun dc4c8d56-8c0c-4d64-9f41-23ae6aa004ba:1`, validation receipt `aa388b77-4c95-4d9c-bcc6-e5ec399dba41:1`
- Reviewed delta since cycle 2: commit `9039a8b2` — new shared emitter `runtime/metrics.py::publish_metric_set`, routing of `runtime/model.py`, `runtime/entrypoint.py` and `runtime/audit.py` through it (all three `_publish_metrics` copies removed), new `tests/test_metrics.py`, isolation test in `tests/test_model.py`, new concurrency and foreign-buffer regression tests in `tests/integration` and `tests/security`, `factory/test-report.md` round-2 update (source delta is exactly those four runtime files; no other production, infra, contract or workflow file changed).
- Whole change re-verified on the new digest; security-critical core, stack, generated specs, CI workflow, docs and traceability remain intact.

## Summary

Cycle-2 blocking finding **F12** and nit **F13** are **verified fixed**, and no blocker or major finding remains. The change is accepted.

- **F12 (fixed).** `runtime/metrics.py::publish_metric_set` replaces the three module-level Powertools `Metrics` emitters. Each event is published through a fresh `EphemeralMetrics` (verified in the installed Powertools 3.41.0: `EphemeralMetrics is AmazonCloudWatchEMFProvider`, a non-singleton provider whose `metric_set`/`dimension_set`/`metadata_set`/`default_dimensions` are per-instance — `a.metric_set is b.metric_set` is `False`) and the whole `add_dimension → add_metric → flush_metrics → clear_metrics` sequence runs under one process-wide `threading.Lock`, with `clear_metrics()` in `finally` and emission failures contained (logged with namespace + error type only). A foreign `Metrics()` buffer (e.g. `galaxy_common`'s `HandlerInvocation`) is never read, flushed or cleared, and a shared `Metrics` object at a module seam is deliberately ignored in favour of the isolated provider. Evidence:
  - Unit: `tests/test_metrics.py` (5 tests) — foreign-buffer isolation, two-thread barrier concurrency producing two complete correctly-dimensioned EMF documents with no loss and no `PowertoolsUserWarning`, injected-seam add/flush/clear contract, failure containment + clear in `finally`, and all three call sites routing through the emitter.
  - Developer: `unit:test_model.py::test_model__fallback_metric_is_isolated_from_a_foreign_shared_metrics_buffer` (red before the fix: `['HandlerInvocation','ModelFallbackUsed'] != ['ModelFallbackUsed']`).
  - Independent (test stage): `int::test_model_registry__fallback_profile_is_used_on_primary_failure__two_concurrent_emissions_produce_complete_emf_documents_without_loss` (two threads at a barrier, `reasoning→fast` vs `slow→tiny`, exactly two complete EMF documents with own dimensions/values and no cross-contamination) and `sec::test_ai_agents__side_effecting_tool_calls_require_explicit_permit_and_confirmed_intent__foreign_metrics_buffer_does_not_merge_or_get_cleared_by_audit_emf` (foreign `OtherNamespace` buffer preloaded with `HandlerInvocation`; runtime audit writes emit only `AgentAuditWriteFailed`; flushing the foreign buffer afterwards yields its own untouched document).
  - Order-independence re-run in this checkout: `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` → **69 passed, 1 skipped**; reverse order → **69 passed, 1 skipped**. The cycle-2 `1 failed, 66 passed, 1 skipped` failures is gone.
- **F13 (fixed).** One shared emitter carries the lock/fresh-provider/clear semantics; `_publish_metrics` no longer exists in `model.py`, `entrypoint.py` or `audit.py`; `tests/test_metrics.py::test_metrics__all_runtime_call_sites_emit_through_the_shared_emitter` pins all three call sites; `runtime/metrics.py` at 100% line coverage.
- **Cycle-1 findings F1, F2 and advisory F10** remain verified fixed on this digest (EMF emission per event with real-Powertools tests and zero warnings; AuthConfig resolved once, gateway/auth/escape containment with `X-Correlation-Id` echoed; design error table and `errors.CONFIGURATION_ERROR_CODES` at 14 codes).
- **Unchanged parts re-verified:** two-credential split and guard token consumption/`Authorization` override, gate order with User-only `IsAuthorized` fail-closed, runtime-owned confirmation store, write-before-refuse conditional-`PutItem` audit, read-only runtime M2M identity and additive model-registry audience, least-privilege stack and `RUNTIME_REGISTRY`, generated allowlist-pruned target specs, credential-free SHA-pinned CI workflow, runbook/demo/READMEs, and the 39 ai-agents + 19 model-registry scenario traceability (all rows PASS, every referenced test exists).

## Remaining findings — all advisory, non-blocking

| Id | Severity | Owner | Status | Note |
|---|---|---|---|---|
| F3 | minor (advisory) | `agent-developer` | open | Live eval mode resolves via the seeded `FakeModelRegistry`/placeholder secret ARN, so `GALAXY_LIVE_EVAL=1` with the shipped case set still reports `cache-ratio-live` PENDING even with a configured deployed binding credential; reconcile implementation or design/spec wording. |
| F4 | minor (advisory) | `agent-developer` | open | Replay predicate `{"timeout","unavailable"}` (entrypoint.py) also matches component 503/504 and gateway 503/429 responses, not only transport timeout/connection; tag transport-origin errors. |
| F5 | minor (advisory) | `agent-developer` | open | No bounded `botocore` `Config` on Secrets Manager (`secrets_cache.py`, `m2m.py`) or DynamoDB (`audit.py`) clients; `secrets_cache` holds its lock across the fetch; `PyJWKClient` default 30 s timeout. |
| F6 | minor (advisory) | `agent-developer` | open | Stdlib `logging.getLogger` in `gateway_client.py`, `m2m.py`, `permission.py` instead of Powertools structured logger (AGENTS.md §8.5); permission denial/unavailable warnings lack correlation id. |
| F7 | minor (advisory) | `devops-engineer` | open | `auditRetentionDays` stack prop only affects output description/nag reason; runtime TTL fixed at 7,776,000 s in `audit.py`. |
| F8 | minor (advisory) | `agent-developer` | open | `model.run_with_fallback` remains dead production code duplicating `Runtime._run_fallback`. |
| F9 | minor (advisory) | `agent-developer` | open | `evals/doubles.py` `FakeProfile` defaults still carry `provider="anthropic"`, a public base-URL literal and `model_id="eval-model-haiku"` unlike `evals/cases.py` neutral placeholders; the no-literal test scans only a narrow token list. |
| F11 | nit (advisory) | `agent-developer` | open | `RequestEnvelope.sessionId` and the AgentCore session header copied into the session key have no maximum length. |
| F14 | nit (advisory) | `agent-developer` | new | `_emission_target` ignores a shared `Metrics` object installed at a module `_metrics` seam (correct for production, since shared instances carry class-level state); consequently the round-1 real-`Metrics` seam tests (`test_model.py::test_model__fallback_metrics_are_emitted_as_emf_and_dimensions_do_not_leak`, `test_audit.py::test_audit__write_failure_metric_is_emitted_as_emf_and_dimensions_do_not_leak`) assert `provider.provider.metric_set == {}` on a provider that is never touched — vacuous assertions. The stdout EMF assertions still exercise the real production path, so coverage of behaviour is intact; simplify those tests to drop the vacuous provider-state assertions or inject a `RecordingSink` seam. |

No blocker or major finding is open. Cycle-1 advisories not listed above (F10) are addressed; F1/F2/F12/F13 are verified fixed and their board threads are closed.

## What was done well

- The F12 fix addresses the root cause rather than hiding it: one shared emitter, a per-emission isolated provider (Powertools' documented non-singleton `EphemeralMetrics`), a process-wide lock around the complete add→flush→clear sequence, no dependence on the class-level buffer, and foreign buffers left untouched. The concurrency, foreign-buffer, isolation and no-warning properties are each pinned by unit, developer and independent integration/security tests, and the combined suites now pass in both orders.
- F2 containment is complete and leak-free (four closed configuration-error codes reconciled in `design.md`, only agent/profile/reference in messages, correlation id echoed from both the pipeline and the route catch-all, structured logs carrying correlation id and exception type only).
- EMF metrics were re-verified end to end: `ModelFallbackUsed`, `ModelFallbackFailed`, `ModelInputTokens`, `ModelCacheReadTokens`, `AgentAuditWriteFailed` are emitted per event with the designed namespace and dimensions, and the previous Powertools warning noise is gone (809 passed, 0 warnings).
- Security-critical core, infrastructure and documentation stand unchanged and pass re-verification; traceability is complete (39 + 19 scenarios, 69 ctr/int/sec and 81 unit references all present).

## Checks performed (cycle 3, in this checkout)

| Check | Result |
|---|---|
| `node … evidence digest add-agent-runtime-and-mcp-gateway` before and after review | `3e575956a8af077f7d8d0922a78cee9f3f7a883f37e6818a766e5bc9cbb798a9` both times (matches assignment) |
| `uv run --directory agents/sample-agent pytest tests -q` | 809 passed, 0 warnings |
| `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py tests/security/test_agent_runtime_and_mcp_gateway.py -q` | 69 passed, 1 skipped |
| Same two files reversed (`security` then `integration`) | 69 passed, 1 skipped |
| `uv run pytest tests/security/test_agent_runtime_and_mcp_gateway.py -q` | 30 passed |
| `uv run pytest tests/integration/test_agent_runtime_and_mcp_gateway.py -q` | 39 passed, 1 skipped (`@pytest.mark.cloud`) |
| `uv run --with schemathesis pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q` | 23 passed |
| `uv run --directory packages/agent-tracing pytest tests -q` | 98 passed |
| `npm --prefix infra test -- --runInBand` targeted 4 suites | 4 suites, 109 passed |
| `npm --prefix infra run typecheck` and `npm --prefix infra run lint` | exit 0 |
| `uv run --directory agents/sample-agent ruff check . && ruff format --check . && mypy --strict src` | clean (54 files formatted, 30 source files) |
| `uv run --directory packages/agent-tracing ruff check . && mypy --strict src` | clean |
| `uv run python -m galaxy_sample_agent.evals.runner --mode deterministic --json` | 6 passed, 0 failed, 1 pending, exit 0 |
| `npx openspec validate add-agent-runtime-and-mcp-gateway --strict` | valid |
| Traceability re-check: 39 + 19 scenario rows all PASS, names verbatim, 69 ctr/int/sec refs and 81 unit refs exist; report digest `3e575956…` | 0 missing |
| `EphemeralMetrics` isolation verified empirically (per-instance dicts, not shared; has `flush_metrics`/`clear_metrics`) | confirmed |
| Source delta since cycle 2 limited to `runtime/{metrics,model,entrypoint,audit}.py` plus tests/factory docs | confirmed |

Not re-run this cycle: full 37-suite infra Jest (infra unchanged since cycle 1; targeted 4 suites re-run), cdk synth (unchanged), consumed-contract Schemathesis modules (contracts/services unchanged), coverage percentages (reported 94% on `galaxy_sample_agent`, `runtime/metrics.py` 100% in the round-2 report), deployed smoke (deploy stage 9.2). VI-1..VI-7 and advisories A-1..A-8 remain as recorded in the updated `factory/test-report.md`.

## Residual risk carried to the director

- Accepted residuals unchanged: R-1 (a holder of the runtime M2M secret plus a valid user token can call `tools/call` at the gateway bypassing the runtime confirmation turn; component Cedar still enforces the user), R-4/A-8 (no per-user throttle or token budget), and deploy-stage verification items VI-1/VI-4/VI-5/VI-6, A-6/H-9 and the live cache-ratio measurement. The gateway MCP session has no auto-reinitialize on an expiry response; the advisories in the table above are quality/observability improvements and do not block release.
