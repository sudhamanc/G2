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
   OTel-based SDKs are the only instrumentation route.** → ADR-0012.
   Alternatives rejected: CloudWatch-only (no LLM-native views), self-hosted
   (hourly compute, §7), other vendors (human fixed the scope), legacy
   decorator-only SDK route (superseded), raw OTLP without SDK (loses masking
   hooks, attribute propagation, span filtering).
2. **The foundation is a dedicated package `packages/agent-tracing`
   (`galaxy_agent_tracing`), not `py-common`; the factory side is a local
   opencode plugin at `.opencode/plugins/galaxy-factory-tracing/`.** →
   ADR-0013. Alternatives rejected: foundation in `py-common` (drags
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
5. **Go-live gate:** human rotates the Langfuse keys → update the secret only.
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

*(Owned by technical-designer — left empty.)*
