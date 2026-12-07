# Code review: add-langfuse-observability

Reviewer: code-reviewer · Date: 2026-12-07 · Branch `change/add-langfuse-observability` @ 37be2f0

## Verdict: **PASS** (minors and nits listed for follow-up; no blockers, no majors)

## Summary

The change lands one observability contract implemented twice — the Python
foundation `packages/agent-tracing` (backend-developer) and the opencode
plugin `.opencode/plugins/galaxy-factory-tracing/` (agent-developer) — plus
docs. I reviewed both implementations against the `ai-agents` and
`factory-observability` spec deltas, `design.md` (LLD), the threat-model
carried-forward obligations (TM-LF-01/02/03/09), AGENTS.md §8, and the two
review-requests on the board (m-0400 docs, m-0403 test hardening). The
implementation is faithful to the design, the failure model (fail-open
export, fail-closed masking) is implemented exactly as specified on both
sides, credential handling matches the secret-store contract (host pinning,
in-memory only, explicit constructor passing, no env fallback), and the test
suites are behavior-driven with no signs of being written to pass. All suites
re-run green by me (below). Findings are one minor wiring gap, one minor
docs-accuracy issue, and four nits — none blocks the stage.

## What I re-ran (all green)

| Suite | Command | Result |
|---|---|---|
| Python foundation | `uv run pytest packages/agent-tracing/tests -q` | 82 passed |
| Plugin unit | `npx vitest run` (plugin dir) | 79 passed (6 files) |
| Plugin typecheck | `npx tsc --noEmit` | clean (strict, noUncheckedIndexedAccess) |
| Python lint/format | `uv run ruff check` + `ruff format --check` (both packages) | clean |
| Python types | `uv run mypy --strict src` inside each package | clean (both packages) |
| Spec validation | `npx openspec validate add-langfuse-observability --strict` | valid |

Note: `mypy --strict` run from the repo root fails on `google.adk`/`google.genai`
import-untyped — that is expected: the per-package `pyproject.toml` carries the
`[[tool.mypy.overrides]]` for those modules, and the packages pass cleanly when
mypy runs with their config (the convention the test report uses). Not a defect.

## Exit-criteria coverage

1. **Correctness vs the spec deltas.** Every requirement in
   `specs/ai-agents/spec.md` (7 reqs, 13 scenarios) and
   `specs/factory-observability/spec.md` (6 reqs, 8 scenarios) maps to
   delivered code and a test (the test report's 21-scenario matrix is accurate
   — I spot-checked each mapping against the test sources). The two
   foundation-level scenarios (4, 6) and the pending-AWS scenario (8, the
   4.2 scan gate) are honestly marked.
2. **Shared masking contract.** `masking.py` MASK_PATTERNS 1–10 and
   `masking.ts` MASK_PATTERNS are regex-for-regex equivalent (I diffed each:
   patterns 1–4, 6–10 identical modulo JS `i`/`g` flags; pattern 5 identical
   keyword alternation and value class `[^\s"',}]{6,}`; pattern 8
   lookaround + `://` narrowing identical; replacement strings identical).
   Both pin the list order with a test (`test_pattern_list_is_ten_ordered_rules`,
   `masking.test.ts` "mirrors the Python list"). The one deliberate divergence
   — placeholder handling (Python whole-value passthrough vs TS anywhere-in-value
   protection) — is documented in `masking.ts` and already tracked as board
   m-0396 (minor, leak-free; the TS side is the stricter one). The
   README pattern table (m-0400 item 1) accurately mirrors the code: names,
   order, replacements, `mask_pii` gating and the `://` narrowing all match.
3. **Fail-closed mask + fail-open export.** Python: `masking.py` has
   deliberately no try/except; malformed metadata JSON raises → SDK drops the
   batch (tested). TS: the mask wrapper catches its own errors and returns the
   verified `@langfuse/otel` 6.2.0 sentinel, is wired into
   `LangfuseSpanProcessor` with **no** surrounding try/catch (index.ts:134-136),
   and every other hook/handler is guarded (tested, including the
   fault-injected throw → sentinel path). Export paths are async/best-effort
   on both sides; `setup_tracing` never raises (all failure seams tested);
   plugin self-disables on dependency/credential/SDK-init failure.
4. **Credential resolution.** Both sides: `galaxy/langfuse` JSON, `pk-lf-`/
   `sk-lf-` prefix checks, https scheme check, hostname pin against
   `("us.cloud.langfuse.com",)` / `ALLOWED_HOSTS` — overridable only via
   constructor/parameter seam, never env (both sides have a test proving the
   disallowed-host case returns None/null + one value-free WARNING).
   Credentials are passed explicitly to the Langfuse constructor /
   `LangfuseSpanProcessor`; no `LANGFUSE_*` env is ever set; nothing is
   written to disk or logged (tests assert warnings contain no key values).
   Bounded resolution on both sides (botocore 2s/3s/1-attempt; TS
   requestTimeout 5000 / maxAttempts 1).
5. **Correlation-seeded trace ids.** Product: `create_trace_id(seed=correlation_id)`
   with `correlation_id`/`order_id`/`model_profile` metadata (tested against
   the real deterministic SDK function in the integration test). Factory:
   `createTraceId("galaxy-factory:<change>:<stage>")` passed as
   `parentSpanContext` with the documented placeholder span id — recomputable
   from a factory-log entry, as the spec requires.
6. **Plugin event subset + disable precedence.** The pinned subset
   (`session.created/idle/execution.failed/deleted/usage.updated`) is
   documented against the installed @opencode/client 2.4.5 V2 event union
   (with the reasoned exclusion of `session.usage.recorded`); the
   disable-precedence tests prove zero credential/SDK/hook/subscription work
   when disabled (m-0403 item 1 — confirmed: the assertions check
   `resolveCredentials` not called, `sdk.starts === 0`, empty hook maps and
   empty subscribe args, which does prove the contract).
7. **Code standards (§8.5).** mypy --strict clean per package; tsc strict
   clean; no `print` in Python prod paths; no `console.log` in the plugin
   (the `console.error` in `log.ts` is the design's sanctioned local-log
   channel); Pydantic at the secret-JSON boundary; no TODO/FIXME left; no
   committed caches (`git ls-files` clean of `__pycache__`/`.mypy_cache`);
   handlers thin; `runs.ts` keeps Langfuse out via an injected factory seam
   (clean module boundary); no py-common duplication (patterns are
   deliberately self-contained per ADR-0017, with the py-common TM-03
   narrowing cited).
8. **Docs-first compliance.** The design and code comments record
   verification against installed/shipped sources, not memory: `@langfuse/otel`
   6.2.0 `applyMask` read from `npm pack` output; two recorded deviations
   where the installed SDK differs from the design sketch (`service_name`
   not a `Langfuse()` param — setup.py:17-20; no `set_attribute` on
   `LangfuseSpan` — adk.py:82-86, environment rides `propagate_attributes`).
   These are the right kind of deviations: recorded, minimal, sanctioned-API.
9. **Tests.** Behavior-asserting, deterministic, no network (moto + injected
   seams; vi.doMock for all four plugin deps). Error paths are first-class
   (every credential failure case, mask-fault injection, throwing handlers,
   disabled paths). The new `tests/index.test.ts` (m-0403) mocks at the right
   seams and its fail-open assertions genuinely prove the contract. The npm
   audit justification (17 findings, all transitive to the exact-pinned
   `@opencode/plugin@2.4.5`, off the tracing runtime path, Windows-only
   cross-spawn / no archive extraction / no untrusted globs) is sound and
   recorded per task 5.2.

## Findings

### RC-1 (minor) — `onTaskDispatch` fallback is never wired in production — owner: agent-developer

- **File:** `.opencode/plugins/galaxy-factory-tracing/index.ts:167-177` (execute.before hook), `runs.ts:305` (`onTaskDispatch`)
- **Problem:** Design › Run and stage detection (1) specifies a fallback: when the child session's first message cannot be read, the `task` tool's `execute.before` input (the handoff text is the task prompt) is the recorded fallback source. `runs.ts` implements `onTaskDispatch`/`lastTaskHandoff` and `runs.test.ts` tests it — but `index.ts` never calls `onTaskDispatch`; the execute.before hook only calls `onToolBefore`. In production `lastTaskHandoff` is therefore always `null`, and a child session whose `readFirstMessage` fails goes untraced (with a warning) instead of falling back.
- **Why it matters:** a designed, tested degradation path is dead code in production; the maintainability rule flags tested-but-unwired code, and the fallback exists precisely for the context-read-failure case the fail-open contract anticipates.
- **Suggested fix:** in the `execute.before` hook body, when `event.tool === "task"`, also call `runTracer.onTaskDispatch({ input: event.input })` (one line inside the existing guard); add one index.test.ts case asserting the fallback fires through the real wiring.
- **Board:** posted as a challenge to @agent-developer.

### RC-2 (minor) — docs overstate cost capture ("token usage and cost") — owner: factory (AGENTS.md), tech-writer (brief/CHANGELOG)

- **Files:** `AGENTS.md` §2.5 observability bullet (commit 23c40df); `docs/architecture/architecture-brief.md` Agent Observability table ("token usage/cost"); `CHANGELOG.md` add-langfuse-observability entry ("token usage/cost")
- **Problem:** The delivered foundation records token usage and latency per generation (via the ADK instrumentor) but does **not** guarantee cost: design › Risks explicitly accepts that "BYO model ids may not price automatically in Langfuse" (model name + profile are recorded; cost auto-calc gaps accepted). The ai-agents spec requires token usage and latency — not cost. AGENTS.md is the single source of truth future agents read; claiming cost is recorded will mislead them (and demo audiences).
- **Why it matters:** docs-first honesty; the design's own risk register contradicts the delivered-docs claim.
- **Suggested fix:** soften to "token usage and latency (cost where the model is priced in Langfuse)" in all three places, or add the accepted-gap caveat. One-line edits.
- **Board:** posted as a challenge to @factory.

### RC-3 (nit) — `agent_trace_scope` return annotation is `Any` — owner: backend-developer

- **File:** `packages/agent-tracing/src/galaxy_agent_tracing/adk.py:71`
- **Problem:** The design sketch types it `Iterator[AgentTraceScope]`; the implementation returns `Any` (the `@contextmanager`-wrapped generator can carry the precise annotation). Loses type information for consumers under mypy --strict.
- **Fix:** annotate `-> Iterator[AgentTraceScope]` (import `Iterator` from `collections.abc`).

### RC-4 (nit) — plugin README/design say "when disabled … logs nothing"; the implementation logs one info line — owner: agent-developer

- **Files:** `.opencode/plugins/galaxy-factory-tracing/README.md` (Disable section); `index.ts:79,84`
- **Problem:** The disable paths log one `logInfo` line each (and `index.test.ts` asserts it — the behavior is good for debuggability); the README and design text say "logs nothing". The implementation is the better behavior; the doc wording is wrong.
- **Fix:** README wording → "logs one line and emits nothing" (design text can stay as the contract's intent or be corrected at next touch).

### RC-5 (nit) — segment metadata omits `worktree` — owner: agent-developer

- **File:** `.opencode/plugins/galaxy-factory-tracing/runs.ts:296`
- **Problem:** Design › Run and stage detection (2) specifies segment metadata `{change, stage, worktree, startedAt}`; the implementation sets `{change, stage, startedAt}`. Non-secret, non-blocking; the worktree path would help locate a run's checkout from a trace.
- **Fix:** add `worktree: process.env.PWD ?? process.cwd()` (or the opencode-provided project dir) to the segment metadata — it is a non-secret identifier, consistent with the attribute-coverage constraint.

### RC-6 (nit, already tracked) — placeholder-handling divergence between the two masking halves

Board **m-0396** (red-flag, agent-developer): Python passes a `[secret:NAME]` placeholder through only when it is the whole attribute value; the plugin protects placeholders embedded anywhere. Leak-free, neither spec violated, and the plugin (the factory-traces side, which the spec scenario is about) is the stricter implementation. Tracked on the board; not re-raised here. Suggested follow-up: align the Python side to protect embedded placeholders (or record the divergence in the shared README artifact) at the next masking touch.

## What was done well

- The fail-closed/fail-open split is implemented exactly as the threat model demanded, and the *reason* for each exception (the mask callback) is documented at the code site, not just in the design.
- Test seams are clean and honest: injected client factories, structural observation interfaces, `vi.doMock` at module boundaries — tests exercise the real state machine and the real wiring (`index.test.ts` runs the actual `setup`).
- Deviations from the design sketch where the installed SDK differs are recorded in code with the sanctioned-API substitution — exactly the docs-first behavior the langfuse skill mandates.
- The test report's honesty (foundation-level vs pending-AWS markings, npm-audit justification with exploitability facts) is model behavior for the factory.
- No committed caches, no secrets in the repo, no `print`/`console.log` in prod paths, thin handlers, and the plugin's Langfuse-free `runs.ts` boundary is a genuinely good module design.

## Board record

- Answered m-0400 (docs review-request) and m-0403 (test review-request) in-thread.
- Posted RC-1 → @agent-developer and RC-2 → @factory as challenges (non-blocking; verdict PASS per the minors/nits rule, precedent m-0217).
- m-0396 acknowledged in-thread (tracked, not re-raised).
