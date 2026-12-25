## High-level design

Galaxy keeps the project-specific instructions and shared Factory generates the agent definitions. Existing records remain authoritative. New coordination state is local and excluded from commits. No TMF requests, application commands or events change.

```mermaid
flowchart LR
  G[Galaxy configuration and skills] --> F[Pinned Factory]
  F --> R[13 project agents]
  R --> B[Existing board and OpenSpec records]
  R --> T[Galaxy tracing plugin]
  B --> D[Delivery dashboard]
  T --> D
```

## Detailed design

Generate in a dedicated checkout. Validate neutral prompts against the pin, bind feature prompts to a matching branch and restore neutral output before committing. The director coordinates unique runs. No existing task or review becomes a new approval. The local tracing plugin preserves its deterministic stage identity and masking and adds assignment context. No schema, DDL, contract, durable execution or infrastructure changes are needed.

## Decisions

Keep the existing architecture brief canonical and add an entry point at the shared path. Leave historical control databases in place. Keep the old command center available for historical inspection. Use one writer for board and control operations after cutover.

## Risks / Trade-offs

Legacy tasks without targets require reviewed replanning. Incomplete dependency expressions remain blocked. Reject duplicate tracing installations and do not start a second coordinator during rollback. Test regeneration offline against the pinned source before switching over.

## Migration Plan

Drain existing runs, compare the agent roster and history, install the pinned tooling, verify regeneration, then restart OpenCode. To roll back, stop new runs and use a clean checkout of the prior revision while retaining uncommitted records and local state.
