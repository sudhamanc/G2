# ADR-0017: Tracing foundation as a dedicated shared package; factory tracing as a local opencode plugin

- **Status:** Accepted
- **Date:** 2026-12-07
- **Deciders:** solution-architect (factory: add-langfuse-observability, HLD stage)
- **Change:** add-langfuse-observability
- **Applies to:** where the agent tracing foundation lives and how the factory
  (process side) is traced; superseded only by a new OpenSpec change + ADR

## Context

The change lands the observability contract **before** the agents exist: every
future component agent (and `galaxy-copilot`) becomes observable by adopting a
shared foundation, with no per-agent tracing code (spec: "One shared tracing
foundation for all agents"). The proposal delegates the foundation's home to
the architect: `packages/py-common` or an agents-shared module.

The factory side is different in kind: the factory is not an ADK agent but the
opencode process itself, dispatching specialist subagents as opencode child
sessions. Its tracing must be a **local opencode plugin** (TypeScript,
`.opencode/plugins/`, auto-discovered per current opencode plugin docs), using
the Langfuse JS/TS SDK. Current opencode docs confirm the hook surface a
plugin needs: `setup(ctx)` lifecycle with `ctx.options`, the public event
stream (`ctx.event.subscribe`), session hooks (`ctx.session.hook`), tool
hooks (`ctx.tool.hook("execute.before"/"execute.after")`), session
introspection (`ctx.session.list/get/context/wait`) and `ctx.storage`.

Facts shaping the placement decision:

- `packages/py-common` (`galaxy_common`) is the Lambda-service library:
  Powertools setup, DSQL access, outbox/events, idempotency, error model.
  Agents run on **Bedrock AgentCore Runtime**, not Lambda, and must not pull
  service-only dependencies (DSQL connector, outbox) into the agent image.
- The agent dependency surface is small and specific: `langfuse` (Python
  SDK v5), `openinference-instrumentation-google-adk`, and the existing
  `galaxy_agents` model-resolution helper for the model-profile attribute.
- The factory plugin must fail open and never alter factory execution, so it
  lives entirely inside the plugin boundary (its own try/catch, its own
  credentials, its own disable switch) — not in agent or factory prompts.

## Decision

1. **The shared tracing foundation is a dedicated Python package
   `packages/agent-tracing` (import name `galaxy_agent_tracing`)**, consumed by
   every agent under `agents/**`. It owns: runtime credential resolution from
   Secrets Manager, Langfuse client + ADK instrumentor setup, the
   correlation-id/session/user attribution API, the masking hook, the config
   disable switch, and flush/shutdown. It does **not** go into `py-common`.
2. **The factory tracing plugin is a local opencode plugin at
   `.opencode/plugins/galaxy-factory-tracing/`** (auto-discovered; no
   `opencode.jsonc` entry needed), TypeScript, depending on `@opencode/plugin`,
   `@langfuse/tracing`, `@langfuse/otel` and `@opentelemetry/sdk-node`. It
   resolves credentials at plugin start from Secrets Manager via the
   developer's local `aws-toolkit` profile, holds them in memory only, and is
   disableable via plugin options / environment for offline runs.
3. **The two halves share one contract, not code:** the same secret, the same
   Langfuse project, the same tag scheme (`source=product-agent` vs
   `source=factory`), the same placeholder convention for secrets
   (`[secret:NAME]`), and the same fail-open rule. Code is language- and
   runtime-specific by necessity (Python on AgentCore vs TypeScript in
   opencode).

## Consequences

- **Positive:** agents adopt tracing with one dependency and one setup call;
  agent images stay free of Lambda-service dependencies; the factory plugin is
  self-contained and cannot affect factory verdicts; `opencode.jsonc` stays
  untouched (auto-discovery), matching the proposal's impact note.
- **Cost:** one more Python package in the uv workspace; the plugin adds npm
  dependencies local to the plugin directory (not the app workspaces).
- **Risk:** the plugin depends on opencode's plugin API, which evolves
  (current docs are v2-style `Plugin.define` with hooks); pin the
  `@opencode/plugin` version and re-validate at build time. Mitigated by
  fail-open: an API drift degrades tracing, never the factory.
- **Risk:** two implementations of one contract can drift. Mitigated by the
  shared spec language (tags, placeholder form, fail-open) and the
  self-audit-against-best-practices requirement in the langfuse skill.

## Alternatives considered

- **Foundation inside `packages/py-common`:** rejected — drags DSQL/outbox/
  Powertools service dependencies into AgentCore agent images and couples
  agent tracing to Lambda-service release cycles.
- **Per-agent tracing code:** rejected — the spec forbids it ("an agent
  becomes observable by adopting the foundation"); duplication invites
  credential leaks and dropped correlation ids, the exact failure modes the
  proposal cites.
- **Tracing foundation as an MCP tool or AgentCore Gateway feature:**
  rejected — wrong layer; tracing is in-process instrumentation of the agent
  runtime, not a tool the agent calls.
- **Factory tracing via a wrapper around the opencode CLI or a separate
  process:** rejected — a wrapper cannot see subagent session internals
  (model calls, tool calls) that the plugin hook surface exposes; a separate
  process would need its own event plumbing for no benefit.
- **Factory tracing as a configured npm package plugin:** rejected for now —
  a local directory under `.opencode/plugins/` is auto-discovered, needs no
  publish step, and keeps the plugin inside the repo's review/test boundary.
  Publishing can follow if reuse outside this repo is ever needed.
