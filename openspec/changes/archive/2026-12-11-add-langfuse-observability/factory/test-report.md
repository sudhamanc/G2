# Test report: add-langfuse-observability

Verdict: **PASS — live-trace legs (4.1/4.2) green after the fix cycle** — the plugin loads and traces under opencode 2.4.5 (m-0983/m-0985 fixed, verified live), the secret-scan gate passes on BOTH halves with the m-0984 accepted-risk allowlist implemented (lld-1), and both self-audits are clean. See §9 (re-run); §8 is the original blocked run, kept as the record.
Run: 2026-12-11T06:55Z · git 5f70ba1+ (branch `change/add-langfuse-observability`) — build⇄test cycle 2 of 3
Previous run: 2026-12-11T05:45Z · git 6f244a7 — FAIL: 3 open defects blocked the live legs (m-0983, m-0985, m-0984); all three resolved (§9).
Earliest run: 2026-12-07T08:02Z · git 23c40df — local portions (5.1 + 5.2) PASS; live legs were pending-AWS then.

Scope of this run: the LIVE-trace legs — 4.1 (langfuse-skill self-audit on both halves) and 4.2 (mandatory secret-scan build gate) — RE-RUN after the agent-developer plugin fixes (m-0983/m-0985), the m-0984 gate-semantics decision (lld-1 accepted-risk allowlist, implemented in `tests/security/secret_scan_gate.py`) and the lld-2/lld-3 follow-ups. The local surface (§1–§7) is the 2026-12-07 record, unchanged and re-verified green in this run (§9.5).

> **Parallel-session note:** a second test-engineer session was active on the same tasks (4.1/4.2) in this worktree during this run. It raised m-0983 (plugin load failure) and m-0984 (public-key gate semantics) and built the canonical secret-scan gate (`tests/security/secret_scan_gate.py`); this session raised m-0985 (handoff detection), built the live runner, and wrote this reconciled report. The two runs are consistent (same public-key finding; same zero-factory-trace outcome). The factory should treat 4.1/4.2 as one workstream and reconcile the two handoffs.

## 1. Traceability matrix (21 scenarios)

Legend: ✅ = passing automated test (local); 🟡 = verified at foundation level (reference example + stub runners; per-agent adoption is a forward obligation of future agent changes, design › Migration Plan step 3); ⏳ = pending-AWS (needs real traces: task 1.3 secret + aws-toolkit login).

> **Live-leg update (2026-12-11, §8):** scenario 8's gate has now RUN — result HIT (m-0984, gate-semantics decision); scenarios 14/16 live Langfuse-project checks are BLOCKED on the plugin defects (m-0983 load + m-0985 handoff detection); scenario 18's live credential-resolution check is now ✅ (verified in the live run); scenario 20's live unreachable-platform leg was not exercised (platform reachable; unit coverage stands).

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
| 8 | Traces exclude secrets and sensitive data | Trace scan finds no secret values | Task **4.2 secret-scan build gate** over fetched traces (the scan itself is the test) | ❌ **gate RAN (2026-12-11) — HIT**: live publicKey found in the Python-half trace metadata (`scope.attributes.public_key`); m-0984 (§8). Gate tooling: `tests/security/secret_scan_gate.py` |
| 9 | Observability credentials resolve at runtime from the secret store | Agent resolves credentials at startup | `tests/test_credentials.py::test_success_moto`; `tests/test_setup.py::test_default_client_factory_passes_credentials_explicitly` (explicit credentials, never `LANGFUSE_*` env); `tests/test_config.py::test_allowed_hosts_is_never_env_readable`; secret is out-of-band (task 1.3) — no key in repo/committed config by construction | ✅ (live-verified 2026-12-11: the live run resolved the real secret and exported) |
| 10 | Tracing fails open | Platform unreachable does not break the agent | `tests/test_setup.py::test_flush_and_shutdown_idempotent_and_catch_everything`; `test_client_factory_failure_never_raises`; `test_unexpected_failure_never_raises` (export failures never escape; Langfuse export is async best-effort); plugin side: `tests/index.test.ts` fail-open suite (12 new tests, §2) | ✅ |
| 11 | Tracing fails open | Credential resolution failure disables tracing for the run | `tests/test_setup.py::test_credential_failure_yields_disabled_handle` (WARNING + disabled handle, requests complete); `tests/test_credentials.py` (all 12 failure cases → `None` + one value-free WARNING, never raises); plugin side: `tests/index.test.ts` "unresolvable credentials → disabled for the session" | ✅ |
| 12 | One shared tracing foundation for all agents | New agent is traceable without tracing code | `tests/test_example_integration.py::test_example_contains_no_tracing_code_beyond_adoption_calls` (sync-runner guard passes over the example source; no masking/export code of its own); `test_example_emits_trace_shaped_result_offline` | ✅ |
| 13 | One shared tracing foundation for all agents | Tracing disabled by configuration | `test_example_integration.py::test_example_disabled_config_emits_nothing_and_still_answers` (answers normally, zero spans); `tests/test_setup.py::test_disabled_config_creates_no_client_and_no_instrumentor`; `tests/test_adk_scope.py::test_run_agent_disabled_still_runs_and_emits_nothing`; plugin side: `tests/index.test.ts` disable-precedence suite | ✅ |

### factory-observability (6 requirements, 8 scenarios) — `.opencode/plugins/galaxy-factory-tracing` (vitest)

| # | Requirement | Scenario | Test(s) | Result |
|---|---|---|---|---|
| 14 | Factory runs emit subagent traces | A factory run with two subagents produces one tagged trace | `tests/runs.test.ts` "opens one segment per (change, stage) with a deterministic trace id", "sets the factory tags and metadata on the segment root" (`source=factory`/`change=`/`stage=`/`environment=`), "names the agent observation by role and nests it under the segment root"; `tests/index.test.ts` happy path (segment + role-named agent observation wired through the real `setup`) | ❌ **live check FAILED (2026-12-11)**: a real opencode v2.4.5 factory dispatch produced **no trace** — handoff detection broken against the installed opencode (m-0983 load + m-0985 detection, §8). Unit suite green; live leg blocked on the fix |
| 15 | Factory runs emit subagent traces | Subagents are individually identifiable | `tests/runs.test.ts` "suffixes a repeat dispatch of the same role with #2, #3" | ✅ |
| 16 | Factory traces carry run correlation | Trace found from the factory log | `tests/runs.test.ts` "opens one segment per (change, stage) with a deterministic trace id" (`traceId = createTraceId("galaxy-factory:<change>:<stage>")` — recomputable from a factory-log entry) + change/stage tags; "two stages → two segment traces" | ❌ live filter check BLOCKED (no trace emitted — m-0983 + m-0985, §8); the deterministic trace id itself was recomputed successfully (`fc4dbd9b685d576c6db6fb7317914ee3`) |
| 17 | Factory traces exclude secret values | Secret used by a subagent is traced as a placeholder | `tests/masking.test.ts` "[secret:NAME] survives masking intact", "protects an embedded placeholder inside tool output JSON (pattern 5 would otherwise redact it)", "a placeholder embedded next to a secret still redacts the secret" | ✅ (see m-0396: Python half passes placeholders through whole-value only — cosmetic, leak-free, tracked on the board) |
| 18 | Plugin credentials resolve at startup from the secret store | Plugin starts with resolvable credentials | `tests/credentials.test.ts` "resolves valid credentials (success scenario)", "never logs credential values on success", host-pin tests; `tests/index.test.ts` mask-wiring test (explicit publicKey/secretKey/baseUrl into `LangfuseSpanProcessor`, never env) | ✅ **live-verified (2026-12-11)**: the real factory run resolved `galaxy/langfuse` with no WARNING, initialized the SDK, and registered hooks (§8.2) |
| 19 | Plugin credentials resolve at startup from the secret store | Unresolvable credentials disable tracing | `tests/credentials.test.ts` (missing secret, AccessDenied, malformed JSON, non-https, disallowed host → null + one value-free WARNING, never raises); `tests/index.test.ts` "unresolvable credentials → disabled for the session; factory unaffected" | ✅ (also verified by agent-developer against real opencode v2.4.5 — m-0397) |
| 20 | Plugin fails open | Platform unreachable during a factory run | `tests/index.test.ts` fail-open suite (NEW, 12 tests): dependency-import failure → warning + self-disable; SDK init failure → warning + self-disable; hook-registration failure degrades but setup returns a working cleanup; throwing event handler and throwing hook body are both swallowed and logged locally; `tests/runs.test.ts` "ends every open observation and is idempotent" (shutdown) | ✅ local; live unreachable-platform leg not exercised in the 2026-12-11 run (platform reachable); the live run did confirm a plugin-internal error (handoff WARNING) left the factory run unaffected (exit 0) |
| 21 | Tracing is disableable by configuration | Disabled configuration produces no traces | `tests/index.test.ts` disable-precedence suite (NEW): `GALAXY_FACTORY_TRACING_DISABLED=1` → no-op, zero credential work, no hooks, no subscription; `enabled=false` plugin option → same; `enabled=true` does not disable | ✅ (also verified by agent-developer against real opencode — m-0397) |

**Coverage: 21/21 scenarios mapped.** 2026-12-07 local run: 19 ✅, 2 🟡 foundation-level (scenarios 4, 6), 1 ⏳ (scenario 8). 2026-12-11 live run: scenario 8 ❌ (gate HIT — m-0984), scenarios 14/16 ❌/blocked live (m-0983 + m-0985), scenario 18 ✅ live.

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

## 5. Pending-AWS legs — RESOLVED 2026-12-11 (see §8)

The 2026-12-07 run left 4.1/4.2 pending-AWS (task 1.3 secret + expired aws-toolkit login). Both are now unblocked and were executed: the secret exists (`galaxy/langfuse`, three fields, `baseUrl=https://us.cloud.langfuse.com`) and the login is valid. Results and the defects they found are in §8. The live legs of scenarios 14/16/20 remain blocked on defects m-0983 + m-0985 (plugin load + handoff detection).

## 6. Defects

No defects found in the local test surface.

Cross-references (already on the board, not re-raised):
- **m-0396** (red-flag, agent-developer → backend-developer/technical-designer): placeholder-handling divergence between the two masking halves (Python whole-value-only vs plugin anywhere-in-value). Cosmetic, leak-free; neither spec violated. Relevant to scenario 17 — the plugin (factory traces, the scenario's subject) preserves the placeholder form correctly.
- **m-0397** (review-request, agent-developer → test-engineer): answered in-thread — all four risky spots verified (mask-error path ✅, runs.ts state machine ✅ incl. fake-event-stream lifecycle/`#2` suffix/two-trace-ids/20 000-char truncation, index.ts wiring now automated by the new `tests/index.test.ts`, credentials host-pin/fail-open ✅); pattern-parity re-diff confirmed (patterns 1–10 verbatim, `masking.test.ts` "mirrors the Python list: 10 patterns in order" + `test_masking.py::test_pattern_list_is_ten_ordered_rules`).

## 7. Agent evals

No ADK eval sets exist for this change (no component agents were built or modified — the change adds the tracing foundation and the factory plugin only). The reference adoption example (`packages/agent-tracing-example`) is covered by the offline integration test instead. N/A.

## 8. Live-trace legs (tasks 4.1 + 4.2) — 2026-12-11 run

Environment: Langfuse Cloud US (`https://us.cloud.langfuse.com`), secret `galaxy/langfuse` (Secrets Manager us-east-2, `aws-toolkit` profile), opencode **v2.4.5**, `langfuse` Python SDK **5.3.0**, `@langfuse/otel`/`@langfuse/tracing` **6.2.0**. Fetched payloads live outside the repo (`$TMPDIR/opencode/langfuse-audit/`) — fetched traces are internal/confidential (TM-LF-02); nothing fetched is committed.

**Docs-first:** the best-practices page was fetched fresh at run time (`https://langfuse.com/docs/observability/best-practices.md`); the masking page was re-fetched for the scope-attribute finding (`https://langfuse.com/docs/observability/features/masking.md`).

**Defects found (all open, all block 4.1/4.2):**

| Board thread | Defect | Owner | Blocks |
|---|---|---|---|
| **m-0983** (red-flag) | Plugin **fails to load** under opencode's strip-only TS loader — TS parameter properties (`index.ts` L295/L316) → `ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX`; zero `source=factory` traces ever | agent-developer | factory half of 4.1/4.2 |
| **m-0985** (red-flag) | Plugin **handoff detection broken** against opencode 2.4.5 — dispatch tool is `subagent` not `task` (fallback dead) + child first message is preambled (`parseHandoff` start-of-message requirement fails); emits zero traces **even when the plugin loads** | agent-developer | factory half of 4.1/4.2 (together with m-0983) |
| **m-0984** (challenge) | Secret-scan gate **HITs on the Langfuse public key** (`scope.attributes.public_key`) — an unavoidable SDK instrumentation-scope attribute that `mask_otel_spans` cannot reach; the gate as worded ("key pair") can never pass on the Python half. Needs a gate-semantics decision | technical-designer (spec wording may also need product-analyst) | 4.2 sign-off |

### 8.1 Python half — real trace emitted, fetched, audited

- **Emitted:** new test tooling `packages/agent-tracing/tests/live/run_example_live.py` runs the reference adoption example through the REAL path (`build_handle()` → `setup_tracing()` → real credential resolution from Secrets Manager → real Langfuse client → real export). Trace id `f1c4ed89e4463f78294aee5fe85a3203` — deterministic, `create_trace_id(seed="corr-selfaudit-python-001")`, recomputable.
- **Fetched:** `@langfuse/cli api observations list --trace-id … --fields core,basic,io,metadata,trace_context,usage,metrics,model --all --json` → 1 observation.
- **Audit vs the freshly-fetched best-practices doc:**

| Best-practices criterion | Result |
|---|---|
| Trace scope: one self-contained unit of work | ✅ one agent turn = one trace |
| Correct observation types | ✅ SPAN (stub runner — no LLM calls; the ADK instrumentor supplies GENERATIONs for real agents) |
| Correct nesting, no dangling observations | ✅ single root, no children |
| No aggregated whole-loop generation | ✅ n/a (no generations in the stub example) |
| Names: stable, verb-first, no dynamic values | ✅ `order-intake:chat` — spec-pinned `<agent>:<operation>` shape; the order id rides metadata, not the name |
| Root input/output meaningful (user message / response) | ⚠️ minor observation: input is `{"user_message": "…"}` (single-key JSON wrapper); best practice prefers the bare user message. The shape is spec-pinned (the integration test asserts it) — owner/factory judgment, non-blocking |
| Metadata for request context | ✅ `correlation_id`, `order_id`, `model_profile` |
| Model/tokens/cost on generations | ⚠️ expected-absent (stub runner, no LLM calls; noted in the demo doc) |
| Tags: small set of independent labels | ✅ `source=product-agent` / `agent=order-intake` / `environment=dev` (spec-pinned scheme) |
| Environment set | ✅ `dev` |
| User id / session id | ✅ `u-selfaudit` / `sess-selfaudit-001` |
| No noisy observations | ✅ single clean observation |
| **No secret values in payloads (spec MUST NOT + 4.2 gate)** | ❌ **the live Langfuse publicKey appears in trace metadata as `scope.attributes.public_key` — m-0984 (gate-semantics decision)** |

- **The public-key finding (m-0984, in discussion — not a settled defect):** the Langfuse Python SDK v5.3.0 hardcodes the public key as an OTel **instrumentation-scope** attribute (`langfuse/_client/resource_manager.py` L148/L274: `get_tracer(..., attributes={"public_key": public_key})`); the backend surfaces scope attributes as `scope.attributes.*` observation metadata. `mask_otel_spans` **cannot** reach instrumentation scope (documented: "The hook can only change span attributes. It cannot change … instrumentation scope"; `langfuse/types.py` `OtelSpanData` docstring). So **every** trace from **any** Langfuse Python SDK v5 user carries it — inherent, not a galaxy defect. The public key is a public identifier (cannot authenticate alone; the secret key is required), but the gate wording ("key pair") and the ai-agents spec ("Credentials … MUST NOT be … in trace payloads") read as covering it → the gate HITs and, as worded, can never pass on the Python half. **The secretKey was NOT found anywhere** in the payload (clean). Resolution is a board decision (m-0984): either narrow the gate's hard known-value scan to the secret key + fixtures and record the public key as an explicit accepted-risk entry (alongside the TM-LF-02 residual), or — if the public key must be treated as a secret — fix it upstream in the Langfuse SDK (out of this change's control) or via a custom `span_exporter` that strips the scope attribute before export. Spec-wording clarification may also need product-analyst.

### 8.2 Plugin half — real factory run: NO traces (m-0983 load failure + m-0985 handoff detection)

- **Run:** a real opencode v2.4.5 factory dispatch in this worktree (`opencode run --standalone --print-logs --auto`, AWS_PROFILE=aws-toolkit) instructing the primary agent to dispatch one `subagent`-tool child whose prompt begins with a valid `FACTORY HANDOFF` block (`change: add-langfuse-observability`, `stage: test`, `role: test-engineer`), the child reading README.md and replying `HANDOFF-OK`.
- **Two distinct plugin defects, both blocking:**
  1. **Load failure (m-0983, raised by the parallel session):** under the opencode **background service** (the factory's real execution environment), the plugin **fails to load** — its TS parameter properties (`index.ts` L295/L316) are rejected by Node's strip-only TS loader (`ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX`). Confirmed in `~/.local/share/opencode/log/opencode.log` across three worktrees and runs 3d341530/7bb72565 (2026-12-09→11); zero `source=factory` traces ever. The vitest suite cannot catch this (it compiles TS with a real transformer).
  2. **Handoff detection (m-0985, this session):** in **this** `--standalone` run the plugin **did load and run** (log: "loading plugin … galaxy-factory-tracing", zero "failed to load"; the plugin's own WARNING was emitted and it processed the child session) — yet emitted **no trace**: `[galaxy-factory-tracing] WARNING no parseable FACTORY HANDOFF for child session ses_d9c6e5e7cffeiSP58g21a0gfat; not traced`. Two root causes, both design assumptions invalidated by the installed opencode 2.4.5: (a) the dispatch tool is named **`subagent`**, not `task` (opencode DB: 489 `subagent` tool parts, **0** `task`; hook event shape confirmed against `@opencode/plugin` 2.4.5 types) → `index.ts`'s `event.tool === "task"` fallback gate never fires; (b) opencode prepends `"You are a subagent spawned by another session.\n"` to every child session's first user message (DB: the child's first message is preamble + handoff; 400/478 stored handoff messages carry the preamble) → `parseHandoff`'s start-of-message requirement never matches. **Both paths fail on every real dispatch → zero factory traces even after the m-0983 load fix.**
- **What worked live (verified in this run):** plugin auto-discovery; **credential resolution from `galaxy/langfuse` with no WARNING** (scenario 18 live-verified); Langfuse SDK init; hook registration; event subscription; fail-open (the run completed, exit 0 — the plugin's local WARNING did not affect the factory run).
- **Net effect:** the factory half of 4.1/4.2 cannot be satisfied until **both** m-0983 and m-0985 are fixed (load + detection). Scenarios 14/16 live legs stay blocked.

### 8.3 Secret-scan build gate (task 4.2) — built, run, HIT on the Python half

Canonical gate tooling (committed): **`tests/security/secret_scan_gate.py`** — a repeatable command (run from the repo root):

```sh
# LIVE — fetch traces from the Langfuse project and scan them:
AWS_PROFILE=aws-toolkit uv run --package galaxy-agent-tracing \
    python tests/security/secret_scan_gate.py [--trace-id <id> ...]
# OFFLINE — scan previously fetched observation JSON files:
uv run --package galaxy-agent-tracing python tests/security/secret_scan_gate.py --trace-file a.json b.json
```

Two checks, a hit on either FAILS the gate (exit 1) and blocks stage sign-off: (1) **known-secret-value scan** — the Langfuse key pair (read from `galaxy/langfuse` at runtime, never committed) + the fixture AWS keys must appear nowhere; (2) **MASK_PATTERNS pattern-gap check** — the shared masking list (`galaxy_agent_tracing.masking.MASK_PATTERNS`, the artifact both halves mirror) run over each payload (`[secret:NAME]` placeholders excluded). Secret values are never printed (hits report a stable label + observation id + field path + a redacted snippet). Exit codes: 0 clean / 1 hit / 2 could-not-run.

Results (this run):

| Half | Gate result | Detail |
|---|---|---|
| python | **HIT — gate failed** | `secret_scan_gate.py --trace-id f1c4ed89e4463f78294aee5fe85a3203` → 2 hits, both the **public key** at `metadata.scope.attributes.public_key` (known-secret `langfuse-public-key` + mask-pattern `langfuse-public-key`); **secretKey absent (clean)**; fixture AWS keys absent. Resolution is the m-0984 decision (the public key is an unavoidable SDK scope attribute). |
| plugin | **BLOCKED — no traces to scan** | happy path broken (m-0983 + m-0985, §8.2); re-run the gate after the fixes. The deterministic trace id to fetch is `fc4dbd9b685d576c6db6fb7317914ee3` (`createTraceId("galaxy-factory:add-langfuse-observability:test")`). |

**Go-live checklist:** the gate must be **CLEAN on both halves** before sign-off (design › Test design hooks; threat-model TM-LF-02). Current state: python **HIT** (m-0984 decision pending), plugin **blocked** (m-0983 + m-0985). Recorded here for task 7.2 (deploy report) to carry onto the go-live checklist alongside the key-rotation gate.

### 8.4 Regression re-verification (this run)

| Suite | Result |
|---|---|
| agent-tracing pytest | **82 passed** (coverage 97% lines — threshold 80% met) |
| factory plugin vitest | **81 passed** (6 files) |

Note: the workspace `.venv` was corrupted by the worktree move (stale shebangs, partial pytest/moto installs) and was recreated with `uv sync --all-packages` before this run; no repo files were affected (`.venv` is gitignored).

## 9. Re-run after fixes (tasks 4.1 + 4.2, build⇄test cycle 2) — 2026-12-11

Environment: unchanged from §8 (Langfuse Cloud US, secret `galaxy/langfuse`, aws-toolkit profile, opencode 2.4.5, langfuse Python SDK 5.3.0, @langfuse/otel 6.2.0). Fetched payloads live outside the repo (`$TMPDIR/opencode/langfuse-audit/`); nothing fetched is committed.

**What changed since §8:** agent-developer fixed m-0983 (strip-only load: explicit fields cb29a24, `.ts` import extensions 515b380, `spanContext()` c15b2e0) + m-0985 (`subagent` tool gate + bounded preamble tolerance cb29a24) with discriminating tests (39a2a4f, 687458d); technical-designer decided the m-0984 gate semantics (option (a), m-0991/m-0993, design 1e4dc1e); product-analyst applied the lld-2 spec clarification (bb474b7); backend-developer applied lld-3 (embedded-placeholder protect/restore, 48616e5 + 5ff3b19, verified in-thread m-1010). This session implemented **lld-1** — the accepted-risk allowlist in `tests/security/secret_scan_gate.py` (commit 5f70ba1) — exactly as specified in design.md › Test design hooks › "Accepted-risk allowlist", with 12 new unit tests (`tests/security/test_secret_scan_gate.py`).

### 9.0 lld-1 — accepted-risk allowlist (gate-tool change, commit 5f70ba1)

Implemented per design › Consequences: a hit is downgraded to an accepted-risk record ONLY on an exact match of BOTH the label AND the field path `metadata.scope.attributes.public_key`; the known-secret scan still scans the publicKey value everywhere (any other occurrence still fails); the mask-pattern (pk-lf-) match at the allowlisted path is accepted only when the matched text EQUALS the known publicKey; the secret key + fixture AWS keys have no accepted path; accepted records print (human line + `--json` `acceptedRisk`, each with the justification) but do not fail the gate; fail-closed on anything unrecognised. Also fixed the gate's placeholder-gap exclusion to mirror production masking (`masking._protect_placeholders`) so a pattern-5 match starting INSIDE a `[secret:NAME]` placeholder is not reported as a gap (m-0396 contract). 12/12 gate unit tests pass.

### 9.1 Python half — re-run: emitted, fetched, audited, gate CLEAN

- **Emitted:** `packages/agent-tracing/tests/live/run_example_live.py` re-run through the real adoption path — status `emitted`, trace id `f1c4ed89e4463f78294aee5fe85a3203` (deterministic, `create_trace_id(seed="corr-selfaudit-python-001")`), answer "Order po-1 is in_progress." The only WARNING is the expected fail-open GoogleADKInstrumentor note (google-adk not installed in this env; the stub runner makes no LLM calls).
- **Fetched:** `@langfuse/cli api observations list --trace-id f1c4ed89… --fields core,basic,io,metadata,trace_context,usage,metrics,model --all --json` → 2 observations (the §8 run + this re-run; both `SPAN order-intake:chat`).
- **Audit vs the freshly-fetched best-practices doc** (`https://langfuse.com/docs/observability/best-practices.md`, re-fetched at run time):

| Best-practices criterion | Result |
|---|---|
| Trace scope: one self-contained unit of work | ✅ one agent turn = one trace |
| Correct observation types | ✅ SPAN (stub runner — no LLM calls; the ADK instrumentor supplies GENERATIONs for real agents) |
| Correct nesting, no dangling observations | ✅ single root per run, no children |
| No aggregated whole-loop generation | ✅ n/a (no generations in the stub example) |
| Names: stable, verb-first, no dynamic values | ✅ `order-intake:chat` — spec-pinned `<agent>:<operation>`; the order id rides metadata |
| Root input/output meaningful | ⚠️ unchanged minor observation from §8.1: input is the `{"user_message": "…"}` wrapper; best practice prefers the bare user message. Shape is spec-pinned (integration test asserts it) — non-blocking, owner/factory judgment |
| Metadata for request context | ✅ `correlation_id`, `order_id`, `model_profile` |
| Model/tokens/cost on generations | ⚠️ expected-absent (stub runner, no LLM calls) |
| Tags: small set of independent labels | ✅ `source=product-agent` / `agent=order-intake` / `environment=dev` |
| Environment set | ✅ `dev` |
| User id / session id | ✅ `u-selfaudit` / `sess-selfaudit-001` |
| No noisy observations | ✅ two clean observations, no HTTP/DB clutter |
| **No secret values in payloads** | ✅ **secretKey absent; fixture AWS keys absent; the publicKey appears ONLY at `metadata.scope.attributes.public_key` — now an accepted-risk record (m-0984), not a failure** |

- **Gate (4.2, python half):** `AWS_PROFILE=aws-toolkit uv run --package galaxy-agent-tracing python tests/security/secret_scan_gate.py --trace-id f1c4ed89e4463f78294aee5fe85a3203` → **RESULT: CLEAN, exit 0** — 2 observations scanned, 0 hits, **4 accepted-risk records** (2 observations × {known-secret `langfuse-public-key`, mask-pattern `mask-pattern:langfuse-public-key`}, all at `metadata.scope.attributes.public_key`, each carrying the m-0984 justification). The §8 HIT is now the accepted record the decision intended.

### 9.2 Plugin half — re-run: real factory traces exist, audited, gate CLEAN

- **Traces:** the agent-developer's live factory dispatch (2026-12-11T06:42Z, run `fe8909b0`) emitted `source=factory` traces under the deterministic id `fc4dbd9b685d576c6db6fb7317914ee3` — fetched and audited in this run. Two segment roots share the id (Langfuse merged the runs): `1ed16ecee9acd716` (root-only, from the first post-load-fix run before the `spanContext()` fix) and **`6820117e4a44b343`** (the complete one, startedAt 06:42:34Z) — audited against the complete one, as the handoff directs.
- **Shape audit (the designed tree, verified observation-by-observation):**
  - segment root `factory-stage:add-langfuse-observability:test` (SPAN) tagged **`source=factory`, `change=add-langfuse-observability`, `stage=test`, `environment=dev`** ✅; metadata carries `startedAt`, `stage`, `change` ✅;
  - **`test-engineer` AGENT observation** nested under the root, metadata `role=test-engineer`, `stage=test`, `change=add-langfuse-observability`, `sessionID=ses_d9c2927f…` — parsed from the PREAMBLED handoff (the m-0985 fix path) ✅;
  - nested **TOOL `read`** (input: the README.md path; output: the file content) + **GENERATION `test-engineer:model-call` ×2** under the AGENT ✅;
  - `environment=dev` on every observation ✅; no dangling observations ✅.
- **m-0983 (load) verified:** opencode log run `fe8909b0` — `loading plugin … galaxy-factory-tracing` present; **zero** "failed to load plugin" lines in the recent log; the trace itself is the proof (before the fix, zero `source=factory` traces ever existed).
- **m-0985 (handoff detection) verified:** **zero** "no parseable FACTORY HANDOFF" warnings in the whole log; the role-named AGENT observation with parsed role/stage/change/sessionID proves the preambled handoff parsed.
- **Suite re-verified:** plugin vitest **101 passed** (7 files, incl. `load-smoke.test.ts` with the strip-only canary + setup-init legs), `tsc --noEmit` clean. Risky spots from m-1006 checked: canary temp-dir cleanup is in `finally` (no leak); the preamble tolerance is bounded (exact prefix, rest must be empty or a line break, header must be on its own line — extra text on the preamble line rejects); the tool gate matches `subagent` OR `task` and the non-dispatch-tool discrimination test pins it.
- **Gate (4.2, plugin half):** `… secret_scan_gate.py --trace-id fc4dbd9b685d576c6db6fb7317914ee3` → **RESULT: CLEAN, exit 0** — 6 observations scanned, **0 hits, 0 accepted-risk records**. The TS half carries NO `pk-lf-`/`sk-lf-` text at all (@langfuse/otel 6.2.0 does not attach the public key as a scope attribute — verified in the raw payload), so the TS half needs no accepted-risk entry.

### 9.3 Secret-scan gate results (task 4.2) — per-half, for the go-live checklist

| Half | Traces scanned | Hits | Accepted-risk records | Gate |
|---|---|---|---|---|
| python (product agents) | 2 (trace `f1c4ed89e4463f78294aee5fe85a3203`) | 0 | 4 (publicKey @ `metadata.scope.attributes.public_key`, m-0984 justification) | **CLEAN — exit 0** |
| plugin (factory) | 6 (trace `fc4dbd9b685d576c6db6fb7317914ee3`, complete root `6820117e4a44b343`) | 0 | 0 | **CLEAN — exit 0** |

Secret key (`sk-lf-`) and fixture AWS keys: **absent from both halves** (hard-fail checks, no accepted path). MASK_PATTERNS pattern-gap check: clean on both halves. **Go-live checklist status: the 4.2 gate is CLEAN on both halves**; the only remaining go-live gate is the human key-rotation prerequisite (7.1 five-step procedure, task 7.2 deploy report carries it). The 4 accepted-risk records above are listed here for task 7.2 to carry onto the go-live checklist alongside the TM-LF-02 residual.

### 9.4 Defect verification (raiser-closes)

| Thread | Defect | Verification | Status |
|---|---|---|---|
| m-0983 | plugin fails to load under strip-only TS | §9.2: trace exists + log shows clean load + load-smoke canary test | **verified → closed** |
| m-0985 | handoff detection broken vs opencode 2.4.5 | §9.2: preambled handoff parsed (role-named AGENT obs), zero warnings | **verified → closed** |
| m-0984 | gate HIT on public key (gate semantics) | §9.0/§9.1: allowlist implemented per design, gate CLEAN with accepted records | **verified → closed** |
| m-1006 | review-request: plugin fixes + tests | §9.2: suite/tsc/risky spots verified; replied in-thread | answered (raiser closes) |
| m-1009 | review-request: lld-3 placeholder masking | 87 pytest / 97% cov / ruff / mypy-strict (per-package) green; regex parity with plugin confirmed; replied m-1010 | answered (raiser closes) |

### 9.5 Regression re-verification (this run)

| Suite | Result |
|---|---|
| agent-tracing pytest | **87 passed** (coverage 97% lines — threshold 80% met; includes the 5 lld-3 placeholder tests) |
| secret-scan gate unit tests | **12 passed** (`tests/security/test_secret_scan_gate.py`) |
| factory plugin vitest | **101 passed** (7 files) + `tsc --noEmit` clean |
| `npx openspec validate add-langfuse-observability --strict` | valid |

**Verdict: PASS.** Tasks 4.1 and 4.2 are ticked. No open blocker/major defects on the live legs; the two minor non-blocking observations (§8.1 root-input wrapper shape; stub-runner GENERATION absence) stand as recorded.
