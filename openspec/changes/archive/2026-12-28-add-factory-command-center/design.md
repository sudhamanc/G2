# Design

## Context

The shared project-CLI dashboard on http://localhost:4711, started from the coordinator checkout, is the single local operator entry point; its control ledger is the coordinator's ignored `.factory/state/` directory (`controls.sqlite`), with evidence receipts in each feature checkout's ignored `.factory/state/` (docs/factory.md; docs/runbooks/factory-command-center.md). The in-repo board tooling delivered by this change (`scripts/board-ui.mjs` behind `npm run board:ui`, with its `<gitdir>/factory-board` store in `scripts/factory-gate.mjs`) is historical/legacy: inspection only while the shared dashboard is stopped. It re-reads messages when loading Kanban and again when loading Plan, and `scripts/factory-board.mjs` resolves storage relative to its own file. Current factory dispatch is an agent protocol, not a remote process controller. See proposal.md.

## Goals / Non-Goals

**Goals:** one shared interpretation, one local entry point and ledger, stable inspection, observable dispatch boundaries, no mandatory network dependency. **Non-goals:** new orchestration service, production operator portal or live process suspension.

## Decisions

- Project existing records instead of synchronizing a second database. Preserve AGENTS.md §4.3b and the tracing boundaries of ADR-0016/0017.
- Use the shared project-CLI dashboard at http://localhost:4711 with `.factory/state/` as the single local entry point and control ledger (`docs/factory.md`, `docs/runbooks/factory-command-center.md`). The in-repo `scripts/board-ui.mjs` (`npm run board:ui`) and its `<gitdir>/factory-board` store (`scripts/factory-gate.mjs`) remain historical/legacy tooling for inspection only, used with the shared dashboard stopped; never run both control systems or dispatch from both. Use same-origin browser modules instead of adding a second build pipeline. Separate record interpretation, adapters and rendering. Measure removal of repeated reads and rules rather than trading readability for fewer lines.
- Use a cooperative handoff gate rather than process signals or treating an operator message as proof of execution. A disconnected agent cannot be controlled from the dashboard.

## Risks / Trade-offs

- Partial writes or conflicting worktrees → keep last valid revision with scoped freshness warnings and source drill-down.
- Ambiguous dependency prose → explicit, reviewed change IDs in roadmap cells; quarantine unresolved edges and their descendants.
- Missing spend or duration evidence → report sample coverage, not invented zeroes.
- Lost acknowledgement → reconcile durable receipts with dispatch ID before any retry; require intervention for unknown outcomes.
- Two local entry points or ledgers → treat the shared dashboard and `.factory/state/` as the only control plane; the legacy `board:ui`/`<gitdir>/factory-board` is inspection-only with the shared dashboard stopped, so operator controls stay connected.

## Migration Plan

Follow the Factory cutover in `docs/factory.md`: install the pinned `.factory` package in the coordinator and each worktree and verify it, then start the shared project-CLI dashboard from the coordinator and open http://localhost:4711. Exercise a candidate on a spare loopback port first, compare CLI parity and current routes, and check the owning process's PID, working directory and command before replacing a listener. Keep one coordinator and one control plane; use the legacy `npm run board:ui` only for historical inspection with the shared dashboard stopped, never both. Enable controls only after runner capability negotiation. On rollback, reconcile pending holds, stop only the owned process and restart the previously verified version from its original checkout, preserving original logs, message IDs and receipts; never delete a live ledger.

## High-level design

```mermaid
flowchart LR
  W["Worktree records · existing"] --> S["Shared snapshot · new"]
  S --> D["Shared project-CLI dashboard · http://localhost:4711 · single local entry point"]
  T["Factory traces · existing"] --> R["Read-only summary · new"] --> D
  D --> U["Six views and one inspector · new"]
  U --> G["Operator gate · new"] --> F["Factory dispatcher · existing"]
  F --> W
  G --> C[("Authoritative control ledger · .factory/state/controls.sqlite")]
  C --> D
  B["Legacy in-repo board-ui · inspection only when shared dashboard stopped"] -.-> W
  B -.-> L[("Legacy store · gitdir/factory-board, not the control ledger")]
  classDef legacy fill:#f4f4f4,stroke:#999,stroke-dasharray:5 5
  class B,L legacy
```

```mermaid
sequenceDiagram
  Browser->>Dashboard: Read snapshot with revision
  Dashboard->>Reader: Check local changes once
  Reader-->>Dashboard: Stable projection plus warnings
  Dashboard-->>Browser: Changed summary or 304
  Browser->>Dashboard: Inspect change and stage
  Dashboard-->>Browser: Evidence and scoped telemetry status
```

```mermaid
sequenceDiagram
  Operator->>Dashboard: Confirm action for attempt
  Dashboard->>Gate: Persist unique request in .factory/state
  Dashboard-->>Operator: Pending receipt
  Factory->>Gate: Check before next dispatch
  Gate-->>Factory: Hold, continue or reserve retry
  Factory->>Gate: Record acknowledgement and dispatch reference
  Dashboard-->>Operator: Updated receipt and activity
```

```mermaid
sequenceDiagram
  Operator->>Dashboard: Confirm action for stale attempt or missing runner
  Dashboard->>Gate: Check target, heartbeat, approvals and retry budget
  Gate-->>Dashboard: Refuse (stale, unauthorized or unavailable)
  Dashboard-->>Operator: Safe explanation and rejection audit; no dispatch
  Note over Dashboard: Telemetry timeout or missing price
  Dashboard-->>Operator: Local evidence stays usable with unavailable or partial values
```

Local inputs: roadmap rows, logs, board statuses, activity and trace observations. Local outputs: board messages in `.opencode/board/messages/`, control requests and receipts in the coordinator's `.factory/state/controls.sqlite` with evidence receipts in each feature checkout's `.factory/state/`, and operator audit. The shared dashboard at http://localhost:4711 is the single local entry point and `.factory/state/` is its control ledger; the in-repo `board:ui`/`<gitdir>/factory-board` tooling is historical/legacy inspection only, used with the shared dashboard stopped. No TMF mapping, cloud events or idle infrastructure cost. Cache unchanged reads, coalesce concurrent polls, avoid idle trace queries, and keep the UI usable when remote telemetry times out.

## Detailed design

### Local contract and trust boundary

Document existing and additive local routes in the implementation contract `contracts/openapi/factory-board.yaml` before handlers. No product contracts, AsyncAPI, DSQL DDL, Lambda permissions, durable executions, MCP tools or model profiles. Use existing read-only secret access for `galaxy/langfuse`, never browser credentials for Langfuse.

- Serve loopback only; validate Host and origin; protect private endpoints with a short-lived local session and mutations with an anti-forgery token. No arbitrary paths, child command strings or caller-selected actor identities. Escape untrusted content and restrict request sizes.
- `GET /api/snapshot` returns revision, source health, changes, tracks, thread summaries and assignments. Conditional requests use a stable ETag excluding poll time. Load bodies, history and scoped trace detail on demand. Keep legacy board, Kanban and Plan reads as projections.
- Keep post/reply semantics; accept opaque worktree and thread keys. Resolve under current registered roots and reject stale identity. Use trusted shared CLI operations with explicit storage roots, never execute a different worktree's code. Apply lifecycle permissions to the actual human actor.
- `POST /api/controls` takes action, target run/change/stage/attempt, expected revision and request ID. `202` means pending; receipt lookup returns requested, acknowledged, rejected or indeterminate with reason and time. `400` invalid, `401/403` unauthorized, `404` unknown, `409` stale/illegal, `503` unavailable. Redact errors.

### Projection

Index inputs once per revision. Key changes by ID with provenance; prefer the canonical change branch for active evidence and retain archive conflicts visibly. Keep last formal verdict separate from current assignment, pending gates and confidence. Use structured change links first; legacy exact references are evidence, not commands. Mark inferred activity per §4.3b. Never promote a lone docs/deploy PASS to archive eligibility.

Group messages by source before joining replies; coalesce identical copies with source membership retained. Resolve diverging lifecycle records per source, never by first matching ID. Reuse CLI actionable and addressing predicates. Update only changed rows; preserve draft keys, focus, graph viewport and per-view filters through navigation and refresh.

Parse roadmaps once, validate aliases, ranges, explicit IDs and cycles. Compute earliest finish in topological order as duration plus latest prerequisite finish, then backtrack critical predecessors. Use observed completed intervals or editable labeled assumptions; exclude completed work from remaining time. Bound finish below by max(path duration, remaining count / weekly capacity × five working days), display uncertainty and invalid inputs. No mutation from scenario controls.

### Controls and evidence

Integrate the gate into the factory's dispatch and resume protocol. Persist local private receipts outside tracked evidence, atomically reserve one dispatch per attempt, and validate target, heartbeat, approvals and loop budget at consumption. Pause holds subsequent work after outstanding reports. Resume wakes only the matching hold. Retry reserves a new eligible attempt, never silently repeats deployment. A stale runner makes new actions unavailable. Audit rejection and reconcile on restart.

Query only `source=factory` traces correlated by change, stage and observation identity. Use bounded paginated reads with independent timeout and cache. Allowlist timings, roles, statuses, usage and spend; never raw inputs, outputs or secrets. Union overlapping intervals clipped to the selected window per agent. Count distinct completed changes, elapsed first-dispatch to completion, first-attempt successes over known outcomes, and explicit retries. Sum distinct billable leaves, showing currency and missing coverage.

### Screens

Use the local OpenCode service as the authoritative source of historical session counters and live session state independently of trace export. Resolve project IDs by exact canonical Git path, paginate bounded session lists, and use the active-session endpoint. Include only factory trees and repository-defined specialist sessions. Never fetch message bodies. Return only sanitized numeric counters, role, model, timestamps, state, attribution and opaque keys. A window selects sessions by last activity, not individual calls. Keep traces and session counters distinct. Model-specific what-if prices are local browser preferences, never provider billing.

Hash routes for overview, kanban, plan, threads, agents and insights preserve filters and link to shared change, conversation, agent and trace inspectors. Overview starts with intervention needs and active work. Plan offers roadmap, timeline, critical path and forecast. Agents exposes assignment freshness and confirmed controls. Insights offers time windows and trace waterfalls. Support search, light/dark, keyboard, narrow screens, loading, empty, stale, partial, error, pending and retry states.
