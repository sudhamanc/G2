# ADR-0012: Langfuse Cloud (OTel-based) as the AI agent observability platform

- **Status:** Accepted
- **Date:** 2026-12-07
- **Deciders:** solution-architect (factory: add-langfuse-observability, HLD stage)
- **Change:** add-langfuse-observability
- **Applies to:** every ADK agent under `agents/**` (product side) and the
  factory's opencode tracing plugin (process side); superseded only by a new
  OpenSpec change + ADR

## Context

Galaxy's observability stack (AGENTS.md §5) is CloudWatch Logs/metrics, X-Ray
and Powertools. That covers Lambda services and durable executions, but it has
no model for agent execution: no per-model-call token usage, cost, latency,
nested supervisor-to-subagent routing, or conversation sessions. The proposal
(add-langfuse-observability) scopes both halves — product ADK agents and the
factory's own specialist subagents — onto an agent observability platform, and
the human has provisioned **Langfuse Cloud, US region
(`https://us.cloud.langfuse.com`)** and fixed the scope.

Constraints that shape the choice:

- AGENTS.md §7: no always-on compute without an ADR + human approval; a
  self-hosted Langfuse would need container compute (ECS/Fargate) or similar —
  an hourly-charged deployment the Free-plan posture forbids.
- AGENTS.md §8.5: secrets only in Secrets Manager, never in code, committed
  env files, logs or trace payloads.
- The Langfuse skill (`.opencode/skills/langfuse/`) mandates docs-first
  design: current Langfuse docs (fetched 2026-12-07) describe the Python SDK
  as **v5** and the JS/TS SDK as **v6**, both **OpenTelemetry-based**, with
  Langfuse Cloud v4 as the server. The legacy decorator-only route (SDK v2/v3
  style) is superseded.
- The Google ADK integration route in current docs is OTel-based:
  `openinference-instrumentation-google-adk` (`GoogleADKInstrumentor`) plus a
  Langfuse client; ADK `sub_agents`/`Workflow` spans nest automatically and
  `runner.run_async(user_id, session_id)` maps to trace user/session.
- Trace payloads may contain customer order data and conversation content, and
  would leave AWS to an external SaaS. The human provisioned and scoped this,
  so the data-classification decision is accepted; masking rules are designed
  in (see design.md Security).

## Decision

1. **Langfuse Cloud US is the agent observability platform** for both halves
   of the change, one project, distinguished by tags
   (`source=product-agent` vs `source=factory`). It sits **alongside**
   CloudWatch/X-Ray, which remain the observability stack for Lambda services,
   orchestration and the event hub (§5 unchanged for non-agent components).
2. **OTel-based instrumentation is the only route.** Product agents: Langfuse
   Python SDK v5 + `openinference-instrumentation-google-adk` per the current
   Langfuse Google ADK integration docs. Factory plugin: Langfuse JS/TS SDK v6
   (`@langfuse/tracing` + `@langfuse/otel` `LangfuseSpanProcessor` on an
   `@opentelemetry/sdk-node` `NodeSDK`). No legacy decorator-only
   instrumentation.
3. **Credentials resolve at runtime from Secrets Manager** (one secret, e.g.
   `galaxy/langfuse`, holding public key, secret key and base URL), in memory
   only, passed to the SDK constructors/processors explicitly. No
   `LANGFUSE_*` values in committed env files or agent configuration. Key
   rotation is therefore a Secrets Manager update only — the prerequisite that
   the chat-shared keys shared during scoping must be rotated before go-live
   costs nothing in code.
4. **Fail-open is a hard requirement:** export is asynchronous and
   best-effort (OTel batch export; SDK errors caught and logged); credential
   resolution failure disables tracing for the run with a local warning; no
   durable retry, no event-hub involvement.
5. **Masking before export** via the SDK masking hooks (Python
   `mask_otel_spans`, JS/TS `mask` on the span processor), plus the rule that
   secret values never enter payloads at all (placeholder form only, e.g.
   `[secret:NAME]`).

## Consequences

- **Positive:** LLM-native views (token/cost/latency per generation, agent
  graph, sessions) for both product agents and factory runs with no new AWS
  resources and no idle cost; one contract both halves share; vendor-neutral
  OTel foundation; rotation is an ops-only action.
- **Cost:** Langfuse Cloud is external SaaS billed by the human's Langfuse
  account (free tier / usage-based); Galaxy adds no AWS spend. Traces are
  best-effort, so a Langfuse outage cannot amplify cost or block work.
- **Data leaves AWS** to an external SaaS in the US region. Mitigations:
  masking hooks, secret/PII exclusion requirements in the specs, no secrets in
  payloads ever, and the human-approved scope.
- **External dependency:** a Langfuse outage degrades observability only
  (fail-open); agent and factory behavior is unaffected.
- **Version drift:** Langfuse and ADK evolve; downstream agents must re-fetch
  current docs at build time (langfuse skill mandate) and self-audit emitted
  traces against the best-practices page before sign-off.
- **BYO models:** Langfuse auto-costs by model name from its pricing table;
  custom/BYO model ids may not price automatically. Accepted for the showcase;
  manual cost override is a possible follow-up, out of scope.

## Alternatives considered

- **CloudWatch/X-Ray only for agents:** no generation-level token/cost/session
  views, no agent graph; would require hand-rolling an LLM trace model.
  Rejected — the proposal's whole point is the LLM-native contract.
- **Self-hosted Langfuse:** needs always-on container compute (hourly charge,
  VPC-adjacent), violating §7 cost posture without a compensating benefit for
  a showcase. Rejected.
- **Other vendors (LangSmith, W&B, Datadog LLM Observability):** the human
  provisioned Langfuse Cloud and fixed the scope; no technical advantage
  identified for the OTel-based route that would justify re-scoping. Rejected.
- **Legacy Langfuse SDK decorator route (pre-OTel, Python v2/v3 style):**
  superseded by current docs; less context captured and no ADK integration.
  Rejected.
- **OTLP directly to the Langfuse OTel endpoint without the SDK:** viable but
  loses SDK conveniences the design relies on (masking hooks, attribute
  propagation, default span filtering, `create_trace_id` seeding). Rejected in
  favour of the SDKs, which are themselves OTel-based.
