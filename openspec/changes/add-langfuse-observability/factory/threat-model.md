# Threat model: add-langfuse-observability

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD D1–D9 +
LLD: shared contract, `packages/agent-tracing` foundation, `galaxy-factory-tracing`
plugin, `galaxy/langfuse` secret, error model), `specs/ai-agents/spec.md`
(7 ADDED requirements), `specs/factory-observability/spec.md` (6 ADDED
requirements), ADR-0016 (Langfuse Cloud OTel observability), ADR-0017
(foundation package + factory plugin), AGENTS.md §8.5/§8.6 (binding),
`.opencode/skills/langfuse/` (docs-first mandate). Board: no open threads
addressed to security-reviewer at start (`threads --open --to
security-reviewer` → none).

**Cycle-1 verdict: CHANGES_REQUESTED** — 2 major findings (TM-LF-01, TM-LF-02),
both owned by `technical-designer`; 3 minors (TM-LF-03/04/05) listed. Board
challenges posted per finding (m-0370..m-0374).

**Re-run verdict (cycle 1, after design fixes in commit 64ca5bf): PASS** — all
five fixes verified in design.md and confirmed in-thread (answers m-0380..
m-0384; threads m-0370..m-0374 resolved). See § 7 Verification.

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| `galaxy/langfuse` secret (`publicKey`, `secretKey`, `baseUrl`) | **Secret** | Secrets Manager `us-east-2`, created out-of-band by devops (never in CDK code, repo or committed env) | The Langfuse **secret key authenticates the Langfuse API — it grants READ access to every trace in the project**, not just ingestion. Treat as high-value. |
| Chat-shared Langfuse key pair (current, pre-rotation) | **Secret — already exposed** (pasted in chat during scoping) | Langfuse Cloud project + chat history | Go-live gate: human rotates (proposal assumption, factory log scope-2). Until rotated, anyone with the old key can read all traces. Rotation must include **deleting the old keys** (TM-LF-04). |
| Product-agent traces | **Internal / confidential — PII-adjacent** (user request text, model outputs, MCP tool call inputs/outputs incl. customer order data, Cognito `sub` as `user_id`) | Langfuse Cloud US (external SaaS) | Leaves AWS by human-approved scope (ADR-0016). Masking at export; `mask_pii` for email/phone. |
| Factory traces | **Internal / confidential** (full subagent transcripts: repo code, file contents, shell command outputs, board/handoff text, prompts) | Langfuse Cloud US (external SaaS) | The largest exfiltration surface in the change — factory runs export repository content to a third party. Accepted by the human's scope; secrets must never appear (spec MUST NOT — see TM-LF-02). |
| AWS profile credentials on the developer machine (`aws-toolkit`) | **Secret** | `~/.aws/`, OS keychain/SSO cache | Not owned by this change, but the plugin process runs with these privileges; a compromised plugin dependency could exfiltrate them (TM-LF-09 supply chain). |
| Correlation ids, order ids, change ids, stage tags, model-profile names | Internal identifiers — **not secret by design** | trace metadata/tags | Explicitly not masked (design › Masking); they are the correlation contract. |
| Trace ids (deterministic seeds) | Derived, non-secret | `create_trace_id(seed=correlation_id)` / `createTraceId("galaxy-factory:<change>:<stage>")` | Guessable seeds do not enable reads — reading traces requires the Langfuse key pair, not the trace id. |

No DSQL tables, no DynamoDB, no S3, no durable executions, no step results and
no events in this change — "secrets in step results/events" and "DLQ replay
safety" are N/A (§4).

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Agent runtime (AgentCore) → Secrets Manager `galaxy/langfuse` | AWS-internal, IAM | Execution-role `GetSecretValue` grant only; bounded timeout (connect 2 s / read 3 s, 1 attempt); failure → tracing disabled, one WARNING, no values. |
| Developer machine (plugin) → Secrets Manager | AWS-internal, IAM (developer `aws-toolkit` profile) | Same JSON shape + validation; failure → plugin disables itself. |
| Agent runtime / plugin → Langfuse Cloud US (OTLP HTTPS export) | **Outbound to external SaaS** | HTTPS; key pair from secret; `baseUrl` must be `https://` (validated at resolution); async batch, fail-open. **Data classification boundary** — see TM-LF-07. |
| opencode process → plugin hooks (`ctx.tool.hook`, `ctx.session.hook`, event stream) | **In-process, high-privilege** | The plugin sees every tool input/output and session transcript of every factory session. This is the change's largest internal data surface (TM-LF-02). |
| opencode plugin loader → `.opencode/plugins/galaxy-factory-tracing/` | Repo-controlled code + its npm deps | Auto-discovered, runs with the developer's full privileges; in-repo review boundary + own lockfile (TM-LF-09). |
| ADK runtime → `openinference-instrumentation-google-adk` → Langfuse export | In-process instrumentation | Third-party code inside the agent image; supply chain (TM-LF-09). |
| Langfuse project readers (human + anyone holding the key pair) | External | The secret key is a **read credential** for the whole project; protection = Secrets Manager + rotation gate + human-owned Langfuse account. |

Not applicable to this change: public APIs, TMF endpoints, callbacks/webhooks
(no inbound surface at all), CPQ M2M, simulators, UIs/`localStorage`, IDOR/PM
scoping (no customer-data reads added), mass assignment (no PATCH surface),
SSRF via registry URLs (the only outbound URL — `baseUrl` — comes from the
trusted secret store, never from user/agent input; §4).

## 3. STRIDE table

Threats are tagged **TM-LF-nn** with severity and the mitigating design element
or required fix. "Design covers?" = yes/no + where.

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| TM-LF-01 | **Masking error on the TS side fails open → secrets exported unmasked.** The Python hook is explicitly fail-closed (`galaxy_mask_otel_spans` raises → SDK drops the batch, design › Masking + error model). The plugin's `mask` function has **no specified error behavior**; the plugin's blanket "every hook body wrapped in try/catch" fail-open rule could equally swallow a mask error and let the span export unmasked. | `masking.ts` / `LangfuseSpanProcessor` | T/I | Low / **High** (secret leak to third party) | Specify fail-closed on the TS side: mask internal error → span/batch dropped, never exported unmasked; if the SDK's `mask` hook cannot express "drop", the plugin wrapper must catch its own error and suppress the span; verify against `@langfuse/otel` docs at build time; add a vitest test for the mask-error path. | **No — GAP (major)** |
| TM-LF-02 | **Secret values enter factory traces through raw tool inputs/outputs.** The plugin traces every tool call's `input`/`result` (`execute.before`/`after`). The `[secret:NAME]` substitution only covers the sanctioned secret mechanism (`secret.run` results). Secrets obtained any other way — shell reading a credentials file, a connection string, an AWS Secrets Manager JSON response (`SecretString`), an env dump — reach the trace raw. Pattern 5 does not match `"SecretString": "…"` (keyword followed by more word chars before `:`), and pattern 6 skips strings containing `://` (connection strings). The factory-observability spec says traces MUST NOT contain secret values — absolute — but the design's only enforcement for this path is the regex list. | plugin tool observations, `masking.ts` | I | Medium / **High** | Design must close the MUST NOT: (a) extend the pattern list (AWS SM JSON `SecretString` shape, connection-string credentials `scheme://user:pass@`, common env-secret shapes); (b) cap tool-observation input/output length (also bounds cost); (c) make the self-audit's **secret scan of fetched traces mandatory for both halves** (the ai-agents spec already has the "trace scan finds no secret values" scenario — extend to factory traces as a build gate); (d) if any residual regex gap is accepted, record it as an explicit accepted risk in design › Risks with human sign-off. | **No — GAP (major)** |
| TM-LF-03 | **Compromised secret redirects trace data to an arbitrary HTTPS host.** `baseUrl` validation is scheme-only (`https://`). An attacker who can write the secret can point exports at their own HTTPS endpoint (they could read the keys anyway, but this also silently redirects *future* traffic after a rotation). | `resolve_credentials` / `credentials.ts` | T/I | Low / Medium | Pin the host at resolution: allow only `us.cloud.langfuse.com` (or an explicit `*.cloud.langfuse.com` allowlist) in addition to the HTTPS check; mismatch → treat as resolution failure (fail-open, no trace). | Partial (scheme only) — **minor** |
| TM-LF-04 | **Old chat-shared keys stay valid after "rotation".** The go-live gate says the human rotates keys and the secret is updated. Creating a new key pair without deleting the old one leaves the chat-exposed keys valid — the exposure persists silently. | rotation runbook / go-live gate | T | Medium / High | The gate and runbook step must state: create new key pair → update secret → **delete the old keys in the Langfuse project** → verify old keys rejected. | Partial (wording) — **minor** |
| TM-LF-05 | **Secret grant ARN wildcard is broader than needed.** Grants are on `arn:…:secret:galaxy/langfuse-*`; the secret is human-created with an exact name, so the wildcard also grants read on any future `galaxy/langfuse-*` secret. | CDK grant (design › Secrets Manager secret) | E | Low / Low | Grant on the exact ARN `arn:…:secret:galaxy/langfuse` (or document why the suffix wildcard is required). | No — **minor** |
| TM-LF-06 | **Disable switches silently hide activity.** `GALAXY_TRACING_ENABLED=false` / `GALAXY_FACTORY_TRACING_DISABLED=1` / plugin option can turn tracing off without a trace. | disable switches | R | Low / Low | **Accepted, no fix.** Traces are best-effort observability, not the audit record. The tamper-evident audit trail is independent: git commits, board messages, `factory/log.md` — all committed and reviewable without Langfuse. Product-side disable lives in deployment config (infra, visible in git). | Yes (accepted; document) |
| TM-LF-07 | **Trace data exfiltration surface: customer order data + repo content leave AWS to a third-party SaaS.** Product traces carry user messages and MCP tool payloads (customer order data); factory traces carry repo code and transcripts. The Langfuse secret key grants project-wide read. | export path, Langfuse Cloud | I | Accepted / Medium | **Accepted by human scope** (proposal Assumptions, ADR-0016: human provisioned and fixed the scope; US-region endpoint fixed in the secret). Mitigations in place: masking at export, secret/PII exclusion spec requirements, `[secret:NAME]` convention, no secrets in payloads ever. Residual obligations: protect the key pair (Secrets Manager only, rotation gate TM-LF-04); any future change that widens what enters traces (datasets, evals, prompt management) re-opens this decision. | Yes (accepted scope) |
| TM-LF-08 | **Prompt injection / trace poisoning.** Untrusted content (user messages, tool outputs from external systems, documents) is recorded in traces. A malicious actor could craft content to mislead a human reading traces, or poison future dataset/eval consumption. | trace content | T/I | Low / Low | No feedback loop exists today (prompt management, datasets and evals are out of scope; traces are never fed back into agents). Agents already treat tool output as untrusted (AGENTS.md §2.5). **Forward obligation:** any future change consuming traces (datasets, evals, Langfuse prompt management) must re-assess injection through stored trace content. | Yes (no feedback loop; forward obligation recorded) |
| TM-LF-09 | **Supply chain: Langfuse SDKs, OpenInference instrumentation, opencode plugin deps.** The plugin runs with the developer's full privileges (AWS profile, file access, all session data); a malicious/compromised dependency in the plugin dir or the agent image exfiltrates everything it sees. | `packages/agent-tracing` deps, plugin `package.json` | T/E | Low / High | Mitigations: plugin is in-repo (review boundary) with its own committed lockfile; `@opencode/plugin` exact-pinned; dynamic imports under try/catch. Required at build/review: lockfiles committed; `uvx pip-audit` on `packages/agent-tracing` and `npm audit --omit=dev` in the plugin dir clean (standing AGENTS.md §8.6 requirement — verified at review stage, not a design gap); keep the dependency surface minimal (no new deps beyond the design list). | Yes (standing requirement; verify at review) |
| TM-LF-10 | **Credential leakage via logs, config or traces.** Keys could leak through WARNING logs, committed env files, `LANGFUSE_*` env fallback, or trace payloads. | both halves | I | Low / High | Design covers: credentials passed **explicitly** to SDK constructors, never via `LANGFUSE_*` env (design › Setup step 4); WARNING logs carry **no values**; config models carry no credential fields; spec scenarios pin "no observability key in repo/config" and "trace scan finds no secret values"; masking patterns 1–2 redact `pk-lf-`/`sk-lf-` even if they appear. Residual: covered by TM-LF-02 for non-mechanism secrets. | Yes (design › Setup, › Secrets, › Masking; specs) |
| TM-LF-11 | **Fail-open paths leak or amplify.** Export failure, credential failure, instrumentation failure, plugin crash. | error model | D/I | Low / Low | Design covers: every failure path degrades to "untraced" + local log; no retry, no durable state; bounded startup resolution (≤ 5 s); `setup_tracing` never raises; plugin self-disables on import failure; export is async batch (no request-path latency). **Fail-open never leaks**: the only fail-open-vs-leak interaction is the masking error path — Python is fail-closed (TM-LF-01 fixes the TS side). Abrupt AgentCore recycle can lose a batch (availability only, accepted). | Yes (error model), except TM-LF-01 |
| TM-LF-12 | **Deterministic trace ids enable enumeration or cross-tenant linkage.** Trace ids seeded from correlation id / `galaxy-factory:<change>:<stage>` are recomputable by anyone who knows the seed. | `create_trace_id(seed=…)` | I | Low / Low | Reading a trace still requires the Langfuse key pair; ids are not bearer credentials. Seeds are validated ids (correlation id regex `^[A-Za-z0-9._-]{1,64}$` from the delivered `resolve_correlation_id`; change/stage are internal). No fix. | Yes (no action) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** N/A — no registry, no connector, no user-supplied
  outbound URL. The only outbound endpoint (`baseUrl`) comes from the trusted
  secret store and is validated HTTPS (host pinning recommended, TM-LF-03).
- **Callback spoofing / replay:** N/A — no inbound endpoints, no callbacks.
- **IDOR / PM scoping:** N/A — no customer-data read APIs added; Verified
  Permissions untouched.
- **Prompt injection through tool outputs / agent tool overreach:** the change
  adds no tools and no agent-visible capability (design › Agents and MCP).
  Untrusted content enters *traces* (TM-LF-08, no feedback loop). Agents'
  existing untrusted-output handling (AGENTS.md §2.5) is unaffected.
- **Secrets in durable step results, logs or events:** N/A (no durable
  executions, no events). Logs: WARNING-only, no values (TM-LF-10).
- **Mass assignment in TMF PATCH:** N/A — no API surface.
- **DLQ replay safety / idempotency:** N/A — no queues.
- **Least-privilege IAM:** the only grant is `GetSecretValue` on the Langfuse
  secret to agent execution roles + the documented developer-profile read
  (no IAM change). Tighten the ARN wildcard (TM-LF-05). No CDK stack owns the
  secret string (rotation stays an ops action) — correct per §8.5.
- **Frontend:** N/A — no UI changes; no `localStorage` tokens introduced.

## 5. Findings and required fixes

| Id | Severity | Owner | Finding | Required fix |
|---|---|---|---|---|
| TM-LF-01 | **major** | technical-designer | TS `mask` error behavior unspecified; blanket plugin try/catch could fail open and export unmasked spans (Python side is explicitly fail-closed). | Specify fail-closed for the plugin mask path (mask error → span dropped, never exported); verify `@langfuse/otel` behavior at build time; add the error-model row + a vitest test. |
| TM-LF-02 | **major** | technical-designer | Factory traces raw tool inputs/outputs; secrets outside the `[secret:NAME]` mechanism rely on regex masking with known gaps (`SecretString` JSON, connection strings); the spec's MUST NOT is unenforced for this path. | Extend pattern list + cap tool-observation size + make the fetched-trace secret scan a mandatory build gate for both halves, or record explicit human-accepted residual risk in design › Risks. |
| TM-LF-03 | minor | technical-designer | `baseUrl` validated for scheme only. | Pin allowed host(s) at resolution. |
| TM-LF-04 | minor | technical-designer (design note) / devops-engineer (runbook at build) | Rotation gate does not require deleting the old chat-shared keys. | State key deletion + old-key-rejection verification in the go-live gate and runbook step. |
| TM-LF-05 | minor | technical-designer (design line) / devops-engineer (implementation) | Secret grant ARN wildcard `galaxy/langfuse-*` broader than needed. | Grant the exact secret ARN. |

TM-LF-06/07/08/09/10/11/12 are accepted or covered; no action beyond the
forward obligations recorded above.

## 6. Verdict

**CHANGES_REQUESTED.** TM-LF-01 and TM-LF-02 are design-level gaps against the
specs' absolute "MUST NOT contain secret values" requirement and the design's
own fail-closed principle; both are small, well-scoped design edits owned by
`technical-designer`. The minors (TM-LF-03/04/05) should fold into the same
pass. No blocker-level findings: the architecture (secret-store-only
credentials, explicit constructor passing, HTTPS-only export, fail-open
without leak paths other than TM-LF-01, in-repo plugin with lockfile) is sound.

## 7. Verification (re-run, cycle 1 — design fixes in commit 64ca5bf)

Mode: `threat-model` re-run. Inputs: `design.md` at commit 64ca5bf
(2026-12-07), board threads m-0370..m-0374 (challenges) and their fix answers
m-0375..m-0379 (technical-designer). Each fix was verified against the actual
design text, not just the board answers; the one external factual claim
(TM-LF-01's SDK behavior) was independently re-verified against the shipped
package.

| Finding | Fix verified in design.md (64ca5bf) | Verdict |
|---|---|---|
| TM-LF-01 (major) | § Secrets › **Mask error behavior — fail-closed on both sides**: the plugin `mask` callback is explicitly **excluded from the blanket hook try/catch** fail-open rule; the plugin mask wrapper catches its own internal error and returns the sentinel `<fully masked due to failed mask function>` (never the input, never re-raises); attribute-coverage constraint added (no secret-derived content in span names/custom attributes — the one gap the SDK mask does not cover). Error model now has two rows (Python batch-drop; TS per-attribute sentinel with SDK catch as backstop). Vitest hook: mask-error-path test (fault-injected throw → sentinel, wrapper not under blanket try/catch). **Independent re-verification:** I packed the shipped `@langfuse/otel@6.2.0` and read `applyMask` in `dist/index.mjs` — it catches a throwing mask and returns exactly that sentinel; covered attributes are exactly observation/trace input/output, trace metadata, `observation.metadata.*`; the span still exports (per-attribute fail-closed, not batch-drop). The design's claim matches the shipped source. | **Fixed** |
| TM-LF-02 (major) | § Masking: pattern 5 extended to keyword-embedded keys (`"SecretString": …`, `AWS_SECRET_ACCESS_KEY=…`, `client_secret: …` all match — regex checked); new pattern 6 redacts `scheme://user:pass@` passwords; new pattern 7 redacts PEM private-key blocks; list renumbered 1–10, mirrored both sides. § Factory plugin item 4: `truncateForObservation` 8000-char cap (env-overridable) on every observation input/output **before** masking. § Test design hooks › Self-audit: secret scan of fetched traces is a **mandatory build gate for both halves** — known secret values of the test run must appear nowhere + MASK_PATTERNS pattern-gap check; a hit fails the gate and blocks stage sign-off; result recorded in the factory test report and part of the go-live checklist. § Risks › **TM-LF-02 residual**: explicit accepted-risk record with rationale. **Adequacy judgment on the accepted risk: adequate, no escalation.** The residual (novel secret shapes appearing in runs *after* sign-off, matching no pattern and no scanned known value) is inherently unenforceable by regex alone; the rationale is sound (traces are best-effort observability, never the audit record — TM-LF-06; the gate runs per change; the highest-value credential, the Langfuse key pair, is protected by Secrets Manager + rotation gate TM-LF-04 regardless of trace content) and the design flags it for human visibility at go-live with the scan results on the go-live checklist. The spec's absolute MUST NOT is enforced where it can be (known values, per-change gate). | **Fixed** |
| TM-LF-03 (minor) | `TracingConfig.allowed_hosts` default `("us.cloud.langfuse.com",)`; `resolve_credentials` validates `urlsplit(baseUrl).hostname` (lowercased) against it in addition to the https scheme; mismatch → resolution failure (None + one WARNING, fail-open, no trace). TS `credentials.ts` mirrors with an `ALLOWED_HOSTS` module constant; the allowlist is a constructor/config seam, explicitly **not** an env var (correct — an env knob would re-open the redirect hole). Error-model row updated; test hooks: moto `https://evil.example.com` → None; vitest disallowed-host → disabled; fail-open verification updated to use the matching `allowed_hosts` override. | **Fixed** |
| TM-LF-04 (minor) | Migration Plan step 5 and § Secrets Manager secret › Rotation both state the full ordered procedure: (1) create a **new key pair**; (2) update the secret (`put-secret-value`); (3) **delete the old chat-shared key pair** in the Langfuse project — with the explicit note that creating without deleting leaves the exposure persisting silently; (4) **verify the old keys are rejected** (authenticated call returns 401); (5) record completion in the factory log. Devops runbook obligation recorded (devops-engineer carries the five steps verbatim at build/deploy). | **Fixed** |
| TM-LF-05 (minor) | § Secrets Manager secret › Grants: grant on the **exact CDK-resolved secret ARN** returned by `Secret.fromSecretNameV2` (`grantRead` emits a policy on the fully resolved ARN, suffix included); the `galaxy/langfuse-*` wildcard is explicitly rejected as broader than needed. The technical-designer's correction to my suggested fix is right and matches AWS docs: Secrets Manager appends a random 6-character suffix to every secret ARN, so a bare exact ARN would not match either — the resolved-ARN approach is the correct least-privilege form. Refresh-on-recreate (new suffix → loud deploy-time lookup failure) recorded. | **Fixed** |

**Board:** all five challenge threads (m-0370..m-0374) carried the
technical-designer's fix answers (m-0375..m-0379); I confirmed each in-thread
(m-0380..m-0384) and resolved them. `threads --open --to security-reviewer`
was empty at start and after resolution.

**Verdict: PASS.** No open findings; TM-LF-06..12 remain accepted/covered as
in cycle 1. Build-stage obligations carried forward: re-verify the
`@langfuse/otel` mask behavior against the pinned version at build time
(docs-first mandate), run the mandatory secret-scan build gate over both
halves' fetched traces, and carry the five-step rotation procedure into the
devops runbook.
