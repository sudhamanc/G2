## Why

Galaxy's local agents still accept unstructured handoffs and allow a previous review to survive later code changes. Use the shared Factory to enforce scoped work and current evidence without losing Galaxy's project rules or delivery history.

## What Changes

- Pin one reviewed Factory revision and generate the director, specialists and commands from Galaxy-owned configuration and role guidance.
- Keep existing board, skill, architecture, roadmap, active change, archive and telemetry locations. Adapt the existing tracing integration to the new handoff.
- Require new run identifiers and fresh verification for work crossing the cutover.

## Capabilities

### New Capabilities

- `factory-integration` — reproducible project setup, role generation and continuity checks.

### Modified Capabilities

None. Existing application and factory tracing contracts remain in force.

## Impact

Local development tools, operator documentation and project-specific Factory agents only. No Galaxy component, TMF API, OpenAPI or AsyncAPI contract, event, table, UI, application agent, MCP tool or simulator changes. No deployment or live credentials required.

## Out of scope

Moving historical records, transferring active leases, completing other changes, changing application architecture or issuing cloud commands.

## Assumptions

One coordinator controls new assignments. Existing writers must be drained before switching coordinators.

## Demo story

Open the dashboard and locate a completed feature and the active command-center change. Verify that a new assignment uses a unique run, while the existing board and previous reviews remain readable.
