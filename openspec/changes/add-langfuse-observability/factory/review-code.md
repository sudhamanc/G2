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

---

## Verification re-review (2026-12-07, commit 62d2a4a) — SEC-LF-01, SEC-LF-02, RC-1

Scope: verify the three minor plugin fixes in `.opencode/plugins/galaxy-factory-tracing`
(commit 62d2a4a; plugin tree unchanged since — `git diff 62d2a4a HEAD` on the plugin
directory is empty). No code edited during verification.

### SEC-LF-01 (security, m-0404) — VERIFIED FIXED

- `handoff.ts:53` defines `IDENTIFIER_RE = /^[A-Za-z0-9._-]{1,64}$/`; `parseHandoff`
  applies it to `change`, `stage` and `role` (`handoff.ts:82-84`) and returns `null`
  on any mismatch — exactly the fix the security review prescribed.
- Fail-safe direction confirmed end-to-end: `null` → `runs.ts:242-244` warns and skips
  tracing, so a rejected block can never reach the unmasked sinks (segment root span
  name `runs.ts:293`, trace tags `runs.ts:295`, agent observation name `runs.ts:250`).
- Boundary cases tested (`tests/handoff.test.ts`, "SEC-LF-01" case): spaces/prose,
  punctuation (`;`), `@` in role, and 65-char over-long all reject; 64-char value with
  dots/underscores/dashes passes. The regex is anchored and bounded, so no unbounded
  span-name input remains.
- Tradeoff accepted per the review's own guidance: a legitimate handoff whose
  change/stage/role contains characters outside `[A-Za-z0-9._-]` would go untraced —
  fail-safe, and change ids are kebab-case, stages come from the fixed stage set and
  roles are agent ids (AGENTS.md §3.2, §4.3).

### SEC-LF-02 (security review, m-0405) / RC-1 (code review, m-0408) — VERIFIED FIXED

- `index.ts:173-175`: the `execute.before` hook now calls
  `runTracer.onTaskDispatch({ input: event.input })` when `event.tool === "task"`,
  inside the existing fail-open guard — the one-line fix both reviews prescribed.
  The design › Run and stage detection (item 1) fallback is now live in production.
- Ordering concern checked (m-0414 risky spot 3): `onTaskDispatch` runs before
  `onToolBefore` in the same guard; the two touch independent state
  (`lastTaskHandoff` vs `pendingTools`), so ordering is irrelevant — confirmed by
  reading `runs.ts:305-323`.
- The wiring test (`tests/index.test.ts`, "SEC-LF-02 / RC-1" case) is discriminating:
  no messages exist for any session, so `readFirstMessage` always fails and the ONLY
  handoff source is the dispatch recorded through the registered `execute.before`
  hook; the test then pushes a `session.created` for the child and asserts both the
  segment root `factory-stage:add-langfuse-observability:build` and the
  `backend-developer` agent observation exist. Without the fix, `lastTaskHandoff`
  stays `null`, `resolveHandoff` returns `null` and `started` would be empty — the
  test fails. Not written to pass vacuously.
- Test-harness change checked (m-0414 risky spot 2): `makeCtx`'s `pushEvent` queue
  replaces the old "stay open until aborted" generator with a drain loop. No
  lost-wakeup window: `wake` is set synchronously inside the `Promise` executor, so a
  `pushEvent` call (synchronous JS) can never interleave between resolver assignment
  and the await; a stale abort listener can only fire on abort, which terminates the
  loop anyway. Test-only code; no production impact. All 13 index tests green.

### Suites re-run (this verification)

- `npx vitest run` in `.opencode/plugins/galaxy-factory-tracing`: **81/81 pass**
  (6 files), including the two new cases.
- `npx tsc --noEmit`: clean.

### Verdict

**PASS.** SEC-LF-01, SEC-LF-02 and RC-1 are genuinely fixed in the shipped code with
discriminating tests; no new findings. Board: verified and resolved m-0404, m-0405,
m-0408 in-thread; answered the m-0414 review-request. RC-2..RC-6 remain as listed in
the original review (RC-2 owned by factory/tech-writer, already addressed on the
board per m-0409/m-0398; RC-3..RC-6 are nits for follow-up).

---

## Re-review (2026-12-11, commit d2fba14) — task 7.1 rotation runbook (board m-0975)

Reviewer: code-reviewer · docs-only review of `docs/runbooks/langfuse-secret-rotation.md`
(+ tasks.md 7.1 tick) against design › Secrets Manager secret › Rotation / Grants,
threat-model TM-LF-04/TM-LF-05, and the security reviewer's carry-forward notes
(factory/review-security.md).

### Verdict: **PASS** (one minor finding, posted to the board; no blockers, no majors)

### The four risky spots from m-0975

1. **Five-step TM-LF-04 procedure verbatim and in order — ✅.** Runbook §2 steps
   1–5 match design › Rotation (1)–(5) exactly: human creates new key pair →
   `put-secret-value` → **delete the old chat-shared pair** → verify old keys
   rejected (401) → record completion in the factory log. The design's rationale
   ("creating a new pair without deleting the old one leaves the chat-exposed keys
   valid and the exposure persists silently") is carried into the runbook's
   "Why this exact order" section, and step 4 additionally proves the **new** pair
   works (200) — an addition consistent with the design's intent, not a deviation.
2. **TM-LF-05 exact-ARN grant section — ✅.** Runbook §3 matches design › Grants
   point-for-point: import by name via `Secret.fromSecretNameV2` in the
   agent/foundation stack (no new secret resource), `grantRead` on the fully
   resolved ARN (suffix included), never a hand-written `galaxy/langfuse-*`
   wildcard, `GetSecretValue` to AgentCore execution role(s) only, refresh-on-
   recreate with a loud deploy-time failure, and the plugin's no-IAM-change note
   deferred to the plugin README. The code snippet's API shape
   (`fromSecretNameV2(scope, id, secretName)`) is correct.
3. **Commands executable as written — ✅.** All `aws secretsmanager` invocations
   use valid flags (`create-secret` with `--tags`, `get-secret-value --query
   'SecretString' --output text`, `put-secret-value` with shell-variable JSON).
   The step-4 curl endpoint was independently re-checked by me unauthenticated:
   `GET https://us.cloud.langfuse.com/api/public/projects` → **401** (endpoint
   exists, path and Basic-auth shape correct); devops live-tested invalid pair →
   401 per the review request. The `ResourceExistsException` note in §1 is
   accurate.
4. **No secret values in the runbook — ✅.** Grep for real key material
   (`pk-lf-…`/`sk-lf-…` with ≥8 chars) → zero hits; all 7 occurrences are
   `<NEW_…>`/`<OLD_…>` placeholders. The commit diff touches only the runbook and
   the tasks.md tick.

### Security carry-forward (review-security.md)

- TM-LF-05 was recorded as a forward obligation owned by devops at the first
  agent stack; this runbook discharges the documentation half of that obligation
  correctly. The grant itself remains forward (no CDK in this change) — unchanged.
- SEC-LF-01/02 are code fixes already verified in the 62d2a4a re-review above;
  nothing in the runbook touches them.

### Finding

| Id | Severity | Owner | Location | Finding |
|---|---|---|---|---|
| RC-LF-RB-1 | **minor** | devops-engineer | live secret `galaxy/langfuse` vs runbook §1 | The runbook's creation command (and design › Grants) require tags `project=galaxy, env=dev, component=ai-agents`, but the **live secret carries no tags** (`describe-secret` → `Tags: null`, checked 2026-12-11, name/shape only — no values read). AGENTS.md §7 requires every resource tagged. Fix: one-time `aws secretsmanager tag-resource --secret-id galaxy/langfuse --tags …` (or note it in §1 as a post-creation step); no runbook text change strictly required, but the runbook should not imply the live secret already matches. Board: posted to devops-engineer. |

Nit (no board message): step 2's `export LF_PK='…'` leaves the new key values in
the operator's shell history; `read -rs LF_PK` (or `--secret-string file://` with
a wiped temp file) would be cleaner. The keys are rotated-on-use and the runbook
already says "never into a committed file", so this is hygiene, not a defect.

### What was done well

The runbook explains *why* the order matters (the silent-exposure trap), gives
both failure branches in step 4 with concrete recovery actions, and the
troubleshooting table maps every failure mode to a fix — including the
ARn-suffix redeploy case. The "CDK must not own the secret string" rule and the
human-vs-devops responsibility split are stated up front.
