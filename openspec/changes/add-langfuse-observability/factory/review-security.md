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
