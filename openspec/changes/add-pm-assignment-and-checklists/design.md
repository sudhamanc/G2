# Design

## Context

See `proposal.md` — Why for motivation. This design applies the decided
architecture (AGENTS.md §2, §5, §7) to the PM workspace. Current state that
shapes the approach:

- **Delivered `project-management`** (archive 2026-12-10 core, 2026-12-11
  reporting/appointments): `project_customer_project` with
  `state IN ('active','closed')` and **no owner column**; `project_task` with
  `owner text NOT NULL` and `status IN ('open','inProgress','completed')`;
  append-only `transitions` jsonb on RAID/task rows; events through
  `project_outbox` (same-transaction commit); plain Lambdas behind the existing
  API router at `/tmf-api/projectManagement/v5` (no durable executions here —
  §2.2 puts plan-item machinery in orchestration only).
- **Delivered `identity-access`** (archive 2026-12-04): decision-time Cedar
  scoping — `identity_customer_assignment` rows are the source of truth, read
  on every request by the shared `galaxy_common.policy.authorize` helper
  (ADR-0011 join key: system-of-record customer `external_id`); roles ride the
  access token as Cognito group membership, 1:1 with TMF672-shaped role
  records; fail-closed (no decision → 503).
- **Delivered portal shell** (`project-portal` spec): scoped login, portfolio,
  project detail with live AppSync Events updates, agent chat. This change adds
  role-gated internal views to the same app (m-1466 decision 3).
- **Parallel wave:** #16 `add-project-documents-and-notes` is in HLD
  concurrently and ships a read-only computed `documentRequirementStatus`
  surface (board m-1499, shape accepted); #18 audit trail and #20 appointment
  flow-back also touch `project-management`. All three deltas here are
  strictly additive (m-1466 decision 1) — no delivered requirement is
  modified, so the design must not change delivered behavior, only extend it.
- **Constraints:** DSQL limits (§8.4 — OCC retry, `CREATE INDEX ASYNC`, typed
  columns for anything filtered/sorted, one DDL statement per migration file);
  authorization stays in the policy service and fails closed (§8.6); no new
  components, no new always-on services, idle cost near zero (§7).

## Goals / Non-Goals

**Goals:**

- Project ownership with a shared unassigned queue; claim/assign/transfer
  through authorized modes with **concurrent-claim resolution via OCC per
  §8.4** (exactly one winner, loser gets 409); every change evented,
  idempotent and recorded with actor + timestamp.
- Rule-based automatic assignment at project creation: configurable, ordered,
  maintained through the API (no redeploy), and **fail-safe — assignment
  failure never blocks or rolls back project creation**.
- `program-manager` supervision and `internal-read-only` visibility in
  Verified Permissions with **decision-time effect** (no redeploy, revocation
  on next request) — recorded in **ADR-0024**.
- Handoff and closure checklists as configurable templates instantiated per
  project; **execution-readiness and closure gated with 409 naming the open
  mandatory items**; customer-acceptance capture archived immutably and
  retrievable after closure.
- Task ownership defaults plus recall / bypass / transfer with recorded
  actor+timestamp; overdue-task derivation scoped per role; a per-user
  "my follow-ups" workspace; all delivered inside the existing portal shell.

**Non-Goals (design-level boundaries):**

- **Orchestration-side honoring of the readiness gate** — the spec fixes the
  project-level gate only (m-1466 decision 2 leaves orchestration to this
  design; D6 records why orchestration is not wired).
- **Document-type gating of the handoff checklist (OM-PM-12)** — out of scope
  per the proposal; #16's status surface is consumed only through a reserved
  seam (D13), never by the delivered gate behavior.
- Notification delivery (#17), entity audit trail (#18), enrichment/site
  checklists (#9), rollout-group ownership (#4/#5), KPI board (#14) — owned by
  other changes.
- Capacity-aware / round-robin assignment rules; archetype-keyed checklist
  binding; Studio screens for checklist/rule configuration (the API is the
  configuration surface in this change).
- New events beyond the three specified, new hub listeners, new queues or
  schedulers.

## Decisions

- **D1 — Ownership is a nullable owner column plus an append-only history;
  concurrent claims are resolved by conditional update + OCC retry (§8.4).**
  `project_customer_project` gains a nullable `owner_user_id` (the new typed
  scoping key for the ownership-sensitive commands) and a new append-only
  `project_assignment_history` table (project, previous/new owner, mode ∈
  claim|assign|transfer, actor, timestamp). A claim/assign command runs in one
  small DSQL transaction: `UPDATE project_customer_project SET owner_user_id
  = :actor … WHERE id = :id AND owner_user_id IS NULL` (claim) or
  `… AND (owner_user_id = :previousOwner OR :previousOwner IS NULL)` (assign/
  transfer) — the conditional write **is** the invariant. Two concurrent
  claims hit snapshot isolation on the same row: one commits, the other gets
  `40001`/`OC000`, retries with jittered backoff per §8.4, re-evaluates, finds
  the owner set and returns **409 TMF `Error`** — exactly one winner by
  construction, no lock table, no application-level check-then-write race.
  `Idempotency-Key` (Powertools, DynamoDB) makes replays of the *same* command
  return the original result without a second history row. *Alternatives
  rejected:* a DynamoDB claim-lock row (an extra write path and a lease
  expiry to reason about); SELECT-then-UPDATE without the condition (the race
  the spec scenario exists to forbid); a unique partial index on an "owner"
  sentinel (cannot express "exactly the first writer wins" as cleanly).

- **D2 — Assignment modes are one idempotent command family authorized by
  Cedar; rights follow the owner column at decision time.** Claim: any active
  `project-manager`. Manual assign / transfer-in: a `program-manager` within
  its oversight scope or an `admin`. Transfer-out: the owning PM, the
  supervising PGM, or an admin. Target validation (active + holds
  project-manager role, else 400) reads the identity-access user-status
  mirror at decision time (same shared-DSQL pattern as ADR-0024).
  "The previous owner loses modify rights immediately" needs no revocation
  machinery: every sensitive command re-decides against the **current**
  `owner_user_id` in the Cedar context (ADR-0024 decision 4), so the old owner
  is denied on its very next request. Authorization shape, the new
  `manageProjectAssignment` action and the queue's own resource type are
  recorded in **ADR-0024**; this design adds no authorization mechanism.

- **D3 — Auto-assignment rules are ordered DSQL configuration evaluated
  fail-safe AFTER project creation commits.** New `project_assignment_rule`
  table: `priority` (int, first-match-wins), typed condition columns
  (`customer_external_id` required; the condition grammar stays deliberately
  simple per the proposal assumption), `target_user_id`. Maintained by admins
  and program managers through a TMF630 resource (`projectAssignmentRule`
  list/create/update/delete, `Idempotency-Key`, audited) and read **at
  project-creation time**, so rule changes apply to subsequent projects with
  no redeploy. The creation handler (both the order-feed consumer and manual
  creation share one service function) runs: (1) commit project + checklist
  instances + `CustomerProjectCreateEvent`; (2) evaluate rules, first match;
  (3) validate the target; (4) commit the conditional assignment (owner IS
  NULL) + `CustomerProjectAssignmentChangeEvent` **in a second transaction**.
  Any failure in steps 2–4 (no match, deactivated/non-PM target, DSQL error)
  leaves the project unassigned and records a metric/log line — creation is
  never blocked or rolled back (spec: "assignment failure MUST NOT block
  project creation"). *Alternatives rejected:* applying the rule inside the
  creation transaction (a rule defect would then abort creation — the exact
  coupling the spec forbids); SSM-parameter rules (no CRUD, no ordering, no
  audit — DSQL configuration matches #16's D5 precedent).

- **D4 — Task ownership becomes nullable with a `bypassed` state; every
  action lands in an append-only `project_task_action` log.** Migrations on
  the delivered `project_task`: relax `owner` to nullable and extend the
  status CHECK with `'bypassed'` (one DDL statement per file; DSQL support for
  both verified in LLD against the local DSQL test setup before the contract
  work merges). Task creation defaults the owner to the project's current
  `owner_user_id` read in the same transaction; an unassigned project yields
  an owner-less task (excluded from everyone's follow-ups). Actions, each
  recorded with actor + timestamp and `Idempotency-Key`:
  - **recall** (open|inProgress → open, owner → null; final state → 409),
  - **bypass** (requires non-empty reason → 400 otherwise; → `bypassed`;
    excluded from open/overdue counts; never deleted),
  - **transfer / reassign** (owner change to an active user).
  Events: every owner change **and** recall publish exactly one
  `ProjectTaskAssignmentChangeEvent` (the recall payload carries both
  `owner: null` and `status: open` — one event per command, per the delta's
  "exactly one event"; interpretation posted to product-analyst, board
  m-1529). Bypass
  is a pure state change and rides the delivered
  `ProjectTaskStateChangeEvent` vocabulary. *Alternative rejected:* a generic
  `projectTaskAction` event type — the delta names the assignment event, and
  reusing it keeps the consumer set (portal follow-ups) to one channel.

- **D5 — Checklist templates are DSQL configuration; instances are created
  with the project in the same transaction.** New tables:
  `project_checklist_template` (`kind ∈ handoff|closure`, name, active flag),
  `project_checklist_template_item` (label, `mandatory` bool, optional
  default-owner), `project_checklist` (one per project per kind, created in
  the project-creation transaction from the selected template — the spec
  scenario "checklist instance is created with the project"), and
  `project_checklist_item` (state open|complete, `completed_by`,
  `completed_at`, optional owner for follow-ups). Item completion is an
  idempotent command by the project's PM, supervising PGM or admin (Cedar
  `manageProjectAssignment`), recording actor + timestamp; each completion
  publishes exactly one `ProjectChecklistStateChangeEvent` (subject = the
  checklist). Rejected commands publish nothing. Templates are read at
  instantiation; template edits affect subsequent projects (existing
  instances are never mutated retroactively — immutability of completed
  acceptance history depends on it). *Alternative rejected:* SSM config —
  templates are domain data with per-instance lifecycle, same reasoning as
  D3.

- **D6 — Readiness is a new typed attribute, not a change to the delivered
  project state machine; both gates count open mandatory items inside the
  gate transaction.** `project_customer_project` gains
  `execution_readiness ∈ ('pending','ready')` (default `pending`); the
  delivered `state IN ('active','closed')` CHECK is untouched, keeping the
  change strictly additive. `POST …/customerProject/{id}/readyForExecution`
  (name pinned by the contract) runs one transaction: load the project, count
  open **mandatory handoff** items; > 0 → **409 TMF `Error` naming each open
  item** (ids + labels in `reason`), state unchanged; 0 → set `ready`,
  commit. Closure (`state → closed`, the delivered transition) gains the same
  gate against open mandatory **closure** items, then commits
  `CustomerProjectStateChangeEvent` as delivered. A closed project rejects
  **every** mutation (assignment, task actions, checklist completion,
  readiness) with 409 — a domain precondition checked before the Cedar
  decision path's work, uniform across all mutation endpoints. The gate is
  **not** wired into orchestration: the spec fixes project-level behavior
  only, an orchestration-side gate would be a cross-component behavior change
  with no spec delta (additive-only rule), and the readiness attribute is
  exposed for a future change to consume if product wants it. *Alternatives
  rejected:* extending the project state enum (would MODIFY the delivered
  state machine — forbidden by the parallel-wave rule); materializing
  gate state (a staleness window on a fail-closed gate is exactly what the
  count-in-transaction avoids).

- **D7 — Customer acceptance is an append-only archive row written in the
  same transaction as the acceptance item's completion.** The closure
  template's reserved item key `customerAcceptance` accepts an evidence
  reference on completion; the completion transaction also inserts one
  `project_customer_acceptance` row (project id unique, actor, timestamp,
  evidence ref — a document reference per #16, stored as text). The table has
  **no UPDATE/DELETE statements in code and no mutation route**; any attempt
  to alter or delete the record returns 409 TMF `Error` (code
  `immutableRecord`). The read path is not gated by project state, so the
  record stays retrievable after closure, as specified. *Alternative
  rejected:* an S3 object archive — document storage/versioning is #16's
  TMF667 work; the acceptance record only references evidence.

- **D8 — Overdue tasks are derived at query time; no sweeper, no
  materialization.** The overdue collection is a computed TMF630 read
  resource: tasks with `due_date < now()` and status not in
  `{completed, bypassed}` (the spec's `cancelled` term is carried as a
  reserved exclusion — no task-cancel state exists in this change), joined
  for project/owner/due-date, with `daysPastDue` computed at read time.
  Index: `(status, due_date)` on `project_task`. Caller scoping happens in
  the handler after the Cedar role permit (ADR-0024): PM → projects it
  **owns**; PGM → projects owned by the PMs it supervises; admin → all;
  internal-read-only → all, read-only. The ownership-based PM reading
  (rather than assigned-customer) matches the new ownership model and the
  PGM derivation in the same requirement; the alternative reading is posted
  to product-analyst (board m-1529). *Alternative rejected:* a daily
  EventBridge Scheduler sweep writing an overdue flag — an always-charged
  schedule and a staleness window for zero benefit at showcase scale;
  query-time derivation satisfies "derived without manual curation".

- **D9 — "My follow-ups" is one computed read resource, scoped to the
  caller.** Aggregates, per signed-in user: projects it owns; tasks assigned
  to it that are open/inProgress (**including ad hoc tasks** — the task
  resource already supports creation on any project the caller may manage);
  and checklist items it owns that are not complete. Overdue flags computed
  at read time (same predicate as D8). No new table — three indexed queries
  behind one endpoint, so the portal gets the workspace in one call and one
  live channel.

- **D10 — The three new events ride the existing `project_outbox` with
  same-transaction commit.** `CustomerProjectAssignmentChangeEvent` (subject =
  project id), `ProjectTaskAssignmentChangeEvent` (subject = task id),
  `ProjectChecklistStateChangeEvent` (subject = the project's checklist id),
  each `galaxy.project-management.<EventType>`, CloudEvents 1.0 envelope with
  populated `correlationid` (and `orderid` where the project's originating
  order is known), committed in the same DSQL transaction as the change,
  republished by the existing sweeper if publication fails. Consumers are
  idempotent on event id. No new hub listeners are registered; the portal's
  AppSync bridge subscribes through the delivered mechanism.

- **D11 — New roles and supervision are decision-time data, per ADR-0024.**
  New Cognito groups `programManager` and `internalReadOnly` (seeded
  idempotently, manageable through the delivered TMF672 role API); new
  `identity_program_assignment` table owned by identity-access; new
  TMF630-conformant, idempotent, admin-only `programAssignment` resource;
  the shared `galaxy_common.policy` helper resolves `supervisedPMs` and the
  `assignedCustomers` union at decision time **only for callers holding
  `programManager`** (backward compatible for every delivered component);
  unassignment revokes oversight on the next decision. The
  **internal-read-only** role gets an unrestricted read permit (read
  `readProjectData`-class actions for any customer, no assignment needed) and
  **no mutation permits at all** — the "read never implies write" scenario
  falls out of fail-closed default-deny, with no special-case code. Recorded
  in **ADR-0024** (decisions 1–5; the read-any permit is added there as
  decision 6).

- **D12 — The PM workspace is delivered inside the existing Project Portal
  app, role-gated.** New views on the delivered shell: unassigned queue
  (claim/assign/transfer actions, live removal on assignment), my follow-ups,
  PGM oversight view (supervised projects + in-scope transfer), overdue-task
  view, handoff/closure checklist panels on the project detail with gate
  feedback (the 409's named items drive the refusal message; completion of
  the last mandatory item clears the gate via the checklist event), and a
  read-only rendering mode for `internalReadOnly` (no mutating controls —
  the UI is a convenience; the API's 403 is the enforcement). Live updates
  extend the delivered AppSync Events channels (per-project channels carry
  assignment/checklist events; a per-user channel carries follow-up-relevant
  task/checklist events — channel naming pinned by the LLD). *Alternative
  rejected:* Studio — the roadmap (row 15) and m-1466 decision 3 assign the
  workspace to project-portal.

- **D13 — Integration with #16: the readiness gate stays checklist-only in
  this change; a reserved seam models document-bound items.** The spec delta
  (product-analyst, requirements PASS) defines the gate over handoff
  checklist items only; wiring #16's `documentRequirementStatus` into the
  gate now would implement behavior no scenario covers (OM-PM-12 is
  explicitly out of the proposal). The m-1499 contract shape is **accepted
  as-is**, and the checklist template item model reserves an optional
  `document_type_binding` column (nullable, unused here): a future additive
  delta can turn a bound item's satisfaction into a read of
  `documentRequirementStatus` (fail-closed: a 503 from the status surface
  must fail the gate, never pass it) without schema churn. Coordination:
  shape accepted and seam explained in reply to m-1499 (m-1526); the
  now-vs-later decision asked of product-analyst (m-1527).

## Risks / Trade-offs

- **[DDL on delivered tables]** Relaxing `project_task.owner` to nullable,
  extending its status CHECK with `bypassed`, and adding columns to
  `project_customer_project` touch delivered schemas. → Mitigation: one DDL
  statement per migration file (§8.4 rule); the LLD must verify DSQL support
  for `ALTER TABLE … ALTER COLUMN … DROP NOT NULL` and constraint
  drop/re-add on the local DSQL test setup **before** the contract merge;
  fallback if unsupported is an additive nullable column pair
  (`owner_user_id` superseding `owner`) decided there, not a table rewrite.
  Existing rows keep their owner; the partial unique index on active
  order-fed projects is unaffected.
- **[Parallel-wave migration numbering]** #15, #16, #18 and #20 all add
  migration files to `services/project-management/migrations/` — two changes
  picking the same `NNNN` number breaks the ledger. → Raised as board
  red-flag m-1530 to the factory: allocate disjoint ranges per change (this
  design assumes it owns the next block after #16's) or serialize the
  migration
  merge; the LLD/tasks must confirm the numbering with the factory before
  writing files.
- **[Concurrent-claim contention]** Jittered OCC retries under a claim storm
  (many PMs, one project). → Bounded by showcase scale (a handful of PMs,
  human-speed claims); the loser path is a cheap re-read + 409. Retry budget
  is the standard §8.4 backoff, no unbounded loops.
- **[Rule fail-safe hides defects]** A broken rule silently leaves projects
  unassigned. → Every skipped assignment emits a structured log + CloudWatch
  metric (`assignment_rule_skipped` with reason); the unassigned queue is the
  visible recovery path, which is the spec's intent.
- **[Recall publishes one event, not two]** Recall is both an owner change
  and a state transition; the design emits exactly one
  `ProjectTaskAssignmentChangeEvent` (payload carries both) to honor the
  delta's "exactly one event" and avoid double-counting in consumers. →
  Interpretation posted to product-analyst (board m-1529); if challenged,
  the payload already carries the state, so no contract change is needed
  either way.
- **[Overdue PM scope reading]** "Projects they manage" is read as
  **owned** projects (consistent with the ownership model and the PGM
  derivation), not assigned customers. → Posted to product-analyst (board
  m-1529); the scoping filter is one handler predicate, so the
  alternative reading is a one-line change if the requirement means
  otherwise.
- **[PGM decision-time cost]** The shared policy helper adds one DSQL read
  per request for `programManager` callers (supervision rows + their
  customer assignments). → Accepted in ADR-0024; reads are indexed by
  `user_id`, sub-millisecond at showcase scale, and only for the new role.
- **[Closed-project guard on delivered endpoints]** "Closed rejects
  mutations with 409" adds a precondition to delivered mutation endpoints
  (PATCH, task/RAID commands). → Additive per the delta; the guard is one
  domain precondition reused by every mutation path, covered by new
  scenarios; no delivered scenario behavior changes (no delivered data is
  closed before this change's smoke tests).
- **[Readiness has no hub event of its own]** Readiness transitions ride no
  new event type (the delta adds none); the portal clears the gate indication
  from `ProjectChecklistStateChangeEvent` + a refetch of the project. →
  Accepted; if a future change needs live readiness fan-out, an additive
  event or the delivered `CustomerProjectStateChangeEvent` payload can carry
  it.

## Migration Plan

Purely additive; no delivered behavior changes until each step ships:

1. **Contracts first:** extend `contracts/openapi/project-management.yaml`
   (ownership fields on `customerProject`; `unassignedQueue`; assignment
   claim/assign/transfer commands; task recall/bypass/transfer commands;
   `projectAssignmentRule`; checklist templates/items; `overdueTask`;
   `myFollowUps`; `projectAcceptance`; the readiness and close gates' 409
   shapes) and `contracts/asyncapi/project-management.yaml` (three channels);
   extend `contracts/openapi/identity-access.yaml` (`programAssignment`).
   Lint with Redocly; regenerate clients.
2. **Board coordination before code:** resolve the migration-numbering
   red-flag (m-1530) with the factory; track the m-1527 OM-PM-12 answer
   and the m-1529 interpretation confirmations.
3. **Infra (additive CDK deltas):** seed Cognito groups `programManager` and
   `internalReadOnly` (get-or-create, delivered mechanism); add the Cedar
   permits (extend existing permits with `programManager`; new
   `manageProjectAssignment`, `UnassignedQueue`, read-any, and
   `internalReadOnly` permits — ADR-0024); **no new functions, queues,
   buckets, schedulers or SSM parameters** (rules and templates are DSQL).
4. **Migrations** (numbering per step 2): new tables
   `project_assignment_history`, `project_assignment_rule`,
   `project_task_action`, `project_checklist_template`,
   `project_checklist_template_item`, `project_checklist`,
   `project_checklist_item`, `project_customer_acceptance`; new columns
   `owner_user_id`, `execution_readiness` on `project_customer_project`;
   task `owner` nullable + status CHECK extension; `CREATE INDEX ASYNC` for
   every new filter/sort path (queue, overdue `(status, due_date)`,
   follow-ups); identity-access: `identity_program_assignment` + indexes.
5. **Shared library:** extend `galaxy_common.policy` with decision-time
   supervision resolution (backward compatible; guarded by existing
   py-common tests — ADR-0024 consequence).
6. **Services:** project-management domain (ownership/claims with OCC, rules,
   task actions, checklist gates, acceptance archive, overdue + follow-ups
   derivations, closed-project guard) on the existing router; identity-access
   `programAssignment` resource (admin-only, idempotent, audited).
7. **Portal:** role-gated workspace views + read-only mode + live channels
   (D12); generated clients from the new contracts only.
8. **Deploy & smoke (dev):** create a project via a simulated accepted order
   (rule match → assigned; no rule → queue), concurrent double-claim (one
   200, one 409), checklist completion → gate 409 → complete → ready,
   closure gate → acceptance capture → closed → mutation refused 409,
   overdue scoping per role, read-only refusal.
9. **Rollback:** revert the additive CDK deltas and the new migrations'
   ledger entries; delivered tables keep their new nullable columns (harmless
   to the rolled-back code). No consumer depends on the new events until the
   portal/notification changes land.

## Open Questions

- **Migration numbering with the parallel wave** — needs the factory's
  allocation (board red-flag m-1530); does not change the specs or the
  approach.
- **Whether OM-PM-12 (document-type gating) gets an additive delta after
  #16 lands** — the seam (D13) is ready; the gate behavior itself is product
  decision. Asked product-analyst on the board (m-1527); deferrable without
  changing this change's tasks.
- **Endpoint/command naming** (`readyForExecution` sub-resource vs action,
  `myFollowUps` shape) — LLD/contract decisions; behavior fully specified.
- **Whether #17 notifications subscribes to the three events at its build
  time** — events are published regardless; no design impact.

## High-level design

### Component view

```mermaid
flowchart LR
    subgraph UIs
        PP["Project Portal (existing app)<br/>NEW role-gated PM workspace:<br/>unassigned queue · my follow-ups ·<br/>oversight · overdue · checklist panels ·<br/>read-only mode"]
    end

    subgraph AuthNAuthZ
        COG["Cognito user pool (existing)<br/>NEW groups: programManager,<br/>internalReadOnly"]
        VP["Verified Permissions (existing)<br/>EXTENDED permits + NEW manageProjectAssignment,<br/>UnassignedQueue, read-any (ADR-0024)"]
    end

    APIGW["API Gateway HTTP API (existing)<br/>/tmf-api/projectManagement/v5<br/>+ identity-access routes"]

    subgraph PM["project-management (existing component)"]
        ROUTER["API router Lambda (existing)<br/>+ NEW routes: queue · assignment commands ·<br/>task actions · checklists · gates ·<br/>overdue · follow-ups · acceptance · rules"]
        OUTBOX[("project_outbox (existing)")]
        DB[("Aurora DSQL (existing cluster)<br/>NEW: project_assignment_history,<br/>project_assignment_rule, project_task_action,<br/>project_checklist_template(+_item),<br/>project_checklist(+_item),<br/>project_customer_acceptance<br/>ALTERED: project_customer_project<br/>(owner_user_id, execution_readiness),<br/>project_task (owner nullable, +bypassed)")]
    end

    subgraph IA["identity-access (existing component)"]
        IAR["programAssignment resource (NEW)<br/>admin-only, idempotent, audited"]
        IDB[("Aurora DSQL<br/>NEW: identity_program_assignment")]
    end

    PYC["packages/py-common (shared)<br/>policy.authorize: decision-time<br/>supervision resolution (ADR-0024)"]

    subgraph Bus["event-hub (existing)"]
        EB["EventBridge custom bus"]
        SQSC["per-consumer SQS + DLQ (existing)"]
    end

    APS["AppSync Events (existing mechanism)<br/>live portal updates"]

    AG["project-status agent (existing ADK agent)<br/>+ NEW MCP tools via AgentCore Gateway"]
    D16["#16 documentRequirementStatus<br/>(read-only computed surface)<br/>seam reserved — not consumed by<br/>this change's gate (D13)"]

    PP -->|"REST + Idempotency-Key (JSON)"| APIGW
    PP -->|"signed in (OIDC PKCE)"| COG
    APIGW --> ROUTER
    APIGW --> IAR
    ROUTER --> PYC
    IAR --> PYC
    PYC -->|"IsAuthorized (fail closed)"| VP
    PYC -->|"decision-time reads<br/>(only for programManager)"| IDB
    ROUTER --> DB
    ROUTER --> OUTBOX
    OUTBOX -->|"same-txn publish, sweeper republish"| EB
    EB --> SQSC
    SQSC -->|"portal bridge"| APS
    APS --> PP
    IAR --> IDB
    AG -->|"MCP tool calls carry caller token"| APIGW
    ROUTER -.->|"future read (OM-PM-12 delta)"| D16
```

New: the PM workspace views, the nine `project_*`/`identity_*` tables and
columns, the `programAssignment` resource, the two Cognito groups, the Cedar
permit extensions, the three event types, and the MCP tool set. Existing and
untouched in structure: the portal app, API Gateway, Cognito/VP enforcement
path, the project-management router and outbox, the event bus, the AppSync
mechanism, the agent runtime.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `project-management` | Project ownership: nullable owner, unassigned queue, claim/assign/transfer with OCC-serialized concurrent claims, assignment history | TMF630 conventions on custom `customerProject`; new read collection `unassignedQueue`; new commands `claim`/`assign`/`transfer` (TMF630-style action sub-resources) | `project-management` |
| `project-management` | Rule-based auto-assignment at creation (ordered, fail-safe, API-maintained) | Custom `projectAssignmentRule` (admin/PGM CRUD, TMF630) | `project-management` |
| `project-management` | Task ownership defaults; recall / bypass / transfer with recorded actor+timestamp | Commands on custom `projectTask` (`recall`, `bypass`, `transfer`); status vocabulary extended (`bypassed`) | `project-management` |
| `project-management` | Handoff + closure checklist templates and per-project instances; item completion | Custom `projectChecklistTemplate` (+items), `projectChecklist`, `projectChecklistItem` (TMF630) | `project-management` |
| `project-management` | Execution-readiness gate (409 naming open mandatory items) and closure gate; closed-project mutation guard | Readiness command on `customerProject`; delivered close transition gated | `project-management` |
| `project-management` | Customer-acceptance capture, immutable archive, retrievable after closure | Custom `projectAcceptance` (read-only; mutations → 409) | `project-management` |
| `project-management` | Overdue-task derivation, per-role scoping; my-follow-ups aggregation | Computed read collections `overdueTask`, `myFollowUps` (TMF630 paging headers) | `project-management` |
| `project-management` | The three new events via `project_outbox`, same-transaction commit | TMF688 hub on the EventBridge bus | `project-management`, `event-hub` |
| `identity-access` | `program-manager` role, supervision assignments (admin-only), decision-time effect | TMF672-shaped role handling; new TMF630 `programAssignment` resource | `identity-access` |
| `identity-access` / Cedar | `internalReadOnly` cross-customer read visibility; deny-all mutations by absence of permits | Verified Permissions policy set (fail closed) | `identity-access` |
| `packages/py-common` | Decision-time supervision resolution in `policy.authorize` (backward compatible) | — | shared |
| `apps/project-portal` | PM workspace: queue, follow-ups, oversight, overdue, checklist panels, read-only mode; live updates | — | `project-portal` |
| `agents/project-status` | Follow-up / overdue answers scoped to the caller via MCP tools | MCP tools via AgentCore Gateway | `ai-agents` |

No new TMF API is introduced (proposal); every resource follows TMF630
conventions (`id`/`href`/`@type`, `offset`/`limit` + `X-Total-Count`/
`X-Result-Count`, `fields=`, `Idempotency-Key` on commands, TMF `Error`
schema, merge-patch where patchable).

### Key flows

**Flow 1 — Sync path with the concurrency failure: two PMs claim the same
project (exactly one winner).**

```mermaid
sequenceDiagram
    autonumber
    participant A as pm-1 (portal)
    participant B as pm-2 (portal)
    participant GW as API Gateway + Cognito JWT
    participant R as project-management router
    participant CX as py-common policy / Verified Permissions
    participant DB as Aurora DSQL (project_customer_project)
    participant OB as project_outbox
    participant BUS as EventBridge bus

    par concurrent claims
        A->>GW: POST /customerProject/proj-1/actions/claim<br/>Idempotency-Key k1
    and
        B->>GW: POST /customerProject/proj-1/actions/claim<br/>Idempotency-Key k2
    end
    GW->>R: authenticated calls (401 without token)
    R->>CX: authorize(claimProject, UnassignedQueue/ProjectRecord)
    Note over CX: fail closed: no decision → 503<br/>non-PM role → 403 (no queue disclosure)
    CX-->>R: ALLOW for both active PMs
    par OCC transactions (one small txn each)
        R->>DB: UPDATE … SET owner_user_id=pm-1<br/>WHERE id=proj-1 AND owner_user_id IS NULL
        DB-->>R: 1 row updated — winner
    and
        R->>DB: UPDATE … SET owner_user_id=pm-2<br/>WHERE id=proj-1 AND owner_user_id IS NULL
        DB-->>R: 40001/OC000 snapshot conflict
    end
    R->>DB: winner txn: INSERT project_assignment_history<br/>+ INSERT project_outbox row (same transaction)
    R->>BUS: publish CustomerProjectAssignmentChangeEvent<br/>(subject proj-1, correlationid)
    R-->>A: 200 — proj-1 owned by pm-1,<br/>removed from unassigned queue
    Note over B,DB: loser retries with jittered backoff (§8.4),<br/>re-evaluates: owner is set
    B->>GW: (retry of k2)
    GW->>R: claim attempt
    R-->>B: 409 TMF Error — already claimed
    Note over R: duplicate k1 replay → original 200,<br/>exactly one history row (idempotency)
```

**Flow 2 — Async path: accepted order creates the project; rule-based
auto-assignment is fail-safe.**

```mermaid
sequenceDiagram
    autonumber
    participant PO as product-ordering (order state event)
    participant SQS as SQS (order-feed consumer)
    participant PM as project-management handler
    participant DB as Aurora DSQL
    participant OB as project_outbox
    participant BUS as EventBridge bus
    participant PP as Project Portal (AppSync)

    PO->>SQS: ProductOrderStateChangeEvent (accepted)
    SQS->>PM: deliver (idempotent on event id)
    PM->>DB: txn 1: find-or-create project<br/>+ instantiate checklist instances<br/>+ INSERT CustomerProjectCreateEvent (outbox)
    DB-->>PM: committed — project exists, owner NULL
    Note over PM: creation is now safe: any rule<br/>failure below MUST NOT roll this back
    PM->>DB: read project_assignment_rule (ordered)
    alt first match target is an active PM
        PM->>DB: txn 2: conditional assign (owner IS NULL)<br/>+ history row + AssignmentChangeEvent (outbox)
        PM->>BUS: publish CustomerProjectAssignmentChangeEvent
        BUS-->>PP: live: project shows owner, never in queue
    else no match / target deactivated / lookup error
        PM->>PM: log + metric assignment_rule_skipped(reason)
        Note over PM,DB: project stays unassigned,<br/>appears in the unassigned queue —<br/>spec: assignment never blocks creation
        BUS-->>PP: live: CustomerProjectCreateEvent → queue view lists it
    end
```

**Flow 3 — Checklist gate: refusal names the open items, completion clears
it.**

```mermaid
sequenceDiagram
    autonumber
    participant U as pm-1 (portal)
    participant R as project-management router
    participant CX as Cedar (manageProjectAssignment)
    participant DB as Aurora DSQL
    participant BUS as EventBridge bus
    participant PP as Project Portal (live)

    U->>R: POST /customerProject/proj-1/readyForExecution
    R->>CX: authorize — project PM / supervising PGM / admin
    R->>DB: txn: load project (state=active?)<br/>COUNT open mandatory handoff items
    alt open mandatory items exist
        DB-->>R: 2 open mandatory items
        R-->>U: 409 TMF Error naming item ids + labels<br/>(no event published — rejected command)
        U->>PP: gate feedback: open items shown by name
    else all mandatory complete
        DB-->>R: 0 open
        R->>DB: txn: SET execution_readiness='ready'<br/>(+ history of the transition if any)
        R-->>U: 200 — readiness reported as ready for execution
    end
    Note over U,PP: meanwhile, completing the last mandatory item:
    U->>R: POST /projectChecklistItem/ci-1/actions/complete
    R->>CX: authorize
    R->>DB: txn: item → complete (actor, timestamp)<br/>+ ProjectChecklistStateChangeEvent (outbox)
    R->>BUS: publish (subject = proj-1's checklist)
    BUS-->>PP: live: gate indication clears,<br/>ready-for-execution action becomes available
```

**Flow 4 — Closure gate and immutable acceptance.**

```mermaid
sequenceDiagram
    autonumber
    participant U as pm-1 (portal)
    participant R as project-management router
    participant DB as Aurora DSQL
    participant BUS as EventBridge bus

    U->>R: complete closure item customerAcceptance<br/>(evidence ref ev-1)
    R->>DB: txn: item → complete<br/>+ INSERT project_customer_acceptance<br/>(actor pm-1, ts, ev-1; append-only)<br/>+ ProjectChecklistStateChangeEvent
    Note over R,DB: no UPDATE/DELETE path exists;<br/>alter/delete attempts → 409 immutableRecord
    U->>R: close project proj-1
    R->>DB: txn: COUNT open mandatory closure items
    alt open mandatory closure items
        R-->>U: 409 naming the open items; proj-1 stays open
    else all complete
        R->>DB: txn: state → closed<br/>+ CustomerProjectStateChangeEvent (delivered event)
        R-->>U: 200 — state closed
    end
    Note over U,DB: any further mutation of proj-1<br/>(assignment, task action, checklist, readiness)<br/>→ 409; acceptance record stays retrievable
    BUS-->>U: portal updates live
```

### Events

Produced (all via `project_outbox`, same-transaction commit, CloudEvents 1.0,
`source = urn:galaxy:project-management`, populated `correlationid`, `orderid`
where the project's originating order is known; republished by the existing
sweeper if publication fails):

| CloudEvents `type` | Subject | Producer | Consumers | Purpose |
|---|---|---|---|---|
| `galaxy.project-management.CustomerProjectAssignmentChangeEvent` | project id | project-management (claim / assign / transfer / rule-based assign) | portal live queue + oversight views; #17 notifications (future, subscribes independently) | ownership changed: new owner, actor, mode, previous owner |
| `galaxy.project-management.ProjectTaskAssignmentChangeEvent` | task id | project-management (task assign/reassign/transfer/recall) | portal my-follow-ups live view; #17 (future) | task owner changed — recall reports the task open + unassigned |
| `galaxy.project-management.ProjectChecklistStateChangeEvent` | the project's checklist id | project-management (item completion; gate-relevant state changes) | portal checklists + gate indication; #17 (future) | item state change with completing actor + timestamp |

Consumed: nothing new — the component's existing order-state feed is
unchanged. Rejected commands (400/403/409) publish nothing (spec scenario).
Rejected-alternative: a generic readiness event — none of the three types
covers it and the delta adds none; the portal refetches the project on
checklist events (Risk section).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| Projects (incl. `owner_user_id`, `execution_readiness`), assignment history, assignment rules, tasks (incl. `bypassed`), task-action log, checklist templates/instances/items, acceptance archive | `project-management` | New/extended `project_*` tables in the shared DSQL cluster; component-prefixed per convention |
| Supervision assignments (`identity_program_assignment`), roles/groups, user-status mirror | `identity-access` | Decision-time source of truth; read by the shared policy helper (ADR-0024), never by project-management handlers except target validation via the mirror pattern noted in Integration |
| Order state, product specs | `product-ordering`, `product-catalog` | Referenced only (existing feed); no backfill |
| Documents, required-document config + status surface | #16 `add-project-documents-and-notes` | Read-only seam reserved (D13); acceptance evidence refs point at #16 document ids |

**Projections / read models (computed at read time, never materialized):**
`unassignedQueue` (projects with `owner_user_id IS NULL`), `overdueTask`
(predicate D8, per-role scoping), `myFollowUps` (D9 aggregation),
checklist gate counts (inside the gate transaction only). None has a write
path or a staleness window.

### Integration

- **External systems:** none touched; no simulators required (proposal).
- **Internal transports:** all new commands are sync REST with
  `Idempotency-Key` (the async variant is the event stream consumers observe
  — proposal assumption, consistent with §8.2 in that both entry styles exist
  at the component level: commands sync, effects async via events). The
  order-feed consumer is the existing async entry for project creation.
- **Auth:** Cognito JWT on every endpoint (401 without); Cedar decisions
  fail closed (503 without a decision). Agent/MCP tool calls carry the
  caller's token — no service-account bypass for ownership-sensitive actions.
- **Identity target validation:** assignment targets are validated against
  the identity-access user-status/role mirror using the shared decision-time
  read pattern (ADR-0024); any lookup failure fails safe to "unassigned"
  (D3), never to "assigned".
- **#16 seam:** `documentRequirementStatus` is consumed only by a future
  OM-PM-12 delta through the reserved `document_type_binding` (D13); if
  consumed, its 503 (product-ordering outage) must fail the gate closed.

### Agents and MCP

New/extended MCP tools on the project-management AgentCore Gateway surface
(all operate as the calling user; the policy service decides every one):

| MCP tool | Backing operation | Used by |
|---|---|---|
| `getUnassignedQueue` | queue read | project-status agent (PM community questions) |
| `claimProject` / `assignProject` / `transferProject` | assignment commands | project-status agent (PGM/admin flows) |
| `recallTask` / `bypassTask` / `transferTask` | task-action commands | project-status agent |
| `completeChecklistItem` | checklist completion | project-status agent |
| `markProjectReadyForExecution` / `closeProject` | gated transitions | project-status agent |
| `getOverdueTasks` / `getMyFollowUps` | computed reads | project-status agent (follow-up/overdue answers) |

The **project-status agent** answers "what do I need to act on?" and "what is
overdue?" using the computed reads, scoped by the caller's own token — an
agent can never see another user's follow-ups or another PM's overdue tasks,
because the same Cedar scoping applies to tool calls. Evals must cover:
out-of-scope follow-up questions refused, bypass without reason rejected,
gate refusal reported with named items, and no side-effecting tool invoked
for read-only-role callers (permission model in `identity-access`, §2.5).
BYO model profiles (`reasoning`/`fast`) as delivered; no model pinned here.

### Security

Trust boundaries and enforcement (input for the security reviewer's STRIDE
model):

- **Boundary 1 — internet → API Gateway:** Cognito JWT required everywhere
  (delivered); new endpoints inherit it. 401/403/409/400 all TMF `Error`.
- **Authorization (Verified Permissions, fail closed):** claim permitted for
  any active PM (queue resource type, ADR-0024 §5); ownership-sensitive
  commands under `manageProjectAssignment` (owner-or-supervisor-or-admin,
  with `targetOwner`/`targetCustomer` resolved from the loaded row); PGM
  supervision resolved at decision time (ADR-0024 §3–4) — unassignment
  denies on the next request; `internalReadOnly` reads anywhere, mutates
  nowhere (ADR-0024 §6 — deny by absence of permits).
- **Concurrency integrity:** the conditional update is the invariant; a
  forged/stale claim cannot overwrite an owner (WHERE clause), and OCC
  serialization prevents lost updates.
- **Gate integrity:** readiness/closure counts are read inside the gate
  transaction — no check-then-act window between counting and transitioning.
- **Immutability:** acceptance archive has no mutation code path or route;
  checklist history rows are append-only (completions never overwritten).
- **Input validation:** bypass reason non-empty (400); assignment target
  must resolve to an active PM (400); evidence ref validated as a string
  reference (no URL fetch in this change — #16 owns document access).
- **Prompt injection (§2.5):** agent tool outputs (task titles, reasons,
  evidence refs) are untrusted content; the agent renders, never executes.
- **Secrets/data classification:** no new secrets. Data touched: user ids,
  project metadata, actor names in history — internal business data, no PII
  beyond actor identity; events and step-free handler logs carry correlation
  ids, never tokens. SSRF guard not engaged (no outbound calls).
- **Audit:** assignment/supervision changes are audited through the
  delivered identity-access audit for supervision resources and through the
  per-change history tables here; the full entity audit trail is #18.

### NFRs

- **Latency (sync APIs):** p95 ≤ 500 ms for assignment/task/checklist
  commands (one small DSQL transaction + one Cedar decision); p95 ≤ 800 ms
  for the computed reads (`overdueTask`, `myFollowUps` — a few indexed
  queries). OCC retry adds at most the jittered backoff budget on contention,
  which is human-speed in the showcase.
- **Showcase volumes:** hundreds of projects, low thousands of tasks, a
  dozen PMs/PGMs, tens of concurrent viewers — every new query is an indexed
  DSQL scan at this scale; no pagination surprises (TMF paging headers).
- **Availability:** inherits DSQL/EventBridge/VP multi-AZ availability; the
  policy service failing closed means an outage denies (503) rather than
  leaks — unchanged from delivered behavior.
- **Idle cost:** **near zero — no new hourly-charged service.** No new
  Lambdas (routes join the existing router), no new queues, buckets,
  schedulers or streams; the new tables/indexes share the existing DSQL
  cluster; Cedar/VP calls are the existing per-request pattern (the PGM-only
  extra supervision read is per-request, not standing). The only standing
  cost delta is DSQL storage for the new rows — negligible.
- **Live-update latency:** portal views within a few seconds (existing
  AppSync Events path, delivered requirement).

### AWS fit

Confirmed against AGENTS.md §7: **us-east-2** only (all new resources are
regional Lambda-route/DSQL/Cedar extensions in the existing stacks); **no
VPC/NAT** (DSQL via the IAM connector pattern, as delivered); **Free-plan
compatible** (no MSK/Kinesis/Neptune/MemoryDB; no new service at all —
EventBridge, SQS, DSQL, Verified Permissions, Cognito, AppSync are already
in use); **no cross-Region** features; **no Lambda@Edge/StackSets**; no
hourly-charged service added (see NFRs — idle cost near zero, so no cost
ADR is required); tagging applies to any new resource (none beyond table
columns). IAM: no new execution roles expected (routes reuse the router
role; the DSQL grants extend the delivered component grant — cdk-nag clean,
verified by the devops deploy).

## For detailed design

Questions the technical designer must answer (contracts, DDL, handlers, UI,
IAM, error model):

1. **Migration DDL + numbering:** exact DSQL statements for `owner` nullable
   and the status CHECK extension on `project_task` (verify
   `ALTER TABLE … DROP NOT NULL` / constraint drop-and-re-add against the
   local DSQL test setup; fallback per Risks), the two new
   `project_customer_project` columns, and the nine new tables with all
   `CREATE INDEX ASYNC` files — one statement per file; migration file
   numbering agreed with the factory (parallel-wave red-flag).
2. **Contract shapes:** resource/endpoint names and payloads for
   `unassignedQueue`, the claim/assign/transfer commands, task
   recall/bypass/transfer, `projectAssignmentRule`, checklist
   template/item resources, the readiness and close-gate 409 error bodies
   (exact `code`/`reason` carrying the open item ids + labels),
   `overdueTask`, `myFollowUps`, `projectAcceptance`, and identity-access
   `programAssignment`; the three AsyncAPI channels with payload schemas
   linked to the OpenAPI resources; Redocly-clean.
3. **OCC claim implementation:** the exact conditional-update SQL per mode
   (claim/assign/transfer), the retry budget and jitter (§8.4), and how the
   409 loser path distinguishes "already claimed" from other state conflicts.
4. **Recall event payload:** pin the single
   `ProjectTaskAssignmentChangeEvent` payload (owner null + status open +
   actor) so the one-event interpretation is testable.
5. **Gate transaction details:** where the closed-project guard sits relative
   to the Cedar decision; the readiness transition's audit/history row (if
   any); idempotency semantics of `readyForExecution` and `close`.
6. **Rule evaluation service:** the shared creation-path function signature
   used by both the order-feed consumer and manual creation; the
   `assignment_rule_skipped` metric name/dimensions; target-validation read
   (mirror table vs component read-forward — pick one, justify).
7. **Py-common policy change:** the exact `supervisedPMs`/`assignedCustomers`
   union context keys and the backward-compatibility test guard (ADR-0024).
8. **AppSync channel naming** for the new live updates (per-project
   assignment/checklist channels; per-user follow-up channel) and the portal
   cache-invalidation map per event.
9. **Portal route map + role gating:** routes for queue / follow-ups /
   oversight / overdue, the read-only rendering mode's control-hiding list,
   and `data-testid` conventions for the gate feedback UI.
10. **MCP tool definitions** (input schemas, auth propagation) and the
    project-status agent eval cases listed under Agents and MCP.
11. **Seed/demo data:** demo checklist templates (handoff + closure incl.
    the `customerAcceptance` item), demo assignment rules, and demo
    supervision assignments — via the delivered seeding mechanism, not
    hard-coded.

## Detailed design

_(Owned by the technical designer — left intentionally empty.)_