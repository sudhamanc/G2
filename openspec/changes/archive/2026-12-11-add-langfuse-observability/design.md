# Design

## Context

See proposal.md — Why. Current state and constraints that shape the approach:

- Galaxy's observability today is CloudWatch Logs/metrics, X-Ray and Powertools
  (AGENTS.md §5). Nothing models agent execution: no per-model-call token
  usage, cost, latency, nested supervisor→subagent routing or conversation
  sessions.
- The agents under `agents/**` **do not exist yet**. This change lands the
  observability contract and the shared foundation first; every future agent
  change adopts the foundation (spec: "One shared tracing foundation for all
  agents").
- The factory (AGENTS.md §4) runs as the opencode process on a developer
  machine and dispatches specialist subagents as opencode child sessions. Its
  tracing must be process-side: a local opencode plugin.
- The human has provisioned Langfuse Cloud US (`https://us.cloud.langfuse.com`)
  and fixed the scope: both halves go to the same Langfuse project,
  distinguished by tags. The chat-shared keys must be rotated by the human
  before go-live (factory log issue scope-2); the design resolves credentials
  from the secret store so rotation is a Secrets Manager update only.
- Docs-first mandate: this design was written against current Langfuse docs
  fetched 2026-12-07 (Python SDK v5, JS/TS SDK v6, both OpenTelemetry-based;
  Google ADK integration via `openinference-instrumentation-google-adk`) and
  current opencode plugin docs (`Plugin.define` with `setup(ctx)`, event
  stream, session/tool hooks). Downstream agents must re-fetch and self-audit
  at build time (`.opencode/skills/langfuse/`).
- AGENTS.md constraints: secrets only in Secrets Manager (§8.5), fail-open and
  non-blocking export, no new always-on compute (§7), correlation id
  propagation end to end (§8.5).

## Goals / Non-Goals

**Goals:**

- One observability contract for agent execution, implemented twice (Python
  foundation for ADK agents, TypeScript plugin for the factory) against the
  same Langfuse project, secret and tag scheme.
- A shared tracing foundation (`packages/agent-tracing`) that makes any agent
  observable with one setup call and zero per-agent tracing code.
- A local opencode plugin (`.opencode/plugins/galaxy-factory-tracing/`) that
  traces factory runs with per-subagent `agent` observations, run correlation
  (change id + stage) and placeholder-only secrets.
- Fail-open, disableable, secret-store-resolved credentials on both sides.

**Non-Goals (design-level boundaries beyond the proposal's out-of-scope list):**

- No change to any Lambda service, orchestration, event-hub or TMF contract;
  CloudWatch/X-Ray remain the stack for non-agent components.
- No Langfuse prompt management, datasets, experiments, evaluators or custom
  dashboards (future changes).
- No tracing of non-agent processes (durable executions, connectors).
- No second observability vendor and no self-hosted Langfuse.
- The foundation defines the contract and reference adoption; it does not
  build any agent (each component change owns its agent).

## Decisions

1. **Langfuse Cloud US (external SaaS) is the agent observability platform;
   OTel-based SDKs are the only instrumentation route.** → ADR-0016.
   Alternatives rejected: CloudWatch-only (no LLM-native views), self-hosted
   (hourly compute, §7), other vendors (human fixed the scope), legacy
   decorator-only SDK route (superseded), raw OTLP without SDK (loses masking
   hooks, attribute propagation, span filtering).
2. **The foundation is a dedicated package `packages/agent-tracing`
   (`galaxy_agent_tracing`), not `py-common`; the factory side is a local
   opencode plugin at `.opencode/plugins/galaxy-factory-tracing/`.** →
   ADR-0017. Alternatives rejected: foundation in `py-common` (drags
   Lambda-service deps into AgentCore images), per-agent tracing code (spec
   forbids), wrapper process / MCP-tool factory tracing (cannot see subagent
   internals the plugin hooks expose).
3. **One secret, `galaxy/langfuse`** (JSON: `publicKey`, `secretKey`,
   `baseUrl`), read at runtime by both sides; credentials passed explicitly to
   SDK constructors/processors — no `LANGFUSE_*` in committed env files or
   agent config. Rotation = Secrets Manager update only.
4. **Product-side instrumentation:** Langfuse Python SDK v5 +
   `GoogleADKInstrumentor` (`openinference-instrumentation-google-adk`);
   agents must use ADK `runner.run_async()` (the sync `runner.run()` runs on a
   background thread and loses OTel context — per current Langfuse ADK docs).
   Supervisor→component nesting comes from ADK `sub_agents`/`Workflow` spans;
   the foundation adds **no** dispatch span of its own, which is what keeps
   duplicate nodes out (spec: "without duplicate nodes").
5. **Correlation:** the trace id is derived deterministically from the
   request's `X-Correlation-Id` (Langfuse `create_trace_id(seed=...)`, W3C
   trace-context compatible), and `correlation_id` / `order_id` ride in trace
   metadata. This makes a trace findable from a CloudWatch/X-Ray correlation id
   and back.
6. **Attribution:** ADK `runner.run_async(user_id=..., session_id=...)` maps
   to Langfuse trace user/session automatically (current ADK integration
   docs); the foundation maps the Cognito subject to `user_id` and the ADK
   session id to `session_id`. Model-profile name rides as metadata on the
   trace and generations (the foundation knows it from model resolution);
   token usage and latency are captured per generation by the OpenInference
   ADK instrumentation.
7. **Secret/PII exclusion:** masking hooks at export (Python
   `mask_otel_spans`, JS/TS `mask` on `LangfuseSpanProcessor`) as defense in
   depth, on top of the existing rule that secret values never enter payloads
   (placeholder form `[secret:NAME]` only — opencode's secret mechanism
   already substitutes values in tool output).
8. **Fail-open everywhere:** OTel batch export is asynchronous and non-
   blocking; SDK errors are caught and logged; credential resolution failure
   disables tracing for the run with a local warning; bounded startup
   resolution timeout. No durable retry, no event-hub involvement.
9. **Disable switches:** product side — agent configuration flag /
   `GALAXY_TRACING_ENABLED=false` (non-secret env config); factory side —
   plugin option `enabled: false` or `GALAXY_FACTORY_TRACING_DISABLED=1`, plus
   opencode's own plugin control (`-galaxy-factory-tracing`).

## Risks / Trade-offs

- [Chat-shared keys are live until the human rotates them] → go-live gate on
  rotation (factory log scope-2); secret-store resolution means rotation is an
  ops-only action; building/testing against current keys is allowed meanwhile.
- [Trace payloads leave AWS to an external SaaS and may contain customer order
  data] → masking hooks, spec-enforced secret/PII exclusion, human-approved
  scope, US-region endpoint fixed in the secret.
- [BYO model ids may not price automatically in Langfuse] → model name and
  profile are recorded; token counts are exact; cost auto-calc gaps accepted
  for the showcase (manual cost override is a possible follow-up).
- [opencode plugin API drift between versions] → pin `@opencode/plugin`,
  re-validate hook surface at build time; fail-open means drift degrades
  tracing, never the factory.
- [ADK sync runner silently loses OTel context] → foundation mandates and
  wraps `run_async`; a lint/test guard rejects sync `runner.run()` in traced
  agents (detailed design decides the guard).
- [One long factory run = one very long trace] → observations arrive over
  time under one trace id, which Langfuse supports; if a run proves unwieldy,
  splitting per stage is a contract change to raise, not a silent fix.
- [Unwanted third-party spans inflate billable units] → rely on the SDK
  default export filter (Langfuse + GenAI/LLM scopes only) and self-audit
  emitted traces per the langfuse skill before sign-off.
- [Two implementations of one contract drift] → shared spec language (tags,
  placeholder form, fail-open), shared secret, and the same self-audit
  requirement on both sides.
- **[TM-LF-02 residual, board m-0371] Regex masking is defense in depth, not
  a proof.** The primary control is that secret values never enter payloads
  (the `[secret:NAME]` convention + opencode's substitution); the extended
  pattern list (§ Masking, patterns 1–10) and the 8000-char observation cap
  shrink but do not eliminate the surface of raw tool observations. A novel
  secret shape that matches no pattern could pass through masking.
  **Enforcement of the spec's absolute MUST NOT:** the mandatory build-gate
  secret scan (§ Test design hooks › Self-audit) — fetched traces from both
  halves are scanned for the known secret values used in the test run and
  for pattern-list matches; a hit fails the build gate and blocks stage
  sign-off. **Residual accepted risk:** secret shapes that appear only in
  runs *after* sign-off, matching no pattern and no scanned known value, are
  not covered by the gate. Rationale: traces are best-effort observability
  (never the audit record — TM-LF-06), the scan gate runs per change, and
  the highest-value credential (the Langfuse key pair itself) is protected
  by Secrets Manager + the rotation gate (TM-LF-04) regardless of what
  traces contain. Recorded here for human visibility at go-live; the
  go-live checklist includes the scan results.
- **[TM-LF-02 accepted risk, board m-0984] The Langfuse public key at the SDK
  instrumentation-scope attribute.** The Langfuse Python SDK v5 embeds the
  PUBLIC key as `scope.attributes.public_key` on every trace; it is
  unmaskable (instrumentation scope is out of `mask_otel_spans`' reach) and is
  a public identifier (cannot authenticate alone). The secret-scan gate
  accepts this one artifact at the exact field path
  `metadata.scope.attributes.public_key` (location-scoped allowlist, § Test
  design hooks › Accepted-risk allowlist) and still fails on the secret key,
  the fixture AWS keys, and any other occurrence of the public key. Recorded
  here for human visibility at go-live alongside the scan results.

## Migration Plan

1. **Secret first (devops):** create `galaxy/langfuse` in Secrets Manager
   (us-east-2) with the current key pair + `baseUrl=https://us.cloud.langfuse.com`;
   grant read to the agent execution roles (AgentCore Runtime) and document
   the developer-profile read for the plugin.
2. **Land the foundation** (`packages/agent-tracing`) with its unit tests and
   a reference adoption example; land the plugin
   (`.opencode/plugins/galaxy-factory-tracing/`) with its tests.
3. **Adoption contract:** every future agent change wires the foundation at
   agent startup (recorded in the ai-agents baseline consumption); no agent
   ships untraced once the foundation exists.
4. **Self-audit:** emit real traces (product + factory), fetch them, audit
   against the Langfuse best-practices page (fetched fresh), fix gaps — the
   langfuse skill's required loop — before stage sign-off.
5. **Go-live gate (TM-LF-04, board m-0373):** the human rotates the Langfuse
   keys — full procedure: create a **new key pair** in the Langfuse project →
   update the secret only (`put-secret-value`) → **delete the old chat-shared
   key pair in the Langfuse project** → **verify the old keys are rejected**
   (authenticated call with the old pair returns 401) → record in the factory
   log. The devops runbook step carries the same procedure.
6. **Rollback:** set the disable switches (config / plugin option); no data
   migration, no schema, no deploy dependency beyond the secret.

## Open Questions

(Deferrable; none changes the specs, the approach or the task breakdown.)

- Exact opencode event type names for child-session lifecycle and message
  parts, and the cleanest factory-run boundary detection — technical designer
  validates against the installed opencode version at build time.
- Whether AgentCore Runtime ships an ADOT/X-Ray setup that argues for the
  isolated-TracerProvider option (Langfuse advanced-features doc) — decided at
  build time by inspecting the runtime image.
- Final masking pattern list (secret regexes, PII classes) — detailed design.
- `environment` attribute values per deployment (dev vs demo) — detailed design.

## High-level design

### Component view

```mermaid
flowchart TB
  subgraph dev["Developer machine (local, no AWS compute)"]
    OC["opencode + factory agent\n(existing)"]
    PL["galaxy-factory-tracing plugin\nNEW - .opencode/plugins/"]
    OC --> PL
  end

  subgraph aws["AWS us-east-2 (existing services only)"]
    SM[("Secrets Manager\nsecret: galaxy/langfuse\nNEW entry")]
    subgraph rt["Bedrock AgentCore Runtime (existing)"]
      AG["ADK agents + galaxy-copilot\n(future - not built by this change)"]
      FT["agent-tracing foundation\nNEW - packages/agent-tracing"]
      AG --> FT
    end
    CW["CloudWatch / X-Ray\n(existing - unchanged)"]
  end

  LF["Langfuse Cloud US\nexternal SaaS, provisioned by human\nhttps://us.cloud.langfuse.com"]

  PL -- "resolve creds at plugin start\n(aws-toolkit profile, in memory)" --> SM
  FT -- "resolve creds at runtime\n(execution role, in memory)" --> SM
  FT -- "OTLP batch export\nasync, fail-open" --> LF
  PL -- "OTLP batch export\nasync, fail-open" --> LF
  OC -. "no tracing change" .-> CW
```

New: the secret entry, `packages/agent-tracing`, the plugin. Everything else
is existing and unchanged. No new AWS services, no new compute.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `packages/agent-tracing` (NEW) | Shared tracing foundation: runtime credential resolution, Langfuse client + ADK instrumentor setup, correlation/session/user attribution, masking hook, disable switch, flush/shutdown | none — no TMF surface | `ai-agents` (delta) |
| `agents/**` (future) | Adopt the foundation at startup; no per-agent tracing code | none | `ai-agents` |
| `.opencode/plugins/galaxy-factory-tracing/` (NEW) | Trace factory runs: one tagged trace per run, per-subagent `agent` observations, run correlation, placeholder-only secrets, fail-open, disableable | none | `factory-observability` (new) |
| Secrets Manager (existing) | Holds `galaxy/langfuse` (publicKey, secretKey, baseUrl); rotation = update only | none | — |
| Langfuse Cloud US (external) | Ingests and renders traces; one project, tag-distinguished sources | none | — |
| CloudWatch / X-Ray (existing) | Unchanged observability for all non-agent components | none | — |

No TMF OpenAPI/AsyncAPI contract changes, no new events on the EventBridge
bus, no data tables, no UIs, no simulators (proposal Impact).

### Key flows

**Sync path — product agent request (traced):**

```mermaid
sequenceDiagram
  participant U as User via API
  participant A as Agent runtime (ADK, AgentCore)
  participant F as agent-tracing foundation
  participant S as Secrets Manager
  participant L as Langfuse Cloud

  Note over F,S: runtime startup (once)
  F->>S: GetSecretValue galaxy/langfuse (bounded timeout)
  S-->>F: publicKey, secretKey, baseUrl (in memory only)
  F->>F: init Langfuse client + GoogleADKInstrumentor + masking hook
  Note over U,L: per request
  U->>A: request + X-Correlation-Id (+ order id where applicable)
  A->>F: open trace, trace id seeded from correlation id
  F->>F: propagate_attributes: trace name, user_id, session_id, tags, metadata
  A->>A: model calls and tool calls (nested spans, run_async)
  A-->>U: normal answer (unaffected by tracing)
  F-->>L: async batch export (non-blocking, best-effort)
```

**Process path — factory run (plugin):**

```mermaid
sequenceDiagram
  participant FA as factory agent (opencode)
  participant P as tracing plugin
  participant S as Secrets Manager (aws-toolkit profile)
  participant L as Langfuse Cloud

  Note over P,S: plugin start
  P->>S: resolve galaxy/langfuse
  alt resolved
    S-->>P: credentials (in memory only)
    P->>P: start NodeSDK + LangfuseSpanProcessor + masking
  else resolution fails
    P->>P: log warning, tracing disabled, factory continues
  end
  Note over FA,L: a factory run
  FA->>FA: /factory run for change X, stage Y
  FA->>FA: dispatch subagent sessions (e.g. backend-developer, test-engineer)
  P->>P: observe session/tool events; subagent = agent observation named by role
  P-->>L: export trace tagged change-id, stage, source=factory
```

**Failure path — credential failure and platform unreachable (fail-open):**

```mermaid
sequenceDiagram
  participant U as User
  participant A as Agent runtime
  participant F as foundation
  participant L as Langfuse Cloud

  U->>A: request
  alt secret unreachable at startup
    F->>F: log warning; run untraced for this runtime
  end
  A->>A: handle request normally
  F-->>L: export fails (unreachable / timeout / auth)
  Note over F: SDK catches and logs locally; no retry, no durable state
  A-->>U: normal answer, unchanged latency budget
```

### Events

No CloudEvents are produced or consumed by this change: Langfuse ingestion is
an outbound HTTPS OTLP export, not an EventBridge bus event, and no Galaxy
component state changes. The `factory-observability` capability's "events" are
trace exports; the `ai-agents` delta adds none. (If a future change wants
factory-run completion to fan out to other components, that is a new
proposal.)

### Data ownership

- **Langfuse Cloud (external)** owns the trace data it ingests. Galaxy keeps
  no copy; there is no projection or read model in Galaxy.
- **Secrets Manager** owns `galaxy/langfuse` (the only Galaxy-owned data this
  change touches).
- **No DSQL tables, no DynamoDB, no S3** changes. Idempotency/correlation
  tables are untouched.

### Integration

- **Systems touched:** Langfuse Cloud US (external) and AWS Secrets Manager
  (existing). No simulators involved.
- **Transport:** outbound HTTPS OTLP batch export from both sides —
  asynchronous, non-blocking, best-effort. No sync dependency on Langfuse in
  any request path; no callbacks, queues or polling.
- **Auth:** Langfuse key pair (public + secret key) from the secret; the
  secret key authenticates ingestion and is itself a secret (never traced,
  never logged).
- **Credential resolution:** product side — AgentCore execution role reads the
  secret at runtime startup, bounded timeout, in memory only. Factory side —
  plugin start reads it via the developer's `aws-toolkit` profile, in memory
  only. Failure on either side disables tracing with a local warning.
- **Simulator behavior needed:** none.

### Agents and MCP

- No new MCP tools and no AgentCore Gateway changes: this change adds no
  agent-visible capability. MCP tool calls the agents already make appear in
  traces as `tool` observations nested under their agent observation (via the
  ADK instrumentation).
- The foundation is consumed by every agent at startup; the contract for
  future agent changes is: adopt `galaxy_agent_tracing`, pass the request's
  correlation id / user / session, and write no tracing code of your own.
- `galaxy-copilot` routing to component agents nests automatically through ADK
  `sub_agents`/`Workflow` spans; the foundation must not add a dispatch span
  around a subagent call (duplicate-node rule).

### Security

- **Trust boundaries:** (1) agent runtime → Langfuse Cloud over HTTPS with the
  key pair; (2) developer machine → Secrets Manager → Langfuse Cloud; (3)
  opencode plugin internals (plugin code sees subagent transcripts — treat
  them as sensitive and mask before export).
- **Authn/authz:** Langfuse key pair is the only credential; read grants are
  least-privilege — AgentCore execution roles (product) and the developer
  profile (plugin) each read only `galaxy/langfuse`. No IAM users, no new
  roles beyond execution-role grants.
- **Secrets:** credentials resolve from Secrets Manager at runtime, in memory
  only, passed explicitly to SDK constructors/processors; never in code,
  committed env files, agent config, logs or trace payloads. Rotation is a
  Secrets Manager update only (go-live gate: rotate the chat-shared keys).
- **Data classification:** traces may contain customer order data and
  conversation content → external SaaS (US region) is accepted by the human's
  scope; masking hooks redact secrets and sensitive patterns at export;
  secret values appear only as `[secret:NAME]` placeholders; trace input is
  the user request content, not internal call arguments (spec requirement).
- **Base URL hygiene:** the `baseUrl` comes from the secret store (trusted);
  validate it is HTTPS at resolution time so a compromised secret cannot
  redirect trace data to an arbitrary endpoint.
- The security reviewer builds the threat model from this section; the main
  surfaces are the plugin's view of subagent transcripts and the export path
  to an external SaaS.

### NFRs

- **Latency:** tracing adds no measurable synchronous latency — export is
  async batch; the only synchronous cost is startup credential resolution,
  bounded by a short timeout and paid once per runtime/plugin start. Agent
  response latency budget is unchanged (fail-open spec).
- **Expected volumes (showcase):** tens of agent requests per day; a handful
  of factory runs per week, each with a few subagents. Far inside Langfuse
  Cloud free-tier/usage posture; no sampling needed initially (`sample_rate`
  is available if the demo ever needs it).
- **Availability:** tracing is best-effort by design; Langfuse or Secrets
  Manager outages degrade observability only. Agent and factory availability
  are unaffected.
- **Idle cost: near zero.** No new AWS resources at all — no Lambda, no
  queues, no always-on compute. The plugin runs only inside the developer's
  opencode process; the foundation runs inside the already-existing AgentCore
  Runtime. Langfuse Cloud is external and billed to the human's Langfuse
  account, not to AWS.

### AWS fit

- Services used: **Secrets Manager only** (one new secret entry, read grants
  on existing execution roles). No new AWS services, no new stacks beyond the
  secret entry, no always-on compute.
- AGENTS.md §7 confirmed: everything stays in **us-east-2** (the secret); no
  VPC, no NAT, no cross-Region features; Free-plan compatible (Secrets
  Manager read usage is negligible); no banned services. Langfuse Cloud is
  external and not an AWS resource, so §7 region rules do not apply to it.
- Tagging: the secret entry carries `project=galaxy`, `env=dev`,
  `component=ai-agents` (or the devops convention for shared secrets).

## For detailed design

Questions the technical designer must answer (none changes the specs):

1. Secret shape and name confirmation (`galaxy/langfuse`, JSON fields), and
   which CDK stack/construct creates the entry and grants (devops task).
2. Foundation API shape: `setup_tracing(config) -> context/handle`, how the
   AgentCore app wrapper calls it, and the exact attribute mapping
   (correlation id → deterministic trace id seed; user/session mapping from
   Cognito claims and ADK session; model-profile metadata injection point in
   `galaxy_agents.models.resolve`).
3. Guard against ADK sync `runner.run()` in traced agents (lint rule or test).
4. Masking pattern list: secret regexes (`pk-lf-`, `sk-lf-`, AWS keys,
   `[secret:NAME]` passthrough), PII classes to mask, and whether masking
   runs on input/output/metadata only or all attributes.
5. Plugin internals: exact opencode event types for child-session lifecycle
   and message parts (validate against the installed opencode version),
   factory-run boundary detection, and how change id + stage are extracted
   (factory log vs handoff message vs session metadata).
6. Whether to use the isolated TracerProvider option on AgentCore Runtime
   (inspect the runtime image for ADOT/X-Ray first).
7. Flush/shutdown strategy on AgentCore (atexit reliability) and in the
   plugin (opencode shutdown path).
8. `environment` attribute values per deployment and tag scheme details
   (`source=product-agent` / `source=factory`, change-id and stage tags).
9. Test strategy: how unit tests exercise credential-resolution failure and
   export failure without network (moto / local stub), and the self-audit
   procedure against the best-practices page for both halves.

## Detailed design

*(Written by technical-designer, LLD stage, 2026-12-07. Docs-first: every SDK
shape below was resolved against current Langfuse docs fetched 2026-12-07
(Python SDK v5.3.0, JS/TS SDK v6.2.0, `openinference-instrumentation-google-adk`
1.1.10, `google-adk` 2.16.0) and current opencode plugin docs
(`@opencode/plugin` 2.4.5, matching the installed opencode v2.4.5). Build-time
re-validation is mandated by the langfuse skill and recorded in Test design.
Threat-model cycle-1 fixes (TM-LF-01..05, board m-0370..m-0374) folded in
2026-12-07: the `@langfuse/otel` 6.2.0 mask error behavior was verified
against the **shipped package source** (`npm pack @langfuse/otel@6.2.0`,
`applyMask` catch → per-attribute sentinel replacement) and the masking docs
(`mask_otel_spans` raise → batch drop), not from memory.)*

### Contracts

**This change has no OpenAPI or AsyncAPI contracts.** It adds no TMF surface,
no REST operations, no events on the EventBridge bus, no data tables and no UI
(proposal Impact: "TMF APIs: none. No OpenAPI/AsyncAPI contract changes, no
new events, no data tables, no UIs, no simulators"). `contracts/openapi/**`
and `contracts/asyncapi/**` are untouched; Redocly lint is not applicable. The
only "contract" artifacts are the shared tracing contract (§ Shared contract
below), the `galaxy/langfuse` secret shape (§ Secrets Manager secret), and the
two implementations that must conform to it.

### Shared contract (both halves)

One contract, two implementations (ADR-0017). Everything below is identical on
the Python and TypeScript sides; the pattern list in masking is the single
shared artifact both READMEs cite.

| Element | Value |
|---|---|
| Secret | Secrets Manager `galaxy/langfuse`, JSON `{publicKey, secretKey, baseUrl}` (§ Secrets Manager secret) |
| Project | one Langfuse Cloud US project, tag-distinguished sources |
| Tags | `source=product-agent` \| `source=factory`; product side adds `agent=<agent-name>`; factory side adds `change=<change-id>` and `stage=<stage>`; both add `environment=<dev\|demo>` |
| Trace naming | product: `<agent-name>:<operation>` (e.g. `order-intake:chat`); factory: `factory-stage:<change-id>:<stage>` |
| Observation naming | product: ADK instrumentation names agent/generation/tool observations (no foundation code); factory: subagent role names (`backend-developer`, distinct per dispatch), `<tool>` for tool calls, `<role>:model-call` for generations |
| Secret placeholder | `[secret:NAME]` only; secret values never enter payloads |
| Masking | pattern set in § Masking (Python `mask_otel_spans`, TS `mask` on `LangfuseSpanProcessor`); **fail-closed on both sides** — mask error never exports unmasked data (§ Secrets › Mask error behavior) |
| Fail-open | export is async batch; every failure path degrades to "untraced" + local log; nothing blocks or fails the agent/factory — **sole exception: masking errors are fail-closed** (drop/mask the data, never leak it) |
| Disable | product: `GALAXY_TRACING_ENABLED=false` / `TracingConfig(enabled=False)`; factory: `GALAXY_FACTORY_TRACING_DISABLED=1`, plugin option `enabled: false`, or opencode plugin control `-galaxy-factory-tracing` |
| Environment attribute | `langfuse.environment` span attribute = `GALAXY_TRACING_ENV` (product) / `GALAXY_FACTORY_TRACING_ENV` (factory), default `dev`, `demo` for demo deployments |
| Correlation | product: trace id = `create_trace_id(seed=X-Correlation-Id)` + `correlation_id`/`order_id` metadata; factory: trace id = `createTraceId("galaxy-factory:<change>:<stage>")` + `change`/`stage` metadata — both deterministic and recomputable from Galaxy-side ids |

### packages/agent-tracing (Python foundation)

**Package.** New uv workspace member `packages/agent-tracing`, distribution
name `galaxy-agent-tracing`, import name `galaxy_agent_tracing` (ADR-0017).
Add `"packages/agent-tracing"` to the root `pyproject.toml`
`[tool.uv.workspace] members`. Dependencies (versions resolved from PyPI
2026-12-07): `langfuse>=5.3,<6`,
`openinference-instrumentation-google-adk>=1.1,<2`, `boto3` (Secrets Manager
read only), `pydantic>=2` (config models). No dependency on `py-common` —
agent images must not pull Lambda-service deps (ADR-0017). Dev group: `pytest`,
`moto`, `ruff`, `mypy`.

```text
packages/agent-tracing/
  pyproject.toml
  README.md                  # adoption contract + masking pattern list (shared artifact)
  src/galaxy_agent_tracing/
    __init__.py              # public API re-exports
    config.py                # TracingConfig, from_env
    credentials.py           # LangfuseCredentials, resolve_credentials
    setup.py                 # setup_tracing, TracingHandle
    adk.py                   # AgentRequestContext, agent_trace_scope, run_agent
    masking.py               # galaxy_mask_otel_spans + MASK_PATTERNS
    testing.py               # find_sync_runner_calls (guard helper)
  tests/
    test_config.py test_credentials.py test_setup.py
    test_masking.py test_adk_scope.py test_guards.py
```

**Public API** (`galaxy_agent_tracing/__init__.py`):

```python
__all__ = [
    "AgentRequestContext", "AgentTraceScope", "LangfuseCredentials",
    "TracingConfig", "TracingHandle",
    "agent_trace_scope", "resolve_credentials", "run_agent", "setup_tracing",
]
```

**Config** (`config.py`) — non-secret env config only; no credential ever
appears in config:

```python
@dataclass(frozen=True, slots=True)
class TracingConfig:
    enabled: bool = True                    # GALAXY_TRACING_ENABLED in {"false","0"} → False
    secret_id: str = "galaxy/langfuse"      # GALAXY_TRACING_SECRET_ID
    region: str = "us-east-2"
    credential_timeout_seconds: float = 5.0
    environment: str = "dev"                # GALAXY_TRACING_ENV → "dev" | "demo"
    sample_rate: float = 1.0                # GALAXY_TRACING_SAMPLE_RATE
    mask_pii: bool = True                   # mask emails/phones (masking.py)
    flush_on_request: bool = False          # see Flush/shutdown
    service_name: str = "galaxy-agent"
    allowed_hosts: tuple[str, ...] = ("us.cloud.langfuse.com",)  # TM-LF-03:
    # host pinning at resolution; tests override via the constructor seam,
    # never via env (an env knob would re-open the redirect hole)

    @classmethod
    def from_env(cls, **overrides: object) -> TracingConfig: ...
```

**Credential resolution** (`credentials.py`) — bounded, fail-open, in memory
only:

```python
@dataclass(frozen=True, slots=True)
class LangfuseCredentials:
    public_key: str      # must start with "pk-lf-"
    secret_key: str      # must start with "sk-lf-"
    base_url: str        # must be https:// AND its hostname must be in
                         # config.allowed_hosts (TM-LF-03, board m-0372:
                         # host pinning — a compromised secret cannot
                         # redirect trace data to a plain-HTTP URL or to an
                         # arbitrary HTTPS endpoint)

def resolve_credentials(
    config: TracingConfig,
    *,
    client: Any | None = None,   # test seam: boto3 SecretsManager client
) -> LangfuseCredentials | None:
    """GetSecretValue(config.secret_id) with botocore Config(
    connect_timeout=2, read_timeout=3, retries={"max_attempts": 1},
    region_name=config.region) — total bound ≤ config.credential_timeout_seconds.
    Parse JSON {publicKey, secretKey, baseUrl}; validate the three fields, the
    https scheme, and the hostname pin: urlsplit(baseUrl).hostname (lowercased)
    must be in config.allowed_hosts — default ("us.cloud.langfuse.com",), the
    US cloud endpoint the human provisioned (proposal Assumptions). ANY failure
    (missing secret, access denied, timeout, malformed JSON, non-HTTPS URL,
    disallowed host) → log one WARNING (no values) and return
    None. Never raises."""
```

**Setup** (`setup.py`) — one call at agent startup, never raises:

```python
class TracingHandle:
    enabled: bool                 # False → agent runs untraced
    client: Langfuse | None       # None when disabled
    def flush(self) -> None: ...      # best-effort, catches everything
    def shutdown(self) -> None: ...   # flush + SDK shutdown, idempotent

def setup_tracing(config: TracingConfig | None = None) -> TracingHandle:
    """1. TracingConfig.from_env() merged with overrides.
    2. enabled=False → disabled handle (no client, no OTel setup).
    3. resolve_credentials(config); None → WARNING + disabled handle.
    4. Langfuse(public_key=..., secret_key=..., base_url=...,
       mask_otel_spans=galaxy_mask_otel_spans, sample_rate=...,
       service_name=...) — credentials passed explicitly to the constructor,
       never via LANGFUSE_* env vars (SDK docs: constructor args win; env
       fallback exists but we never set it).
    5. GoogleADKInstrumentor().instrument() from
       openinference.instrumentation.google_adk, guarded by a module-level
       once-flag and a try/except (failure → WARNING + disabled handle).
    6. Register atexit(handle.shutdown) (idempotent).
    7. Return the handle. The whole body is wrapped so no exception escapes."""
```

The Python SDK v5 sets up OpenTelemetry itself when the client is initialized
(docs: "The Python SDK automatically sets up OpenTelemetry when initializing
the client"), so the foundation adds no TracerProvider code. **Isolated
TracerProvider (HLD Q6):** default is the standard setup above. The build task
inspects the AgentCore Runtime image for a preinstalled ADOT/X-Ray provider
before the first real agent lands; if one exists, the Langfuse SDK's
`should_export_span`/processor registration is the documented integration
point (Langfuse advanced-features doc, "existing OpenTelemetry setup") and the
change is confined to `setup.py` behind the same handle API. Decision recorded
here; no API change either way.

**Per-request wiring** (`adk.py`) — the only code agents call per request:

```python
@dataclass(frozen=True, slots=True)
class AgentRequestContext:
    agent_name: str            # "order-intake", "galaxy-copilot", ...
    operation: str             # "chat", "status-report", ...
    correlation_id: str        # the request's X-Correlation-Id
    user_id: str               # Cognito sub claim of the acting user
    session_id: str            # ADK session id (conversation grouping)
    order_id: str | None = None
    model_profile: str | None = None   # resolved profile NAME (never a model id)
    user_input: str = ""       # the user's request text → trace input

@dataclass(frozen=True, slots=True)
class AgentTraceScope:
    trace_id: str | None       # deterministic; None when disabled
    enabled: bool

@contextmanager
def agent_trace_scope(
    handle: TracingHandle, request: AgentRequestContext
) -> Iterator[AgentTraceScope]:
    """When handle.enabled:
      trace_id = handle.client.create_trace_id(seed=request.correlation_id)
      with handle.client.start_as_current_observation(
          as_type="span",
          name=f"{request.agent_name}:{request.operation}",
          trace_context={"trace_id": trace_id},
          input={"user_message": request.user_input},
      ) as root:
          root.set_attribute("langfuse.environment", config.environment)
          with propagate_attributes(
              trace_name=f"{request.agent_name}:{request.operation}",
              user_id=request.user_id,
              session_id=request.session_id,
              tags=["source=product-agent",
                    f"agent={request.agent_name}",
                    f"environment={config.environment}"],
              metadata={"correlation_id": request.correlation_id,
                        **({"order_id": request.order_id} if request.order_id else {}),
                        **({"model_profile": request.model_profile}
                           if request.model_profile else {})},
          ):
              yield AgentTraceScope(trace_id, True)
    When disabled: yield AgentTraceScope(None, False) (no-op, no spans)."""

async def run_agent(
    handle: TracingHandle,
    request: AgentRequestContext,
    runner: Runner,
    new_message: types.Content,
) -> AsyncIterator[Event]:
    """The mandated ADK entry point. Wraps
    `async for event in runner.run_async(user_id=request.user_id,
    session_id=request.session_id, new_message=new_message)` inside
    agent_trace_scope(handle, request); records the final response text as
    the root observation's output; when config.flush_on_request, calls
    handle.client.flush() in a finally (caught, bounded). Never calls the
    sync runner.run() — see the guard below."""
```

Verified against the current Langfuse Google ADK integration docs:
`runner.run_async(user_id=..., session_id=...)` maps automatically to the
trace's user and session; `propagate_attributes(trace_name=, tags=,
metadata=, user_id=, session_id=)` sets trace-level attributes on every
observation in scope; the sync `runner.run()` executes on a background worker
thread and loses OTel context, which is why `run_agent` is the only sanctioned
entry point.

**Supervisor nesting / no duplicate nodes.** `galaxy-copilot` routes via ADK
`sub_agents` (or ADK 2.x `Workflow`); the OpenInference instrumentation emits
one span per agent/Workflow node and nests them automatically (docs Example 3:
"the trace shows every node as its own span, with its own model calls, token
usage, and cost"; "For dynamic delegation, LLM agents can alternatively
coordinate `sub_agents` themselves — the spans nest the same way"). The
foundation adds **no dispatch span**: `agent_trace_scope` is the request root
that carries the deterministic trace id, and the ADK agent spans nest under
it — a parent/child relationship, not the forbidden sibling
dispatch+execution duplication (langfuse skill, "Don't emit duplicate dispatch
+ execution nodes").

**Model-profile metadata.** The agents do not exist yet, so the injection
point is a contract: each agent's app wrapper resolves its model profile name
through the future `galaxy_agents` model-resolution helper (model-registry
profile name — never a provider/model id, AGENTS.md §2.5) and passes it as
`AgentRequestContext.model_profile`. The foundation rides it as trace metadata
and, via `propagate_attributes`, as metadata on every observation in scope —
including the ADK generations — satisfying "records the model-profile name
used" per model call.

**Token usage and latency.** Captured per generation by
`GoogleADKInstrumentor` (OpenInference spans carry `gen_ai.usage.*`, which
Langfuse maps to `usage_details`; latency comes from span timings). The
foundation adds no token/latency code; the self-audit (Test design) verifies
the mapping on real traces. BYO model ids may not auto-price (HLD risk) —
accepted; the profile name makes generations filterable regardless.

**Sync-runner guard (HLD Q3).** `testing.py` ships an AST helper:

```python
def find_sync_runner_calls(source: str) -> list[int]:
    """Line numbers of `X.run(...)` calls where X matches /runner/i —
    i.e. the sync ADK Runner.run() that loses OTel context. run_async(
    is not flagged."""
```

Adoption contract: every agent change adds a one-line test
`assert find_sync_runner_calls((src / "app.py").read_text()) == []` (or scans
the agent package). Because `run_agent` is the only sanctioned entry point and
it only iterates `run_async`, an agent that adopts the foundation correctly is
structurally safe; the guard catches hand-rolled sync runners.

**Masking** (`masking.py`) — Python `mask_otel_spans` hook (the recommended
hook: it runs at export stage on raw OTel span attributes, so it also covers
spans from the third-party ADK instrumentation — the legacy `mask` hook does
not, per Langfuse issue #11222 and the masking docs):

```python
def galaxy_mask_otel_spans(
    *, params: MaskOtelSpansParams
) -> MaskOtelSpansResult | None:
    """For every span in params.spans, for every string attribute value:
    apply MASK_PATTERNS in order. For `langfuse.*.metadata.*` keys (JSON-
    encoded in SDK v5): json.loads → mask recursively → json.dumps.
    Values already in `[secret:NAME]` placeholder form pass through — the
    placeholder form survives ANYWHERE in the value (see "Placeholder handling"
    below), not only when the whole value is a placeholder.
    Return MaskOtelSpansResult(span_patches=...) with sparse patches, or
    None when nothing matched. Synchronous, deterministic, no I/O.
    On internal error: RAISE (fail-closed) — the SDK then drops the batch,
    which loses observability but never leaks; the agent is unaffected."""
```

Pattern list (shared contract; mirrored verbatim in the plugin's
`masking.ts`; deliberately self-contained — no py-common import, per ADR-0017;
the same shapes py-common's `SECRET_VALUE_PATTERNS` rejects, plus Langfuse and
PII classes). **Extended 2026-12-07 per threat model TM-LF-02** (board
m-0371): pattern 5 now matches keyword-embedded JSON keys (`"SecretString":
"…"`, `"aws_secret_access_key": …`), and new patterns 6–7 close the two known
gaps in the factory tool-observation path — connection-string credentials and
PEM private-key blocks:

| # | Pattern | Replacement |
|---|---|---|
| 1 | `pk-lf-[A-Za-z0-9-]{8,}` | `[REDACTED LANGFUSE PUBLIC KEY]` |
| 2 | `sk-lf-[A-Za-z0-9-]{8,}` | `[REDACTED LANGFUSE SECRET KEY]` |
| 3 | `(AKIA\|ASIA)[0-9A-Z]{16}` | `[REDACTED AWS ACCESS KEY ID]` |
| 4 | `Bearer\s+[A-Za-z0-9\-._~+/]{16,}={0,2}` | `Bearer [REDACTED]` |
| 5 | `(?i)[\w.-]*(?:password\|passwd\|pwd\|secret\|token\|api[_-]?key\|client[_-]?secret\|access[_-]?key\|credential\|private[_-]?key)[\w.-]*["']?\s*[:=]\s*["']?[^\s"',}]{6,}` — the keyword may carry word characters before and after it, so `"SecretString": "…"`, `AWS_SECRET_ACCESS_KEY=…` and `client_secret: …` all match | key kept, value `[REDACTED]` |
| 6 | connection-string credentials: `(?i)([a-z][a-z0-9+.-]*:\/\/[^\/\s:@]+:)[^@\s\/]+(@)` — redacts the password in `scheme://user:pass@host` (postgres, mysql, amqp, https, …) | `\1[REDACTED]\2` |
| 7 | PEM private-key block: `-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----` | `[REDACTED PRIVATE KEY]` |
| 8 | bare 40-char base64-alphabet token, skipped for strings containing `://` (same narrowing as py-common TM-03; connection strings are handled by pattern 6) | `[REDACTED]` |
| 9 | email (`mask_pii` only) | `[REDACTED EMAIL]` |
| 10 | phone (`mask_pii` only) | `[REDACTED PHONE]` |

Scope: **all string attributes** (input, output, metadata and everything
else) — `mask_otel_spans` sees raw attributes, so there is no need to
distinguish input/output from metadata; masking everything is both simpler and
safer. Order ids, correlation ids and user ids are NOT masked (they are the
correlation contract and are not secret).

**Placeholder handling — the contract is "the `[secret:NAME]` form survives
ANYWHERE in the value" (board m-0396, decision 2026-12-11).** The two halves
must agree on this, or they drift (the § Risks "two implementations of one
contract" risk). The plugin's `mask` wrapper protects placeholders anywhere in
a value (protect/restore via inert tokens), so a placeholder embedded in raw
tool input/output JSON — e.g. `{"output":"… [secret:LANGFUSE_SECRET_KEY] …"}` —
survives intact. The Python `mask_text` currently passes a placeholder through
only when it is the WHOLE value (anchored `_PLACEHOLDER_RE.match`), so an
embedded placeholder is mangled by pattern 5 into `[secret:[REDACTED]` — the
reference NAME is lost. This is **cosmetic and leak-free** (opencode's secret
mechanism already substituted the real value before it reached the trace, so no
secret value appears either way; the factory-observability placeholder-form
scenario is about FACTORY traces, which come from the plugin and are correct),
but it diverges from the contract and from the ai-agents intent "only the
secret reference name (placeholder form) is visible". **Decision:** pin the
contract to the plugin's "anywhere" behaviour (it matches the scenario intent
and eliminates the drift) and align Python `mask_text` to protect embedded
placeholders (protect/restore, or a non-anchored placeholder guard). This is a
**non-blocking backend-developer follow-up** in `packages/agent-tracing`
(production tracing code, outside technical-designer's edit scope); the factory
may instead record the whole-value-only reading as an accepted cosmetic
divergence, but the contract above is the target. No security downside:
protecting the placeholder STRING does not expose any value.

**Fail-open and disable switch.** `setup_tracing` never raises; every failure
path returns a disabled handle with one WARNING (no values, no stack traces
beyond the local log). Export failures are handled inside the SDK ("Cannot
break your application: SDK errors are caught and logged" — SDK overview
docs); the foundation adds no retry, no durable state, no event-hub
involvement. `GALAXY_TRACING_ENABLED=false` (or `TracingConfig(enabled=False)`)
skips credential resolution and OTel setup entirely: agents run normally and
emit no traces (spec scenario).

**Flush/shutdown (HLD Q7).** `atexit(handle.shutdown)` covers graceful exits.
AgentCore Runtime instances can be recycled abruptly, so per-request flushing
is available but **off by default** (`flush_on_request=False`): a blocking
flush in the request path would violate the non-blocking-export NFR, and the
showcase volume (tens of requests/day) tolerates losing a batch on abrupt
recycle (fail-open). When an agent runtime exposes a lifecycle/shutdown hook,
its wrapper calls `handle.shutdown()`. The plugin side flushes via
`sdk.shutdown()` in the opencode plugin cleanup (reliable — plugins unload
before the server exits).

### Factory plugin (.opencode/plugins/galaxy-factory-tracing/)

**Layout and dependencies.** Local, auto-discovered plugin directory (opencode
docs "Discover": immediate plugin package directories under `.opencode/plugins/`
load automatically; `opencode.jsonc` untouched). Self-contained npm package —
its own `package.json`, lockfile and test setup, outside the repo's npm
workspaces:

```text
.opencode/plugins/galaxy-factory-tracing/
  package.json        # type: module; deps pinned below; "test": "vitest run"
  index.ts            # Plugin.define entry + setup/cleanup
  credentials.ts      # Secrets Manager resolution (aws-toolkit profile)
  masking.ts          # mask function — same pattern list as Python
  handoff.ts          # FACTORY HANDOFF block parser
  runs.ts             # run/stage state machine + observation handles
  log.ts              # local plugin log (console.error → opencode server log)
  README.md           # install (npm install in this dir), disable, verify
  tests/              # vitest: handoff fixtures, masking, state machine
```

Dependencies (versions resolved 2026-12-07): `@opencode/plugin@2.4.5` (exact
pin — matches the installed opencode; ADR-0017 risk mitigation),
`@langfuse/tracing@^6.2.0`, `@langfuse/otel@^6.2.0`,
`@opentelemetry/sdk-node@>=0.202.0 <0.300.0` (the range the Langfuse SDK
docs mandate), `@aws-sdk/client-secrets-manager@^3`; dev: `vitest`,
`typescript`. All Langfuse/OTel imports are **dynamic inside `setup` under
try/catch**: if dependencies are missing or the SDK fails to initialize, the
plugin logs a warning and disables itself — a broken plugin directory can
never break opencode startup (fail-open).

**Strip-only TypeScript constraints (m-0983, live-run findings).** opencode
loads this plugin through Node's strip-only TypeScript loader (the
background-service plugin loader), which strips types without transforming.
Two consequences, both pinned in the shipped code:

- **Explicit `.ts` import extensions (strip-only ESM):** every relative ESM
  import carries its file extension (`import { … } from "./runs.ts"`);
  extensionless specifiers fail with `ERR_MODULE_NOT_FOUND` under strip-only
  loading. `tsconfig.json` sets `allowImportingTsExtensions` (with `noEmit`).
  Transformer-based loaders (opencode standalone, vitest) accept explicit
  extensions too, so this is compatible with every loader.
- **Explicit field declarations, no parameter properties:** the strip-only
  loader rejects TS parameter properties with
  `ERR_UNSUPPORTED_TYPESCRIPT_SYNTAX` — every class uses explicit field
  declarations + constructor assignment, and no enums, namespaces or
  decorators. A load smoke test with a canary leg proves the loader path
  genuinely rejects parameter properties, so the smoke tests cannot pass
  vacuously.

**Hook surface (validated against opencode 2.4.5 docs + the installed
binary).** The plugin uses:

| Surface | Use |
|---|---|
| `Plugin.define({ id, setup(ctx) })` returning a cleanup fn | lifecycle; cleanup calls `sdk.shutdown()` |
| `ctx.options` | plugin option `enabled: false` (object form in `opencode.jsonc` when configured) |
| `ctx.event.subscribe({ types, signal })` | lifecycle events (below) |
| `ctx.session.hook("context", cb)` | every agent-loop model request: `sessionID`, `agent`, `model` → generation observations |
| `ctx.session.hook("http.response", cb)` | pairs model-request completions (`sessionID`, `kind`) → end generations |
| `ctx.tool.hook("execute.before"/"execute.after")` | tool calls (`tool`, `input`, `sessionID`; after: `status`, `result`/`error`) → tool observations |
| `ctx.session.get/list/context` | session introspection: parentage, agent id, first message (handoff parse) |
| `ctx.storage` | not needed (state is in-memory per process; fail-open) |

Event types: the docs' `V2EventEncoded` schema is the build-time authority.
**Build-time verification (done — the pinned subset, m-0983/m-0985 fix
cycle):** against the installed opencode v2.4.5 / `@opencode/client` 2.4.5
types, the V2 event union has **no `session.error` and no
`message.part.updated`** (both are V1-schema names), and
`session.usage.recorded` is a durable event **not** in the subscribable
V2Event union. The working subset pinned in `index.ts` is therefore:
`session.created` (child-session detection via `parentID`), `session.idle`,
`session.execution.failed` and `session.deleted` (end the subagent's agent
observation) and `session.usage.updated` (best-effort token metadata).
Over-subscribing is safe (unknown type names are ignored with a server-log
warning), but the subscription is pinned to what actually fires in V2.

**Run and stage detection (`handoff.ts`, `runs.ts`).** The authoritative
change-id/stage source is the **FACTORY HANDOFF block** (AGENTS.md §4.3), not
the factory log: every subagent prompt begins with it and carries `change:`,
`stage:` and `role:` lines.

1. `session.created` with a `parentID` (child session = dispatched subagent)
   → `ctx.session.context({ sessionID })` → parse the first user message with
   the handoff parser (`handoff.ts`) → `(change, stage, role)`. The parser is
   a line-based generalisation of the design regex
   (`^FACTORY HANDOFF\nchange: (.+)\nstage: (.+)\n...`), built for what
   opencode 2.4.5 actually puts in a child session's first message (m-0985):
   the block must start the message, but the known subagent preamble
   `You are a subagent spawned by another session.` is tolerated as exactly
   one bounded leading line (anything else before the header rejects); the
   header is the contiguous run of `key: value` lines after it — parsing
   stops at the first blank or non-key line, so prose later in the prompt can
   never contribute a field; `change`, `stage` and `role` are all required
   (`role` from `role:` or the §4.3 return block's `agent:`); and all three
   are validated against an identifier shape (`^[A-Za-z0-9._-]{1,64}$`,
   SEC-LF-01) because they flow into span names and trace tags the SDK mask
   does not cover — a mismatch rejects the whole block (that dispatch is
   untraced, fail-safe, rather than a spec-violating generic name). Fallback
   when the context read fails: the subagent-dispatch tool's
   `execute.before` input (the handoff text is the task prompt) recorded per
   dispatch — opencode 2.4.5 names the dispatch tool **`subagent`** (not
   `task`; m-0985), and the plugin matches both `subagent` and `task` for
   forward/backward compatibility.
2. **Stage-segment trace:** key `(change, stage)`. On first sight, open the
   root span `factory-stage:<change>:<stage>` with
   `traceId = await createTraceId("galaxy-factory:<change>:<stage>")` (deterministic
   — recomputable from a factory-log entry, satisfying "a trace can be found
   from a factory log entry for that stage"), passed as `parentSpanContext`
   (`spanId: "0123456789abcdef"`, `traceFlags: 1` — the documented pattern for
   a predetermined trace id). Trace attributes: tags
   `["source=factory", "change=<id>", "stage=<stage>", "environment=<env>"]`,
   metadata `{change, stage, startedAt}`. A run spanning several
   stages produces one trace per stage segment; filtering by the `change` tag
   shows them together (spec scenarios 1 and 2 of factory-observability).
3. **Subagent agent observations:** `asType: "agent"`, name = the handoff
   `role:` (e.g. `backend-developer`) — never a generic shared name. A second
   dispatch of the same role within one segment gets `#2`, `#3`… (spec:
   "distinguishable … not two identically named siblings"). Nested under the
   stage-segment root. Held in a `Map<sessionID, observation>` behind the
   `runs.ts` `Observation` seam — Langfuse is never imported in `runs.ts`
   (the observation factory and `createTraceId` are injected by `index.ts`,
   so the state machine is pure and vitest-testable with fakes); ended (with
   the subagent's final handoff summary as output, when parseable) on
   `session.idle` / `session.execution.failed` / `session.deleted`.
4. **Tool calls:** `execute.before`/`execute.after` with a `sessionID` map to
   that session's agent observation → `asType: "tool"` observations named by
   the tool and paired by tool call id, input/output masked. Tool calls in the
   factory root session nest under a `factory` agent observation in the current segment.
   **Size cap (TM-LF-02 fix, board m-0371):** every observation input/output
   the plugin records (tool input/output, subagent handoff-summary output)
   passes through `truncateForObservation(value, MAX_TOOL_OBSERVATION_CHARS)`
   in `runs.ts` **before** it is set on the span — default **8000 chars**,
   head kept + `…[truncated N chars]…` marker, env-overridable
   (`GALAXY_FACTORY_TRACING_MAX_OBSERVATION_CHARS`). The cap bounds export
   cost and, more importantly, bounds the secret-exposure surface of raw tool
   observations: masking (the pattern list) then runs on the truncated value.
5. **Model calls:** `session.hook("context")` starts a generation observation
   (`asType: "generation"`, name `<role>:model-call`, `model` from the event)
   under the session's agent observation; `http.response` (same `sessionID`;
   only `kind: "primary"` pairs — the agent loop is sequential, FIFO per
   session) ends it; dangling generations end on `session.idle`/`error`.
   Token usage from `session.usage.updated` events is attached as generation
   metadata (best-effort; if the event shape drifts, tracing degrades, never
   breaks — fail-open). (`session.usage.recorded` is not in the subscribable
   V2 event union — § Hook surface.)

**Explicit observation parenting (`spanContext()`, m-0983 live-run finding).**
Child observations (agent, tool, generation) are parented explicitly via
`parentSpanContext: parent.spanContext()` rather than OTel context
propagation — this works for every observation type (the Langfuse
Agent/Tool/Generation observation classes lack `.startObservation`). The
accessor is the OTel `Span.spanContext()` method (`@opentelemetry/api`
1.9.1, `build/src/trace/span.d.ts`): there is **no `context()` method** — an
early build called `otelSpan.context()` and threw `is not a function` on
every child observation (the test fakes mirrored the wrong assumption; they
are now pinned to the real shape).

**Secrets.** opencode's secret mechanism already substitutes values in tool
output as `[secret:NAME]` (the placeholder the spec requires); the plugin's
`mask` function (same pattern list as Python, applied to every observation's
input/output/metadata by `LangfuseSpanProcessor`) is defense in depth. The
plugin never logs credential values and never writes them to disk.

**Mask error behavior — fail-closed on both sides (TM-LF-01 fix, board
m-0370).** The plugin's `mask` callback is **not** a hook or event handler and
is therefore **excluded from the blanket try/catch fail-open rule** below; it
is the one path where swallowing an error could export unmasked data. Its
contract:

1. **Verified SDK behavior (docs-first, 2026-12-07, `@langfuse/otel` 6.2.0
   shipped source — re-verify at build time against the pinned version):**
   `LangfuseSpanProcessor.onEnd` → `applyMaskInPlace` runs the `mask` callback
   per covered attribute inside `applyMask`, which **catches a throwing mask
   and replaces that attribute with the literal sentinel
   `<fully masked due to failed mask function>`** — the original value is
   never exported. The span itself still exports (with sentinel values), so
   this is per-attribute fail-closed, not batch-drop. The covered attributes
   are exactly `langfuse.observation.input`, `langfuse.trace.input`,
   `langfuse.observation.output`, `langfuse.trace.output`,
   `langfuse.trace.metadata` and `langfuse.observation.metadata.*`.
2. **Plugin mask wrapper:** applies `MASK_PATTERNS` to the `data` string; on
   any internal error it catches and returns the same sentinel string (belt) —
   it never returns the input unmasked and never re-raises into the SDK's
   catch (suspenders), so the behavior is deterministic and does not depend
   on SDK catch semantics alone.
3. **Attribute-coverage constraint:** because the SDK mask only covers the
   attributes listed in (1), the plugin **must not write secret-derived
   content into any other attribute** (span names, custom attributes such as
   `change`/`stage`/`worktree`). Custom attributes are non-secret identifiers
   by design; tool inputs/outputs and handoff summaries go only into
   observation input/output/metadata.
4. The Python side is unchanged and independently fail-closed:
   `galaxy_mask_otel_spans` raises → the SDK drops the whole export batch
   (masking docs: "If `mask_otel_spans` raises an exception … Langfuse drops
   the whole export batch").

**Credential resolution** (`credentials.ts`): `SecretsManagerClient`
(region `us-east-2`, `requestHandler: { requestTimeout: 5000 }`,
`maxAttempts: 1`) using the default credential chain — the developer's
`aws-toolkit` profile per the machine convention (`AWS_PROFILE` or
`~/.aws/config`). Same JSON shape, https validation and **host pinning** as
the Python side (TM-LF-03, board m-0372): `ALLOWED_HOSTS =
["us.cloud.langfuse.com"]` is a module constant (test seam: an optional
parameter, never an env var); the parsed URL's hostname must match, or
resolution fails. Resolution failure → WARNING + tracing disabled for the
session; the factory starts and runs normally (spec scenario).

**Fail-open.** Every hook body and event handler is wrapped in try/catch —
a plugin error can never surface as a factory failure (spec: "no trace export
error surfaces as a stage failure"). **The `mask` callback is the sole
exception** (see § Secrets › Mask error behavior): it is fail-closed, never
swallowed fail-open. Export runs through the OTel batch
processor (async, non-blocking). Local log: `console.error` with a
`[galaxy-factory-tracing]` prefix → opencode server log.

**Disable.** `GALAXY_FACTORY_TRACING_DISABLED=1` (checked first, before any
credential work), `ctx.options.enabled === false`, or opencode's own plugin
control (`-galaxy-factory-tracing` in a configured `plugins` array). When
disabled the plugin loads, logs nothing, and emits nothing.

### Secrets Manager secret

- **Name:** `galaxy/langfuse` (ADR-0016 decision, board m-0367). Note: this
  departs from the per-component `galaxy/dev/<component>/…` convention used by
  the M2M client secrets — deliberate: it is a shared, human-managed
  credential, not a component-owned one. If devops prefers the convention,
  `galaxy/dev/langfuse` is a one-line change in `config.py`/`credentials.ts`
  defaults; the design does not depend on it.
- **Shape:** JSON `{"publicKey": "pk-lf-…", "secretKey": "sk-lf-…",
  "baseUrl": "https://us.cloud.langfuse.com"}`. All three fields required;
  `baseUrl` must be HTTPS (validated at resolution).
- **Creation:** out-of-band by devops (runbook step:
  `aws secretsmanager create-secret --name galaxy/langfuse --profile aws-toolkit …`
  with the current key pair). The values never enter the repo, CDK code or
  committed env files (§8.5) — CDK must not own the secret string, because
  rotation is a `put-secret-value` ops action that CDK would fight.
- **Grants (TM-LF-05 fix, board m-0374):** when the first agent stack exists,
  devops imports the secret by name (`Secret.fromSecretNameV2`) in the
  agent/foundation stack and grants `secretsmanager:GetSecretValue` to the
  AgentCore execution role(s) only — **on the exact resolved secret ARN that
  the CDK lookup returns, never on a hand-written wildcard**. Note: a bare
  `arn:…:secret:galaxy/langfuse` would NOT match either — Secrets Manager
  appends a random 6-character suffix to every secret's ARN at creation
  (AWS docs: identity-based policies), so the earlier
  `galaxy/langfuse-*` wildcard was broader than needed (it would also match
  any future `galaxy/langfuse-…` secret). `Secret.fromSecretNameV2` resolves
  the actual secret and `grantRead` emits a policy on its fully resolved ARN
  (suffix included) — exact, least privilege, and stable across deploys. If
  the secret is ever deleted and recreated, the grant must be refreshed (new
  suffix) — a deploy-time lookup failure, loud rather than silent. The
  developer profile read for the plugin is documented in the plugin README
  (no IAM change — the human already has `aws-toolkit` access). Tags:
  `project=galaxy`, `env=dev`, `component=ai-agents`.
- **Rotation (TM-LF-04 fix, board m-0373):** `aws secretsmanager
  put-secret-value` only; both sides pick up the new keys at next
  runtime/plugin start (no cache, no deploy). **Go-live gate — the full
  procedure, in order:** (1) the human creates a **new key pair** in the
  Langfuse project; (2) update the secret (`put-secret-value`); (3)
  **delete the old (chat-shared) key pair in the Langfuse project** —
  creating a new pair without deleting the old one leaves the chat-exposed
  keys valid and the exposure persists silently; (4) **verify the old keys
  are rejected** (an authenticated API call with the old key pair returns
  401); (5) record completion in the factory log. The devops runbook step
  for the secret carries the same five steps as an obligation (devops owns
  the runbook at build/deploy time).

### Error model

No new HTTP error codes or TMF errors — this change adds no API surface.
Tracing failures are local-log-only and never reach API consumers, stage
verdicts or committed artifacts:

| Failure | Detected by | Behavior | Log |
|---|---|---|---|
| Credential resolution failure (missing secret, denied, timeout, malformed JSON, non-HTTPS URL, **host not in `allowed_hosts`** — TM-LF-03) | `resolve_credentials` / `credentials.ts` | tracing disabled for the runtime/session; agent/factory run normally | one WARNING, no values |
| Instrumentation failure (`GoogleADKInstrumentor().instrument()` raises) | `setup_tracing` | disabled handle; agent runs untraced | WARNING |
| Export failure (Langfuse unreachable, auth rejected, timeout) | SDK internals (batch processor) | batch dropped; no retry, no durable state | SDK logger (`langfuse`), local only |
| Masking hook error — **Python** (TM-LF-01) | `galaxy_mask_otel_spans` raises | SDK drops the whole export batch (fail-closed: lose observability, never leak; masking docs verified 2026-12-07); agent unaffected | ERROR |
| Masking hook error — **TS plugin** (TM-LF-01) | plugin mask wrapper catches its own internal error → returns the sentinel `<fully masked due to failed mask function>`; the SDK's own per-attribute catch (`@langfuse/otel` 6.2.0 `applyMask`, verified in shipped source) is the backstop | the affected attribute exports as the sentinel — **never unmasked**; the span still exports; fail-closed | ERROR (wrapper) / SDK WARN (backstop) |
| Plugin hook/handler error | plugin try/catch (**excludes the mask callback** — see § Secrets › Mask error behavior) | swallowed; factory unaffected | `[galaxy-factory-tracing]` console.error |
| Plugin dependency/import failure | dynamic import try/catch in `setup` | plugin disables itself; opencode starts normally | WARNING |

### NFRs

- **Latency:** no measurable synchronous cost in any request path. The only
  synchronous work is startup credential resolution, bounded at
  `credential_timeout_seconds` (5 s default; botocore connect 2 s / read 3 s,
  1 attempt) paid once per runtime/plugin start. Export is async batch
  (SDK-managed); `flush_on_request` stays off by default so no flush ever
  joins the request path.
- **Volumes:** tens of agent requests/day; a handful of factory runs/week.
  No sampling (`sample_rate=1.0`); the knob exists if a demo ever needs it.
- **Availability:** best-effort by design. Langfuse or Secrets Manager
  outages degrade observability only.
- **Cost:** near zero. No new AWS resources beyond one secret entry; no
  always-on compute; Langfuse Cloud billed to the human's account.
- **Security:** credentials in memory only, passed explicitly to SDK
  constructors/processors; HTTPS-only base URL; masking at export (fail-closed
  on hook error); `[secret:NAME]` placeholder convention; traces may contain
  customer order data — accepted by the human's scope (ADR-0016), masked per
  § Masking.

### Test design hooks

**Foundation (pytest, no network):**

- `moto` `mock_secretsmanager` for `resolve_credentials`: success; missing
  secret; `AccessDenied`; malformed JSON; `http://` base URL; **base URL on a
  disallowed host (TM-LF-03: `https://evil.example.com` with default
  `allowed_hosts` → `None`)** → all failure cases return `None` + one
  WARNING; success case validates field parsing.
- `setup_tracing` with an injected fake client factory (seam in `setup.py`):
  disabled-config path creates no client and no instrumentor; credential
  failure yields a disabled handle; instrumentor failure yields a disabled
  handle; `setup_tracing` never raises in any of the above.
- Masking: pure-function tests over fabricated span snapshots — each pattern,
  JSON-encoded metadata decode/re-encode, `[secret:NAME]` passthrough,
  `://`-URL narrowing for pattern 6, `mask_pii=False` behavior, and the
  fail-closed raise path.
- `agent_trace_scope`/`run_agent` with a stub async runner: trace id equals
  `create_trace_id(seed=correlation_id)`; user/session/tags/metadata
  attributes set; root input is the user message; disabled handle emits
  nothing.
- Guard: `find_sync_runner_calls` fixtures (sync `runner.run(` flagged,
  `run_async(` not) + the per-agent adoption test contract.
- Reference adoption example: a minimal traced agent under
  `packages/agent-tracing/example/` (reusing the `tests/stubs/order-intake`
  stub style) exercised by an integration test — this is also the demo's
  "product agent answers an order status question" trace.

**Plugin (vitest in the plugin directory, no network):** handoff-parser
fixtures (well-formed block, missing fields, non-handoff prompts); masking
pattern parity with the Python list (including the TM-LF-02 extensions:
`"SecretString": "…"`, `scheme://user:pass@host`, PEM block); **mask-error
path (TM-LF-01): a mask invocation whose pattern application throws (fault
injected via a test seam) returns the sentinel
`<fully masked due to failed mask function>` and never the input — the
wrapper is fail-closed, and it is not wrapped by the blanket hook
try/catch**; **observation truncation: a 20 000-char tool result is capped
to `MAX_TOOL_OBSERVATION_CHARS` with the truncation marker**; the `runs.ts`
state machine driven by a fake event stream (created → idle → error →
deleted; same-role twice → `#2`; two stages → two segment traces with
deterministic ids); disable-switch precedence; credential-failure →
disabled; **disallowed `baseUrl` host → disabled (TM-LF-03)**.

**Self-audit (required by the langfuse skill, both halves):** emit real
traces (reference agent + a real factory run with the plugin), fetch them with
`@langfuse/cli`, audit against
`https://langfuse.com/docs/observability/best-practices` **fetched fresh**,
fix gaps, re-run until clean; record what was audited and changed in the
factory test report.

**Mandatory secret-scan build gate (TM-LF-02 fix, board m-0371) — BOTH
halves, not optional:** for the traces fetched in the self-audit, run a
secret scan over the fetched payloads: (1) every secret value known to the
test run (the Langfuse key pair, fixture AWS keys, any `[secret:NAME]`
values resolved during the run) must appear **nowhere** in any trace payload
— this is the ai-agents spec scenario "Trace scan finds no secret values",
extended to the factory traces (the factory-observability spec's absolute
MUST NOT); (2) the MASK_PATTERNS list is run over the payloads as a
pattern-gap check (a match indicates a masking gap to fix, not necessarily a
leak). **A hit fails the build gate and blocks stage sign-off** — the scan
result (clean/hit, per half) is recorded in the factory test report and is
part of the go-live checklist (see § Risks › TM-LF-02 residual).

**Accepted-risk allowlist (board m-0984, decision 2026-12-11) — the Langfuse
public key at the SDK instrumentation-scope attribute.** The Langfuse Python
SDK v5 attaches the PUBLIC key as an OTel **instrumentation-scope** attribute
unconditionally (`langfuse/_client/resource_manager.py`:
`get_tracer(..., attributes={"public_key": …})`); the `mask_otel_spans` hook
**cannot** reach instrumentation scope (documented: "The hook can only change
span attributes. It cannot change … instrumentation scope"), and the backend
surfaces scope attributes as `metadata.scope.attributes.public_key` on every
observation. So **every** trace from **any** SDK-v5 user carries the public key
— inherent, not a galaxy defect. The public key is a **public identifier**, not
a secret: it cannot authenticate alone (Langfuse Basic auth requires
`publicKey:secretKey`), it is displayed in the Langfuse UI, and Langfuse names
it "public". Treating it as a secret would be treating a username as a
password; and the only "fix" (a custom `span_exporter` stripping the scope
attribute) would add a new custom component to the export path — new
fail-open/fail-closed surface against § Fail-open — to hide a non-secret
identifier, and would have to be mirrored and re-verified on the TS half too.

**Decision: option (a) — narrow the hard known-value gate, keep defence in
depth.** The gate gains an **accepted-risk allowlist**: a hit is downgraded
from a failure to an accepted-risk *record* only when it matches an allowlist
entry on BOTH the label AND the exact field path. The single entry:

| label | accepted field path | justification |
|---|---|---|
| `langfuse-public-key` (and `mask-pattern:langfuse-public-key`) | `metadata.scope.attributes.public_key` | SDK-v5 instrumentation-scope attribute, unmaskable, public identifier (cannot authenticate alone); decision m-0984, TM-LF-02 |

Consequences — the gate tool `tests/security/secret_scan_gate.py` is changed
accordingly (**test scope; owned by test-engineer**, since technical-designer's
edit scope is `openspec/changes/**`, `contracts/**`, `docs/architecture/**` and
cannot touch `tests/**`):

- The known-secret scan still scans for the **publicKey value** everywhere; a
  hit at the allowlisted path is recorded as accepted, **any other occurrence
  still FAILS** (a pasted key pair in a prompt / tool input/output is maskable
  and stays covered). Defence in depth is preserved, not removed.
- The mask-pattern check's pattern 1 (`pk-lf-…`) match at the allowlisted path
  is accepted **only when the matched text equals the known publicKey** (a
  *different* `pk-lf-` value at that path is not accepted — still fails).
- The secret key (`sk-lf-`) and the fixture AWS keys have **no** accepted path:
  any occurrence fails the gate, as before.
- Accepted-risk records are printed in the gate output (human line + `--json`
  `acceptedRisk` array, each carrying the justification) for the go-live
  checklist but do **not** fail the gate (exit 0 when there are no unaccepted
  hits). The gate stays **fail-closed on anything it does not recognise**.

This keeps the spec's absolute MUST NOT enforced where it can be (the secret
key, and every non-scope-attribute occurrence of any scanned value), and
records the one unavoidable, benign, non-secret artifact as an explicit
accepted risk alongside the TM-LF-02 residual (§ Risks). **Spec wording:** the
ai-agents requirement "Credentials (key pair and endpoint) MUST NOT be … in
trace payloads" literally covers the public key, so the factory routes a minor
clarification to product-analyst (public key = public identifier, excluded;
secret key = the credential that must never appear) — flagged in the handoff,
not edited here. The scenario "Trace scan finds no secret values" is
satisfiable as written (the scanned set is the authenticating secrets).

Fail-open verification: point `baseUrl` at an unreachable host **with the
matching `allowed_hosts` test override** (the config seam — host pinning
means a bare unreachable host would now fail resolution, TM-LF-03) and
confirm the agent/factory completes normally with the export failure logged
locally.

### Answers to the HLD "For detailed design" questions

1. **Secret shape/name:** confirmed — `galaxy/langfuse`, JSON
   `{publicKey, secretKey, baseUrl}`; created out-of-band by devops (never in
   CDK code), imported by name for grants; see § Secrets Manager secret.
2. **Foundation API:** `setup_tracing(config) -> TracingHandle` at startup;
   `agent_trace_scope`/`run_agent` per request; correlation id → deterministic
   trace id via `create_trace_id(seed=…)`; user = Cognito sub, session = ADK
   session id (auto-mapped by `run_async`); model-profile name passed by the
   agent wrapper (future `galaxy_agents` resolver) as
   `AgentRequestContext.model_profile` and attached as trace + observation
   metadata.
3. **Sync-runner guard:** AST helper `find_sync_runner_calls` + per-agent
   one-line test; `run_agent` is the only sanctioned entry point and only
   iterates `run_async`.
4. **Masking:** pattern list in § Masking (Langfuse keys, AWS key ids, bare
   40-char tokens, bearer, keyword-embedded key=value secrets incl.
   `"SecretString"`, connection-string credentials, PEM private-key blocks,
   optional email/phone PII); applied to **all** string attributes (not just
   input/output/metadata); **fail-closed on both sides** — Python: hook
   raises → SDK drops the batch; TS: mask wrapper returns the fully-masked
   sentinel on internal error, backed by the verified `@langfuse/otel` 6.2.0
   per-attribute catch (§ Secrets › Mask error behavior).
5. **Plugin internals:** hook surface validated against opencode 2.4.5
   (§ Factory plugin); factory-run boundary = the `factory` root session;
   change id + stage extracted from the FACTORY HANDOFF block in child-session
   first messages (authoritative), `task` tool input as fallback; one trace
   per (change, stage) segment with deterministic trace ids.
6. **Isolated TracerProvider:** default = standard Langfuse SDK setup (it
   manages OTel itself); build-time inspection of the AgentCore Runtime image
   for ADOT/X-Ray decides whether the documented existing-OTel-setup
   integration is needed — confined to `setup.py`, no API change.
7. **Flush/shutdown:** product — `atexit` + `handle.shutdown()`, optional
   `flush_on_request` (default off, keeps the request path non-blocking);
   plugin — `sdk.shutdown()` in the `setup` cleanup (reliable plugin unload).
8. **Environment + tags:** `GALAXY_TRACING_ENV` / `GALAXY_FACTORY_TRACING_ENV`
   (default `dev`, `demo` for demos) → `langfuse.environment`; tag scheme in
   § Shared contract (`source=`, `agent=`, `change=`, `stage=`,
   `environment=`).
9. **Test strategy:** § Test design hooks — moto + injected client seams for
   credential/export failures without network (incl. the TM-LF-03
   disallowed-host case); vitest state-machine, mask-error-path and
   truncation tests for the plugin; the langfuse-skill self-audit loop on
   both halves before sign-off, **plus the mandatory secret-scan build gate
   over the fetched traces of both halves (TM-LF-02)** — a hit blocks stage
   sign-off.

