# Security review: add-langfuse-observability

Mode: `code` (post-test). Inputs: `design.md` (LLD), `factory/threat-model.md`
(cycle-1 fixes verified, re-run PASS), `specs/ai-agents` + `specs/factory-observability`,
AGENTS.md §8.5/§8.6, `.opencode/skills/langfuse/`, `factory/test-report.md`.
Board at start: `threads --open --to security-reviewer` → none. Reviewed commits
4c0ba07..db2576b (branch `change/add-langfuse-observability`):
`packages/agent-tracing/` (+ `packages/agent-tracing-example/`) and
`.opencode/plugins/galaxy-factory-tracing/`.

## Verdict: **PASS** (minor-only findings, listed below; both posted to the board
as m-0404 / m-0405, owner agent-developer, non-blocking per the minor-only rule).

No blocker or major findings. Every threat-model mitigation (TM-LF-01..05,
06..12) holds in the shipped code, with the two build-stage live legs
(4.1 self-audit, 4.2 secret-scan gate) correctly recorded as pending-AWS —
the code path and gate wiring were verified, not the live run (per dispatch).

## 1. Threat-model mitigations verified

| Mitigation | Verified in shipped code | Evidence |
|---|---|---|
| **TM-LF-01 — fail-closed mask on BOTH halves** | **Yes** | Python: `masking.py` has deliberately **no try/except** — an internal error RAISES and the SDK drops the batch (module docstring + code; `test_masking.py` fail-closed raise path). TS: `masking.ts` `mask()` wrapper catches its own internal error and returns the sentinel `<fully masked due to failed mask function>` — never the input, never re-raised; `index.ts:136` wires it into `LangfuseSpanProcessor` with **no surrounding try/catch** (the blanket `guard()` wraps hooks/handlers only — mask is the documented sole exception); `tests/index.test.ts` "TM-LF-01: the mask callback is wired… and masks secrets" + `tests/masking.test.ts` mask-error-path (fault-injected throw → sentinel, never the input, no re-raise). Build obligation (re-verify pinned SDK behavior) recorded against shipped `@langfuse/otel@6.2.0` source in `masking.ts` header, plugin README and factory log — matches the threat-model re-run's independent verification. |
| **TM-LF-02 — patterns 1–10 mirrored, observation cap, secret-scan gate** | **Yes** | Pattern parity: `masking.py` MASK_PATTERNS vs `masking.ts` MASK_PATTERNS re-diffed by me — 10 rules, same order, same regexes (JS `gi` ≡ Python `(?i)`; pattern 8 `skipWhenContains: "://"` ≡ `skip_for_urls`); both suites assert the 10-ordered-rule list. TM-LF-02 extensions present on both sides: pattern 5 keyword-embedded keys (`"SecretString": …`, `AWS_SECRET_ACCESS_KEY=…`, `client_secret: …`), pattern 6 `scheme://user:pass@`, pattern 7 PEM blocks. Cap: `truncateForObservation` (default 8000, `GALAXY_FACTORY_TRACING_MAX_OBSERVATION_CHARS` overridable) applied in `runs.ts` to **every** observation input/output (tool before/after, handoff summary) **before** masking. Gate: task 4.2 defines the mandatory fetched-trace secret scan (both halves; a hit fails the gate and blocks stage sign-off); wired into `tasks.md` 4.2 + design › Test design hooks + test-report §5 (pending-AWS) + go-live checklist via task 7.2. The gate is a process gate over fetched traces — no production code path to exercise; the masking patterns it scans against are the tested ones. |
| **TM-LF-03 — host pinning at resolution, https-only, fail-open without leaking** | **Yes** | Python `credentials.py::_validate`: https scheme + `urlsplit().hostname` (lowercased) ∈ `config.allowed_hosts` (default `("us.cloud.langfuse.com",)`); `config.py::from_env` deliberately does **not** read `allowed_hosts` from env (constructor seam only; `test_allowed_hosts_is_never_env_readable`). TS `credentials.ts`: `ALLOWED_HOSTS` module constant, optional-parameter test seam, never env; `URL` parse + `https:` protocol + hostname check. Every failure → one value-free WARNING + `None`/`null` (tracing disabled, factory/agent unaffected); `resolve_credentials` never raises (broad catch, error reduced to type/code name). |
| **Credential handling** | **Yes** | Secrets Manager resolution on both sides (bounded: botocore connect 2 s/read 3 s/1 attempt; TS requestTimeout 5000/maxAttempts 1). In memory only: Python passes credentials explicitly to `Langfuse(...)` (`setup.py::_default_client_factory`); TS passes them explicitly to `LangfuseSpanProcessor` (`index.ts:128-137`). **No `LANGFUSE_*` env fallback is set anywhere** (grep over both halves: zero hits in source). No secrets in code/logs/traces: `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over the changed packages → only `tokens:` (token-count metadata); WARNING logs carry reasons/error names/codes, never values; no committed env files; lockfiles committed (root `uv.lock`, plugin `package-lock.json`; plugin `.gitignore` ignores only `node_modules/`). |
| **`[secret:NAME]` placeholder convention** | **Yes** | Passthrough on both sides. Known divergence (board m-0396, agent-developer's red-flag, not mine to re-raise): Python protects whole-value placeholders only; TS protects placeholders anywhere in a value (protect/restore via inert NUL tokens). The TS side is the more protective one and is the subject of the factory-observability scenario; the divergence is cosmetic and leak-free. Minor nit (no action): the TS placeholder name charset includes `.` (`[A-Za-z0-9_.-]`), Python's does not — TS is more permissive, safe direction; fold into the m-0396 resolution if Python aligns. |
| **Plugin view of tool I/O (what could leak)** | **Yes, with one minor** | The plugin sees every tool input/output and session transcript. Shipped controls: every observation input/output truncated (8000) then masked at export; observation metadata carries only non-secret identifiers (`change`, `stage`, `role`, `sessionID`, usage numbers); tool results/errors only on `execute.after`; `readLastMessageText` output goes through `extractHandoffSummary` + truncate + mask (observation output is a masked attribute). Residual: handoff-parsed `change`/`stage`/`role` reach **unmasked** span names and trace tags unvalidated — finding SEC-LF-01 below (minor). |
| **Fail-open paths never leak** | **Yes** | Every failure path degrades to "untraced" + local value-free log: Python `setup_tracing` never raises (outer catch; disabled handle on credential/client/instrumentor failure; teardown on instrumentor failure); plugin self-disables on dependency-import failure, credential failure or SDK-init failure; hook/handler errors swallowed by `guard()` — **except** the mask callback (fail-closed, TM-LF-01). Export is async batch; no retry, no durable state. The only fail-open-vs-leak interaction in the threat model is the mask error path, which is fail-closed on both sides. |
| **Disable switches** | **Yes** | Plugin: `GALAXY_FACTORY_TRACING_DISABLED=1` checked **first** (zero credential work), then `ctx.options.enabled === false`, then opencode plugin control; tested (`tests/index.test.ts` disable-precedence suite) and verified by agent-developer against real opencode v2.4.5 (m-0397). Python: `GALAXY_TRACING_ENABLED=false` / `TracingConfig(enabled=False)` skips credential resolution and OTel setup entirely; tested. |
| **TM-LF-05 — exact-ARN grant** | **Carry-forward (no CDK in this change)** | Confirmed: the change touches no `infra/` (tasks.md: "No … CDK-stack work in this change"; no infra diff). The exact-resolved-ARN grant obligation is recorded as a forward obligation in tasks 1.3/7.1 and design › Grants (with the ARN-suffix correction). Devops owns it at the first agent stack; nothing in this change can violate it. |
| **TM-LF-09 — supply chain / dependency audits** | **Yes (recorded)** | `uvx pip-audit` over the locked export (967 pinned requirements incl. dev group): **clean**. `npm audit --omit=dev` (plugin dir): 17 findings (3 critical, 1 high, 13 moderate) — I re-ran and confirmed **all are transitive to the exact-pinned `@opencode/plugin@2.4.5` → `@opencode/util`** npm-tooling stack (`tar`, `cross-spawn`, `minimatch`, `glob`, `pacote`, `sigstore/tuf`); **none touch the tracing runtime path** (`@langfuse/otel`, `@langfuse/tracing`, `@opentelemetry/sdk-node`, `@aws-sdk/client-secrets-manager` are absent from the vulnerability list). Exploitability in this context: `cross-spawn` findings are Windows-only; `tar` findings require extracting an untrusted archive (the plugin extracts none); `minimatch`/`glob` require untrusted globs (none supplied); `@opencode/plugin` 2.4.5 is the latest published version and the exact pin is a design requirement (`fixAvailable: false` for 16/17). Recorded with justification per task 5.2 — **forward obligation:** re-run the audit when the pin is bumped (agent-developer). |
| TM-LF-04 (rotation gate), TM-LF-06..08, 10..12 | Accepted/covered per threat-model §7; no code surface in this change to re-verify beyond the above (rotation is the go-live gate, tasks 7.1/7.2; TM-LF-10 verified via the credential-handling row). |

## 2. Findings

| Id | Severity | Owner | file:line | Finding | Fix guidance |
|---|---|---|---|---|---|
| SEC-LF-01 | **minor** | agent-developer | `handoff.ts:37`, `runs.ts:250,293,295` | Handoff-parsed `change`/`stage`/`role` are arbitrary `key: value` text and flow **unvalidated** into attributes the SDK mask does **not** cover: the segment root span name `factory-stage:<change>:<stage>`, the trace tags `change=`/`stage=` (set via `otelSpan.setAttribute`), and the agent observation name `<role>`. The design's attribute-coverage constraint (Mask error behavior (3)) requires these to be non-secret identifiers, but nothing enforces identifier shape; the TM-LF-08 prompt-injection path (untrusted content influencing a factory-written handoff) is the scenario the constraint exists for. Practical risk today is low (the factory writes handoffs from structured inputs). | Validate `change`/`stage`/`role` in `parseHandoff` against `^[A-Za-z0-9._-]{1,64}$`; mismatch → return `null` (dispatch untraced, fail-safe). Board: m-0404. |
| SEC-LF-02 | **minor** (functional, non-security) | agent-developer | `index.ts:167`, `runs.ts:305` | The `task`-tool handoff fallback is dead code: design › Run and stage detection (item 1) requires recording the `task` tool's `execute.before` input as the fallback when the child-session context read fails; `runs.ts::onTaskDispatch` implements it and `runs.test.ts` exercises it, but `index.ts`'s `execute.before` hook only calls `onToolBefore` — `onTaskDispatch` is never called from production code. Consequence: if `readFirstMessage` fails, the fallback is always `null` and the dispatch goes untraced. Fail-safe direction (untraced, never leaked) — not a security defect. | In `index.ts`'s `execute.before` handler, when `event.tool === "task"`, also call `runTracer.onTaskDispatch({ input: event.input })` (guarded like the rest). Board: m-0405. |

Observations (no action, no board message): the TS placeholder-protection
divergence (m-0396, already on the board) and the placeholder-charset nit
(`.` in the TS name charset — safe direction). The npm-audit findings are
recorded with justification per task 5.2 (see TM-LF-09 row).

## 3. Checks performed (AGENTS.md §8.6 / review checklist)

- **Access:** N/A — no inbound API surface, no routes, no callbacks/simulators;
  the only credentials are outbound (Secrets Manager read, Langfuse export).
- **IAM:** no CDK diff in this change (verified); TM-LF-05 exact-ARN grant is a
  recorded forward obligation (tasks 1.3/7.1). `cdk-nag` not applicable.
- **Input handling:** no SQL, no `eval`/`exec`, no deserialization of untrusted
  data beyond `JSON.parse` of the secret (wrapped, validated) and the handoff
  parser (line-based, bounded); no templating engine.
- **Secrets:** only Secrets Manager references; nothing in code, env files,
  logs, events or step results (no durable executions/events in this change);
  model API keys never returned by any API (no API surface).
- **Dependencies:** audits above; lockfiles committed; dependency surface
  matches the design list exactly (no extras, no `py-common`).
- **Frontend:** N/A — no UI changes; no `localStorage` tokens.
- **Agents:** no new tools, no agent-visible capability added; the foundation
  adds no dispatch span (duplicate-node rule) and mandates `run_async` only
  (AST guard `find_sync_runner_calls` + adoption test contract).

## 4. Board

- Start: `threads --open --to security-reviewer` → none.
- Posted: m-0404 (SEC-LF-01, challenge → agent-developer), m-0405 (SEC-LF-02,
  red-flag → agent-developer). Both minor, non-blocking; threads stay open for
  the owner to fold into the next plugin touch (repo precedent: m-0217, m-0344).
- Related threads reviewed, not re-raised: m-0396 (placeholder divergence,
  agent-developer → backend-developer/technical-designer), m-0397/m-0402/m-0403
  (review-requests to test-engineer/code-reviewer, answered).

```handoff
status: PASS
change: add-langfuse-observability
stage: review-security
agent: security-reviewer
summary: All threat-model mitigations hold in the shipped code: TM-LF-01 fail-closed masking on both halves (Python raise→batch-drop; TS sentinel wrapper excluded from the blanket try/catch, mask wiring asserted in tests), TM-LF-02 patterns 1-10 mirrored verbatim + 8000-char observation cap + the mandatory secret-scan gate wired (4.2 pending-AWS, code path and gate wiring verified), TM-LF-03 host pinning (constructor seam, never env) with fail-open-without-leak, credentials Secrets-Manager-only/in-memory/explicit-ctor with no LANGFUSE_* env fallback and no secret values in code or logs, disable switches tested, TM-LF-05 exact-ARN grant a recorded forward obligation (no CDK in this change). Audits: pip-audit clean; npm audit 17 findings all transitive to the exact-pinned @opencode/plugin tooling stack, none on the tracing runtime path — recorded with justification per task 5.2. Two minor findings (SEC-LF-01 unvalidated handoff identifiers in unmasked span names/tags; SEC-LF-02 dead task-fallback wiring), both owned by agent-developer, posted as m-0404/m-0405, non-blocking.
artifacts:
  - openspec/changes/add-langfuse-observability/factory/review-security.md
issues:
  - id: review-security-1
    severity: minor
    owner: agent-developer
    detail: SEC-LF-01 — handoff-parsed change/stage/role flow unvalidated into unmasked span names and trace tags (handoff.ts:37, runs.ts:250,293,295); validate against ^[A-Za-z0-9._-]{1,64}$ in parseHandoff. Board m-0404.
  - id: review-security-2
    severity: minor
    owner: agent-developer
    detail: SEC-LF-02 — runs.ts onTaskDispatch fallback never wired in index.ts execute.before (dead path; design › Run and stage detection item 1); functional, fail-safe direction. Board m-0405.
next: factory
```

---

# Delta security review (post-entry-12): secret-scan gate + masking placeholder protection + plugin fixes

Mode: `code` (re-review of the delta since the last security PASS — factory log
entry 12, commit `277ec00`). Reviewed commits: `5f70ba1`/`7b64e06` (secret-scan
gate + accepted-risk allowlist + `tests/security/test_secret_scan_gate.py`),
`48616e5`/`5ff3b19` (`packages/agent-tracing` masking placeholder protection),
`cb29a24`/`515b380`/`c15b2e0`/`687458d` (plugin load/`spanContext`/dispatch
fixes), `1e4dc1e` (design › Accepted-risk allowlist + § Risks TM-LF-02),
`bb474b7` (specs/ai-agents public-vs-secret-key clarification). The SEC-LF-01/02
fixes (`62d2a4a`) are also in this delta and were re-confirmed present and
effective (handoff.ts `IDENTIFIER_RE`, index.ts `onTaskDispatch` wiring). Board
at start: `threads --open --to security-reviewer` → none.

## Verdict: **PASS** — no blocker or major finding; two observations listed below,
both "no action" (not findings, no board message). Every exit criterion verified.

## 1. Exit-criteria verification

| # | Exit criterion | Verified | Evidence |
|---|---|---|---|
| 1 | Gate allowlist cannot be abused to mask real secret leakage (exact-path + exact-value constraints hold; fail-closed otherwise) | **Yes** | `_match_allowlist` (secret_scan_gate.py:361-388) requires an **exact** match of BOTH `entry.label` AND `entry.field_path` (`!=` → `continue`, never a prefix/subtree match); for `exact_value_required` entries the matched text must **equal** the known secret value for the base label (`matched_text != known` → `continue`). The allowlist is a hardcoded module tuple (`ACCEPTED_RISK_ALLOWLIST`, :140-152) — not env/file/input-readable, so it cannot be widened at runtime; the only way to change it is a code change (this review). Anything unrecognised returns `None` → stays a hit → exit 1 (fail-closed). Pinned by 13 passing tests incl. the negative paths: different pk-lf- value at the allowlisted path fails (`test_gate__different_pk_value_at_allowlisted_path__fails`), a different rule's match at the path fails (`test_gate__other_mask_rule_at_allowlisted_path__fails_fail_closed`), unrecognised label/path → `None` (`test_match_allowlist__unrecognised_label__none`). |
| 2 | The secret key and the fixture AWS keys have no accepted path | **Yes** | The allowlist contains only `langfuse-public-key` / `mask-pattern:langfuse-public-key` entries. The secret key's label is `langfuse-secret-key` and the fixture keys' labels are `fixture-aws-key[i]` — neither is in the allowlist, so `_match_allowlist` returns `None` for them at ANY path. Pinned: `test_gate__secret_key_at_allowlisted_path__fails_no_accepted_path` and `test_gate__fixture_aws_key_anywhere__fails` (both assert `accepted_risks == []` and a hit). The publicKey value is still scanned **everywhere** (known-secret scan is not path-gated); only the one SDK-scope path is accepted, any other occurrence fails (`test_gate__public_key_in_user_data__fails`, `test_gate__public_key_at_a_different_metadata_path__fails`). |
| 3 | MASK_PATTERNS unchanged and still effective | **Yes** | `git diff 277ec00..HEAD` on masking.py touches only the placeholder regex/token, `_protect/_restore_placeholders`, `mask_text`, and the `fullmatch` call — the `MASK_PATTERNS` tuple is byte-identical (10 rules; `grep -c "MaskPattern("` = 11 both sides incl. the class def). Effectiveness re-confirmed: `test_masking.py` 26 pass; live probe — unwrapped `sk-lf-…` and `AKIA…` are masked, a bare inert token matches **no** rule. The gate imports the real list (`from galaxy_agent_tracing import masking`, never redefines) and refuses to run without it (`MASK_PATTERNS` empty → exit 2, fail-closed). |
| 4 | Placeholder protection cannot smuggle secrets past masking (round-trip inert-token based, cannot collide with pattern output) | **Yes** | Round-trip is NUL-delimited inert tokens (`\x00N\x00`, masking.py:44,161-185; TS `masking.ts:115-130` identical charset + `?? ""` fail-safe). Probe: **no** MASK_PATTERN matches a bare token; every replacement is a `[REDACTED…]` string containing no NUL, so a pattern can never forge or consume-then-misplace a token; out-of-range/forged token restores to **empty** (fail-safe, never raises, never leaks). Embedded placeholder survives masking intact; whole-value passthrough unchanged; unwrapped secrets still masked. The only passthrough is the `[secret:NAME]` **form** itself — see Observation O-2 for the (theoretical, non-exploitable) wrapped-value boundary. |
| 5 | Plugin fixes do not weaken fail-closed masking or fail-open export | **Yes** | `masking.ts` has **no diff** in this delta → the fail-closed mask wrapper (sentinel, never the input) and its wiring are untouched; index.ts mask wiring (lines 142-144) still connects `mask` directly into `LangfuseSpanProcessor`, deliberately **outside** the blanket `guard()`. The diff to index.ts/runs.ts is only: explicit `.ts` import extensions (strip-only loader), `spanContext()` replacing the non-existent `context()` (m-0983 — fixes a runtime break, fail-safe direction), parameter-property removal (strip-only compatibility), and the `onTaskDispatch` call for `subagent`/`task` (SEC-LF-02) placed **inside** the existing `guard()` (index.ts:176-185). `guard()` itself is unchanged → fail-open export semantics unchanged. Plugin suite 101/101 pass incl. the strip-only load smoke tests and disable-precedence. |
| 6 | TM-LF-02 accepted-risk recording is adequate | **Yes** | design.md § Risks records both the TM-LF-02 residual (regex masking is defense-in-depth; lines 136-153) and the specific public-key accepted risk (lines 154-163) with the unmaskable-instrumentation-scope + public-identifier rationale; § Test design hooks › Accepted-risk allowlist (lines 1145-1194) pins the exact-path/exact-value semantics and the fail-closed consequences; the go-live checklist carries the scan results. The gate prints each accepted-risk record with its justification (human line + `--json` `acceptedRisk`) for the checklist. The spec clarification (bb474b7) correctly distinguishes the authenticating secret key (MUST NOT appear) from the public identifier (excluded). This matches the threat-model re-run's adequacy judgment for the TM-LF-02 residual; the public key is a narrower, better-justified instance of the same reasoning. |

## 2. Observations (no action, no board message)

- **O-1 — mask-pattern check reports at most one match per rule per string**
  (`rule.pattern.search`, not `finditer`, secret_scan_gate.py:436-437). This is
  **not** an abuse vector: for any non-allowlisted field the first match is a
  hit → the gate fails (the safe outcome) regardless of later matches; and the
  single allowlisted field is the SDK-v5 leaf attribute `metadata.scope.attributes.public_key`
  holding exactly the publicKey, where only an exact-publicKey pattern-1 match is
  accepted — a second distinct match cannot realistically coexist there. Defense-in-depth
  nicety only (report all matches per rule); no finding.
- **O-2 — the placeholder NAME charset `[A-Za-z0-9_.-]+` also matches secret-value
  shapes**, so a value wrapped as `[secret:sk-lf-…]` / `[secret:AKIA…]` would pass
  masking unmasked (probe-confirmed). This is **by design and not a practical
  smuggling vector**: `[secret:NAME]` is opencode's redaction output where NAME is a
  secret *name* (env-var id), and opencode's substitution contract replaces the value
  with the name before it reaches the trace — the masking layer only preserves the form,
  never creates it from a value. A wrapped-value leak would require an attacker who
  already knows the secret value, and the trace is a weak secondary channel (it goes to
  Langfuse, not the attacker). The behaviour is identical on the TS half (same charset,
  already assessed leak-free in cycle 1) and the design records "no security downside:
  protecting the placeholder STRING does not expose any value." Noted for completeness;
  no action (a name-shaped NAME charset would be a defense-in-depth tightening, not a fix).

## 3. Checks performed (AGENTS.md §8.6 / review checklist)

- **Secrets:** `git grep -nE "(api[_-]?key|secret|password|token)\s*[:=]"` over the
  delta files → only pattern-list comments, no secret literals. No real-looking
  `pk-lf-`/`sk-lf-`/`AKIA` literals committed outside test fakes (the only AKIA hits
  repo-wide are the AWS-docs example key `AKIAIOSFODNN7EXAMPLE` in other changes' test
  files). The gate's fixture AWS keys (`AKIAABCDEFGHIJKLMNOP`,
  `wJalrXUtnFEMI/…EXAMPLEKEY`) are deliberate non-real scan targets. The gate never
  prints a secret value: hits/records carry a stable label + observation id + field path,
  and every snippet goes through `_safe_snippet` (all known values → `[REDACTED]`, 80-char
  cap). Secrets load from Secrets Manager (or a local `--secret-file`) into memory only;
  the Basic-auth header is built in-memory and never logged; error paths print
  `type(exc).__name__` only.
- **Access / IAM:** no inbound API surface, no routes, no CDK diff; the gate runs with
  the developer profile (same privilege as the plugin) to read the secret — no new grant.
- **Input handling:** no SQL, no `eval`/`exec`; the gate `json.loads` only the secret and
  trace files (local/trusted), and the handoff parser is line-based and bounded with the
  new `IDENTIFIER_RE` gate.
- **Fail-closed / fail-open:** gate exits 2 (refuses to run) if MASK_PATTERNS is not
  importable; masking raises on internal error (batch dropped); plugin self-disables and
  `guard()` swallows hook errors except the mask callback. Unchanged by the delta.
- **Dependencies:** no dependency change in this delta (plugin `package.json`/lockfile and
  `packages/agent-tracing` deps untouched); the cycle-1 audit record stands.
- **Frontend / agents:** N/A — no UI change; no new tools or agent-visible capability.

## 4. Board

- Start: `threads --open --to security-reviewer` → none. No langfuse thread is addressed
  to security-reviewer (m-0975/m-0988/m-1018 are review-requests to code-reviewer;
  m-0977 to devops-engineer; m-1005 to factory; m-1021 to test-engineer).
- No findings → no board message posted (observations O-1/O-2 are "no action").

```handoff
status: PASS
change: add-langfuse-observability
stage: review-security
agent: security-reviewer
summary: Delta since the last security PASS (entry 12, 277ec00) reviewed: the secret-scan gate's accepted-risk allowlist is sound — exact label AND exact field path, exact-value for the mask-pattern entry, hardcoded (not runtime-widenable), fail-closed on anything unrecognised; the secret key and fixture AWS keys have no accepted path (tests pin this); the publicKey is still scanned everywhere and only the one SDK-scope leaf path is accepted. MASK_PATTERNS is byte-identical (10 rules) and still effective. The placeholder protect/restore round-trip is inert NUL-token based — no pattern matches a token, replacements carry no NUL, and every failure mode is fail-safe (empty/lost placeholder, never a leak); the wrapped-value passthrough is the opencode redaction FORM (name, not value) and not a practical smuggling vector. Plugin fixes (strip-only imports, spanContext, onTaskDispatch inside guard) leave the fail-closed mask and fail-open export untouched. TM-LF-02 accepted-risk recording is adequate (design § Risks + § Test design hooks + go-live checklist + gate output with justification). All suites green (gate 13, masking 26, plugin 101); no secret literals committed. Two no-action observations (O-1 first-match-only, O-2 permissive placeholder charset) — neither an abuse vector.
artifacts:
  - openspec/changes/add-langfuse-observability/factory/review-security.md
issues: []
next: factory
```
