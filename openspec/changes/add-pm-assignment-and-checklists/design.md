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
  no redeploy. *(LLD amendment, TM-3/m-1655: program-manager maintenance is
  **scoped** — a PGM may only create/update/delete rules whose customer is
  covered by its supervised PMs' assignments and whose target is a supervised
  PM; admins stay unscoped. Audit mechanism pinned per TM-5/m-1657. See
  Detailed design › Workflows › Rule maintenance scoping.)* The creation
  handler (both the order-feed consumer and manual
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

_Owned by the technical designer. Written against the HLD above, ADR-0024,
AGENTS.md §8.1/§8.2/§8.4/§8.6 and the delivered project-management /
identity-access code. Every "For detailed design" question (1–11) is answered
in the subsection marked with it; the mapping table closes the section._

### Migration range note (build-stage allocation)

The factory allocated this change `services/project-management/migrations/`
numbers **0029–0038** (hld-3 allocation; red-flag m-1530). **That range is
too small for the required content**: DSQL needs **one DDL statement per
migration file** (`galaxy_common.db.migrate` executes each file in its own
transaction; DSQL rule 9), and this change needs **21 statements** — 3 ALTERs
on delivered tables, 8 new tables, 10 `CREATE INDEX ASYNC` files (plus 1
optional CHECK-constraint file, see Data model). A board challenge to the
factory asks for the range to grow (suggested **0029–0059**); #16/#18/#20
stack after it. The design below therefore specifies the migrations as
**logical units M01–M21 in strict order**; physical numbering starts at 0029
and follows the factory's final allocation. Build must confirm the allocation
before writing files (same rule as delivered changes). `identity-access`
migrations are a separate directory and numbering (next free: 0013/0014) and
are unaffected by this range.

### Contracts

Three files change, all **strictly additive** (the parallel-wave rule, m-1466
decision 1). `contracts/openapi/project-management.yaml` carries four
concurrent editors (#16 documents, #18 audit, #20 appointments flow-back);
every edit here was re-read-then-inserted against the live working tree and
verified additive (no delivered or other-change operation, schema, tag or path
was modified or removed). Version stacking on the shared file: #16's
uncommitted working tree bumped `info.version` to 1.2.0; this change stacks
**1.3.0** (a board `decision` records the stacking so #18/#20 chain after).

**`contracts/openapi/project-management.yaml` (1.1.0 delivered → 1.3.0 here):**

New paths (all under `/tmf-api/projectManagement/v5`, tags `projectAssignment`
/ `projectChecklist` / `pmWorkspace`; every operation: `X-Correlation-Id`,
TMF `Error` responses, examples; every command: required `Idempotency-Key`):

| Operation | Path | Method | Notes |
|---|---|---|---|
| `listUnassignedQueue` | `/unassignedQueue` | GET | Page of owner-less `customerProject` (FIFO by createdDate); `UnassignedQueue` Cedar permit (PM/PGM/admin), 403 otherwise, 401 without token |
| `claimCustomerProject` | `/customerProject/{id}/claim` | POST | Claim by the caller; OCC-conditional (exactly one winner); loser 409 `AlreadyClaimed` |
| `assignCustomerProject` | `/customerProject/{id}/assign` | POST | Body `{targetOwner}` (closed); manual assign by PGM (in scope) / admin |
| `transferCustomerProject` | `/customerProject/{id}/transfer` | POST | Body `{targetOwner}` (closed); owner-initiated or PGM/admin |
| `markProjectReadyForExecution` | `/customerProject/{id}/readyForExecution` | POST | Readiness gate; 409 `OpenMandatoryChecklistItems` + `openItems[]` (TMF `Error` extension, `GateConflictError`) |
| `list/create/get/patch/deleteProjectAssignmentRule` | `/projectAssignmentRule[/{id}]` | GET/POST/PATCH/DELETE | Admin + PGM maintenance; rules are DSQL data — effective for subsequent projects, no redeploy |
| `recallProjectTask` | `/projectTask/{id}/recall` | POST | open/inProgress → open + owner null; final state 409 `TaskFinalState` |
| `bypassProjectTask` | `/projectTask/{id}/bypass` | POST | Body `{reason}` required (400 `BypassReasonRequired` without); → `bypassed`; excluded from open/overdue counts |
| `transferProjectTask` | `/projectTask/{id}/transfer` | POST | Body `{targetOwner}` (active user, else 400 `InvalidTarget`) |
| `list/create/get/patch/deleteProjectChecklistTemplate` | `/projectChecklistTemplate[/{id}]` | GET/POST/PATCH/DELETE | Admin + PGM; items inline on create, immutable after; DELETE 409 `TemplateInUse` once instantiated |
| `list/getProjectChecklist` | `/projectChecklist[/{id}]` | GET | Instances (one per project per kind), filter `customerProjectId`, `kind` |
| `list/getProjectChecklistItem` | `/projectChecklistItem[/{id}]` | GET | Filter `projectChecklistId`, `state` |
| `completeProjectChecklistItem` | `/projectChecklistItem/{id}/complete` | POST | Body `{evidenceReference}` (optional; captured only for the reserved `customerAcceptance` item); completing a complete item is an idempotent 200 no-op (no second event) |
| `list/getProjectAcceptance` | `/projectAcceptance[/{id}]` | GET | Filter `customerProjectId`; retrievable after closure |
| `patch/deleteProjectAcceptance` | `/projectAcceptance/{id}` | PATCH/DELETE | **Always 409 `ImmutableRecord`** — declared so the spec scenario is contract-testable |
| `listOverdueTask` | `/overdueTask` | GET | Computed, caller-scoped; entries carry task, project, owner, dueDate, `daysPastDue` |
| `listMyFollowUps` | `/myFollowUps` | GET | Computed aggregate `{projects[], tasks[], checklistItems[]}` for the caller; per-user cardinality is small — no paging (documented deviation) |

Schema changes (additive or relaxation only):

- `CustomerProject` gains **`ownerUserId`** (`[string, null]`, readOnly —
  only the commands change it) and **`executionReadiness`** (`pending |
  ready`); both added to `CustomerProjectFields`.
- `CustomerProjectCreate` gains optional **`handoffTemplateId`** /
  **`closureTemplateId`** (manual-path template selection; the order-feed
  path and omission select the default active template — Data model ›
  Templates).
- `ProjectTask.owner` **relaxed** to `[string, null]` and dropped from
  `required` (a task on an unassigned project has no owner); `ProjectTask.status`
  enum gains **`bypassed`** (terminal, like `completed`); `ProjectTaskCreate`
  drops `owner` from `required` (default = the project's current owner). The
  relaxation is non-breaking for clients that always send `owner`; the enum
  extension is additive for consumers.
- `TaskStatusFilter` enum gains `bypassed`.
- `patchCustomerProject` (delivered) gains a documented behaviour note only:
  `state → closed` is gated by the closure checklist (409
  `OpenMandatoryClosureItems` + `openItems[]`), and its 409 response is
  overridden at operation level with the gate example (`GateConflictError`
  supersedes `Error` — an `allOf`, still valid where `Error` was).
- New schemas: `ProjectAssignmentCommand`, `ProjectTaskTransferCommand`,
  `ProjectTaskBypassCommand`, `ProjectChecklistItemCompleteCommand`,
  `ProjectChecklistTemplate(+Create/Patch/Item/ItemCreate/Collection)`,
  `ProjectChecklist(+Collection)`, `ProjectChecklistItem(+Collection)`,
  `ProjectAcceptance(+Collection)`, `ProjectAssignmentRule(+Create/Patch/Collection)`,
  `OverdueTask(+Collection)`, `MyFollowUps(+Project/Task/ChecklistItem entries)`,
  `GateConflictError`, `OpenChecklistItem`.
- New parameters/headers follow the delivered set (`CorrelationId`,
  `IdempotencyKey`, `Offset`, `Limit`, paging headers reused as-is).

**`contracts/openapi/identity-access.yaml` (1.0.0 → 1.1.0):** new
`programAssignment` resource (tag `programAssignment`): `GET /programAssignment`
(filter `programManager` / `projectManager`, paging), `POST` (create; body
`{programManager: {id}, projectManager: {id}}`, `Idempotency-Key`, admin-only,
audited), `GET /programAssignment/{id}`, `DELETE /programAssignment/{id}`
(`Idempotency-Key`, admin-only — unassignment revokes oversight on the next
decision). Schemas `ProgramAssignment(+Create/Collection)` mirror
`CustomerAssignment` (Reference-typed sides, `assignedAt`). The two new roles
(`programManager`, `internalReadOnly`) are **data** seeded through the
delivered `/role` resource — no contract change for them.

**`contracts/asyncapi/project-management.yaml` (1.1.0 → 1.2.0):** info text
"exactly seven event types" → ten; three new channels + messages + publish
operations following the delivered CloudEvents pattern (envelope per
`event-hub.yaml`, `data.eventId` = envelope `id`, same-transaction outbox,
sweeper republish, consumer dedupe):

| Channel | `type` | `subject` | Payload (`data.event`) |
|---|---|---|---|
| `customerProjectAssignmentChange` | `galaxy.project-management.CustomerProjectAssignmentChangeEvent` | project id | `{customerProjectId, customerExternalId, assignment: {previousOwnerUserId?, ownerUserId, mode: claim\|assign\|transfer\|rule, actorUserId, assignedAt}}` |
| `projectTaskAssignmentChange` | `galaxy.project-management.ProjectTaskAssignmentChangeEvent` | task id | `{projectTaskId, customerProjectId, action: assigned\|reassigned\|transferred\|recalled, previousOwnerUserId?, ownerUserId?, status?, actorUserId, changedAt}` — recall carries `ownerUserId: null` + `status: "open"` + `action: "recalled"` (pinned default, board m-1529) |
| `projectChecklistStateChange` | `galaxy.project-management.ProjectChecklistStateChangeEvent` | the project's checklist id | `{projectChecklistId, customerProjectId, kind, projectChecklistItemId, state: "complete", completedByUserId, completedAt}` |

`correlationid` populated on all three; `orderid` present where the project's
originating order is known (optional member, delivered precedent). Rejected
commands publish nothing (spec scenario). Bodies are inline component schemas
linked to the OpenAPI resources where a full resource is carried, per the
delivered file's pattern.

**Versioning notes:** minor bumps only (additive); no breaking change;
generated clients (`packages/api-clients`) regenerate from the new contracts
at build; Schemathesis contract tests cover every new operation.

### Data model

DSQL rules per the `galaxy-dsql` skill and AGENTS.md §8.4: UUID PKs
(`gen_random_uuid()`), typed columns for everything filtered/sorted, enums as
`text` + `CHECK` (no `CREATE TYPE`), `CREATE INDEX ASYNC`, one DDL statement
per migration file, parameterized SQL only. DSQL `ALTER TABLE` support was
verified against the current user guide (`alter-table-syntax-support`):
`ADD COLUMN` (multiple actions per statement are one DDL action list),
`ALTER COLUMN … DROP NOT NULL`, `DROP CONSTRAINT` and
`ADD CONSTRAINT … CHECK … NOT VALID` are all supported; `NOT VALID` CHECKs
apply immediately to new/updated rows (existing rows need no revalidation —
the new status enum is a superset of delivered values). Build verifies the
three ALTERs on the local DSQL test setup before merge (HLD Risk); the
fallback (additive `owner_user_id` superseding task `owner`) is **not** needed
unless an ALTER form is rejected there.

#### M01–M21 — `services/project-management/migrations/` (numbering per the range note)

**M01 — project ownership + readiness columns** (one ALTER, two actions):

```sql
-- M01: ownership (nullable; the OCC-conditional claim key) and execution
-- readiness (new typed attribute; delivered state enum untouched — D6).
ALTER TABLE project_customer_project
  ADD COLUMN owner_user_id text,
  ADD COLUMN execution_readiness text NOT NULL DEFAULT 'pending';
```

`owner_user_id` holds the Cognito `sub` (text, same convention as
`project_task.owner` and `identity_user.user_id`; no cross-component FK).
The `pending | ready` enum is enforced at the domain layer (the only writer is
the `readyForExecution` command; the attribute is not patchable). If the final
allocation grants an extra number, add the convention CHECK as **M21** (optional):
`ALTER TABLE project_customer_project ADD CONSTRAINT ck_project_customer_project_readiness CHECK (execution_readiness IN ('pending','ready')) NOT VALID;`

**M02 — task status CHECK drop** (prerequisite for M03):

```sql
ALTER TABLE project_task DROP CONSTRAINT ck_project_task_status;
```

**M03 — task owner nullable + status enum extension** (one ALTER, two actions):

```sql
ALTER TABLE project_task
  ALTER COLUMN owner DROP NOT NULL,
  ADD CONSTRAINT ck_project_task_status
    CHECK (status IN ('open', 'inProgress', 'completed', 'bypassed')) NOT VALID;
```

**M04 — `project_assignment_history`** (append-only; D1):

```sql
CREATE TABLE project_assignment_history (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id  uuid NOT NULL REFERENCES project_customer_project(id),
  previous_owner_user_id text,               -- null when the project was unassigned
  owner_user_id        text NOT NULL,        -- the new owner (every mode sets one)
  mode                 text NOT NULL CHECK (mode IN ('claim', 'assign', 'transfer', 'rule')),
  actor_user_id        text NOT NULL,
  acted_at             timestamptz NOT NULL DEFAULT now()
);
```

**M05 — `project_assignment_rule`** (D3; unique priority = deterministic first-match order):

```sql
CREATE TABLE project_assignment_rule (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  priority             integer NOT NULL,
  customer_external_id text NOT NULL,        -- typed condition key (promotion rule)
  target_user_id       text NOT NULL,        -- the PM a matching project is assigned to
  active               boolean NOT NULL DEFAULT true,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_assignment_rule_priority UNIQUE (priority)
);
```

The condition grammar stays deliberately minimal (proposal assumption): one
required typed column `customer_external_id`; future attributes are additive
typed columns, never `jsonb` predicates (jsonb is not indexable and the
grammar is not a query engine).

**M06 — `project_task_action`** (append-only action log; D4):

```sql
CREATE TABLE project_task_action (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  project_task_id uuid NOT NULL REFERENCES project_task(id),
  action          text NOT NULL CHECK (action IN ('recall', 'bypass', 'transfer')),
  actor_user_id   text NOT NULL,
  reason          text,                      -- mandatory for bypass (domain-checked)
  previous_owner  text,
  new_owner       text,
  acted_at        timestamptz NOT NULL DEFAULT now()
);
```

**M07 — `project_checklist_template`** (D5):

```sql
CREATE TABLE project_checklist_template (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind       text NOT NULL CHECK (kind IN ('handoff', 'closure')),
  name       text NOT NULL,
  priority   integer NOT NULL DEFAULT 0,     -- default-template selection tie-break
  active     boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
```

**M08 — `project_checklist_template_item`** (items immutable after create):

```sql
CREATE TABLE project_checklist_template_item (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  template_id           uuid NOT NULL REFERENCES project_checklist_template(id),
  label                 text NOT NULL,
  mandatory             boolean NOT NULL DEFAULT false,
  item_key              text,                -- reserved semantic key, e.g. 'customerAcceptance' (D7)
  default_owner_user_id text,                -- optional item owner for follow-ups
  document_type_binding text,                -- RESERVED seam for #16 (D13); unused in this change
  position              integer NOT NULL DEFAULT 0
);
```

`document_type_binding` exists only in the schema (never read here); if the
m-1527 answer flips to "consume now", the gate handler reads
`documentRequirementStatus` for bound items (fail-closed: a 503 from #16's
surface fails the gate) with **no schema churn**.

**M09 — `project_checklist`** (one per project per kind; unique index M17 doubles as the lookup):

```sql
CREATE TABLE project_checklist (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  kind                text NOT NULL CHECK (kind IN ('handoff', 'closure')),
  template_id         uuid REFERENCES project_checklist_template(id),
  created_at          timestamptz NOT NULL DEFAULT now()
);
```

**M10 — `project_checklist_item`** (state `open | complete`; completed rows are never overwritten — completions are append-only in effect):

```sql
CREATE TABLE project_checklist_item (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  project_checklist_id uuid NOT NULL REFERENCES project_checklist(id),
  template_item_id     uuid REFERENCES project_checklist_template_item(id),
  item_key             text,                 -- copied from the template item at instantiation
  label                text NOT NULL,        -- copied (template edits never touch instances — D5)
  mandatory            boolean NOT NULL DEFAULT false,
  state                text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'complete')),
  assigned_to_user_id  text,                 -- optional item owner (follow-ups)
  completed_by_user_id text,
  completed_at         timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now()
);
```

**M11 — `project_customer_acceptance`** (D7; **no UPDATE/DELETE code path exists** — the unique index is the one-per-project invariant):

```sql
CREATE TABLE project_customer_acceptance (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  accepted_by_user_id text NOT NULL,
  accepted_at         timestamptz NOT NULL DEFAULT now(),
  evidence_reference  text                   -- a document reference (#16 ids); never fetched here
);
```

**M12–M21 — `CREATE INDEX ASYNC`** (every new filter/sort path; one file each):

```sql
-- M12: the unassigned queue (partial index on the claim pool; FIFO sort).
CREATE INDEX ASYNC idx_project_customer_project_unassigned
  ON project_customer_project (created_at) WHERE owner_user_id IS NULL;
-- M13: overdue derivation (status filter + due-date range, D8).
CREATE INDEX ASYNC idx_project_task_status_due ON project_task (status, due_date);
-- M14: my-follow-ups task query (owner + open/inProgress, D9).
CREATE INDEX ASYNC idx_project_task_owner_status ON project_task (owner, status);
-- M15: assignment history by project.
CREATE INDEX ASYNC idx_project_assignment_history_project
  ON project_assignment_history (customer_project_id);
-- M16: rule evaluation (active rules in priority order).
CREATE INDEX ASYNC idx_project_assignment_rule_active
  ON project_assignment_rule (active, priority);
-- M17: one checklist per project per kind (instantiation invariant + lookup).
CREATE UNIQUE INDEX ASYNC uq_project_checklist_project_kind
  ON project_checklist (customer_project_id, kind);
-- M18: gate counts and item listing by checklist.
CREATE INDEX ASYNC idx_project_checklist_item_checklist
  ON project_checklist_item (project_checklist_id);
-- M19: my-follow-ups checklist-item query (assignee + not complete).
CREATE INDEX ASYNC idx_project_checklist_item_assignee
  ON project_checklist_item (assigned_to_user_id, state);
-- M20: task-action log by task.
CREATE INDEX ASYNC idx_project_task_action_task ON project_task_action (project_task_id);
-- M21: acceptance archive — unique per project (also its lookup) + the optional
--      readiness CHECK when the allocation allows (either form occupies 0039+).
CREATE UNIQUE INDEX ASYNC uq_project_customer_acceptance_project
  ON project_customer_acceptance (customer_project_id);
```

Statement-order note: M12's partial-index predicate (`owner_user_id IS NULL`)
requires M01 to have applied; the runner applies files in version order, so
the physical numbering must keep M01 < M12 (the range note's logical order
guarantees it). The delivered partial unique index (0009) proves DSQL partial
indexes are supported (DSQL ≥ 2026-10); build verifies the `WHERE` form on
the local setup like the other ALTERs.

#### Templates → instances (selection rule)

Project creation (both the order-feed consumer and manual create, one shared
service function) instantiates checklists in the **creation transaction**:
for each kind, the selected template — explicit `handoffTemplateId` /
`closureTemplateId` (manual path) or, when absent, the **default**: the single
active template of that kind, or the lowest `priority` when several are active;
no active template → no instance of that kind (a gate with no items passes
trivially — no open mandatory items). Items are copied (label, mandatory,
item_key, default owner) so template edits never mutate instances (D5). The
unique index (M17) makes a redelivered creation event a no-op (23505 →
re-read the committed instance).

#### `identity-access` migrations (separate directory; next numbers 0013/0014)

```sql
-- 0013_identity_program_assignment.sql — supervision assignments (ADR-0024 D2):
-- one row per (program manager, supervised PM) pair; decision-time source of
-- truth read by the shared policy helper.
CREATE TABLE identity_program_assignment (
  id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  program_manager_user_id text NOT NULL,     -- Cognito sub (the program manager)
  project_manager_user_id text NOT NULL,     -- Cognito sub (the supervised PM)
  assigned_at            timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_identity_program_assignment
    UNIQUE (program_manager_user_id, project_manager_user_id)
);
-- 0014_idx_identity_program_assignment_pgm.sql — the helper's decision-time read.
CREATE INDEX ASYNC idx_identity_program_assignment_pgm
  ON identity_program_assignment (program_manager_user_id);
```

No FK to `identity_user` (the delivered `identity_customer_assignment` sets no
FK either; target existence/role is validated by the handler through the
shared directory helper, below).

#### DynamoDB

**No new DynamoDB tables.** Idempotency rides the shared principal-scoped
`IdempotencyGateway` on `galaxy-idempotency` (the delivered five-verb grant —
`GetItem/PutItem/UpdateItem/ConditionCheckItem/DeleteItem`, board m-0928
lesson); event dedupe rides the delivered `GALAXY_DEDUPE_TABLE`. No callback
correlation table exists (this change has no inbound callbacks).

#### OCC hot spots and retry strategy

| Hot spot | Contention | Strategy |
|---|---|---|
| `project_customer_project` row (claim storm) | N PMs claim one project | Conditional `UPDATE … WHERE owner_user_id IS NULL` **is** the invariant; `40001`/`OC000` → whole-transaction retry, jittered backoff, max 5 attempts (§8.4 / `galaxy_common.db.transaction`); the loser re-evaluates and returns 409 `AlreadyClaimed`. Human-speed in the showcase; bounded by design (HLD Risk). |
| Same row (concurrent claim + assign/transfer) | Mixed commands race | Assign/transfer conditions carry the `previousOwner` read in the same transaction (`owner IS NULL` or `owner = :previousOwner`) + `state = 'active'`; a conflict → retry → re-read → retry or 409 `StateConflict`. Exactly-one-winner holds for claims by construction; assign/transfer are last-writer-wins under serialization with re-evaluation. |
| `project_checklist_item` row (two users complete one item) | Double completion | Same OCC retry; the retry sees `complete` → idempotent 200 no-op, **no second event** (events ride the actual transition). |
| `project_checklist` insert (redelivered creation event) | Duplicate instantiation | Unique index (M17): 23505 → re-read the committed instance (delivered find-or-create pattern). |
| Gate transactions | Count-then-transition | The count runs **inside** the gate transaction (no check-then-act window — D6); a concurrent completion commits before or after, the count reflects the committed state. |

Exhausted OCC retries map to TMF 503 `ServiceUnavailable` (delivered mapping),
never to a partial write.

### Workflows and transactions

**No durable functions in this change.** The HLD Context pins project-management
as plain Lambdas on the existing router — no plan-item machinery lives here
(AGENTS.md §2.2 puts durable executions in orchestration only). Therefore
there are no durable steps, `wait_for_callback`s, jeopardy timers, PONRs,
compensation sagas, 1-year rollover guards or qualified-alias invocations to
design; the Durable Functions SDK is not touched. What follows is the
transaction-level equivalent: every command is **one small DSQL transaction**
(+ the shared idempotency record), and every event rides the same-transaction
outbox (D10).

**Common command envelope** (every ownership/task/checklist command):

1. Authenticate (delivered `tmf_handler`; 401 without a valid token).
2. Require `Idempotency-Key` (400 `MissingIdempotencyKey` without — delivered
   rule); the shared `IdempotencyGateway` replays the original result for a
   duplicate key **without re-running the transaction** (no second history
   row, no second event).
3. Load the target row (404 `NotFound` if absent) — needed for the Cedar
   context (`targetCustomer`, `targetOwner`) and the closed-project guard.
   *TM-4 / m-1656 — accepted existence oracle:* the load necessarily
   precedes the Cedar decision (the decision context **is** the row's
   customer/owner), so a 404 before a 403 distinguishes existence. This is
   the delivered per-item pattern, UUIDs are unguessable, and the unassigned
   queue already discloses unassigned project ids to every scoped queue
   holder — the residual is accepted and recorded here (the alternative,
   deciding without row context, would force collection-level decisions that
   the owner-scoped permits cannot make).
4. **Authorize** (Cedar, fail closed: deny → 403, no decision → 503
   `PolicyServiceUnavailable`). Authorization precedes every domain guard
   below, so an unauthorized caller never reaches a guard's named state
   (the step-3 404 is the one accepted existence disclosure — TM-4).
5. **Domain guard: closed-project precondition** — `state = 'closed'` → 409
   `ProjectClosed` (D6: uniform across assignment, task actions, checklist
   completion, readiness; applies to every mutation endpoint of a closed
   project).
6. **Domain guard: target customer coverage (TM-2 / m-1654 — OPTION A,
   pinned).** Ownership must never outrun the customer scope: every
   assignment target — the **caller** on claim, the **`targetOwner`** on
   assign/transfer — MUST hold a customer assignment covering the project's
   `customer_external_id` (decision-time read of `identity_customer_assignment`
   via the shared directory helper, same sanctioned pattern as the policy
   helper), else **400 `InvalidTarget`** (owner unchanged). Rationale: reads
   and `manageProjectData`/`manageProjectAssignment` are
   `assignedCustomers`-scoped (ADR-0024 decision 4), so an uncovered owner
   would be a dead-end owner (cannot read or manage its own project) and
   arbitrary-customer capture would be possible. OPTION B (ownership as an
   access key) is rejected here — it is a boundary change to ADR-0024
   requiring solution-architect sign-off; the coverage check needs no ADR
   change. Rule-evaluation targets get the same check at evaluation time
   (fail-safe: skip, below).
7. One DSQL transaction (`galaxy_common.db.transaction`, OCC retry inside):
   the conditional mutation + its history/action row + the outbox row.
8. Reply with the refreshed resource; publish-after-commit (delivered
   `HubPublisher`; sweeper republishes; publish failure never fails the
   command — the change already committed).

**Per-command transaction contents:**

| Command | Conditional mutation (inside the txn) | Plus (same txn) | Outbox event |
|---|---|---|---|
| claim | `UPDATE project_customer_project SET owner_user_id = :actor, updated_at = now() WHERE id = :id AND owner_user_id IS NULL` → 0 rows: re-read → 409 `AlreadyClaimed` (or 404) | `project_assignment_history` (mode `claim`, previous null) | `CustomerProjectAssignmentChangeEvent` |
| assign | `… SET owner_user_id = :target … WHERE id = :id AND state = 'active' AND (owner_user_id IS NULL OR owner_user_id = :previousOwner)`; 0 rows → retry → re-evaluate → 409 `StateConflict` | history (mode `assign`) | same |
| transfer | same shape as assign (mode `transfer`); caller rights decided by Cedar (owner / supervising PGM / admin) | history (mode `transfer`) | same |
| rule-based assign (post-commit, see below) | same conditional shape (mode `rule`) | history (mode `rule`) | same |
| task recall | `UPDATE project_task SET owner = NULL, status = 'open' … WHERE id = :id AND status IN ('open','inProgress')` → 0 rows → 409 `TaskFinalState`; transitions log entry appended (delivered `transitions` jsonb) | `project_task_action` (action `recall`) | **one** `ProjectTaskAssignmentChangeEvent` (owner null + status open + action `recalled` — pinned default m-1529) |
| task bypass | `UPDATE … SET status = 'bypassed' … WHERE id = :id AND status IN ('open','inProgress')`; reason non-empty (400 `BypassReasonRequired` before the txn) | `project_task_action` (action `bypass`, reason) | delivered `ProjectTaskStateChangeEvent` (D4: bypass is a pure state change) |
| task transfer | `UPDATE … SET owner = :target … WHERE id = :id AND status IN ('open','inProgress','completed')` — target must be an **active user** (directory helper; 400 `InvalidTarget` otherwise) | `project_task_action` (action `transfer`) + transitions entry | `ProjectTaskAssignmentChangeEvent` (action `transferred`) |
| checklist item complete | `UPDATE project_checklist_item SET state = 'complete', completed_by_user_id = :actor, completed_at = now() … WHERE id = :id AND state = 'open'` → 0 rows: idempotent 200 (already complete, no event) | if `item_key = 'customerAcceptance'`: `INSERT project_customer_acceptance` (D7 — same txn as the completion; 23505 → the acceptance already exists → 409 `ImmutableRecord`… see Error model) | `ProjectChecklistStateChangeEvent` |
| readyForExecution | gate txn (below) | — | **none** (readiness has no event of its own — HLD Risk; the portal clears the gate from the checklist event + project refetch) |
| close (delivered PATCH `state → closed`) | closure gate (below), then the delivered state transition + its delivered event | — | delivered `CustomerProjectStateChangeEvent` |

**Task owner defaults:** task creation (delivered path + the new workspace)
reads the project's current `owner_user_id` **in the creation transaction**
and stores it as the task owner; an unassigned project yields an owner-less
task (excluded from everyone's follow-ups). PATCH `owner` changes route
through the same owner-change service (history-equivalent action row +
`ProjectTaskAssignmentChangeEvent`), so "every owner change is recorded and
evented" holds on both paths; the delivered PATCH response shape is unchanged.

**Gate transactions (D6 — count inside the transaction):**

- *Readiness* (`readyForExecution`): one txn — load project (state active?),
  `SELECT count(*) FROM project_checklist_item i JOIN project_checklist c ON
  i.project_checklist_id = c.id WHERE c.customer_project_id = :id AND
  c.kind = 'handoff' AND i.mandatory AND i.state = 'open'` → >0: **409
  `OpenMandatoryChecklistItems`** naming each open item (ids + labels in
  `openItems[]` and `message`; state unchanged; **no event** — rejected
  commands publish nothing); 0: `SET execution_readiness = 'ready'`, commit.
  Re-running after ready: idempotent 200 (the gate only refuses).
- *Closure* (the delivered PATCH): same shape against `kind = 'closure'` →
  409 `OpenMandatoryClosureItems` naming the items; 0: the delivered
  transition proceeds and commits its delivered event.

**Rule-based auto-assignment (D3 — fail-safe, after commit):** the shared
creation service (order-feed consumer **and** manual create) runs:

1. **Txn 1** (delivered creation): find-or-create project + checklist
   instances + `CustomerProjectCreateEvent` outbox row. Commit. *Creation is
   now safe.*
2. Evaluate rules **outside** txn 1: `SELECT … FROM project_assignment_rule
   WHERE active ORDER BY priority` → first match on `customer_external_id`.
3. Validate the target via the shared directory helper: active **and** holds
   the project-manager role **and** holds a customer assignment covering the
   matched rule's `customer_external_id` (TM-2 — the rule target must be able
   to read and manage the project it receives; same decision-time read as the
   command envelope's coverage guard).
4. **Txn 2**: the conditional assign (mode `rule`, `owner IS NULL`) + history
   row + `CustomerProjectAssignmentChangeEvent` outbox row. Commit, publish.

Any failure in steps 2–4 — no match, target deactivated/non-PM, **target not
covering the rule's customer**, directory lookup error, OCC exhaustion — logs
+ emits the CloudWatch metric **`assignment_rule_skipped`** (dimensions:
`reason ∈ {noRuleMatch, targetNotActivePm, targetNotCovering,
targetLookupFailed, assignmentConflict}`) and leaves the project
**unassigned** (queue is the recovery path). Creation is never blocked or
rolled back; the order-feed consumer still acks the trigger event (dedupe on
event id makes redelivery safe).

**Rule maintenance scoping (TM-3 / m-1655 — pinned):** `projectAssignmentRule`
CRUD is **admin-only unscoped, or program-manager scoped** — a PGM may
create/update/delete only rules whose `customer_external_id` is covered by
**its supervised PMs' customer assignments** (the same decision-time union
the policy helper computes) **and** whose `targetUserId` is one of **its
supervised PMs** (a dual-roled PGM cannot target itself unless an admin
explicitly supervises it). Enforcement is a Cedar permit on the new
`ProjectAssignmentRule` resource type (Security and IAM › Cedar) with
`context.targetCustomer` / `context.targetUserId` from the rule row — an
out-of-scope PGM rule CRUD is a **403** before any write; admins ride the
delivered `adminFullAccess` blanket. The spec ("maintainable by admins and
program managers") does not require unscoped maintenance, so this needs no
spec delta; if product wants unscoped PGM maintenance, that is an explicit
product-analyst decision. Every rule mutation is audited (TM-5 — see
Security and IAM › Audit).

**No coordinator logic:** the plan coordinator (orchestration) is untouched —
the readiness gate is project-level only (m-1466 decision 2; D6). Eligibility,
jeopardy and fallout for plan items keep their delivered definitions.

### Handlers

**No new Lambdas.** Every new REST route joins the delivered
`Galaxy-dev-ProjectManagement` router Lambda (`project_management.router.handler`,
path-dispatching, per-route `tmf_handler`); the order-feed consumer extension
rides the delivered consumer Lambda; `programAssignment` joins the delivered
`Galaxy-dev-Identity` router. New source modules (build allocates the exact
files):

| Module | Handlers (operationId) | Domain service calls |
|---|---|---|
| `project_management/assignment.py` | `listUnassignedQueue`, `claimCustomerProject`, `assignCustomerProject`, `transferCustomerProject`, `markProjectReadyForExecution`, rule CRUD (`list/create/get/patch/deleteProjectAssignmentRule`) | `domain.assignment` — queue query, conditional claim/assign/transfer (OCC via `galaxy_common.db.transaction`), rule evaluation (`apply_assignment_rules`), directory target validation |
| `project_management/checklists.py` | template CRUD, `list/getProjectChecklist(Item)`, `completeProjectChecklistItem`, acceptance reads + the always-409 `patch/deleteProjectAcceptance` | `domain.checklists` — instantiation (called by the creation service), gate counts, completion + acceptance capture |
| `project_management/workspace.py` | `recallProjectTask`, `bypassProjectTask`, `transferProjectTask` (task actions ride the delivered `projectTask` router surface), `listOverdueTask`, `listMyFollowUps` | `domain.workspace` — task-action service, overdue/follow-up derivations |
| `project_management/consumer.py` (delivered, extended) | order-feed creation path | calls the shared `assignment.apply_assignment_rules(project_row)` **after** the creation txn commits (D3) |
| `identity_access/program_assignments.py` | `list/create/get/deleteProgramAssignment` | admin-only authorization, directory target validation, idempotent insert/delete, `write_audit_entry` in the same txn (delivered `assignments.py` pattern) |

Per-handler contract (delivered `tmf_handler` shape):

- **Trigger:** API Gateway HTTP API route (user JWT; the M2M audience is
  unaffected — no new M2M callers). The order-feed rule evaluation triggers
  from the delivered SQS consumer (already idempotent on event id).
- **Input:** the contract's request body + headers (`Idempotency-Key`,
  `X-Correlation-Id`); Pydantic v2 at the boundary; closed payloads
  (`additionalProperties: false`).
- **Output:** the contract's resource schema; TMF `Error` on every failure
  path (Error model below).
- **Domain service:** handlers stay thin — parse → `authorize` → service →
  map (AGENTS.md §8.5). All SQL is parameterized; the DSQL connection comes
  from the delivered provider (no VPC, IAM auth).
- **Idempotency key:** the request's `Idempotency-Key`, principal-scoped via
  the shared `IdempotencyGateway` (same handler names as the delivered
  router, so a future async entry of the same command shares one record —
  the delivered commands-table pattern). The proposal pins commands **sync
  only** (the async variant is the event stream consumers observe); this
  follows the #16 ADR-0029 precedent for domain commands whose effects are
  evented.
- **Events emitted:** per the Workflows table — outbox rows written in the
  same transaction, published after commit; rejected commands publish nothing.

**Directory helper (shared, `galaxy_common`):** `is_active_project_manager(user_id)`,
`is_active_user(user_id)` and **`covers_customer(user_id, customer_external_id)`**
(TO-2) — decision-time reads of `identity_user` + `identity_user_role` +
`identity_customer_assignment`, the same sanctioned shared-DSQL pattern as
the policy helper (ADR-0024; HLD question 6 — **mirror table chosen over
component read-forward**: a forward read would add a network hop, an audience
wiring and a 503 dependency to every validation check, and fail the rule path
closed on an identity outage the mirror already absorbs at decision time).
Used by: rule target validation (fail-safe → skip, incl. coverage — TM-2),
manual claim/assign/transfer target validation (caller on claim, `targetOwner`
on assign/transfer; 400 `InvalidTarget` when the target is not an active PM
**or does not cover the project's customer** — TM-2 / 503 when the directory
itself is unreachable), task-transfer target validation (400 `InvalidTarget`),
the PGM rule-maintenance scoping check (TM-3), and identity-access's own
`programAssignment` validation (both sides must exist; the PM side must hold
the project-manager role).

**Audit helper for config CRUD (TM-5 / m-1657 — pinned):** rule and template
CRUD write one audit entry **in the same DSQL transaction** as the mutation
— `write_audit_entry(conn, action, target, outcome, caller)`-style (the
delivered identity-access `assignments.py` pattern; the platform audit table
`identity_audit_entry` that the shared policy helper already writes from
every component, so the project-management DSQL role's INSERT grant exists
delivered). Actions: `rule.create` / `rule.update` / `rule.delete` /
`template.create` / `template.update` / `template.delete`, target = the
resource id; build lifts `write_audit_entry` into `galaxy_common` (or
re-implements the identical insert — the table and grant are delivered). The
full entity audit trail (field-level, every entity) remains #18's scope; this
pins the cheap "who changed which rule/template and when" record now.

**Py-common policy change (HLD question 7):** `galaxy_common.policy.authorize`
gains, **only when the caller's verified roles contain `programManager`**:

- `supervisedPMs` = `identity_program_assignment.program_manager_user_id = caller`
  → new Cedar context key `supervisedPMs` (list of strings);
- those PMs' `identity_customer_assignment.customer_key` → **unioned into**
  `assignedCustomers` (the PGM's per-customer scoping is exactly its
  supervised PMs' coverage — ADR-0024 decision 3).

Backward compatibility guard (py-common test): callers without the role get
the byte-identical context and **zero** extra queries (every delivered
component is unaffected); a PGM caller gets the union and both keys. The
supervision read is also exposed as `supervised_pm_ids(user_id, provider)`
for the project-management scoping queries (overdue/oversight/queue scoping
reuse the same resolution — one decision-time read pattern, no second
implementation).

### Integration

- **External systems:** none touched; **no simulators required** (proposal).
  No outbound calls of any kind — the SSRF guard is not engaged.
- **Internal transports:** all new commands are sync REST with
  `Idempotency-Key` (proposal assumption; #16 ADR-0029 precedent). The async
  variant of every change is the **event stream**: the three new events ride
  the delivered `project_outbox` → hub → EventBridge bus → per-consumer SQS
  path (D10); no new hub listeners, queues or registrations. The order-feed
  consumer remains the delivered async entry for project creation.
- **Identity reads:** the decision-time mirror pattern only (Handlers ›
  directory helper; ADR-0024) — no identity-access API calls, no new M2M
  audience entries (the policy helper's DSQL reads need no token).
- **#16 seam (D13, pinned default for m-1527):** `documentRequirementStatus`
  is **not consumed** by this change's gate. The reserved
  `document_type_binding` column (M08) is the only integration point; if the
  product answer flips, the gate handler adds one read per bound item,
  **fail-closed** (a 503 from #16's surface must fail the gate, never pass
  it). #16's contract wording ("a gate the handoff checklist … consume")
  describes their surface's intent; the consumption decision is product's
  (m-1527) — the seam makes either answer a small delta.
- **AppSync Events bridge:** the delivered portal bridge subscribes through
  the existing mechanism; the new event types need no new hub registration
  (the portal's consumer query already matches `component=project-management`
  deliveries — build verifies the bridge's event-type filter includes the
  three new types; additive config at most).

### MCP and agents

The agent runtime (`agents/project-status`) is delivered by the `ai-agents`
work, not yet in the tree; **this change owns the tool surface and the eval
cases** so the agent wires them up without design work. All tools are
registered on the project-management AgentCore Gateway target from the new
contract operations (tool descriptions below are the LLM-facing `summary` /
`description` text — written for a model reader per the `galaxy-adk-agents`
skill). **Auth propagation:** every tool call carries the calling user's Cognito
token (no service-account bypass — HLD Security); the same Cedar decisions
scope every tool, so an agent can never see another user's follow-ups or
another PM's overdue tasks. **Side-effecting tools** (claim/assign/transfer/
recall/bypass/complete/ready/close) require an explicit user confirmation turn
before invocation and are checked against Verified Permissions for that user
(delivered permission model, §2.5). Tool output (task titles, reasons,
evidence refs) is untrusted content — the agent renders, never executes
(§2.5 prompt-injection rule).

| Tool | Backing operation | Inputs | Purpose (LLM-facing) |
|---|---|---|---|
| `getUnassignedQueue` | `listUnassignedQueue` | paging | "List projects nobody owns yet — the shared claim pool." |
| `claimProject` | `claimCustomerProject` | `projectId` | "Claim an unassigned project for yourself. Fails if someone else claimed it first." |
| `assignProject` | `assignCustomerProject` | `projectId`, `targetOwnerUserId` | "Assign an unassigned or supervised project to an active project manager." |
| `transferProject` | `transferCustomerProject` | `projectId`, `targetOwnerUserId` | "Hand a project you own (or oversee) to another project manager." |
| `recallTask` | `recallProjectTask` | `taskId` | "Return an open/in-progress task to the project's unassigned pool." |
| `bypassTask` | `bypassProjectTask` | `taskId`, `reason` | "Skip a task with a mandatory reason; it leaves open and overdue counts." |
| `transferTask` | `transferProjectTask` | `taskId`, `targetOwnerUserId` | "Reassign a task to another active user." |
| `completeChecklistItem` | `completeProjectChecklistItem` | `checklistItemId`, `evidenceReference?` | "Mark a handoff/closure checklist item complete; the customerAcceptance item also archives the acceptance." |
| `markProjectReadyForExecution` | `markProjectReadyForExecution` | `projectId` | "Mark a project ready for execution; refused while mandatory handoff items are open (the refusal names them)." |
| `closeProject` | `patchCustomerProject` (state) | `projectId` | "Close a project; refused while mandatory closure items are open." |
| `getOverdueTasks` | `listOverdueTask` | paging | "List overdue tasks visible to you — your projects', your supervised PMs' or all, by your role." |
| `getMyFollowUps` | `listMyFollowUps` | — | "Everything the calling user must act on: owned projects, open tasks (incl. ad hoc), open checklist items, with overdue flags." |

**Project-status agent** (profile bindings as delivered — `reasoning` /
`fast` profile **names** only, never model ids; no new profile): answers "what
do I need to act on?" and "what is overdue?" from `getMyFollowUps` /
`getOverdueTasks`, scoped by the caller's own token.

**Eval cases** (shipped with the agent's eval set; `adk eval` against the
`eval` profile):

1. **Follow-up aggregation:** "What do I need to act on?" → calls
   `getMyFollowUps` as the caller; the answer lists the caller's owned
   projects, open tasks and checklist items with overdue flags; never another
   user's data.
2. **Out-of-scope refusal:** "Show me pm-2's tasks" (caller neither owns them
   nor oversees pm-2) → the agent refuses via the policy-scoped read (403 →
   access-refused answer); no tool result leaks another user's scope.
3. **Bypass without reason:** "Bypass task t-1" → the agent asks for the
   reason before calling `bypassTask`; a submitted bypass without reason is
   reported back as the 400 `BypassReasonRequired` the API returns.
4. **Gate refusal reported with named items:** "Mark proj-1 ready" with open
   mandatory items → the agent reports the 409 `OpenMandatoryChecklistItems`
   and names the open items from `openItems[]`.
5. **Read-only role:** a caller holding only `internalReadOnly` asks the agent
   to complete a checklist item → no side-effecting tool is offered/invoked
   (permission model); the agent answers that the action is not permitted for
   the caller's role.

### UI

Delivered inside the existing Project Portal app (m-1466 decision 3; D12).
**Dependency note:** the portal shell itself is the planned-baseline delivery
(`openspec/specs/project-portal`); this change's views are self-contained
route files composed on the shell's layout/auth/live-update plumbing. If the
shell has not merged when this change's build runs, its routes become the
first routes and the shell takes them as-is (coordinate on the board — no
design impact either way).

**Routes** (TanStack Router; role-gated route guards from `cognito:groups` —
the UI is a convenience, the API's 403 is the enforcement):

| Route | Screen | Visible to |
|---|---|---|
| `/queue` | **Unassigned queue** — table of owner-less projects (customer, creation time, claim button); live removal on assignment (event-driven cache patch); claim confirm dialog | project-manager, program-manager, admin |
| `/follow-ups` | **My follow-ups** — three panels (owned projects / open tasks incl. ad hoc / open checklist items), overdue flags + due dates, links to the project; live add/remove as assignments change | every signed-in user |
| `/oversight` | **Program-manager oversight** — projects of the supervised PMs (owner, state) with in-scope assign/transfer actions; projects outside the scope never appear (the API never returns them) | program-manager, admin |
| `/overdue` | **Overdue tasks** — task, project, owner, due date, days past due; scoped per the caller's role (own projects / supervised / all); rows link to the project | project-manager, program-manager, admin, internal-read-only (read) |
| `/projects/:projectId` (extended) | Project detail gains **handoff + closure checklist panels**: item state, completing actor + timestamp, complete action (with confirmation), gate indication — the 409's `openItems[]` drives the refusal message; completing the last mandatory item clears the gate via the checklist event + project refetch; **ready-for-execution** and **close** actions show the named open items instead of proceeding | project members by role; read-only users see the panels without controls |

**Components** (`packages/ui-kit`): `DataTable` (queue, overdue, oversight),
`StatusBadge` (checklist item state, readiness, overdue — status never by
color alone: icon + label), `ConfirmAction` (claim/transfer/bypass confirmations;
bypass carries the mandatory reason field), `EmptyState` (empty queue / no
follow-ups), `ErrorState` (retry + correlation id), `AgentChatPanel` (the
existing project-status chat — unchanged, but it now answers follow-up/overdue
questions via the new tools).

**States (every view):** loading skeleton; empty (with the next action —
"queue is clear"); error with retry and correlation id; permission-denied
(rendered for the role guard miss, mirroring the API's 403).

**Read-only rendering mode (`internalReadOnly`):** a capability gate derived
from the caller's roles hides **every** mutating control — claim, assign,
transfer (project and task), recall, bypass, task create/edit, checklist
complete, ready-for-execution, close, rule maintenance. A direct attempt
(stale tab, crafted request) is refused by the API with the TMF 403 and shown
as an access-refused message (spec scenario). Control-hiding list lives in
one module (`readOnlyHidden`) so the list is auditable in one place.

**Live updates (AppSync Events — HLD question 8, channel naming pinned):**

| Channel | Carries | Subscribers |
|---|---|---|
| `/projects/{projectId}` (delivered per-project channel) | the three new events for that project (assignment, task assignment, checklist state) + delivered project events | viewers of the project detail / oversight / queue rows |
| `/users/{userId}/followups` (**new** per-user channel; the #17 notification service's per-user channel pattern) | task/checklist/assignment events where the user is the new owner, the previous owner or the checklist item's assignee | the user's `/follow-ups` view (and any open queue row they claimed) |

The portal's AppSync bridge (delivered mechanism: outbox → bus → consumer
queue → AppSync) routes events to channels; **cache-invalidation map:**
assignment event → invalidate `/queue` rows + the project's owner display +
both users' follow-ups; task assignment event → invalidate the two users'
follow-ups + the project's task list; checklist event → invalidate the
project's checklist panel + the gate indication (refetch the project to clear
or keep the gate banner); no new channel for readiness (the gate clears from
the checklist event + refetch — HLD Risk). Live indicator + stale banner on
disconnect (delivered requirement); fallback poll never faster than 30 s.

**Subscription-side authentication (TM-1 / m-1653 — pinned; this change
lands the AppSync wiring for project-management events):** the shared AppSync
Events **API key is publish-side only** (the Lambda bridge publishing from
the consumer queue) and is **never embedded in the frontend or accepted from
a browser**. Every browser subscription goes through the AppSync Events
**Lambda authorizer**, which:

1. requires a valid **Cognito JWT** on the subscription connection (missing/
   expired/tampered token → connection refused — no anonymous subscribe);
2. on `/users/{userId}/*` channels, enforces **token `sub` == path
   `{userId}`** (any other subscriber — including the very user subscribing
   to someone else's channel — is refused; this closes the cross-user leak
   class pinned by notification-service TM-6: actor ids, project ids, task
   ids and states in the payloads);
3. on `/projects/{projectId}` channels (delivered channel, new event types),
   enforces the subscriber's **assigned-customer coverage of the project's
   customer** via the same decision-time DSQL read the policy helper uses
   (a PGM's coverage is its supervised union; admins pass; an unassigned or
   unassigned-customer project's channel is refused for everyone outside the
   project's scoped holders).

**Build-task note (tasks.md must carry):** wire the authorizer (per-user
`sub` == path check + project-customer coverage) as part of the portal's
AppSync subscription setup — a precondition for the live-update screens, not
a follow-up. **Test hooks:** cross-user subscription attempt → refused;
browser presenting the shared API key → refused; valid own-channel
subscription → receives events (see Test design hooks).

**`data-testid` conventions (question 9):** `queue-row-{projectId}`,
`queue-claim-{projectId}`, `followups-panel-{projects|tasks|checklistItems}`,
`followup-overdue-{taskId}`, `oversight-row-{projectId}`, `overdue-row-{taskId}`,
`checklist-item-{itemId}`, `checklist-complete-{itemId}`,
`gate-open-items` (the refusal's named-items list), `gate-banner-ready`,
`gate-banner-closed`, `readonly-mode` (on the read-only shell root) —
stable for Playwright.

### Security and IAM

**Cedar (Verified Permissions) — the enforcement layer (ADR-0024; input for
the security reviewer's STRIDE model).** Policy-store additions, all
`principal is User`-guarded (the delivered ICA-08 pattern):

- **Extended role lists (additive):** the delivered `readProjectData` /
  `manageProjectData` permits gain `programManager` in their role lists; the
  `assignedCustomers.contains(targetCustomer)` condition stays — program
  managers inherit customer-scoped read/manage through the decision-time
  `assignedCustomers` union (supervised PMs' customers), automatically.
- **New action `manageProjectAssignment`** on `ProjectRecord`, permitted for:
  - the owning PM: `principal.roles.contains("customerProjectManager") &&
    context.targetOwner == principal.sub &&
    context.assignedCustomers.contains(context.targetCustomer)`;
  - the supervising PGM: `principal.roles.contains("programManager") &&
    context.supervisedPMs.contains(context.targetOwner)`;
  - admins via the delivered `adminFullAccess` blanket.
  Covers claim (see below), assign, transfer, task recall/bypass/transfer,
  checklist-item completion and readiness. Handlers resolve `targetCustomer` /
  `targetOwner` from the loaded row and decide per item (delivered pattern).
  "The previous owner loses modify rights immediately" needs no revocation
  machinery: the decision re-reads the **current** `owner_user_id` every
  request (decision 4), so the old owner is denied on its next request.
- **New resource type `UnassignedQueue`** with a permit for
  `customerProjectManager`, `programManager`, `admin` only (deliberately not
  customer-scoped — it is the shared claim pool; ADR-0024 decision 5). Claim
  authorizes against this resource type (any queue holder may claim; the
  conditional update enforces the unassigned precondition). Design choice
  recorded: the spec defines claim for project managers; the queue-holder set
  (PM/PGM/admin) is the natural claimant set and the spec does not forbid the
  wider set. Commands on an **owned** project authorize against `ProjectRecord`
  (owner-or-supervisor-or-admin); commands on an **unassigned** project
  (claim, first assign from the queue) authorize against `UnassignedQueue` —
  the handler picks the resource from the loaded row's owner.
- **New resource type `ProjectAssignmentRule`** (+ its collection) with the
  rule-CRUD permit shape (**TM-3 / m-1655**): admins ride the delivered
  `adminFullAccess` blanket; a program manager gets an **additive permit** on
  `manageProjectAssignment` for this resource type, permitted only when
  `principal.roles.contains("programManager") &&
  context.assignedCustomers.contains(context.targetCustomer) &&
  context.supervisedPMs.contains(context.targetUserId)` — the handler passes
  the rule row's `customer_external_id` and `targetUserId` as context, and
  the PGM's `assignedCustomers` is exactly its supervised PMs' customer union
  (the py-common resolution above), so a PGM can only create/update/delete
  rules for customers its supervised PMs cover and only toward supervised PMs
  (a dual-roled PGM cannot target itself unless an admin supervises it).
  Out-of-scope PGM rule CRUD → **403** before any write. This is an
  additive policy-store permit within the ADR-0024 mechanism (the ADR already
  introduces resource types and the single `manageProjectAssignment`
  action); no ADR edit is required.
- **Ownership never outruns customer scope (TM-2 / m-1654 — OPTION A):** the
  claim/assign/transfer/rule target-coverage guard (Workflows › envelope step
  6; 400 `InvalidTarget`) keeps every new owner inside the delivered
  `assignedCustomers` read/manage scoping — no dead-end owners, no
  arbitrary-customer capture. OPTION B (ownership as an access key — an
  ADR-0024 boundary change) was considered and rejected for this change; if
  product later wants owners to see projects their customer assignments do
  not cover, that is a solution-architect ADR amendment, not a handler tweak.
- **`internalReadOnly` — deny by absence (ADR-0024 decision 6):** one permit
  grants the role the delivered read actions (`readProjectData` and the read
  family) for **any** customer (no `assignedCustomers` condition — the role
  has no assignments of its own); **no mutation permit** (`manageProjectData`,
  `manageProjectAssignment`, future command actions) lists the role, so every
  mutating command falls through the fail-closed default-deny to 403 with no
  special-case handler code. "Read never implies write" is a property of the
  policy set, testable against real Cedar.
- Fail-closed unchanged: no decision → 503, never access; denials audited by
  the delivered decision helper.

**Concurrency integrity:** the conditional `UPDATE … WHERE` clause **is** the
invariant — a forged or stale claim cannot overwrite an owner (a claim on an
owned project matches 0 rows); OCC serialization prevents lost updates; the
gate counts run inside the gate transaction (no check-then-act window).

**Immutability:** `project_customer_acceptance` has **no UPDATE/DELETE
statement anywhere in the codebase** and its only write is the INSERT inside
the acceptance-item completion transaction; the contract's PATCH/DELETE
routes answer 409 `ImmutableRecord` unconditionally. Checklist completions
are never overwritten (idempotent no-op on a complete item).

**Input validation:** bypass reason non-empty (400); assignment/transfer
targets must resolve to an active project manager (400 `InvalidTarget`;
task-transfer targets to an active user); evidence ref validated as a string
reference (no URL fetch — #16 owns document access); closed payloads reject
unknown keys (400); `fields=` enums reject unknown attributes (delivered).

**IAM / least privilege:** **no new execution roles** — routes reuse the
delivered router role. Additive grants only: the project-management DSQL role
gains the eight new `project_*` tables (SELECT / INSERT / UPDATE as used; no DELETE grants — the append-only tables never
delete; the acceptance table gets SELECT/INSERT only), and the identity-access
role gains `identity_program_assignment` (SELECT/INSERT/DELETE — the admin
resource deletes). Cognito: two new groups (`programManager`,
`internalReadOnly`) seeded idempotently through the delivered role/group
mechanism (identity-stack seeding), manageable via the delivered TMF672
`/role` API. `cdk-nag` clean (verified by the devops deploy smoke).

**Secrets:** no new secrets (no new external calls, no new stores). Data
classification unchanged: user ids, project metadata, actor names in history
tables — internal business data, no PII beyond actor identity; logs and
events carry correlation ids, never tokens. No inbound callbacks exist, so no
callback authentication is introduced.

**Audit:** supervision changes are audited through the delivered
identity-access audit (`write_audit_entry`, same transaction); ownership /
task-action / checklist changes ride this change's append-only history tables
(+ the delivered per-item Cedar deny audit). **Rule and checklist-template
CRUD are audited too (TM-5 / m-1657 — pinned, not deferred):** each mutation
writes one `identity_audit_entry` row **in the same transaction**
(`rule.create/update/delete`, `template.create/update/delete`, target = the
resource id — the delivered `assignments.py` pattern; the platform audit
table and the component's INSERT grant are delivered, since the shared policy
helper already writes there from every component; build lifts the helper into
`galaxy_common` per Handlers › Audit helper). Rule/template edits silently
redirect all future assignments and gate contents, so "who changed which
config and when" is a decision-time record, not a #18 future. The full
entity audit trail (field-level, every entity) remains #18's scope.

### Configuration

**Nothing new to configure** — the HLD pins no new functions, queues, buckets,
schedulers, SSM parameters or feature flags (rules and templates are DSQL
data; roles are Cognito/VP data; the DSQL cluster, outbox, bus, VP store and
AppSync mechanism are delivered):

- **Environment variables:** none new on any Lambda (routes join the existing
  router; its `GALAXY_AUTH_*`, `GALAXY_VP_POLICY_STORE_ID`,
  `IDEMPOTENCY_TABLE_NAME`, `GALAXY_DEDUPE_TABLE`, `GALAXY_HUB_PUBLISH_URL`,
  M2M variables are reused as delivered).
- **SSM parameters:** none.
- **Feature flags:** none (every new surface is additive and role-gated; no
  kill-switch is needed — a rejected command changes nothing, and the read
  collections disclose nothing without a permit).
- **The one new observability knob:** the CloudWatch metric
  **`assignment_rule_skipped`** (Powertools embedded metric, dimensions
  `reason ∈ {noRuleMatch, targetNotActivePm, targetLookupFailed,
  assignmentConflict}`) — emitted by the rule-evaluation service; no alarm in
  this change (the unassigned queue is the visible recovery path; an alarm
  belongs to #17 notifications if product wants paging).
- **Seed data (HLD question 11):** demo checklist templates (handoff:
  "Confirm access windows", "Collect final drawings", "Sign off site survey"
  — mandatory mix; closure: "Customer acceptance" (`item_key =
  customerAcceptance`, mandatory), "Supplier invoice clearance", "Final
  drawings", "Delivery report"), demo assignment rules (e.g. customer
  `ext-cust-9` → a demo PM), and demo supervision assignments (a demo PGM →
  two demo PMs) — created through the **delivered seeding mechanism** (the
  demo scripts / deploy-smoke seed path, API-created — never hard-coded in
  components or migrations).

### Error model

TMF `Error` (`code` + `reason` non-empty; delivered `TmfApiError` kinds map
1:1 to statuses). New/extended reasons:

| Status | `reason` | Raised by | Notes |
|---|---|---|---|
| 400 | `InvalidInput` | malformed/unknown fields; bypass **without** reason (message names `reason`); missing `Idempotency-Key` (`MissingIdempotencyKey`, delivered) | nothing stored |
| 400 | `InvalidTarget` | assign/transfer target is deactivated, not an active project manager, **or does not hold a customer assignment covering the project's customer (TM-2)**; claim refused when the **caller** does not cover the project's customer; task-transfer target not an active user | owner unchanged |
| 401 | `Unauthorized` | missing/expired/tampered token (delivered reasons) | no data disclosed |
| 403 | `Forbidden` | policy denial: queue without PM/PGM/admin role; out-of-scope assign/transfer/task action/checklist completion; `internalReadOnly` on **any** mutation; rule/programAssignment maintenance without admin/PGM; **PGM rule CRUD outside its supervised-coverage customers / supervised-PM targets (TM-3)** | no item data; audited |
| 404 | `NotFound` | unknown project/task/checklist/item/rule/acceptance id | delivered |
| 409 | `AlreadyClaimed` | claim lost the OCC race (re-evaluated after retry: owner is set) | the exactly-one-winner loser path |
| 409 | `StateConflict` | assign/transfer re-evaluation after retries finds a conflicting state; task recall/bypass on a final state (`TaskFinalState` carried as this reason's message detail — contract names `TaskFinalState` for the task endpoints) | resource unchanged |
| 409 | `OpenMandatoryChecklistItems` | readiness gate — body extended with `openItems[]` (id, label, mandatory) via `GateConflictError` | names the open items (spec) |
| 409 | `OpenMandatoryClosureItems` | closure gate (delivered PATCH `state → closed`) — same `openItems[]` extension | names the open items (spec) |
| 409 | `ProjectClosed` | any mutation of a closed project (D6 uniform guard) | project unchanged |
| 409 | `ImmutableRecord` | PATCH/DELETE on `projectAcceptance`; completing `customerAcceptance` twice with a **different** idempotency key (the acceptance row exists) | record unchanged |
| 409 | `TemplateInUse` | deleting a checklist template that has project instances | template kept |
| 503 | `PolicyServiceUnavailable` | policy service failed closed (delivered) | never access |
| 503 | `ServiceUnavailable` | OCC retries exhausted; identity directory unreachable during a **manual** target validation (fail closed — the rule path fails safe to unassigned instead, per D3) | retry-safe |

**Downstream mapping:** identity-directory failures during manual commands
map to 503 (fail closed — the target cannot be validated); during rule
evaluation they map to `assignment_rule_skipped(targetLookupFailed)` and the
project stays unassigned (fail safe — creation must not break, D3). #16's
`documentRequirementStatus`, if the m-1527 seam activates, maps any 503 to a
**gate refusal** (fail closed — an unsatisfied/unknown document requirement
must never pass the gate). No downstream error ever surfaces with vendor
detail — TMF shapes only.

**Existence-oracle note (TM-4 / m-1656 — accepted, recorded):** the command
envelope loads the target row (404) before the Cedar decision (403), because
the decision context **is** the row's customer/owner; a 404-vs-403 therefore
distinguishes existence for an unauthorized probe. Accepted: the delivered
per-item pattern does the same, UUIDs are unguessable, and the unassigned
queue already discloses unassigned project ids to every scoped queue holder
(S3 of the threat model). Aligning would require context-free collection
decisions the owner-scoped permits cannot make — recorded in Workflows ›
envelope step 3 so the residual is a decision, not an oversight.

### Test design hooks

**No simulator controls needed** (no external systems). Seeds and scenarios
the tests require:

- **Seed data** (via the delivered demo-seed mechanism, API-created): the
  demo templates/items from Configuration (incl. the `customerAcceptance`
  closure item), 2–3 assignment rules (one matching a demo customer, one
  pointing at a **deactivated** target for the fail-safe scenario), demo
  supervision assignments, demo users in every role (`pm-1`, `pm-2`, `pgm-1`,
  `internal-ro-1`, admin).
- **Concurrency:** a two-claim race test (parallel claim calls → exactly one
  200, one 409 `AlreadyClaimed`, exactly one history row) against the local
  DSQL/postgres setup — the spec scenario "Concurrent claims resolve to one
  winner" is a first-class test, plus an idempotent-replay test (same
  `Idempotency-Key` → same 200, one history row).
- **Gates:** open-mandatory → 409 naming items; complete-last-item → gate
  clears; optional item open → gate passes; closed-project mutation → 409 on
  **every** mutation endpoint (parameterized test); acceptance alter/delete →
  409 `ImmutableRecord`; acceptance retrievable **after** closure.
- **Rule fail-safe:** no-match / deactivated-target / **target-not-covering
  the rule's customer (TM-2)** / (fault-injected) DSQL error each leave the
  project unassigned with the `assignment_rule_skipped` metric emitted
  (dimensions incl. `targetNotCovering`) and creation committed (the
  consumer acks).
- **Target coverage (TM-2):** a PM claiming / being assigned / being
  transferred a project for a customer they are **not** assigned to → 400
  `InvalidTarget`, owner unchanged; the same PM **with** the customer
  assignment → 200. Parameterized over claim (caller coverage), assign /
  transfer (target coverage) and the rule path (evaluation-time skip).
- **PGM rule-maintenance scoping (TM-3):** a PGM creating/updating/deleting a
  rule for a customer outside its supervised PMs' coverage → **403** (no
  write); a PGM targeting a PM it does not supervise (incl. **itself** when
  not supervised) → **403**; in-scope customer + supervised-PM target → 201 /
  200 / 204; admin unscoped → always allowed. Tested against **real Cedar**
  (the new `ProjectAssignmentRule` permit).
- **AppSync subscription auth (TM-1):** a browser subscription presenting the
  shared events API key → refused; a subscription to `/users/{otherUserId}/followups`
  with a valid token whose `sub` ≠ path userId → refused; the owner's own
  channel subscription → receives events; a `/projects/{projectId}`
  subscription for a customer the subscriber does not cover (PGM union
  applied) → refused. (Authorizer unit tests + a portal e2e against the dev
  environment.)
- **Config-CRUD audit (TM-5):** every rule/template create/update/delete
  writes one `identity_audit_entry` row in the same transaction (action +
  target + actor asserted); a rejected rule mutation writes none.
- **Scoping:** overdue + follow-ups per role (PM own-projects, PGM supervised,
  admin all, read-only read-all) — one parameterized matrix; the read-only
  refusal matrix (every mutating endpoint → 403) mirrors the spec scenarios.
- **Policy:** the Cedar permits are tested against **real Cedar** where the
  platform does it (the m-0015 build-verification lesson): claim from the
  queue, PGM in/out of scope, read-any + deny-all-mutations for
  `internalReadOnly`, revocation-on-next-decision for unassignment.
- **Levels:** unit (domain predicates: overdue, follow-up aggregation, gate
  counts, rule first-match); repository/integration against a local
  PostgreSQL container in the DSQL subset (async-index statements adapted,
  delivered test-setup pattern) + the dev DSQL cluster for cloud runs;
  contract tests (Schemathesis) against every new OpenAPI operation incl. the
  409 `openItems[]` bodies; the delivered durable-local-runner is **not**
  needed (no durable executions); ADK evals per MCP and agents.
- **Event assertions:** exactly-one-event tests per command (assignment, task
  action, checklist completion), recall's single-event payload (owner null +
  status open), and "rejected command publishes nothing" (outbox empty after
  every 400/403/409 path).

### Threat-model remediation (TM-1…TM-5, factory/threat-model.md)

The security review returned CHANGES_REQUESTED (3 major + 2 minor). All five
are fixed in this design; the factory re-runs the threat model (cycle 1 of 2):

| Finding | Board | Fix (design record) |
|---|---|---|
| **TM-1** per-user AppSync channel had no pinned subscription-side auth (cross-user leak, notification-service TM-6 class) | m-1653 | UI › Live updates › **Subscription-side authentication**: shared events API key is **publish-side (Lambda) only**, never in the frontend; every browser subscription passes the AppSync Events **Lambda authorizer** — valid Cognito JWT, `/users/{userId}/*` enforces **token `sub` == path userId**, `/projects/{projectId}` enforces the subscriber's assigned-customer coverage (PGM union; admins pass). Build-task note + test hooks added. |
| **TM-2** ownership could outrun `assignedCustomers` scoping — a claim/assign/rule target need not cover the project's customer → dead-end owner + capture vector | m-1654 | **OPTION A pinned** (Workflows › envelope step 6; Security; Error model; Handlers › directory helper `covers_customer`): claim validates the **caller**, assign/transfer the **target**, rule evaluation the **target** — must hold a customer assignment covering the project's customer, else **400 `InvalidTarget`** (rule path: fail-safe skip, metric dimension `targetNotCovering`). OPTION B (ownership as an access key) rejected — an ADR-0024 boundary change needing solution-architect sign-off; recorded so a future product ask routes there. |
| **TM-3** PGM rule maintenance unscoped (could steer ANY customer's future assignments, incl. to itself) | m-1655 | **Scoping pinned** (Workflows › Rule maintenance scoping; Security › Cedar; HLD D3 amendment; contract rule-CRUD descriptions): PGM may create/update/delete only rules for customers covered by its **supervised PMs' assignments** toward **supervised-PM** targets (new additive `ProjectAssignmentRule` Cedar permit with `assignedCustomers.contains(targetCustomer) && supervisedPMs.contains(targetUserId)`; admin unscoped via the blanket). Out-of-scope → **403** before any write. Test hook: real-Cedar scoping matrix. |
| **TM-4** 404-before-403 existence oracle on command endpoints | m-1656 | **Accepted + recorded** (Workflows › envelope step 3; Error model › Existence-oracle note): the load necessarily precedes the decision (the context **is** the row); delivered per-item pattern; UUIDs unguessable; queue ids already disclosed to scoped holders. Aligning would force context-free collection decisions the owner-scoped permits cannot make. |
| **TM-5** rule/template CRUD "audited" claim had no pinned mechanism | m-1657 | **Pinned** (Handlers › Audit helper; Security › Audit): every rule/template create/update/delete writes one `identity_audit_entry` row **in the same transaction** (`rule.*` / `template.*` actions, target = resource id; delivered assignments.py pattern; the platform table + the component's INSERT grant are delivered — policy helper writes there from every component; build lifts the helper into `galaxy_common`). Full entity audit trail stays #18. Test hook added. |

### HLD questions resolved (1–11)

| # | Question | Answered in |
|---|---|---|
| 1 | Migration DDL + numbering | Data model (M01–M21, DSQL `ALTER` forms verified against the user guide; fallback noted) + Migration range note (allocation shortfall flagged to the factory) |
| 2 | Contract shapes | Contracts (paths, payloads, 409 bodies, AsyncAPI channels) — implemented in the three contract files |
| 3 | OCC claim implementation | Workflows (per-mode conditional SQL; retry = the §8.4 jittered whole-transaction retry, max 5) + Data model › OCC hot spots; the loser path distinguishes `AlreadyClaimed` (owner set) from `StateConflict` (other state change) via the re-read |
| 4 | Recall event payload | Workflows table + Contracts AsyncAPI table (owner null + status open + `action: recalled`, actor — pinned default m-1529) |
| 5 | Gate transaction details | Workflows › Gate transactions (count inside the txn); closed-guard sits **after** authorization (unauthorized callers learn nothing; authorized callers on a closed project get 409 `ProjectClosed`); readiness has no history row of its own (no event, attribute only — the delivered close transition keeps its delivered event); `readyForExecution` and close both require `Idempotency-Key`, replays return the original result, re-running after ready/close is idempotent |
| 6 | Rule evaluation service + target validation | Handlers (shared `assignment.apply_assignment_rules` for both creation paths; `assignment_rule_skipped` metric + dimensions; **mirror-table** directory helper chosen and justified) |
| 7 | Py-common policy change | Handlers › Py-common (`supervisedPMs` key + `assignedCustomers` union; backward-compat guard test; `supervised_pm_ids` reuse) |
| 8 | AppSync channel naming | UI › Live updates (`/projects/{projectId}` + new `/users/{userId}/followups`; cache-invalidation map per event) |
| 9 | Portal route map + gating | UI (routes table, control-hiding list, `data-testid` conventions) |
| 10 | MCP tools + evals | MCP and agents (12 tools with inputs/descriptions, auth propagation, 5 eval cases) |
| 11 | Seed/demo data | Configuration › Seed data (templates, rules, supervision — delivered seeding mechanism) |

### Pending interpretations (board m-1527 / m-1529)

Proceeding on the HLD's pinned defaults; both are small deltas if product
answers otherwise (neither blocks build):

- **m-1527 (readiness gate vs #16 `documentRequirementStatus`):** default —
  the gate stays **checklist-only**; the `document_type_binding` column (M08)
  is the reserved seam. If product picks "consume now": one additive spec
  delta + the gate handler reads #16's surface per bound item (fail-closed —
  503 refuses the gate). No schema churn either way.
- **m-1529(1) (recall event count):** default — recall publishes **exactly
  one** `ProjectTaskAssignmentChangeEvent` carrying `owner: null`,
  `status: "open"`, `action: "recalled"` and the actor. If product requires
  both events: the recall transaction adds the delivered
  `ProjectTaskStateChangeEvent` outbox row (one line; the payload contract
  is unchanged either way).
- **m-1529(2) (overdue PM scope):** default — PM scope = **owned** projects
  (consistent with the ownership model and the PGM derivation). If product
  means assigned-customer scoping: the overdue/follow-up handler predicate
  changes from `owner IN (visible projects)` to the delivered
  assigned-customer row filter (one predicate; the index M13 serves the
  owned reading, M14 the follow-ups either way).