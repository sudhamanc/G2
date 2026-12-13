# Proposal

## Why

Operators cannot tell whether a successful deployment still needs verification. The dashboard also opens unrelated conversations when worktrees reuse message IDs and loses the reader's place during refresh.

## What Changes

- Replace competing status interpretations with one connected Overview, Kanban, Project Plan, Threads, Agents and Insights experience at localhost:4711.
- Connect prerequisites, stage history, discussions and real factory traces. Explain readiness, critical paths, capacity projections, activity, utilization and cost from evidence.
- Allow confirmed, audited pause, resume and retry through cooperating factory runners.

## Capabilities

### New Capabilities

- `factory-command-center`: local delivery monitoring, investigation, planning and operator control.

### Modified Capabilities

None. Consume existing `factory-observability` traces.

## Impact

Local dashboard, board CLI, log reader, factory dispatch protocol, operator documentation and tests. Extend local board HTTP contracts. No product components from §2.1, TMF APIs, product OpenAPI/AsyncAPI files, events, tables, Studio, Project Portal, product agents, MCP tools or simulators change.

## Assumptions

One local operator; controls take effect at safe dispatch boundaries. Existing records remain readable. Forecasts are scenarios, not commitments.

## Out of scope

Force-killing work, bypassing approval gates, new cloud infrastructure and changing the trace producer's export contract.

## Demo story

Follow intake routing from deploy PASS to the outstanding verification and its trace. Explore what a simulator delay would move. Pause a disposable run, observe acknowledgement, resume and verify a single retry in the audit history.
