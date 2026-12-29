# factory-command-center Specification

## Purpose

Give a local operator one evidence-backed view of delivery, dependencies, agents and interventions across factory worktrees.

## Requirements

### Requirement: Consistent operational state
Overview, Kanban, Project Plan, Threads, Agents and Insights SHALL use one revision of local evidence. Overview SHALL prioritize human requests, blocked work, active assignments and next actions. Kanban SHALL separate active, blocked, eligible, waiting and archived work with uncapped totals and agent and worktree filters. The dashboard MUST emit no TMF events.

#### Scenario: Verification follows deployment
- **WHEN** deployment passes with a recorded final test still outstanding
- **THEN** every view shows verification pending, the last verdict remains visible and the operator can inspect the request, log and next action without treating the last reporter as assigned.

#### Scenario: Reconcile scope
- **WHEN** 66 unique roadmap changes and one additional archived change exist
- **THEN** the dashboard accounts for 67 changes, shows the additional change outside roadmap progress and counts shared copies once.

### Requirement: Safe conversations
Threads SHALL preserve worktree provenance, support search, grouping, severity, human inbox, posting, replying and authorized lifecycle actions, and agree with the CLI on open work including review requests and replies.

#### Scenario: Colliding roots
- **WHEN** two different roots share m-0301 and the operator replies to one
- **THEN** only its source conversation receives the reply and an ambiguous or vanished target rejects the write with the draft intact.

#### Scenario: Review lifecycle
- **WHEN** m-1415 is an unresolved review request addressed to a reviewer
- **THEN** Open and that reviewer's inbox include it, unauthorized closure fails and verified raiser closure removes it from Open unless another actionable message remains.

### Requirement: Navigable stable workspace
The dashboard SHALL provide searchable deep links to shared change details, history, dependencies, evidence and discussions, keyboard navigation, light and dark layouts and mobile access.

#### Scenario: Refresh and reconnect
- **WHEN** a reader scrolls a dependency view, filters results, edits a draft and connectivity drops and resumes
- **THEN** the dashboard marks stale content, preserves selection, focus, scroll and draft across updates and does not transfer unchanged history on each poll.

### Requirement: Evidence-based planning
The plan SHALL discover roadmaps, show progress, direct and transitive dependencies across tracks, a timeline, critical path and capacity forecasts with visible assumptions. Actual history and scenario projections MUST be distinguishable.

#### Scenario: Change an assumption
- **WHEN** a user adds a delay to a critical predecessor or changes weekly capacity
- **THEN** affected projected dates, limiting chain and capacity bound recompute while recorded dates stay fixed.

#### Scenario: Incomplete dependency evidence
- **WHEN** references are missing, cyclic or ambiguous
- **THEN** the affected changes show the source and problem instead of unqualified readiness or a confident forecast.

### Requirement: Live workload and observability
The dashboard SHALL distinguish active, waiting, idle and unknown assignments, show time-windowed utilization, throughput, cycle time, first-pass rate and retries, and link factory stages to correlated agent, model and tool observations with duration, tokens and cost. It MUST exclude credentials, raw payloads and unrelated traces.

#### Scenario: Investigate a run
- **WHEN** two overlapping executions for a role have correlated telemetry
- **THEN** each execution is selectable, busy time counts overlapping intervals once and usage totals count distinct billable observations once for the selected window.

#### Scenario: Incomplete telemetry
- **WHEN** the trace service is unreachable, pricing is missing or an activity heartbeat expires
- **THEN** the affected values show unavailable, partial or stale rather than fabricated activity or zero, and local records remain usable.

#### Scenario: Recover historical factory sessions
- **WHEN** a repository has local specialist or factory sessions without corresponding remote traces
- **THEN** the board SHALL show scoped session activity and recorded input, output, reasoning and cache counters once per session, separate specialist-only work from supervisor work, and never combine session totals with trace totals.

#### Scenario: Distinguish estimates and provider records
- **WHEN** a provider reports zero without a verified price
- **THEN** the board SHALL distinguish reported cost from actual billing, expose missing rates and label any estimate calculated from operator-supplied rates separately.

### Requirement: Acknowledged operator controls
The dashboard SHALL restrict mutations to authenticated local operations against a current target. Confirmed pause, resume and retry MUST be audited, idempotent, bound to a run and attempt, respect approvals and retry limits, and distinguish request from acknowledgement.

#### Scenario: Pause and resume
- **WHEN** an operator pauses during an active step
- **THEN** the current step can finish, the next dispatch is held on acknowledgement and only an acknowledged resume releases the hold.

#### Scenario: Retry once
- **WHEN** a confirmed eligible retry is delivered twice
- **THEN** one new attempt is dispatched and its request, operator, target and result are inspectable after restart.

#### Scenario: Reject unsupported actions
- **WHEN** a request is unauthorized, stale, cross-origin, exceeds a retry limit or has no cooperating runner
- **THEN** no dispatch occurs, the operator sees a safe explanation and no success is claimed.
