# Design

## Context

Galaxy already isolates delivery tooling under `.factory`. Its custom roles and telemetry plugin remain project-owned.

## Goals / Non-Goals

Upgrade the shared implementation and prove reproducible role generation. Keep application dependencies, tracing, architecture decisions and historical records intact. No application deployment is needed.

## Decisions

Pin the published revision by commit and archive integrity. Reuse the existing integration and role overlays. No new product architecture decision is required.

## Risks / Trade-offs

A document digest detects edits but cannot establish factual accuracy. The director checks the validator's reasoning. A fresh validation requires a fresh test and both reviews. On rollback, drain active runs, restore the prior pin and generated files in a separate checkout, and preserve local state.

## High-level design

```mermaid
flowchart LR
  Goal[Operator intent] --> Validator[Spec validator]
  Analyst[Proposal and scenarios] --> Validator
  Validator --> Gate{Supported?}
  Gate -->|No| Analyst
  Gate -->|Yes| Test[Build and test]
  Test --> Review[Independent reviews]
  Review -. verified corrections .-> Lessons[Coordinator lessons]
  Lessons --> Dashboard[Human review]
```

The coordinator checks the current decision synchronously. Feature sessions can run independently.

```mermaid
sequenceDiagram
  participant D as Director
  participant V as Validator
  participant C as Feature checkout
  D->>V: Dispatch goal and input hashes
  V-->>D: Return evidence and verdict
  D->>C: Check inputs and record decision
  C-->>D: Return validation key or block
```

Lesson capture happens after integration and does not block delivery.

```mermaid
sequenceDiagram
  participant R as Reviewer
  participant D as Director
  participant L as Coordinator
  R-->>D: Verify and close finding
  D->>L: Submit cue, action and evidence
  L-->>D: Return deduplicated lesson ID
  L->>L: Recheck source when inspected
```

No TMF APIs or events are produced or consumed. Validation is local to each feature. Lessons are checked on demand without a new polling loop or telemetry exporter.

## Detailed design

The neutral generator composes project guidance with the pinned role templates. A scoped checkout admits only the current feature's validator digest command. The tester echoes the validation key and both reviewers echo the resulting test key. Missing or stale evidence blocks progress. Keep receipts and lessons in ignored local state.

No Galaxy contracts, DSQL schema, durable execution steps, callbacks, compensations or points of no return change. Failed lesson capture can be retried for the same reviewer closure.
