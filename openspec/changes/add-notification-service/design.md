# Design

## Context

See proposal.md — Why. The platform delivers everything this change consumes:
`event-hub` (delivered `2026-12-05-add-event-hub`: TMF688 hub/listener
registration, per-consumer SQS + DLQ with `maxReceiveCount` 5, the transactional
outbox with a shared sweeper over `GALAXY_OUTBOX_TABLES`, hub-boundary envelope
validation and the idempotent-consumption contract), `product-ordering`
(`ProductOrderCreateEvent`, `ProductOrderStateChangeEvent`), `orchestration`
(`PlanJeopardyRaisedEvent`, `PlanMilestoneReachedEvent` — the delivered
`galaxy.orchestration.*` set), `project-management` (`MilestoneStateChangeEvent`,
`ProjectTaskStateChangeEvent`; tasks carry owner, due date and status) and
`identity-access` (Cognito + Cedar, TMF672 role assignments, fail-closed policy
service). The component-registration precedent for a consumer is orchestration's
deploy-time hub listener custom resource (ADR-0002/0003/0004 patterns: per-consumer
delivery provisioning, per-component M2M publisher identities).

Constraints that shape the approach (AGENTS.md §2, §5, §8): contract-first
OpenAPI 3.1 / AsyncAPI 3.0, TMF630 conventions (`Idempotency-Key`,
`X-Total-Count`, TMF `Error`), Aurora DSQL (typed columns for anything filtered
or sorted, `jsonb` only for opaque payloads, `CREATE INDEX ASYNC`, no
`CREATE TYPE`, OCC retry), EventBridge custom bus with the transactional
outbox, Cognito JWT + Cedar fail-closed, Lambda Durable Functions only where a
wait or saga exists (this change has none — processing is short), `us-east-2`,
no VPC/NAT, no banned services, idle cost near zero. Board decision **m-1457**
(the analyst's eight scope decisions) is adopted in full, not re-opened:
rules-as-data, the service-owned deadline sweep with once-per-item-per-due-date
semantics, PO-sent = accepted-from-CPQ, at-risk seeded disabled, internal users
only, event-time recipient resolution, and the OM-NFR-14 30 s propagation bound.

Three decisions need recording because they are new patterns or a new service:
the component shape (ADR-0026), the deadline sweep (ADR-0027) and the email
transport/retry design (ADR-0028).

## Goals / Non-Goals

**Goals:**

- A new `services/notifications/` component that turns hub events and scheduled
  deadline checks into per-recipient in-app and email notifications for internal
  users, within the OM-NFR-14 propagation bound (p95 ≤ 30 s).
- Configurable notification rules as DSQL data behind a TMF630-style API:
  adding/changing/enabling a notification is configuration, not code — including
  listener-query coverage for newly referenced event types.
- Six seeded OM-PM-81 categories (jeopardy, milestone reached, PO sent, task
  due, overdue, at-risk-disabled) that pass the spec's seed-rule scenario on a
  fresh deployment.
- An idempotent, deduplicated, fault-isolated consumption path: hub SQS + DLQ,
  event-id dedup, and sweep checkpoints that make "once per category per due
  date" hold across restarts, redeliveries and manual triggers.
- Bounded, observable email delivery (SES or capture transport, bounded retries,
  operations failed-list + audited resend) that can never block the in-app
  notification.
- Live UI announcement: `NotificationCreateEvent`/`NotificationStateChangeEvent`
  on the hub via the outbox, plus best-effort per-user AppSync Events publish so
  connected Studio/Portal views update without a reload.
- A read-only, caller-scoped `list_my_notifications` MCP tool over the
  AgentCore Gateway for the project-status agent and `galaxy-copilot`.

**Non-Goals (design-level boundaries):**

- No customer-facing channel (OM-PM-82 stays with the external TMF681 messaging
  platform on the same hub events); no per-user preferences or digest batching.
- No durable executions anywhere in this component (no waits, no sagas); no
  new event contracts in other components; no ownership of task/project/user
  data — resolution reads them live.
- No at-risk activation (rule seeded disabled until `add-four-date-model`);
  no real mail system; no UI screens in this change (the bell/list surfacing
  belongs to the owning Studio/Portal changes consuming this API).

## Decisions

- **D1 — New shared component as a pure hub-event consumer with rules-as-data
  (ADR-0026).** `services/notifications/` consumes hub events, owns no other
  component's data, and expresses every notification as a DSQL rule row managed
  through a TMF630-style API. Alternatives rejected: folding notifications into
  event-hub or project-management (couples delivery policy to their release
  trains); a per-event notification row with a recipient list (per-user scoping
  and unread counts become join problems — fan-out on write keeps every read
  owner-keyed). The component's own dedicated ADK agent is **deferred**: the
  spec'd MCP tool is consumed by the project-status agent and copilot, and an
  agent with no persona or chat surface is dead weight — a visible,
  challengeable deviation from the §2.1 every-component convention, recorded in
  ADR-0026.
- **D2 — Consumer mechanics: plain SQS-driven Lambda, two-layer dedup.** One
  SQS queue + DLQ (`maxReceiveCount` 5) fed by a hub delivery rule; a Powertools
  event-handler Lambda. Dedup: a DynamoDB consumed-event marker (TTL) as the
  fast-path skip, and a DSQL unique key `(source_event_id, recipient_user_id,
  channel)` on notification rows as the authoritative guarantee — a redelivery
  after a partial commit can never create a second notification. No durable
  execution: processing is short and stateless (§8.3 reserves durable
  executions for waits/sagas).
- **D3 — Listener registration is reconciled, not static.** Deploy-time
  registration (CDK custom resource, orchestration's pattern) covers the seeded
  event types; the service also re-checks/extends the hub listener query at
  runtime whenever an enabled rule references an uncovered event type, so
  "new event type → enable a rule" stays config-only. Alternative rejected:
  static CDK registration only (a deploy per new event type would contradict
  rules-as-data).
- **D4 — Recipient resolution reads live over M2M; no local projection.**
  Task owner (from the task record), project PM (order → project → PM
  assignment), role holders (TMF672) and user email addresses are read
  synchronously from project-management and identity-access REST APIs with the
  component's M2M client. Same no-projection stance as ADR-0005's rationale
  (drift risk outweighs read cost at showcase scale); unresolved specifiers
  produce no notification and are recorded for operations diagnosis.
- **D5 — Deadline sweep: service-owned, scheduled, checkpointed per due date
  (ADR-0027).** EventBridge Scheduler run (default hourly) + an authorized
  on-demand trigger for demos; live reads of open tasks with due dates; each
  sweep notification is committed in one DSQL transaction with a checkpoint row
  unique on `(task_id, category, due_date)` — restarts never re-notify, and a
  due-date change is a new key that re-opens notification with no invalidation
  logic. `ProjectTaskStateChangeEvent` is consumed as a freshness aid (retire
  checkpoints of closed tasks), never as a correctness dependency. Sweep
  notifications carry a deterministic synthetic source id
  (`sweep:<taskId>:<category>:<dueDate>`) and reuse the whole event path.
- **D6 — Email via a configured transport abstraction with bounded
  in-invocation retries (ADR-0028).** `EmailTransport` with `ses` (SES v2
  `SendEmail`, execution role, no keys) and `capture` (HTTPS POST to the
  email-capture simulator; dev/demo default) selected by stack configuration —
  never user-editable, so no SSRF surface. In-app commits first; email sends
  after; 3 in-invocation attempts, then `failed` + last error; recovery is the
  audited operations resend. No email queue: §2.4 forbids retrying in two
  layers, and the consumer's SQS redrive already owns event-delivery retries.
- **D7 — Live UI updates: hub announcements are the durable contract; AppSync
  Events publish is best-effort.** Every created/changed notification is
  announced on the hub through the transactional outbox (spec requirement,
  feeds audit and any external listener). The same handler additionally
  publishes a lightweight per-user live message to the AppSync Events channel
  (AGENTS.md §2.6) when an AppSync endpoint is configured; the publish is
  fail-open so a missing AppSync deployment can never fail notification
  creation. The owning UI changes decide subscribe-vs-poll on top of these.
- **D8 — Rule evaluation reads enabled rules per batch from DSQL.** Showcase
  volumes make the read trivially cheap and eliminate cache-staleness between
  a rule edit and the next event ("rule update takes effect without a deploy"
  holds immediately). An in-memory TTL cache is a possible later optimization,
  not designed in.
- **D9 — MCP tool surface: read-only `list_my_notifications` only.** The
  notifications OpenAPI is exposed through the AgentCore Gateway; the tool maps
  to the recipient-scoped list endpoint (recipient derived from the calling
  user's token), performing no side effects. Mark-as-read and rule management
  are deliberately not tools (side effects stay behind human-authenticated,
  Cedar-authorized endpoints).

## Risks / Trade-offs

- **Resolution-chain outage (project-management / identity-access down) delays
  notifications** → the consumer fails the batch, SQS redelivers (up to 5),
  then DLQ + event-hub redrive; per-specifier isolation means one failing
  specifier is recorded as unresolved rather than sinking the whole event where
  the data simply says "no owner". Mitigation: bounded retries, DLQ visibility,
  ops redrive; unresolved records are operations-visible.
- **AppSync Events not deployed in dev yet** → the live "no page reload" leg
  has no transport. Mitigation: D7 makes the publish conditional and fail-open;
  hub announcements remain the guaranteed channel and the UI changes own
  wiring AppSync. Tracked as an open question, not a blocker.
- **Sweep reads make project-management a scheduled dependency** → if it is
  down, the run fails and retries next schedule; no notifications are lost
  because checkpoints exist only for successfully notified tasks.
- **Fan-out multiplies rows** (one per recipient per channel-source) → bounded
  at showcase scale; retention/cleanup policy is set in the detailed design
  (open question below), not left implicit.
- **In-invocation email retries burn consumer time on a persistently failing
  transport** → bounded at 3 short attempts; the in-app notification and its
  announcement are already committed, so the propagation bound is unaffected;
  the failed list + resend is the designed recovery.
- **Listener reconciliation adds a runtime write path to the hub** →
  registration is idempotent (201/409 → done, orchestration's pattern); a
  failed reconcile delays only *new-event-type* rules, never corrupts state.
- **Due-date/timezone semantics in the sweep** (UTC day boundaries vs local
  business days) → LLD must pin this; the spec's scenarios are date-granular
  and unaffected either way, but the choice must be explicit and tested.

## Migration Plan

Greenfield component — no existing behavior to migrate:

1. Deploy the CDK stack: DSQL tables (+ unique constraints, async indexes),
   DynamoDB dedup table (TTL), SQS queue + DLQ, consumer/sweep/API Lambdas,
   HTTP API with Cognito authorizer, EventBridge Scheduler rule, the component
   M2M client (ADR-0003/0004 pattern; added to the hub's audience list), and
   the deploy-time hub listener registration custom resource for the seeded
   event types.
2. Register the component's outbox table with the shared outbox sweeper
   configuration (`GALAXY_OUTBOX_TABLES`) so announcement recovery works.
3. Seed the six rules idempotently post-deploy (ensure-by-natural-key; at-risk
   seeded `enabled=false`) — the seed-rule spec scenario asserts they exist on
   a fresh deployment.
4. Deploy the email-capture simulator transport and point the dev/demo
   transport config at it.
5. **Rollback:** delete the stack; nothing outside the component depends on its
   data (hub events are additive; the external messaging platform's listener is
   out of scope and unaffected). No data migration in either direction.

## Open Questions

- **Notification retention:** how long in-app notifications and delivery
  attempts are kept (proposed: 180 days, cleaned by the sweep or a small
  scheduled job). Deferrable — no spec scenario depends on a specific window.
- **Sweep interval default:** hourly proposed; configurable in stack
  parameters. The demo uses the authorized on-demand trigger. Deferrable.
- **Who owns the AppSync Events API provisioning** (platform baseline vs the
  first UI change that needs it). The notifications side is config-optional
  (D7), so either answer works without rework.
- **Exact M2M read endpoints and audiences** for the project-management task
  reads and identity-access role/user reads — LLD detail against the delivered
  contracts.

## High-level design

### Component view

```mermaid
flowchart LR
  subgraph producers["Existing event producers (unchanged)"]
    PO["product-ordering<br/>ProductOrderCreateEvent<br/>ProductOrderStateChangeEvent"]
    ORCH["orchestration<br/>PlanJeopardyRaisedEvent<br/>PlanMilestoneReachedEvent"]
    PM["project-management<br/>MilestoneStateChangeEvent<br/>ProjectTaskStateChangeEvent"]
  end

  subgraph hub["event-hub (existing, unchanged)"]
    BUS[("EventBridge custom bus<br/>TMF688 hub + listeners")]
    SWEEPER["shared outbox sweeper<br/>(EventBridge Scheduler)"]
  end

  Q["notifications SQS queue + DLQ<br/>(NEW, maxReceiveCount 5)"]

  subgraph notif["notifications component (NEW)"]
    CONSUMER["event-consumer Lambda<br/>(SQS event handler)"]
    SWEEP["deadline-sweep Lambda<br/>(EventBridge Scheduler)"]
    API["REST API Lambda<br/>rules / notifications / ops"]
    RQ["rule-command async queue<br/>(§8.2 async entry)"]
    DSQL[("Aurora DSQL<br/>rules, notifications,<br/>delivery attempts, checkpoints,<br/>unresolved records, outbox")]
    DEDUP[("DynamoDB<br/>consumed-event dedup (TTL)")]
  end

  subgraph reads["Existing read sources (M2M, unchanged)"]
    PMAPI["project-management REST<br/>tasks: owner, dueDate, status<br/>projects, order links"]
    IAAPI["identity-access REST<br/>TMF672 role holders,<br/>user email"]
  end

  subgraph delivery["Delivery"]
    APPSYNC["AppSync Events<br/>per-user channel (best-effort)"]
    SES["Amazon SES v2 (config: ses)"]
    CAPTURE["email-capture simulator<br/>(config: capture; NEW)"]
  end

  subgraph consume["Consumers (existing, unchanged)"]
    UI["Studio / Project Portal<br/>bell + notification list<br/>(UI changes own screens)"]
    GW["AgentCore Gateway"]
    AGENTS["project-status agent /<br/>galaxy-copilot"]
  end

  PO -- "outbox publish" --> BUS
  ORCH -- "outbox publish" --> BUS
  PM -- "outbox publish" --> BUS
  BUS -- "delivery rule (listener query)" --> Q
  Q --> CONSUMER
  CONSUMER -- "dedup fast-path" --> DEDUP
  CONSUMER -- "match rules, resolve,<br/>commit notifications + outbox" --> DSQL
  CONSUMER -- "resolve recipients" --> PMAPI
  CONSUMER -- "resolve roles / emails" --> IAAPI
  CONSUMER -- "email send (after commit)" --> SES
  CONSUMER -- "email send (after commit)" --> CAPTURE
  CONSUMER -- "live announcement (fail-open)" --> APPSYNC
  SWEEP -- "read open tasks with due dates" --> PMAPI
  SWEEP -- "checkpoint + notify (1 tx)" --> DSQL
  API -- "rule CRUD, list/read/mark-read,<br/>resend, unresolved, trigger sweep" --> DSQL
  RQ --> API
  DSQL -- "outbox rows" --> SWEEPER
  SWEEPER -- "republish / publish" --> BUS
  APPSYNC -- "live updates" --> UI
  BUS -- "NotificationCreate/StateChangeEvent" --> UI
  API -- "OpenAPI via gateway" --> GW
  GW -- "list_my_notifications (MCP)" --> AGENTS
```

New: the whole `notif` subgraph, the queue `Q`, the capture simulator
`CAPTURE`. Existing and unchanged: everything else — the service only consumes
events and reads REST APIs; no producer or hub requirement changes.

### Responsibilities and TMF mapping

| Component / unit | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `notifications` (new component, `services/notifications/`) | Consume hub events as a TMF688 listener; evaluate rules; resolve recipients; create per-recipient notifications; announce them; scoped read API; MCP tool | TMF688 (listener); custom `notificationRule` + `notification` resources in TMF630 style; emits `NotificationCreateEvent`/`NotificationStateChangeEvent` (TMF688 events) | `notifications` (new) |
| `event-hub` (existing) | Deliver matching events to the notifications queue; validate envelopes; publish outbox events; DLQ redrive for the consumer's dead-letter | TMF688 hub/listener registration; delivery | `event-hub` (no change) |
| `product-ordering` (existing) | Publish PO create / accepting state-change events (PO-sent category) | TMF622 events | `product-ordering` (no change) |
| `orchestration` (existing) | Publish jeopardy and milestone-reached events | TMF701-adjacent plan events | `orchestration` (no change) |
| `project-management` (existing) | Publish milestone/task state events; serve task/project/order-link reads for sweeps and `projectPm`/`taskOwner` resolution | TMF701/697/646 + custom `customerProject`, `projectTask` reads | `project-management` (no change) |
| `identity-access` (existing) | Role-holder queries (TMF672) and user email resolution; Cedar policies for rule management, ops actions, per-user scoping | TMF672; policy service | `identity-access` (no change) |
| `apps/studio`, `apps/project-portal` | Bell indicator + notification list consuming the new API and the live announcements (screens owned by the UI changes) | — | `studio`, `project-portal` (no change here) |
| AgentCore Gateway + ADK agents | Expose `list_my_notifications` as a scoped read-only MCP tool used by project-status/copilot | — | `ai-agents` (tool consumer, no roster change) |
| `simulators/email-capture` (new simulator transport) | Record sent emails for tests/demos; scriptable failures for the retry demo | capture contract (simulator OpenAPI) | `simulators` |

### Key flows

**Sync path — rule management and read-side commands (Studio admin / user):**

```mermaid
sequenceDiagram
  autonumber
  participant U as "Studio admin / user"
  participant GW as "API Gateway (Cognito JWT)"
  participant A as "notifications API Lambda"
  participant VP as "Verified Permissions"
  participant D as "Aurora DSQL"
  participant H as "event-hub (TMF688)"

  U->>GW: "POST/PATCH /notificationRule (Idempotency-Key)"
  GW->>A: "authenticated request + X-Correlation-Id"
  A->>VP: "authorize manageNotificationRules"
  alt "policy denies or unavailable"
    VP-->>A: "deny / error"
    A-->>U: "403 (or 503 fail-closed), TMF Error"
  else "allowed"
    A->>D: "idempotent rule write (or mark-as-read on own row)"
    D-->>A: "committed (+ outbox row for state changes)"
    A->>H: "ensure listener query covers enabled rules' event types (idempotent reconcile)"
    A-->>U: "200/201 with resource; effective on next event, no deploy"
  end
```

**Async path — hub event to notifications (the core flow, OM-NFR-14 ≤ 30 s):**

```mermaid
sequenceDiagram
  autonumber
  participant O as "orchestration (publisher)"
  participant B as "EventBridge bus (event-hub)"
  participant Q as "notifications SQS + DLQ"
  participant C as "event-consumer Lambda"
  participant K as "DynamoDB dedup"
  participant D as "Aurora DSQL"
  participant P as "project-management / identity-access (M2M reads)"
  participant T as "email transport (ses or capture)"
  participant S as "AppSync Events (per-user)"

  O->>B: "PlanJeopardyRaisedEvent (outbox, correlationid + orderid)"
  B->>Q: "delivery rule match → queue message"
  C->>K: "conditional write on eventId (fast-path skip)"
  alt "already consumed"
    C-->>Q: "ack, no effect"
  else "new event"
    C->>D: "load enabled rules (per batch)"
    alt "no enabled rule matches"
      C-->>Q: "ack, no effect"
    else "match"
      C->>P: "resolve specifiers (projectPm / role / user / taskOwner)"
      P-->>C: "current recipients + emails; gaps recorded"
      C->>D: "1 tx: notification rows (unique event+recipient+channel)<br/>+ unresolved records + outbox rows"
      D-->>C: "committed"
      C-->>Q: "ack"
      par "after commit, best-effort"
        C->>S: "live per-user announcement (fail-open)"
      and
        C->>T: "email send per recipient (bounded retries)"
        T-->>C: "outcome"
        C->>D: "record delivery attempt outcome"
      end
    end
  end
```

Hub announcements (`NotificationCreateEvent`) leave via the outbox → shared
sweeper/publish path like every component's events, so connected UIs and any
external listener see them without this change's consumer being in the path.

**Sweep path — task due / overdue (ADR-0027):**

```mermaid
sequenceDiagram
  autonumber
  participant EB as "EventBridge Scheduler<br/>(or authorized ops trigger)"
  participant W as "deadline-sweep Lambda"
  participant P as "project-management REST (M2M)"
  participant D as "Aurora DSQL"
  participant R as "rule evaluation + resolution<br/>(same machinery as event path)"

  EB->>W: "scheduled (or on-demand) run"
  W->>P: "paged read: open tasks with due dates"
  loop "each task"
    W->>D: "checkpoint lookup (taskId, category, dueDate)"
    alt "already checkpointed for this due date"
      W->>W: "skip"
    else "new (task, category, dueDate)"
      W->>R: "evaluate task-due / task-overdue rules,<br/>resolve recipients"
      R->>D: "1 tx: notification(s) + checkpoint row<br/>+ outbox rows (synthetic source id)"
    end
  end
  Note over W,D: "Due-date change = new key → re-opens naturally;<br/>closed tasks' checkpoints retired via<br/>ProjectTaskStateChangeEvent or expiry"
```

**Failure paths:**

```mermaid
sequenceDiagram
  autonumber
  participant Q as "notifications SQS"
  participant DL as "DLQ"
  participant OP as "operations (Studio)"
  participant C as "consumer / resend path"
  participant T as "email transport"
  participant D as "Aurora DSQL"

  Note over Q,DL: "Consumer crash / persistent fault"
  Q->>C: "deliver (attempt n)"
  C--xQ: "handler fails (e.g. resolution source down)"
  Q->>C: "redelivery ... up to maxReceiveCount 5"
  Q->>DL: "move to dead-letter (no infinite retry)"
  OP->>DL: "list / inspect / redrive (event-hub ops, audited)"
  DL->>Q: "redrive → dedup or unique key prevents double effect"

  Note over C,T: "Email transport failing (ADR-0028)"
  C->>D: "in-app notification + announcement already committed"
  C->>T: "attempt 1..3 (bounded, short backoff)"
  T--xC: "rejects each time"
  C->>D: "mark delivery failed + last error; no further attempts"
  OP->>C: "authorized resend (audited: operator, time)"
  C->>T: "re-send"
  C->>D: "outcome → sent"
```

Dedup guarantees across all failure paths: the DynamoDB marker skips
redelivered events fast; the DSQL unique key `(source_event_id,
recipient_user_id, channel)` is authoritative even when a previous invocation
committed notifications but died before ack — a redelivery inserts nothing.

### Events

All events use the platform envelope: CloudEvents 1.0,
`type = galaxy.<component>.<TmfEventType>`, `source = urn:galaxy:<component>`,
`subject` = affected resource id, extensions `correlationid` (and `orderid` on
order-scoped events). Produced events go through the transactional outbox with
the shared sweeper as recovery.

**Consumed (all existing producers; the service changes no contract):**

| CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| `galaxy.product-ordering.ProductOrderCreateEvent` | product-ordering | notifications | PO-sent category: order accepted from CPQ |
| `galaxy.product-ordering.ProductOrderStateChangeEvent` | product-ordering | notifications | PO-sent category: accepting state changes on the order |
| `galaxy.orchestration.PlanJeopardyRaisedEvent` | orchestration | notifications | jeopardy category |
| `galaxy.orchestration.PlanMilestoneReachedEvent` | orchestration | notifications | milestone-reached category |
| `galaxy.project-management.MilestoneStateChangeEvent` | project-management | notifications | milestone-reached category (milestone state leg) |
| `galaxy.project-management.ProjectTaskStateChangeEvent` | project-management | notifications | freshness aid for the sweep: retire checkpoints of closed tasks, notice due-date changes (never a correctness dependency, ADR-0027) |

**Produced (new, `contracts/asyncapi/notifications.asyncapi.yaml`):**

| CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| `galaxy.notifications.NotificationCreateEvent` | notifications (outbox) | connected Studio/Portal views (via hub/AppSync wiring), audit, any registered external listener | a notification was created for a recipient |
| `galaxy.notifications.NotificationStateChangeEvent` | notifications (outbox) | same | a notification's state changed (read, delivery outcome) |

The listener query registered against the hub covers exactly the event types
referenced by enabled rules (deploy-time seed + runtime reconcile, D3), so the
service never consumes unrelated types; an event matching no enabled rule is
acked without effect (spec scenario).

### Data ownership

**Owned by `notifications` (Aurora DSQL unless noted):**

| Store | Contents | Key access patterns |
|---|---|---|
| `notification_rule` | rules: trigger (event type or sweep category), payload filter (`jsonb`, opaque), channels, recipient specifiers, severity, template, `enabled` | list by enabled state; natural-key lookup for idempotent seeding |
| `notification` | one row per recipient: rule ref, category, `source_event_id`, `order_id`, `correlation_id`, rendered title/body, read state, delivery state | **owner-keyed**: list/count by `(recipient_user_id, created_at DESC)`; unread filter; unique `(source_event_id, recipient_user_id, channel)` for dedup |
| `notification_delivery_attempt` | per-send attempts: status, error reason, operator/time on resend | by notification id |
| `deadline_sweep_checkpoint` | `(task_id, category, due_date)` → notified-at; unique constraint is the once-per-due-date guarantee | point lookup by task; expiry/retirement for closed tasks |
| `notification_unresolved_resolution` | operations-visible record of specifier-resolution gaps (rule, task/event ref, specifier) | list for ops diagnosis |
| outbox rows | announcement events in the same transaction as state changes | shared outbox sweeper |
| DynamoDB consumed-event table (TTL) | fast-path dedup marker per `eventId` | conditional write by event id |

**Read but not owned (live M2M reads, no projection — D4):** tasks (owner,
due date, status), projects and order→project links (project-management);
TMF672 role holders and user email addresses (identity-access/Cognito).

**Read models:** the Studio/Portal bell and notification list read the
notifications API directly — the per-recipient table *is* the read model; no
separate projection is needed. Unread count is an owner-keyed aggregate.

### Integration

| System / endpoint | Transport | Auth | Notes |
|---|---|---|---|
| event-hub (listener registration, event publish) | REST (TMF688) + EventBridge bus | component M2M client (ADR-0003/0004 pattern; added to hub audience) | deploy-time registration CR + runtime reconcile; publish via outbox |
| notifications SQS queue + DLQ | SQS event-source mapping | IAM (service role) | `maxReceiveCount` 5; DLQ redrive via event-hub ops |
| project-management REST reads | sync HTTPS | M2M client credentials + `X-Correlation-Id`/`traceparent` | paged task reads for the sweep; task/project/order-link lookups for resolution |
| identity-access REST reads (TMF672 roles, users) | sync HTTPS | M2M client credentials | role-holder and email resolution at event time |
| email transport `ses` | SES v2 `SendEmail` (HTTPS API) | Lambda execution role (no keys, no secret) | config-selected; verified sender identity |
| email transport `capture` | sync HTTPS POST to simulator | none beyond network (simulator is admin-free capture; non-prod) | fixed stack-config URL — not user-editable, no SSRF surface (ADR-0028) |
| AppSync Events | HTTPS publish | configured per platform pattern | per-user channel; best-effort, fail-open (D7) |
| AgentCore Gateway | MCP tool invocation | caller's token forwarded; gateway auth | read-only tool, recipient = calling user |

**Simulator behavior needed:** the email-capture transport records
`{to, subject, body, correlationId}` per message and supports scenario control
(`/_sim`-style) to script failures — required for the bounded-retries demo and
for contract/integration tests asserting sent content without a real mail
system.

### Agents and MCP

- **MCP tool (this change):** `list_my_notifications` — the notifications
  OpenAPI (exposed through AgentCore Gateway like every component's) yields a
  read-only query of the **calling user's own** notifications. Scoping is
  structural: the endpoint derives the recipient from the authenticated caller,
  so a filter naming another user can only ever return empty (spec scenarios).
  No side-effecting operation (mark-as-read, rule management, resend) is
  exposed as a tool.
- **Agent usage:** the project-status agent and `galaxy-copilot` supervisor
  use the tool to answer "what needs my attention" questions with the user's
  live notification list. They act only through gateway tools (§2.5).
- **No dedicated notifications agent in this change** (D1/ADR-0026): the
  component has no chat persona or UI surface yet; the tool satisfies the
  convention's purpose (agents act through tools). If a notifications agent is
  wanted later, it is a small addition on the same tool surface.
- **Model profile:** any consuming agent keeps its existing profile reference
  (`fast`/`reasoning` via `model-registry`); this change adds no model
  dependency.

### Security

Trust boundaries and controls (the security reviewer builds the STRIDE model
from this):

- **User → API:** Cognito JWT on every endpoint (401 without a token); Cedar
  authorization, fail closed (503 on policy outage): `manageNotificationRules`
  (admin) for rule CRUD; `operateNotifications` (order-operations) for the
  failed-delivery list, resend and unresolved-resolution views; user endpoints
  require no special policy because **the recipient is always the token
  subject** — another user's notification id is a 404 with a TMF `Error` and
  discloses nothing (spec scenario).
- **Component → component:** the notifications M2M client (confidential,
  secret only in Secrets Manager, Cedar-bound to `sourceComponent=notifications`
  per ADR-0003/0004) for hub registration/publish and the project-management /
  identity-access reads. No user tokens are stored or forwarded by the
  consumer (events carry no caller).
- **Hub events:** delivered over the IAM-restricted bus; treated as trusted
  platform data but validated (envelope required at the hub boundary already)
  and never executed — payloads are data for rule filters and templates only.
  Templates render with simple substitution; **no template can trigger
  network, file or code execution** (same stance as JSONata mappings).
- **Email transport:** the transport selection and capture URL are fixed stack
  configuration (SSM/env), never rule- or user-editable — no SSRF surface. SES
  uses the execution role (no long-lived keys). Email bodies are never logged;
  logs carry ids, correlation ids and outcomes only (redaction per §8.5).
- **AppSync publish:** best-effort and fail-open; a failure here can never
  escalate into a notification failure or leak data (channel is per-user).
- **Secrets:** none new beyond the M2M client secret (Secrets Manager); no
  secrets in step results, logs or DSQL.
- **Data classification:** notification content is internal operational data
  (order/task references, internal user names and email addresses). Internal
  user emails are personal data of low sensitivity — stored only as needed for
  resolution reads (not persisted in notifications beyond what rendering
  requires), excluded from logs, and invisible across users.

### NFRs

- **Latency:** sync read APIs (list, unread count, mark-as-read) p95 < 500 ms;
  rule management p95 < 1 s. **Propagation bound (OM-NFR-14): event published →
  notification created p95 ≤ 30 s** — budget: bus → queue < 1 s, consumer
  (dedup + rules + resolution reads + commit) < 5 s typical; email sending and
  AppSync publish happen after commit and outside the bound.
- **Sweep:** default hourly + on-demand trigger; a run over the showcase
  scale (< ~1,000 open tasks with due dates) completes in well under a minute
  with paged reads.
- **Showcase volumes:** ~50 internal users; a few hundred hub events/day
  matching rules; ≤ tens of thousands of notification rows/year before
  retention cleanup (open question). No load-scale NFR beyond the propagation
  bound is asserted here (NFR baseline owns those).
- **Availability:** hub delivery guarantees no matching event is silently
  missed (acknowledged-registration requirement); the consumer's DLQ + redrive
  cover faults; a resolution-source outage degrades to retries/DLQ, never to
  silent loss. Policy-service outage fails closed (403/503), never open.
- **Idle-cost note:** every service in this design is scale-to-zero or
  per-operation billed — Lambda, SQS, EventBridge (bus + Scheduler), API
  Gateway HTTP API, DSQL (serverless), DynamoDB on-demand, SES (per message,
  ~$0.10/1,000), AppSync Events (usage-billed). **No service here carries an
  hourly charge; idle cost stays ≈ $0.** No ADR-for-cost is needed; the only
  judgment calls (ADR-0026/0027/0028) are recorded for pattern reasons.

### AWS fit

Services used: API Gateway HTTP API, Lambda, SQS (+ DLQ), EventBridge custom
bus + EventBridge Scheduler, Aurora DSQL, DynamoDB, S3 (shared event archive /
outbox conventions), Amazon SES v2, AppSync Events, AgentCore Gateway,
Secrets Manager, Cognito, Verified Permissions, CloudWatch/X-Ray.

Confirmation against AGENTS.md §7:

- **Region:** everything deploys in `us-east-2` (SES, AppSync Events, DSQL and
  AgentCore are all available there); nothing in `us-east-1`; no cross-Region
  feature used.
- **No VPC/NAT:** every integration is a public AWS API or an HTTPS call from
  Lambda — no VPC-bound service, no NAT gateway.
- **Free plan:** no MSK/Kinesis/Neptune/MemoryDB; no banned service. SES and
  AppSync Events are Free-plan-available, usage-billed.
- **Cost:** no always-on compute, no hourly-charged resource (see idle-cost
  note). Tagging `project=galaxy`, `env=<env>`, `component=notifications` on
  every resource; `cdk-nag` clean; only service/execution roles, least
  privilege, no IAM users.
- **No deviation from §2/§5/§7** — the design stays inside the decided
  architecture; the new component and its patterns are recorded as ADR-0026/
  0027/0028 rather than as constraint exceptions.

## For detailed design

Questions the technical designer must answer (against the delivered contracts
and DSQL rules — §8.4):

1. **DDL** for all six stores: typed columns for every filtered/sorted field
   (`recipient_user_id`, `created_at`, `read_state`, `enabled`,
   `source_event_id` …), `jsonb` only for opaque filter/template payloads,
   `CREATE INDEX ASYNC`, the unique constraints `(source_event_id,
   recipient_user_id, channel)` and `(task_id, category, due_date)`, OCC retry
   wiring, and the retention/cleanup mechanism for notifications, delivery
   attempts and retired checkpoints.
2. **Contracts:** `contracts/openapi/notifications.openapi.yaml` (rule CRUD +
   notifications list/get/mark-read + unread count + ops: failed list, resend,
   unresolved list, sweep trigger — TMF630 conventions, `Idempotency-Key`,
   paging headers, TMF `Error` responses) and
   `contracts/asyncapi/notifications.asyncapi.yaml` (the two new event types,
   payload schemas linked to the OpenAPI resources); the email-capture
   simulator's contract under `contracts/openapi/simulators/`.
3. **Recipient resolution call chain:** exact project-management and
   identity-access endpoints, M2M audiences, order→project→PM lookup path,
   per-specifier failure handling (recorded-unresolved vs retriable), and
   where user email addresses come from (Cognito attribute vs identity-access
   user resource).
4. **Seed rules:** the six seed-rule payloads (natural keys for idempotent
   seeding), the seeding mechanism (post-deploy step vs custom resource), and
   the at-risk rule's reserved event-type reference while disabled.
5. **Template model:** template fields on the rule (subject/body per channel),
   substitution semantics, and the no-execution guarantee for rendering.
6. **Listener reconcile mechanics:** the registration custom resource and the
   runtime reconcile trigger point (rule write path), idempotency (201/409 →
   done), and failure behavior (retry on next rule write; never blocks the
   rule commit).
7. **IAM/CDK:** stack layout, per-function roles (consumer: DSQL, DynamoDB,
   SQS, hub publish, transport sends, read APIs; sweep: DSQL, hub publish,
   project-management read; API: DSQL, hub reconcile), the M2M client
   provisioning per ADR-0003/0004, and hub-audience addition.
8. **AppSync Events:** channel naming, auth mode, config key, and the
   fail-open publish wrapper.
9. **Async rule-command queue** wiring for §8.2 (queue + shared idempotent
   handler), or a documented rationale if the convention is intentionally
   scoped to core command APIs.
10. **Observability:** metrics (consumed/matched/created/failed, dedup hits,
    delivery outcomes, sweep durations), alarms (DLQ depth, delivery-failed
    rate), and correlation-id propagation through events → notifications →
    emails → MCP tool calls.
11. **Due-date semantics:** UTC day boundary convention for the sweep window
    and the checkpoint `due_date` key, pinned with tests.