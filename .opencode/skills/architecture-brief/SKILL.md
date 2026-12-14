---
name: architecture-brief
description: Establish or refresh the project's architecture brief before the factory plans parallel feature delivery.
---

# Architecture brief

Work in the project root. Use the brief path supplied by the solution architect.
Read the existing brief, README.md, AGENTS.md, applicable decisions, manifests,
entry points, tests and relevant OpenSpec material. Do not inspect credentials,
environment files, private keys or generated dependencies.

1. Describe the product, users, constraints and the smallest end-to-end flow.
   Cite project-relative paths. Distinguish existing behavior, proposed design
   and unknowns. For a new project, derive a proposal from the requirement.
2. Map components, interfaces, data ownership and external dependencies.
   Include a Mermaid diagram showing trust boundaries and the critical path.
3. Record the supported runtime, local checks and deployment model. Document
   authentication, authorization, validation, secret handling and sensitive data.
4. Describe expected load, measurable latency and throughput goals, failure
   handling, timeouts, retries, idempotency, recovery and observability. Mark
   unconfirmed targets as open questions. Do not invent measurements.
5. Name shared files and contracts that require a single writer. Identify
   independent feature boundaries, dependencies and decisions requiring approval.

Write one project-level Markdown brief. Preserve existing decisions and
human-authored content. Link relevant ADRs. Do not edit implementation files.
Report the brief path, supporting evidence and unresolved decisions. Return
BLOCKED if conflicting constraints prevent a coherent design.
