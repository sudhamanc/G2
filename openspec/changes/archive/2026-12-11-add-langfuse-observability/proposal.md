# Proposal

## Why

Galaxy's AI agents — the per-component agents and the `galaxy-copilot` supervisor, plus the software factory's own specialist subagents — currently have no view into what they actually do: no trace of a model call, tool call, token cost or failure path. The human has provisioned Langfuse Cloud (US region, `https://us.cloud.langfuse.com`) and fixed the scope as both: product agents get Langfuse tracing delivered through this OpenSpec change, and the factory's subagents get tracing through a process-side opencode plugin. Without a single observability contract, every future agent change would improvise its own tracing, leak credentials into traces, or drop correlation ids — so the contract and the shared foundation must land before the agents do.

## What Changes

- **Agent observability contract (product side).** Every product agent execution emits a trace to the agent observability platform with: a descriptive trace name, the model-profile name used, input/output token usage and cost, latency, the request's correlation id (and order id where applicable) as metadata, session grouping for multi-turn conversations, and user attribution. Supervisor→component-agent routing appears as nested `agent` observations (no duplicate dispatch nodes).
- **Shared tracing foundation.** One reusable tracing module (Python, for the ADK-based agents) that all agents consume: OTel-based instrumentation per the Langfuse Google ADK integration, credential resolution at runtime from the platform secret store, correlation-id propagation, sensitive-data masking, and flush-on-exit. New agents become traceable by adopting the foundation — no per-agent tracing code.
- **Fail-open guarantee.** Tracing outages (platform unreachable, credential resolution failure) never fail, block or slow an agent request beyond a bounded, non-blocking export path; failures are logged locally.
- **Factory tracing plugin (process side).** A local opencode plugin (`.opencode/plugins/`) that traces factory subagent sessions to the same Langfuse project: one trace per factory run tagged with the change id and stage, each subagent a distinctly named `agent` observation with its tool calls nested, secret values never traced (placeholder form only), credentials resolved at plugin start from the secret store and kept in memory only. Plugin failure never blocks or alters factory execution; tracing is disableable by configuration for offline runs.
- **Secrets and prerequisites.** Langfuse credentials (public key, secret key, base URL) live only in the platform secret store (Secrets Manager) and are resolved at runtime — never in code, committed env files, or trace payloads. The keys shared in chat during scoping MUST be rotated by the human before go-live (prerequisite tracked in the factory log, not a planning blocker).
- **Docs.** README, AGENTS.md (§2.5/§4) and `docs/architecture/architecture-brief.md` gain the observability story (delivered by tech-writer tasks; not spec behavior).

## Capabilities

### New Capabilities

- `factory-observability`: observable behavior of the software factory's own agent tracing — what a factory run's subagent sessions emit to the observability platform, how they are tagged and correlated, the credential and fail-open rules for the process-side plugin, and the disable switch.

### Modified Capabilities

- `ai-agents`: adds the observability requirements to the existing (planned-baseline) capability — trace emission with required attributes, correlation/session/user attribution, nested multi-agent routing, secret/PII exclusion, runtime credential resolution from the secret store, fail-open behavior, and the single shared tracing foundation. No existing ai-agents requirement changes.

## Impact

- **Components/agents:** `agents/*` (every component agent + `galaxy-copilot`) consume the tracing foundation; the foundation itself lands in `packages/py-common` (or an agents-shared module — architect decides). No agent behavior changes beyond tracing.
- **TMF APIs:** none. No OpenAPI/AsyncAPI contract changes, no new events, no data tables, no UIs, no simulators.
- **Factory tooling:** new `.opencode/plugins/` plugin (TypeScript, auto-discovered); `opencode.jsonc` untouched unless the architect needs an explicit plugin entry.
- **Infrastructure:** one secret entry for Langfuse credentials + read grants for the agent execution roles (devops-engineer); no new always-on compute; Langfuse Cloud is external and already provisioned by the human.
- **Docs:** `README.md`, `AGENTS.md`, `docs/architecture/architecture-brief.md` (observability story; tech-writer).
- **Dependencies:** Langfuse Python SDK + OTel ADK instrumentation (`openinference-instrumentation-google-adk`) for agents; Langfuse JS/TS SDK for the plugin. Exact versions resolved from current Langfuse docs at design time — never from memory (the langfuse skill at `.opencode/skills/langfuse/` is mandatory reading for downstream agents: docs-first, self-audit emitted traces against the best-practices page).

## Out of scope

- Prompt management, datasets, experiments, LLM-as-a-judge evaluators and CI/CD experiment gates (future changes; the langfuse skill covers them).
- Custom Langfuse dashboards beyond the defaults (a follow-up if the demo needs them).
- Tracing of non-agent components (Lambda services, orchestration, event hub) — those stay on CloudWatch/X-Ray per AGENTS.md §5.
- Building the agents themselves — each component change owns its agent; this change owns the tracing contract and foundation they must adopt.
- Self-hosted Langfuse; any second observability vendor.

## Assumptions

- Langfuse Cloud US (`https://us.cloud.langfuse.com`) is provisioned by the human; product-agent traces and factory traces go to the **same project**, distinguished by tags (`source=product-agent` vs `source=factory`).
- The human rotates the chat-shared Langfuse keys before go-live; until then the change may be built and tested against the current keys, but go-live is gated on rotation.
- The `ai-agents` capability baseline (planned) exists in the main spec tree; this change adds requirements to it via an ADDED delta.
- The factory plugin runs on a developer machine where the AWS profile `aws-toolkit` can resolve the secret; if resolution fails, the plugin disables tracing and logs a warning (fail-open).
- ADK's OTel-based integration is the instrumentation route for product agents (per current Langfuse docs); the architect validates versions and the exact hook surface for the opencode plugin from docs at design time.
- Trace export is best-effort and asynchronous; no durable retry or event-hub involvement (fail-open covers delivery gaps).
- No unresolved questions block the specs.

## Demo story

Open the Langfuse project and show one trace of a product agent answering "what is the status of order po-1?": the `galaxy-copilot` agent observation with the order-intake agent nested inside it, the tool call to the order API, token usage and cost, the correlation id in the trace metadata, and the conversation grouped as a session — then filter by tag to show a factory run's trace where `backend-developer` and `test-engineer` appear as distinctly named agent observations tagged with the change id. Show that no secret value appears anywhere in the traces (a tool call carrying a credential reference renders as the reference name only), and that pointing the platform at an unreachable URL still lets the agent answer normally (fail-open). Close with the rotated-key prerequisite being the only gate to go-live.
