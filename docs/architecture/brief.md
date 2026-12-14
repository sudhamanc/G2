# Galaxy 2.0 architecture entry point

Read the [canonical architecture brief](architecture-brief.md) for C4 views, request flows, data ownership and decisions. It remains the source of the detailed design. Use the [agent guide](../../AGENTS.md) for component boundaries, current constraints and implementation standards. Cross-check delivered behavior against [archived changes](../../openspec/changes/archive/) and [ADRs](../adr/).

Galaxy demonstrates catalog-driven order fulfillment. A coordinator decomposes orders into durable plan items. The integration hub connects those items to simulators or explicitly registered live systems. Event-fed projections serve the user interfaces. Preserve idempotency, bounded retries, compensation, jeopardy escalation and the point of no return.

Keep the published TMF contracts and component ownership intact. Check authorization on every side effect, keep agent access behind the MCP allowlist and resolve models through profiles. Treat external content as untrusted. Redact sensitive data before persistence or tracing.

For a design change use the architecture-brief skill, update the canonical document and relevant decisions through a reviewed change, then refresh this entry point. Record measured budgets, failure recovery and unresolved assumptions in the feature design.
