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

---

## Re-review (2026-12-11, commit 5f70ba1) — secret-scan gate accepted-risk allowlist (board m-1018, supersedes m-0988)

**Scope:** test-scope only — `tests/security/secret_scan_gate.py` (lld-1 accepted-risk allowlist + the m-0396 placeholder-gap fix), `tests/security/test_secret_scan_gate.py` (12 new cases), and `factory/test-report.md` §9. No production code touched. This review also closes out the still-open m-0988 review-request (the original gate, commit 4ae5159), which m-1018 supersedes.

### Verdict: **PASS** (one minor finding for follow-up; no blockers, no majors)

### The risky spots from m-1018 — all cleared

1. **`_match_allowlist` base-label extraction — can a crafted mask-pattern label bypass the equality check?** No. The allowlist has exactly two entries, both keyed on the literal label `langfuse-public-key` / `mask-pattern:langfuse-public-key` at the exact path `metadata.scope.attributes.public_key`. `label.split(":", 1)[1]` only runs for a label that already `startswith("mask-pattern:")` AND already matched an allowlist entry's exact label — so `base_label` can only ever be `langfuse-public-key`, and `known = dict(secrets).get(base_label)` resolves to the real publicKey. There is no path by which an unrecognised or crafted label reaches the equality branch and gets accepted; anything else returns `None` (fail-closed). Confirmed by reading + the discriminating tests `test_match_allowlist__unrecognised_label__none` and `test_gate__other_mask_rule_at_allowlisted_path__fails_fail_closed`.

2. **The protect/restore mirror uses `masking._protect_placeholders` (private) — acceptable for test tooling?** Yes. The gate is test tooling that must mirror the *real* artifact; importing the private helper keeps the gate tracking the production masking exactly (the same philosophy as importing `MASK_PATTERNS` rather than redefining it). The alternative — re-implementing placeholder protection in the gate — would be the thing that drifts. The `try/except ImportError` + `MASK_PATTERNS = … if _masking is not None else ()` guard and the `main()` early-`return 2` when `MASK_PATTERNS` is empty mean the gate fails closed (exit 2, "could not run") rather than silently scanning with no patterns if the module is absent. Acceptable.

3. **Snippet safety — can any snippet echo a secret value?** No. `_safe_snippet` replaces EVERY known secret value inline (`snippet.replace(value, "[REDACTED]")`) before the length cap, and is used for both check types. The tests assert `PK not in a.snippet` / `PK not in record["snippet"]` for both the accepted-risk and CLI paths. The known-secret scan still scans the publicKey value **everywhere** (only the allowlisted path is downgraded), so a pasted key pair in user data still fails — defence in depth preserved, pinned by `test_gate__public_key_in_user_data__fails`.

4. **Exit-code contract (0 clean-with-records / 1 unaccepted / 2 could-not-run).** Correct. `main()` returns `0 if result.clean else 1`; `clean` is `not self.hits` (accepted-risk records live in `accepted_risks`, not `hits`, so they never fail the gate). The `return 2` paths are: `MASK_PATTERNS` not importable, secret load failure, and `URLError` on fetch. Pinned end-to-end by `test_cli__accepted_risk_only__exit_0_with_record` (exit 0, `clean: true`, 2 records) and `test_cli__unaccepted_hit__exit_1` (exit 1, `clean: false`).

### Allowlist semantics vs design › Accepted-risk allowlist — matches

Read against design.md › Test design hooks › "Accepted-risk allowlist (board m-0984, decision 2026-12-11)":
- location-scoped (label AND exact field path) ✓;
- mask-pattern acceptance only on exact publicKey equality (`exact_value_required=True` → `matched_text != known` → `continue`) ✓;
- secretKey + fixture AWS keys have NO accepted path (they are not in `ACCEPTED_RISK_ALLOWLIST`) ✓;
- fail-closed on anything unrecognised ✓;
- accepted records printed (human line + `--json acceptedRisk`, each with the m-0984 justification) but non-failing ✓.

### Test sensitivity — I mutation-tested the gate (this is where the one finding comes from)

I ran the 12 gate tests green, then applied three widening mutations to `secret_scan_gate.py` and re-ran (restoring the file after each):

| Mutation | Result |
|---|---|
| **(1)** Add an allowlist entry accepting `langfuse-secret-key` at the allowlisted path | **CAUGHT** — `test_gate__secret_key_at_allowlisted_path__fails_no_accepted_path` + `test_match_allowlist__unrecognised_label__none` fail (2 failed, 10 passed) |
| **(2)** Drop `exact_value_required=True` from the mask-pattern entry (accept any `pk-lf-` value at the path) | **CAUGHT** — `test_gate__different_pk_value_at_allowlisted_path__fails` fails (1 failed, 11 passed) |
| **(3)** Loosen the field-path comparison from exact (`entry.field_path != field_path`) to prefix (`not field_path.startswith(entry.field_path)`) | **NOT CAUGHT** — all 12 still pass |

Mutations 1 and 2 confirm the two most important widening dimensions are genuinely pinned. Mutation 3 is the gap (finding RC-LF-GA-1 below).

### Finding

#### RC-LF-GA-1 (minor) — the "exact field path, not subtree" claim is not actually pinned — owner: test-engineer

- **Where:** `tests/security/test_secret_scan_gate.py:106-113` (`test_gate__public_key_at_a_different_metadata_path__fails`) vs `tests/security/secret_scan_gate.py:378` (`if entry.label != label or entry.field_path != field_path:`).
- **Problem:** The test's own comment says "The allowlist is location-scoped: an exact field path, **not a subtree**", but the only negative case it uses is a **sibling** path (`metadata.scope.attributes.other`), which an exact match and a prefix match both reject. A regression that loosens the field-path comparison from exact to **prefix/subtree** matching (mutation 3 above — a genuine widening of the allowlist) survives all 12 tests. The exit criteria require the gate tests to be sensitive to "a widened allowlist"; this is one widening dimension the suite does not catch.
- **Why it matters:** these tests are the regression net for a security control. A future "helpful" refactor to prefix matching would keep the suite green while silently widening where the publicKey is accepted.
- **Real-world impact is low, which is why this is minor not major:** even under prefix matching, only the `langfuse-public-key` label is ever accepted (the secretKey label is not in the allowlist, so it can never leak through this path regardless), and the publicKey is the already-accepted non-secret. The widening would only let the publicKey through at deeper paths under `public_key.*` — and in real SDK-v5 traces `public_key` is a string leaf, not a dict, so such a descendant path does not occur. The production gate is correct and fail-closed today.
- **Suggested fix:** add one discriminating case that places the publicKey at a path sharing the allowlisted prefix but not equal to it — e.g. a descendant `metadata.scope.attributes.public_key.nested` (or a sibling with a shared prefix such as `metadata.scope.attributes.public_key_backup`) — and assert it FAILS (`not result.clean`, the hit present, `accepted_risks == []`). That case is rejected by exact matching but accepted by prefix matching, so it kills mutation 3.
- **Board:** posted as a red-flag to @test-engineer (severity minor).
- **FIXED AND VERIFIED (2026-12-11, commit a9d3905):** test-engineer added `test_gate__public_key_at_descendant_of_allowlisted_path__fails` (publicKey at `metadata.scope.attributes.public_key.nested` — prefix-sharing descendant, not equal) exactly as prescribed. I re-ran mutation 3 myself against the fix: with the field-path comparison loosened to `startswith`, exactly the new test fails (1 failed, 12 passed); the gate file was restored afterwards (`git status` clean). Suite is now 13/13 green. Thread m-1021 closed by factory (decision m-1033).

### What was done well

The allowlist is about as tight as an accepted-risk mechanism can be: two literal entries, both gated on label AND exact path, with the mask-pattern entry additionally gated on exact value equality, and every unrecognised input falling through to a failure. The known-secret scan deliberately still scans the publicKey everywhere so defence in depth is preserved rather than removed. The `_safe_snippet` redaction-before-cap ordering means no snippet can echo a secret. The m-0396 placeholder fix correctly mirrors production masking by importing the real `_protect_placeholders` instead of re-implementing it. And the test suite pins the two highest-risk widening dimensions (secret-key acceptance, value equality) with genuinely discriminating cases — the one gap (path exactness) is a minor follow-up, not a release blocker.

---

## Final review (2026-12-11, delta since 106cb39 — entries 12/13 + runbook verification) — plugin fixes (m-0983/m-0985), lld-3 masking alignment, spec clarification, gate decisions

**Scope:** the full post-review delta on `change/add-langfuse-observability`: the four plugin fixes (cb29a24 strip-only load + subagent tool name + preamble tolerance, 515b380 explicit `.ts` import extensions, c15b2e0 `spanContext()`, 39a2a4f/687458d load-smoke + discriminating tests), the lld-3 Python masking alignment (48616e5, 5ff3b19), the spec clarification (bb474b7), the design.md gate-semantics + placeholder-contract decisions (1e4dc1e), the secret-scan gate allowlist (5f70ba1/7b64e06 — covered in the previous section above, including the RC-LF-GA-1 fix a9d3905 verified there), and test-report §8–§9.

### Verdict: **PASS** — no blockers, no majors; one nit (pre-existing, tracked on another branch)

### 1. Plugin fixes — m-0983 (strip-only load) and m-0985 (handoff detection) — VERIFIED FIXED

**cb29a24 — parameter properties + subagent tool name + preamble tolerance.**
- The two parameter properties (`LangfuseObservationHandle`, `LangfuseObservationFactory`) are replaced with explicit field declarations + constructor assignment — strip-only-compatible, and the class docstring now records the constraint (no parameter properties/enums/namespaces/decorators) so the next editor does not reintroduce it.
- The dispatch gate now matches `event.tool === "subagent" || event.tool === "task"` (opencode 2.4.5's real name + forward/backward compat). The discriminating test proves the gate still discriminates: a handoff-shaped prompt riding a `bash` tool records nothing and the child goes untraced (fail-safe).
- Preamble tolerance is correctly **bounded**: `parseHandoff` strips exactly the known line `You are a subagent spawned by another session.` only when it is followed by end-of-string, `\n` or `\r` (then a line break + optional whitespace). Extra text on the preamble's own line, arbitrary prose, and preamble-alone all still reject — the "the block starts the message" intent is preserved, and the SEC-LF-01 identifier gate downstream is untouched. CRLF is handled (`rest[0] === "\r"` + `/^\r?\n/`).

**515b380 — explicit `.ts` import extensions.** Every relative import in the plugin now carries an explicit `.ts` extension (I grepped: zero extensionless relative imports remain), and `tsconfig.json` gains `allowImportingTsExtensions` (with `noEmit` already set). The commit message's claim that transformer-based loaders also accept explicit extensions is correct — the load-smoke test below proves both loader paths.

**c15b2e0 — `spanContext()` not `context()`.** Verified against the **installed** `@opentelemetry/api` 1.9.1 `build/src/trace/span.d.ts` (line 28: `spanContext(): SpanContext`) — the interface, the call site and the test fake are all pinned to the real shape, with the verification recorded in the code comment (docs-first, §8.9). This was the right find-and-fix order: the live run exposed it, the fake was corrected, and the commit records that the suite had been green on a wrong assumption.

**39a2a4f + 687458d — the tests that close the class of failure.** The load-smoke test is the important one: it imports every plugin module under plain `node` (type stripping, no transformer — the background service's loader path), and its **canary leg** proves the loader genuinely rejects parameter properties (`ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX`), so the smoke tests cannot pass vacuously if the environment ever changes. The setup-initialization leg runs the real `setup()` under the disable switch (no credentials, no network) — the plugin must not just parse but initialize. The m-0985 tests pin the real opencode 2.4.5 shapes (subagent-tool dispatch fires the fallback; preambled first message parses through the primary path; the preamble matrix in handoff.test.ts covers real shape, blank lines, CRLF, extra-text-on-preamble-line rejected, arbitrary prose rejected, preamble-alone rejected). These are exactly the fixtures whose absence let both defects through — the suite now matches production, not a friendlier environment.

### 2. lld-3 — Python masking alignment to the "anywhere" placeholder contract (48616e5, 5ff3b19) — VERIFIED

Read against design.md › Masking › "Placeholder handling" (decision 1e4dc1e, m-0396/m-0995) and the plugin's `masking.ts` (the contract's reference implementation):
- `_PLACEHOLDER_RE` is now non-anchored with the character class `[A-Za-z0-9_.-]` — **byte-for-byte parity** with the plugin's `PLACEHOLDER_RE` (including the dot; pinned by `test_placeholder_with_dot_in_name_passes_through`).
- Whole-value passthrough uses `fullmatch` (semantically identical to the old anchored `match`); embedded placeholders are protected via the same inert-token mechanism as the plugin (`\x00N\x00`, protect → patterns → restore). No mask pattern can match a token (no keyword, no `:=`, no 40-char base64 run), and the replacements are fixed literals, so no pattern can synthesize a token.
- `_restore_placeholders` out-of-range → empty string — mirrors the plugin's `placeholders[Number(index)] ?? ""` exactly.
- `galaxy_mask_otel_spans` keeps the whole-value skip (`fullmatch` → `continue`) and routes everything else through `mask_text`, so embedded placeholders inside raw input/output JSON and inside metadata JSON values survive intact.
- **No leak surface added:** protecting the placeholder STRING exposes no value (the name is the sanctioned visible form per the ai-agents scenario), and `test_embedded_placeholder_alongside_real_secret` proves a real secret in the same value is still masked (`password=hunter2secret [secret:NAME]` → `password=[REDACTED] [secret:NAME]`).
- The five new tests are discriminating: each fails against the old anchored implementation (the embedded-survives and alongside-real-secret cases directly pin the mangled-`[secret:[REDACTED]` regression).
- Fail-closed masking is unchanged: `masking.py` still has no try/except; the pattern list is untouched (security-reviewed PASS stands).

### 3. Spec clarification (bb474b7) + design decisions (1e4dc1e) — VERIFIED

- The ai-agents requirement now distinguishes the **secret key** (the authenticating credential — MUST NOT appear in trace payloads) from the **public key** (a public identifier that cannot authenticate alone — excluded from that prohibition), with "neither key in code or committed configuration" retained. This matches the m-0984 decision and the gate's allowlist semantics exactly; `npx openspec validate add-langfuse-observability --strict` passes.
- design.md records both decisions coherently: the TM-LF-02 accepted-risk bullet (public key at `metadata.scope.attributes.public_key`, unmaskable instrumentation scope, location-scoped allowlist, defence in depth preserved) and the placeholder contract ("the `[secret:NAME]` form survives ANYWHERE"). The design's rationale for rejecting the custom-`span_exporter` alternative (new fail-open/fail-closed surface to hide a non-secret identifier) is sound and on record.

### 4. Secret-scan gate + RC-LF-GA-1 fix — covered above

The gate allowlist review (commit 5f70ba1) is the previous section of this file — verdict PASS, four risky spots cleared, allowlist matches design point for point. The one minor finding (RC-LF-GA-1, path-exactness not pinned) was fixed in a9d3905 and I re-verified the mutation myself: the prefix-match regression now fails exactly the new descendant-path test (1 failed, 12 passed), file restored clean. Suite 13/13.

### 5. Suites re-run (this review, all green)

| Suite | Command | Result |
|---|---|---|
| Plugin unit + load-smoke | `npx vitest run` (plugin dir) | **101/101 pass** (7 files) |
| Plugin typecheck | `npx tsc --noEmit` | clean (strict) |
| Python foundation | `uv run pytest tests -q` (packages/agent-tracing) | **87 passed** |
| Python format/types | `ruff format --check .` + `mypy --strict src` | clean (17 files / 7 files) |
| Secret-scan gate | `uv run pytest tests/security/test_secret_scan_gate.py -q` | **13/13 pass** |
| Spec validation | `npx openspec validate add-langfuse-observability --strict` | valid |

### 6. Observation (nit, pre-existing — not a delta regression)

`uv run ruff check .` **from the package directory** fails with 6 I001 import-sort errors in `packages/agent-tracing/tests/` (ruff 0.17.6 classifies `galaxy_agent_tracing` as first-party via the src layout from that cwd; the import blocks predate this change). Verified pre-existing: the files are byte-identical at the merge base 106cb39, and the identical failure reproduces there. It is already fixed on `change/add-project-reporting-and-appointments` (d797dce4 — `ruff check --fix`, tests only, no behavior change) but that branch is not merged here. From the repo root, `ruff check packages/agent-tracing` passes (different project-root/src detection). Consequence for this change: the 5ff3b190 commit message's "package gate is clean" is true for `ruff format --check` and `mypy --strict` but not for `ruff check .` from the package dir. **Suggested follow-up (factory/backend-developer):** cherry-pick d797dce4 (or run `uv run ruff check --fix` on the six files) when this branch next merges with main. No board message raised — the defect and its fix are already tracked on the other branch; raising a duplicate would be noise.

### What was done well

- The m-0983 fix went beyond the suggested one-line rewrite: the smoke test's **canary leg** makes the suite self-auditing (it fails loudly if the loader ever stops being strip-only, instead of silently going vacuous), and the class-constraint docstring prevents reintroduction.
- The m-0985 preamble tolerance is the right shape — bounded to the exact known line, with the rejection matrix tested, rather than a loose "search for the header anywhere" that would re-open the injection surface SEC-LF-01 closed.
- The lld-3 alignment mirrors the plugin's mechanism **exactly** (token format, regex, out-of-range behavior) instead of inventing a Python-native variant — the two-halves drift the design's § Risks warns about is now structurally impossible for this contract.
- Every fix commit records *how* it was verified against installed sources (the OTel d.ts line, the opencode 2.4.5 event shape, the DB evidence for the preamble), not memory — the docs-first behavior the langfuse skill mandates.
- The factory's parallel dispatch (test-engineer fixing RC-LF-GA-1 while this review ran) landed clean: the fix is exactly the prescribed discriminating case, mutation-verified both ways, with no gate behavior change.
