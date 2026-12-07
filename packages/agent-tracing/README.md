# galaxy-agent-tracing

Shared tracing foundation for Galaxy agents (ADR-0017, change
`add-langfuse-observability`). One `setup_tracing` call at agent startup, one
`run_agent` entry point per request, zero per-agent tracing code.

> Status: scaffold (task 1.1). The full adoption contract — setup, entry
> point, `AgentRequestContext` fields, the sync-runner guard test, disable
> switches, env vars and the shared masking pattern list 1–10 — lands with
> tasks 2.1–2.6 and is completed by task 6.1 (tech-writer).
