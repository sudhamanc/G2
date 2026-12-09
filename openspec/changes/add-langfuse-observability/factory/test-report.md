# Test report: add-langfuse-observability

Verdict: **PASS (local portions — tasks 5.1 + 5.2)** · live-trace legs 4.1/4.2 **pending-AWS** (blocked on task 1.3 `galaxy/langfuse` secret + `aws-toolkit` login, expired)
Run: 2026-12-07T08:02Z · git 23c40df (branch `change/add-langfuse-observability`)

Scope of this run: the LOCAL portions of the test tasks only — 5.1 (21-scenario traceability matrix + vitest hook verification + both suites green + coverage) and 5.2 (dependency audits). The live-trace legs (4.1 langfuse-skill self-audit, 4.2 secret-scan build gate) were NOT attempted per the dispatch and are recorded as pending-AWS below.

## 1. Traceability matrix (21 scenarios)

Legend: ✅ = passing automated test (local); 🟡 = verified at foundation level (reference example + stub runners; per-agent adoption is a forward obligation of future agent changes, design › Migration Plan step 3); ⏳ = pending-AWS (needs real traces: task 1.3 secret + aws-toolkit login).

### ai-agents (7 requirements, 13 scenarios) — `packages/agent-tracing` (pytest)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 1 | Every agent execution emits an observability trace | Agent answers an order status question | `tests/test_example_integration.py::test_example_emits_trace_shaped_result_offline` (end-to-end offline: trace name `order-intake:chat`, model-profile `fast` metadata, deterministic trace id, user message as input); `tests/test_adk_scope.py::test_run_agent_wraps_run_async_and_records_final_output`; `tests/test_adk_scope.py::test_root_span_shape_and_user_message_input` | ✅ (token usage/latency per model call come from the ADK openinference instrumentor — exercised live in 4.1; stub runner emits no tokens, noted in demo doc) |
| 2 | Every agent execution emits an observability trace | Trace input excludes internal call arguments | `tests/test_adk_scope.py::test_root_span_shape_and_user_message_input` (root input = user message only); `test_example_emits_trace_shaped_result_offline` (`obs["input"] == {"user_message": QUESTION}`); internal-call nesting is ADK-instrumentor behavior (live check in 4.1) | ✅ |
| 3 | Traces carry correlation, session and user attribution | Correlation id propagates from the API request | `tests/test_adk_scope.py::test_trace_id_is_seeded_from_correlation_id`; `test_propagate_attributes_set_user_session_tags_metadata` (metadata `correlation_id`/`order_id`); `test_example_emits_trace_shaped_result_offline` (`corr-123`, `po-1`) | ✅ |
| 4 | Traces carry correlation, session and user attribution | Multi-turn conversation groups as one session | `test_propagate_attributes_set_user_session_tags_metadata` (single `session_id` propagated per request); `test_example_emits_trace_shaped_result_offline` (`session_id` attribution) | 🟡 foundation-level (ADK session grouping is the platform's; live grouping check in 4.1) |
| 5 | Traces carry correlation, session and user attribution | Execution attributed to the acting user | `test_propagate_attributes_set_user_session_tags_metadata` (`user_id`); `test_example_emits_trace_shaped_result_offline` (`user_id == "u-1"`) | ✅ |
| 6 | Supervisor routing appears nested, without duplicate nodes | Copilot routes to the order-intake agent | `tests/test_adk_scope.py::test_run_agent_wraps_run_async_and_records_final_output` — asserts **exactly one** observation per request (no dispatch span of its own → no duplicate sibling nodes); nesting itself is ADK `sub_agents`/`Workflow` auto-nesting | 🟡 foundation-level (no real copilot/order-intake agents exist yet; per-agent adoption is a forward obligation — design › Migration Plan step 3; live check in 4.1) |
| 7 | Traces exclude secrets and sensitive data | Tool call carrying a credential reference is masked | `tests/test_masking.py::test_pattern_5_keyword_embedded_secret_string`; `test_placeholder_passthrough`; `test_correlation_order_user_ids_never_masked`; plugin side: `tests/masking.test.ts` "pattern 5", "[secret:NAME] survives masking intact" | ✅ |
| 8 | Traces exclude secrets and sensitive data | Trace scan finds no secret values | Task **4.2 secret-scan build gate** over fetched traces (the scan itself is the test) | ⏳ pending-AWS (4.2; local proxy: the 21 masking unit tests prove every pattern redacts the value) |
| 9 | Observability credentials resolve at runtime from the secret store | Agent resolves credentials at startup | `tests/test_credentials.py::test_success_moto`; `tests/test_setup.py::test_default_client_factory_passes_credentials_explicitly` (explicit credentials, never `LANGFUSE_*` env); `tests/test_config.py::test_allowed_hosts_is_never_env_readable`; secret is out-of-band (task 1.3) — no key in repo/committed config by construction | ✅ |
| 10 | Tracing fails open | Platform unreachable does not break the agent | `tests/test_setup.py::test_flush_and_shutdown_idempotent_and_catch_everything`; `test_client_factory_failure_never_raises`; `test_unexpected_failure_never_raises` (export failures never escape; Langfuse export is async best-effort); plugin side: `tests/index.test.ts` fail-open suite (12 new tests, §2) | ✅ |
| 11 | Tracing fails open | Credential resolution failure disables tracing for the run | `tests/test_setup.py::test_credential_failure_yields_disabled_handle` (WARNING + disabled handle, requests complete); `tests/test_credentials.py` (all 12 failure cases → `None` + one value-free WARNING, never raises); plugin side: `tests/index.test.ts` "unresolvable credentials → disabled for the session" | ✅ |
| 12 | One shared tracing foundation for all agents | New agent is traceable without tracing code | `tests/test_example_integration.py::test_example_contains_no_tracing_code_beyond_adoption_calls` (sync-runner guard passes over the example source; no masking/export code of its own); `test_example_emits_trace_shaped_result_offline` | ✅ |
| 13 | One shared tracing foundation for all agents | Tracing disabled by configuration | `test_example_integration.py::test_example_disabled_config_emits_nothing_and_still_answers` (answers normally, zero spans); `tests/test_setup.py::test_disabled_config_creates_no_client_and_no_instrumentor`; `tests/test_adk_scope.py::test_run_agent_disabled_still_runs_and_emits_nothing`; plugin side: `tests/index.test.ts` disable-precedence suite | ✅ |

### factory-observability (6 requirements, 8 scenarios) — `.opencode/plugins/galaxy-factory-tracing` (vitest)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 14 | Factory runs emit subagent traces | A factory run with two subagents produces one tagged trace | `tests/runs.test.ts` "opens one segment per (change, stage) with a deterministic trace id", "sets the factory tags and metadata on the segment root" (`source=factory`/`change=`/`stage=`/`environment=`), "names the agent observation by role and nests it under the segment root"; `tests/index.test.ts` happy path (segment + role-named agent observation wired through the real `setup`) | ✅ local; live Langfuse project check ⏳ (4.1) |
| 15 | Factory runs emit subagent traces | Subagents are individually identifiable | `tests/runs.test.ts` "suffixes a repeat dispatch of the same role with #2, #3" | ✅ |
| 16 | Factory traces carry run correlation | Trace found from the factory log | `tests/runs.test.ts` "opens one segment per (change, stage) with a deterministic trace id" (`traceId = createTraceId("galaxy-factory:<change>:<stage>")` — recomputable from a factory-log entry) + change/stage tags; "two stages → two segment traces" | ✅ local; live filter check ⏳ (4.1) |
| 17 | Factory traces exclude secret values | Secret used by a subagent is traced as a placeholder | `tests/masking.test.ts` "[secret:NAME] survives masking intact", "protects an embedded placeholder inside tool output JSON (pattern 5 would otherwise redact it)", "a placeholder embedded next to a secret still redacts the secret" | ✅ (see m-0396: Python half passes placeholders through whole-value only — cosmetic, leak-free, tracked on the board) |
| 18 | Plugin credentials resolve at startup from the secret store | Plugin starts with resolvable credentials | `tests/credentials.test.ts` "resolves valid credentials (success scenario)", "never logs credential values on success", host-pin tests; `tests/index.test.ts` mask-wiring test (explicit publicKey/secretKey/baseUrl into `LangfuseSpanProcessor`, never env) | ✅ local; "no file contains the credentials" live check ⏳ (4.1; in-memory-only by construction) |
| 19 | Plugin credentials resolve at startup from the secret store | Unresolvable credentials disable tracing | `tests/credentials.test.ts` (missing secret, AccessDenied, malformed JSON, non-https, disallowed host → null + one value-free WARNING, never raises); `tests/index.test.ts` "unresolvable credentials → disabled for the session; factory unaffected" | ✅ (also verified by agent-developer against real opencode v2.4.5 — m-0397) |
| 20 | Plugin fails open | Platform unreachable during a factory run | `tests/index.test.ts` fail-open suite (NEW, 12 tests): dependency-import failure → warning + self-disable; SDK init failure → warning + self-disable; hook-registration failure degrades but setup returns a working cleanup; throwing event handler and throwing hook body are both swallowed and logged locally; `tests/runs.test.ts` "ends every open observation and is idempotent" (shutdown) | ✅ local; live unreachable-platform run ⏳ (4.1) |
| 21 | Tracing is disableable by configuration | Disabled configuration produces no traces | `tests/index.test.ts` disable-precedence suite (NEW): `GALAXY_FACTORY_TRACING_DISABLED=1` → no-op, zero credential work, no hooks, no subscription; `enabled=false` plugin option → same; `enabled=true` does not disable | ✅ (also verified by agent-developer against real opencode — m-0397) |

**Coverage: 21/21 scenarios mapped.** 19 ✅ locally passing, 2 🟡 foundation-level (scenarios 4, 6 — real component agents do not exist yet; per-agent adoption is a forward obligation), 1 ⏳ pending-AWS (scenario 8 — the 4.2 scan gate is itself the test).

## 2. Suites

| Suite | Command | Passed | Failed | Skipped | Duration |
|---|---|---|---|---|---|
| agent-tracing (pytest) | `uv run pytest packages/agent-tracing/tests -q --cov=galaxy_agent_tracing` | 82 | 0 | 0 | 1.2 s |
| factory plugin (vitest) | `npx vitest run` (plugin dir) | 79 | 0 | 0 | 0.5 s |
| plugin typecheck | `npx tsc --noEmit` | clean | — | — | — |
| spec validation | `openspec validate add-langfuse-observability --strict` | valid | — | — | — |

No flaky tests observed (both suites ran green on the first attempt after the new tests were added; no re-runs needed).

**New tests added by test-engineer (task 5.1):** `tests/index.test.ts` (12 cases) — the plugin entry `index.ts` had no direct test coverage; the disable precedence, fail-open self-disable paths, pinned event subset, TM-LF-01 mask wiring and cleanup were previously only verified manually against real opencode (m-0397). They are now automated with all Langfuse/OTel/AWS dependencies mocked (`vi.doMock`, no network/AWS). The design's two mandated hook verifications were already covered: `runs.ts` state machine (`tests/runs.test.ts`, 20 cases) and the **mask-error path** (`tests/masking.test.ts` "mask error path (TM-LF-01, fail-closed)", 4 cases incl. sentinel literal, throw→sentinel, never-the-input, no-re-raise).

## 3. Coverage (threshold: 80% lines on changed packages)

| Package | Lines % | Notes |
|---|---|---|
| `galaxy_agent_tracing` (Python) | **96%** (360 stmts, 13 miss) | per module: `__init__` 100, `adk` 97, `config` 100, `credentials` 100, `masking` 98, `setup` 90, `testing` 96 |
| `galaxy-factory-tracing` plugin (TS) | **91.26%** (v8, `--coverage.include='*.ts'`, tests excluded) | per file: `credentials.ts` 79.8, `handoff.ts` 100, `index.ts` 87.5, `log.ts` 100, `masking.ts` 97.3, `runs.ts` 96.9 |

Notes: `credentials.ts` sits marginally under 80% per-file — the uncovered lines are the real `SecretsManagerClient` construction path, deliberately stubbed in tests (no AWS in unit tests); the package total (91.26%) meets the threshold. Coverage provider `@vitest/coverage-v8` was installed with `npm install --no-save` — `package.json`/`package-lock.json` untouched (verified via `git status`).

## 4. Dependency audits (task 5.2, TM-LF-09)

| Audit | Command | Result |
|---|---|---|
| Python | `uv export` (967 pinned requirements incl. dev group) → `uvx pip-audit -r … --strict` | **clean — no known vulnerabilities** |
| Node (prod) | `npm audit --omit=dev` (plugin dir) | **17 findings (3 critical, 1 high, 13 moderate) — recorded with justification, see below** |
| Lockfiles | `git ls-files` | both committed: root `uv.lock`, plugin `package-lock.json` |
| Dependency surface | `packages/agent-tracing/pyproject.toml` vs design › Dependencies | **exact match, no extras**: `langfuse>=5.3,<6`, `openinference-instrumentation-google-adk>=1.1,<2`, `boto3`, `pydantic>=2`; dev `pytest`, `moto`, `ruff`, `mypy`; no `py-common` dependency (ADR-0017) |

**npm audit justification (recorded, not fixed — task 5.2 allows this):** all 17 findings are transitive dependencies of the exact-pinned `@opencode/plugin@2.4.5` → `@opencode/util@2.4.5` (npm's own tooling stack: `@npmcli/arborist`, `pacote`, `tar`, `glob`, `minimatch`, `cross-spawn`, `sigstore`/`tuf`). Facts:
- `@opencode/plugin` **2.4.5 is the latest published version** (npm registry checked) and the exact pin is a design requirement (matches the installed opencode v2.4.5) — no version bump can fix this; `fixAvailable: false` for 16 of 17.
- **None of the findings touch the plugin's runtime tracing path** (`@langfuse/otel`, `@langfuse/tracing`, `@opentelemetry/sdk-node`, `@aws-sdk/client-secrets-manager` are clean). The vulnerable packages are used by `@opencode/util` for workspace/package management, which the plugin never invokes.
- Exploitability in this context: `cross-spawn` findings are Windows-only (factory runs on macOS/Linux); `tar` findings require extracting an untrusted archive (the plugin extracts none); `minimatch`/`glob` findings require untrusted glob patterns (none are supplied).
- The fix belongs upstream (opencode project). Action: re-run `npm audit --omit=dev` when opencode ships a newer `@opencode/plugin` and the pin is bumped (forward obligation, agent-developer).

## 5. Pending-AWS legs (NOT run — blocked, per dispatch)

| Task | What it needs | Status |
|---|---|---|
| 4.1 langfuse-skill self-audit on both halves (emit real traces from the 2.6 example + a real factory run, fetch with `@langfuse/cli`, audit against freshly-fetched best practices, fix gaps, re-run until clean) | task 1.3 `galaxy/langfuse` secret (devops) + valid `aws-toolkit` login (**expired**) | ⏳ pending-AWS |
| 4.2 mandatory secret-scan build gate over the 4.1 traces, both halves (a hit fails the gate and blocks stage sign-off) | 4.1 output + the same secret/login | ⏳ pending-AWS |
| Live legs of scenarios 8, 14, 16, 18, 20, 21 (real Langfuse project) | same | ⏳ pending-AWS |

Unblocking: devops completes task 1.3 (create `galaxy/langfuse` out-of-band) and the human runs `aws login --profile aws-toolkit`; then re-dispatch 4.1/4.2 to test-engineer. The local test surface (masking, fail-open, disable, state machine, credentials contracts) is already green, so 4.1/4.2 are expected to be verification-only unless the live audit finds export-shape gaps.

## 6. Defects

No defects found in the local test surface.

Cross-references (already on the board, not re-raised):
- **m-0396** (red-flag, agent-developer → backend-developer/technical-designer): placeholder-handling divergence between the two masking halves (Python whole-value-only vs plugin anywhere-in-value). Cosmetic, leak-free; neither spec violated. Relevant to scenario 17 — the plugin (factory traces, the scenario's subject) preserves the placeholder form correctly.
- **m-0397** (review-request, agent-developer → test-engineer): answered in-thread — all four risky spots verified (mask-error path ✅, runs.ts state machine ✅ incl. fake-event-stream lifecycle/`#2` suffix/two-trace-ids/20 000-char truncation, index.ts wiring now automated by the new `tests/index.test.ts`, credentials host-pin/fail-open ✅); pattern-parity re-diff confirmed (patterns 1–10 verbatim, `masking.test.ts` "mirrors the Python list: 10 patterns in order" + `test_masking.py::test_pattern_list_is_ten_ordered_rules`).

## 7. Agent evals

No ADK eval sets exist for this change (no component agents were built or modified — the change adds the tracing foundation and the factory plugin only). The reference adoption example (`packages/agent-tracing-example`) is covered by the offline integration test instead. N/A.
