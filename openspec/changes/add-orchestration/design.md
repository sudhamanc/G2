# Design

## Context

See proposal.md — Why. The platform delivers everything orchestration builds on:
`service-ordering` (TMF641 decomposition — service orders exist but nothing
consumes them), `service-catalog` + `packages/fulfillment-dsl` (the published,
versioned, immutable fulfillment-pattern DSL 1.0 and the **shared pure
expander** `expand(document, sample) -> PlanPreview` that the dry run and the
real plan builder must both use), `integration-hub` (the delivered GALAXY_HUB_SEAM
`POST /invoke` / `POST /poll` with the **durable-caller extension**: `callbackId`
on invoke, hub-owned `callback_correlation` store, durable completion of
Durable Functions waits — ADR-0016/0017), `event-hub` (TMF688 hub, per-consumer
SQS + DLQ, outbox sweeper over `GALAXY_OUTBOX_TABLES`), `product-ordering`
(TMF622 orders, revisions as referencing orders, `fulfillmentStatusReport`
internal path) and `identity-access` (Cognito + Cedar, fail-closed).

Constraints that shape the approach (AGENTS.md §2, §5, §8): contract-first
OpenAPI/AsyncAPI, TMF630 conventions, Aurora DSQL (typed columns for anything
filtered or sorted, `jsonb` only for opaque payloads, `CREATE INDEX ASYNC`, no
`CREATE TYPE`, OCC retry), EventBridge custom bus with a transactional
outbox, **one Lambda Durable Functions execution per plan item and never one at
order level** (§2.2), Cognito JWT + Cedar for authorization, `us-east-2`, no
VPC, no banned services, idle cost near zero. Board decision **m-1100** (the
analyst's requirements decisions) is built on, not re-opened: the seven
`galaxy.orchestration.*` event names, one plan per service order = one product
order revision (each accepted revision increments the plan generation),
orchestration **does not own** ProductOrder/ServiceOrder state (it reports
progress upstream), and TMF701 exposure.

This is the repository's **first use of Lambda Durable Functions** — the
execution lifecycle pattern (named-execution idempotency, the control/result
callback primitive, the 1-year rollover) is new and is recorded as ADR-0020.

## Goals / Non-Goals

**Goals:**

- A plan builder that turns each created service order into a persisted
  orchestration plan (dependency graph of plan items) by expanding each service
  item's published pattern version with the shared expander — sync REST and
  async hub-event triggers sharing one idempotent handler.
- An event-driven plan coordinator (plain Lambda) that starts newly eligible
  items, rolls plan state up, reports progress (including PONR facts) upstream
  over the delivered `fulfillmentStatusReport` paths, and diffs revisions and
  cancellations against the running plan (generation increment, PONR-aware).
- One long-lived durable execution per plan item: invoke through the hub, wait
  for a callback with polling fallback, jeopardy timers, saga compensation
  before PONR, fallout on exhausted retries, and the 1-year rollover guard.
- Jeopardy (step timers + scheduled sweeper), fallout tasks with retry/skip/
  compensate/cancel actions, and event-fed status projections — never execution
  queries.
- TMF701 `processFlow`/`job` resources with TMF630 retrieval, the seven
  `galaxy.orchestration.*` events, and orchestration-authorized commands.
- A deployable slice the simulators (#8) and the thin UI (#8b) consume:
  callbacks resolving waits, scripted failures recovered by saga, jeopardy
  raising/clearing, fallout recovered by an operator retry.

**Non-Goals (design-level boundaries):**

- **No UI** — Studio cockpit and Portal status screens are `add-vertical-slice-ui`
  (#8b); this change delivers the APIs, events and projections they read.
- **No simulators** — Cosmos/OSO simulators are `add-fulfillment-simulators`
  (#8); this change consumes the hub's delivered seam and is tested against
  hub stubs and the local durable runner.
- **No agents/MCP tools** — the orchestration/fallout agent is roadmap #10; the
  contract is kept strictly TMF-conformant so it doubles as the future
  AgentCore Gateway tool surface without rework.
- **No order-state ownership** — orchestration never writes ProductOrder/
  ServiceOrder state; it reports upstream and lets product-ordering/service-
  ordering apply the TMF622/TMF641 state machines (m-1100).
- **No changes to delivered components** — service-ordering, product-ordering,
  service-catalog, integration-hub and event-hub are consumed as-is; the only
  additive platform entries are identity/registry/queue registrations (Migration
  Plan).

## Decisions

- **D1 — Plan building uses the shared expander against the published pattern
  version, keyed idempotently on the service order.** The builder reads the
  current service order from service-ordering (event is a trigger, not a data
  source — the delivered ADR-0015 pattern), resolves each service item's
  service specification → attached **published** pattern version (immutable;
  read through service-catalog, cached in-memory per execution environment),
  builds the expander sample (sites + mapped characteristics from the service
  order item) and runs `galaxy_fulfillment_dsl.expand()` — the same pure
  function the dry run uses, so preview and real plan cannot drift. The
  expanded items become `orchestration_plan_item` rows (service order item ref,
  pattern id/version, step id, site, dependencies, PONR position, due date,
  retry/timeout/jeopardy policy). Idempotency: a partial unique index on
  `orchestration_plan.service_order_id` (one plan per service order) plus event
  dedupe on `eventId` — a duplicate creation event or a re-submitted sync
  trigger returns the original plan and publishes nothing further. *Alternative
  rejected:* re-implementing expansion in orchestration — rejected: the DSL
  package exists precisely so preview and plan building share one expander
  (packages/fulfillment-dsl README).

- **D2 — One plain event-driven coordinator Lambda consumes all triggers and
  owns every plan-level transition.** A single consumer (SQS ESM over hub
  delivery queues) branches on event type: `ServiceOrderCreateEvent` → plan
  build; `ProductOrderCreateEvent` (referencing an original → revision branch)
  → amendment diff; `CancelServiceOrderCreateEvent` → cancellation;
  `PlanItemStateChangeEvent` / `PlanItemFalloutEvent` (orchestration's own
  events) → plan advance, roll-up and upstream reports; plus fallout actions
  and holds arriving over REST through the router. Every plan-level state
  change is one small OCC-retried DSQL transaction that also writes its outbox
  row(s); publication is post-commit and the sweeper recovers stragglers.
  *Rationale:* the coordinator is deliberately plain (no durable execution —
  AGENTS.md §2.2 rule 4), so plan advancement survives any execution lifetime;
  one consumer keeps the OCC machinery, dedupe and report logic in one place.
  *Alternative rejected:* a separate builder/coordinator consumer pair —
  rejected as unnecessary indirection at showcase scale; the branch table keeps
  the logic separable per module.

- **D3 — Item start protocol: transaction first, named async invoke second,
  reconciliation sweeper as the safety net.** The coordinator marks eligible
  items (`pending` → `running`, with `started_execution_generation`/
  `started_attempt`) in the same transaction that writes the outbox row, then
  — after commit — asynchronously invokes the plan-item durable function
  (qualified alias `live`) with **execution name
  `<planItemId>-g<executionGeneration>-a<attempt>`**, which makes a duplicate
  start a no-op at the Lambda layer (ADR-0020). If the process dies between
  commit and invoke, the item sits `running`-unconfirmed; the scheduled
  sweeper (D6) re-invokes any such item — the execution name and the state
  guard make the re-invoke safe. *Alternative rejected:* invoke-then-mark —
  rejected because a crash between invoke and mark loses the start; the
  chosen order can only lose a start the sweeper recovers.

- **D4 — One durable execution per plan item with a single control/result
  callback per wait point (ADR-0020).** Steps: `load-context` →
  `invoke-system` (hub `/invoke` with idempotency key `<planItemId>-a<attempt>`,
  correlation id, and a **service-issued `callbackId`** — the durable SDK's
  `create_callback` checkpoints it, so it is replay-stable (m-1177)) → wait:
  awaiting that callback with timeout `jeopardyAfter` (or the step timeout when no
  jeopardy interval is declared); on wait timeout the item raises jeopardy,
  switches to **polling** (`wait-for-condition` against hub `/poll` at the
  operation's `pollInterval`) until the step timeout, then fails into fallout.
  The one active callback carries `{kind: "result", …}` (delivered by the hub
  from the system callback, ADR-0017 durable mode) **or** `{kind: "control",
  command: "cancel|amend|retry|skip"}` (delivered by the coordinator/fallout
  action); first completion wins, late duplicates are no-ops. **Every control
  callback is re-validated by the execution against its own phase and PONR
  position on receipt** (the coordinator's pre-send check is an optimization,
  not the guarantee — TM-ORCH-02; the rule table is pinned in Workflows ›
  Control-callback validation). Saga
  compensations run as named steps in reverse order before PONR. Terminal
  states update the item row and write the outbox row(s) in one transaction.
  Full rationale and alternatives:
  [ADR-0020](../../../docs/adr/0020-plan-item-durable-execution-lifecycle.md).

- **D5 — Two generation counters, and the 1-year rollover restarts as a fresh
  execution (ADR-0020).** `orchestration_plan.generation` is the **revision**
  generation (incremented on each accepted revision — m-1100);
  `orchestration_plan_item.execution_generation` counts execution restarts
  (rollover, and is also what the execution name uses). Before each wait, the
  execution caps it at `365d − elapsed − 7d margin`; if the cap would be hit,
  it persists its state on the item row, invokes itself at
  `execution_generation + 1`, and finishes as `rolled_over` — the coordinator
  treats `rolled_over` as continuation (no dependent start, no upstream
  report, no re-publish). This is what lets a plan item wait out a multi-month
  callback while the order stays open past 12 months.

- **D6 — Jeopardy is raised by step timers and a scheduled sweeper, cleared on
  recovery or due-date arrival, and rolled up.** The item's own wait timeout at
  `jeopardyAfter` raises item jeopardy (then polling); an EventBridge Scheduler
  sweeper (rate 5 minutes) raises jeopardy for items whose due date has passed
  the risk threshold without a step timer, clears jeopardy whose due date has
  passed (overdue is no longer "at risk" — the spec's "due date is met"), and
  re-invokes unconfirmed starts (D3). The coordinator rolls jeopardy up: any
  item in jeopardy → plan in jeopardy → the order's status projection in
  jeopardy; completion within the due date clears it. Every raise/clear is
  committed with its outbox row (`PlanJeopardyRaisedEvent` /
  `PlanJeopardyClearedEvent`, subject the item id).

- **D7 — Fallout is a task table plus idempotent REST actions; retries are
  layered and never doubled.** An item that exhausts its durable step retries
  creates an `orchestration_fallout_task` row (item, failure reason, attempts,
  redacted payloads) and publishes `PlanItemFalloutEvent` in the same
  transaction, then waits for a control callback. Order operations act over
  REST (`retry | skip | compensate | cancel`, `Idempotency-Key` required —
  resubmission returns the original result; unknown task → TMF 404): **retry**
  increments the attempt and re-runs the item from its failed step — via a
  `retry` control callback when the execution is still waiting, or a
  coordinator re-invoke with the new attempt (fresh execution name) when it
  has ended; **skip** marks the item skipped and makes dependents eligible;
  **compensate** runs the saga (pre-PONR only) via a control callback;
  **cancel** follows the cancellation path (D8). Layering (spec): durable step
  retries inside the execution → SQS redelivery for consumer-side transient
  failures → fallout; a given failure is retried in exactly one layer — step
  retry exhaustion goes straight to fallout, and event redelivery never
  re-applies a committed transition (dedupe).

- **D8 — Amendments and cancellations are coordinator diffs with PONR
  discipline, audited.** *Revision:* on the revision branch (a
  `ProductOrderCreateEvent` referencing an original, or the sync amendment
  command), the coordinator waits (via SQS redelivery) until service-ordering
  has applied the revision (service order's applied-revision ref matches),
  increments `plan.generation`, and diffs: service order items with no plan
  item → new plan items (expanded, `pending`); plan items whose service order
  item **changed** — the post-revision item's fingerprint differs from the
  item's persisted `input_fingerprint` (its current build inputs; Data model ›
  `input_fingerprint`) — **or was removed**, and are **before PONR** → an
  `amend`/`cancel`
  control callback (the execution continues with amended inputs or compensates);
  items **past PONR** → follow-on items per pattern rules, or the amendment is
  rejected with a TMF-shaped report naming the item. The diff is stored in
  `orchestration_plan_revision` (auditable). *Cancellation:* on
  `CancelServiceOrderCreateEvent` or the sync command: pending items are
  cancelled in-transaction; running pre-PONR items get a `cancel` control
  callback and run compensations; post-PONR items are **reported upstream, not
  silently cancelled** (`workMustStop` signal + per-item PONR facts), and the
  plan ends `cancelled` only once every item has reached a terminal state,
  traceable to the cancellation request. Duplicate notifications are deduped
  and change nothing.

- **D9 — Upstream reporting: orchestration reports, never writes, order state
  (m-1100).** The coordinator maps plan state to the delivered
  `fulfillmentStatusReport` signals — `firstActivity` (first item starts),
  `workComplete` (all items completed), `workFailed` / `workPartial` (failed
  with no work left), `informationRequired` / `informationProvided`
  (customer-info waits), `workMustStop` → `assessmentComplete` →
  `cancellationConfirmed` (cancellation flow) — to
  `POST /serviceOrder/{id}/fulfillmentStatusReport` and
  `POST /productOrder/{id}/fulfillmentStatusReport`, with **per-item PONR
  facts** (`items[].pastPONR = true`, monotonic) reported when an item crosses
  its PONR position (its own step or a completed ancestor is PONR-flagged).
  Reports carry an `Idempotency-Key` (`<planId>-<signal>-<generation>`); a
  redelivered report replays the original result; a `409` (state machine
  conflict, e.g. the order is held upstream) is logged and retried via
  redelivery — a report never moves an order against its state machine because
  the owning component enforces that. This is what keeps orders >12 months
  trackable: no execution and no orchestration write owns order state.

- **D10 — The plan tables ARE the event-fed projections; nothing is ever read
  from executions.** Every plan/item state transition is made by an
  event-driven actor (coordinator, item execution, sweeper, fallout action)
  that commits the row change and its outbox row in one transaction; consumers
  dedupe on `eventId`; TMF701 reads and the order-status roll-up
  (`orchestration_order_status`, maintained by the coordinator's roll-up step)
  are served from these DSQL rows. No code path queries durable executions for
  user-facing status (AGENTS.md §2.2 rule 7); redelivery of any event is
  effect-free (dedupe + state guards + OCC). *Alternative rejected:* a separate
  projection consumer writing denormalized tables — rejected as duplication at
  showcase scale; the spec's guarantees (event-fed, idempotent under
  redelivery, no execution queries) are structural in the plan tables
  themselves. The LLD may split a projection consumer if it prefers; the
  spec-level contract is unchanged.

- **D11 — TMF701 exposure with Galaxy-extension commands.** Plans are
  `processFlow` resources and plan items `job` resources under
  `/tmf-api/processFlowManagement/v4` (TMF701 v4 — the published version),
  TMF630-conformant: read by id, `offset`/`limit` + `X-Total-Count`/
  `X-Result-Count`, `fields=`, filtering by order id and state, TMF-shaped 404.
  The plan view carries the dependency graph, item states, PONR positions,
  jeopardy flags and pattern version; the job view carries the item's
  service-order-item ref, pattern version, attempt, external refs and last
  error. Galaxy extensions under the same base path: plan-building trigger,
  amendment, cancellation, hold/unhold, and the `falloutTask` resource with its
  actions — all commands require orchestration authorization (D14,
  `orchestrationCommand`), reads require the orchestration read authorization
  (D14, `viewOrchestrationData` — m-1129). *Alternative rejected:* a custom `orchestrationPlan`
  resource — rejected because the spec names TMF701 process-flow/job shapes and
  m-1100 fixed TMF701 exposure.

- **D12 — Seven events, outbox-committed, dedicated M2M publisher.**
  `OrchestrationPlanCreateEvent`, `OrchestrationPlanStateChangeEvent`,
  `PlanItemStateChangeEvent`, `PlanItemFalloutEvent`, `PlanJeopardyRaisedEvent`,
  `PlanJeopardyClearedEvent`, `PlanMilestoneReachedEvent` — type
  `galaxy.orchestration.<EventType>`, `source=urn:galaxy:orchestration`,
  subject the affected resource id (plan id / item id), `correlationid` always
  and `orderid` always (every event is order-scoped), committed in the same
  transaction as the change; a rejected command publishes nothing. Published
  through the hub with the dedicated `orchestration` publisher client bound to
  `sourceComponent == "orchestration"` (the delivered ADR-0003/0004 pattern);
  the outbox table `orchestration_outbox` joins `GALAXY_OUTBOX_TABLES` for the
  sweeper. Consumed: `ServiceOrderCreateEvent`, `CancelServiceOrderCreateEvent`
  (service-ordering), `ProductOrderCreateEvent` revision branch
  (product-ordering), and orchestration's own item events.

- **D13 — Milestones: a step carrying a non-empty `name` is a milestone step.**
  DSL 1.0 has no milestone declaration (the `Step` model carries an optional
  `name`), and this change adds no requirements to service-catalog. When the
  item for a named step completes, the execution publishes exactly one
  `PlanMilestoneReachedEvent` naming the milestone (the step's `name`), with
  the plan and order ids. A pattern "defines a milestone on step X" by naming
  it. *Flagged to product-analyst on the board (question):* if a dedicated DSL
  milestone field is intended, that is an additive future service-catalog
  change — the event contract here does not change either way.

- **D14 — Authorization: `orchestrationCommand` for commands, new
  `viewOrchestrationData` for reads (m-1129); both fail closed.** Commands
  (plan-building trigger, amendment, cancellation, hold/unhold, fallout
  actions) require an authenticated caller authorized for orchestration — the
  Cedar action `orchestrationCommand` granted to the order-operations role
  (and admin via the delivered blanket permit), fail-closed (policy service
  unavailable → TMF 503, never access); missing/invalid token → 401,
  unauthorized → 403, both TMF-shaped with no state change. **Reads are gated
  too (m-1129 / TM-ORCH-01):** every read on the TMF701 surface and the
  `falloutTask` resource requires the new Cedar read action
  `viewOrchestrationData` — an additive Identity entry granted to
  order-operations + integrationEngineer (the "internal" engineering persona —
  m-1143 (1b); admin via the delivered blanket) and **not** to
  customerProjectManager,
  fail-closed exactly like commands (VP outage → 503, never access). Rationale:
  §8.6 "a PM sees only assigned customers"; orchestration plans/items carry no
  customer row key, so row-filtering is not implementable at this layer, and
  token-only reads would expose every customer's plans to any authenticated
  caller from the shared Cognito pool. The Project Portal's customer-scoped
  status comes from project-management projections row-filtered by assignment
  (`add-vertical-slice-ui`), so no customer-facing capability is lost.
  Component-to-component: orchestration's M2M client publishes events
  (publisher binding) and is granted the report actions on
  service-ordering/product-ordering as **named-Client** permits (TM-ORCH-05 —
  client-id-pinned Cedar policies in the **Orchestration** stack, Migration
  Plan step 6; m-1143).

## Risks / Trade-offs

- **[First durable-execution use in the repo]** The SDK's named-execution
  idempotency, callback semantics and rollover behaviour are new here. →
  Mitigation: ADR-0020 pins the lifecycle; the LLD must resolve the current
  SDK docs via Context7 before writing SDK calls (AGENTS.md §8.9); the
  coordinator's state guard (D3) is the primary duplicate-start defense so a
  wrong assumption about execution names degrades to a recovered duplicate, not
  a lost or doubled item; the SDK's local test runner covers replay, callback
  success/failure/timeout, retry exhaustion, compensation order and rollover.

- **[OCC hot spot on the plan row]** Every item completion touches its plan. →
  Mitigation: item-row updates and plan-row roll-up are separate small
  transactions; aggregates are derived from item rows (galaxy-dsql rule 3);
  whole-transaction OCC retry with jittered backoff; showcase volumes make
  conflicts rare and bounded.

- **[Revision race with service-ordering]** Both consumers process the same
  `ProductOrderCreateEvent`; orchestration could diff against stale service
  order items. → Mitigation: the coordinator reads the current service order
  and waits (transient failure → SQS redelivery) until service-ordering has
  applied the revision before diffing (D8); the diff is recomputed from
  committed state, so a retry re-derives the same result.

- **[Callback vs control race]** A system result and a control command can
  target the same wait, and a control command can land **after** the item
  crossed PONR (the coordinator's pre-send check is a TOCTOU — `past_ponr` is
  monotonic precisely because the fact is irreversible). → Mitigation: one
  active callback per wait point, first completion wins (ADR-0020); the hub's
  correlation store is already exactly-once for system callbacks; and the
  **execution re-validates every control callback against its own phase and
  PONR position on receipt** — cancel/compensate/amend rejected at/past PONR
  or when completed, retry/skip only in their applicable wait phase, invalid
  command = no-op + audit, never a state change (TM-ORCH-02; Workflows ›
  Control-callback validation). The coordinator's pre-check stays as an
  optimization that makes the rejection path rare, not as the guarantee.

- **[Upstream report conflicts]** A held or final-state order upstream rejects
  reports (409). → Mitigation: reports are idempotent and 409 is retried via
  redelivery, never fatal; the owning component's state machine is the
  authority (D9), so orchestration can never move an order wrongly.

- **[Jeopardy sweeper cadence]** A 5-minute cadence means jeopardy can lag the
  threshold by up to 5 minutes for timer-less items. → Mitigation: step-timer
  items raise jeopardy exactly at their `jeopardyAfter` wait timeout; the
  sweeper is the backstop; showcase volumes make the lag invisible.

- **[Milestone convention is an interpretation]** DSL 1.0 cannot declare
  milestones (D13). → Mitigation: flagged to product-analyst on the board; the
  event contract is stable under either answer, and a dedicated DSL field would
  be an additive future service-catalog change.

## Migration Plan

Purely additive — one new stack plus platform registrations, in this deploy
order:

1. **Foundation** (delivered) — shared DSQL cluster, `galaxy-idempotency`,
   event-dedupe tables. No change.
2. **Identity** (additive) — the **client-id-independent** Cedar entries only:
   the two Cedar **schema actions** `orchestrationCommand` and the **new read
   action `viewOrchestrationData`** (+ their entity types), and the
   **role-keyed grants** (`orchestrationCommand` for order-operations;
   `viewOrchestrationData` for order-operations + integrationEngineer, admin
   riding the delivered `adminFullAccess` blanket; **not**
   customerProjectManager; fail closed like commands — m-1129/TM-ORCH-01). The
   **client-id-pinned** policies (registerHub, the publishEvent binding, the
   named-Client report grants) live in the **Orchestration** stack (step 6),
   **not** here: they interpolate the orchestration M2M client id, which
   ComponentIdentities provisions, and ComponentIdentities depends on Identity
   (userPoolId/Arn), so pinning them in Identity would close a CFN cycle
   (m-1143; the delivered service-ordering precedent —
   `serviceOrderingCommand`/`serviceOrderingRegisterHub`/
   `serviceOrderingPublishBinding` live in `Galaxy-dev-ServiceOrdering`).
3. **ComponentIdentities** (additive) — the `orchestration` M2M publisher
   client (secret at `galaxy/dev/orchestration/m2m-client-secret`); folds into
   the hub audience automatically.
4. **EventHub** (additive) — `GALAXY_OUTBOX_TABLES` gains `orchestration_outbox`;
   deploy-time hub listener registrations for orchestration's consumer
   (`component=service-ordering`, `component=product-ordering`,
   `component=orchestration` — own item events), idempotently, with the
   component's M2M client granted the registered `registerHub` action.
5. **IntegrationHub** (additive) — a `hub_caller` seed row for `orchestration`
   with `mode='durable'` (the delivered ADR-0017 registry; the hub then honors
   `callbackId` and completes durable waits), **plus the cross-stack IAM
   grant the durable-completion path needs** (TM-ORCH-03): the hub's execution
   role gains `lambda:SendDurableExecutionCallbackSuccess` and
   `lambda:SendDurableExecutionCallbackFailure` on the **orchestration
   plan-item function only** (`Galaxy-dev-Orchestration`'s
   `orchestration-plan-item`) — implemented as an additive
   IntegrationHub-stack entry built from the **deterministic function-name
   string** (explicit `functionName` `galaxy-dev-orchestration-plan-item`, a
   shared exported constant; **never a cross-stack token reference** —
   Orchestration consumes IntegrationHub's endpoint (`GALAXY_HUB_URL`), so an
   IntegrationHub → Orchestration token reference would close a CFN cycle; the
   delivered m-0751 precedent). The grant resource is that function's ARN with
   a **version/path wildcard scoped to the function name**
   (`function:galaxy-dev-orchestration-plan-item:*`) — **required**, because
   the durable callback targets the **version-qualified** execution resource
   (`…:plan-item:<version>/durable-execution/<execution>/<callback>`; the
   execution is started via the `live` alias, whose version changes each
   deploy), and a bare function ARN would not match it (IAM exact-match →
   AccessDenied, m-1283). The wildcard is scoped to the plan-item function's
   name, so the grant **cannot reach any other function** — the "plan-item
   function ONLY" intent is preserved (no wildcard beyond the plan-item
   function's version/path, no `lambda:InvokeFunction`). The bare ARN is
   unchanged for the `hub_caller` registry row
   (`GALAXY_HUB_CALLER_FUNCTION_ARN`). `cdk-nag` clean. Without it the
   durable-completion path fails at runtime; without the function-name pin it
   is over-scoped.
6. **Orchestration** (new stack `Galaxy-dev-Orchestration`) — DSQL migrations
   (`services/orchestration/migrations/NNNN_*.sql` + `outbox/`), the HTTP API +
   router Lambda, the coordinator consumer Lambda + SQS delivery queues + DLQs +
   ESMs, the **plan-item durable function** (durable execution enabled at
   creation, alias `live`, execution role with
   `AWSLambdaBasicDurableExecutionRolePolicy` + self-invoke for rollover +
   `SendDurableExecutionCallback*` for the coordinator/fallout path), the
   sweeper Lambda + EventBridge Scheduler schedules, the DSQL-migration custom
   resource, the deploy-time listener registrations, **and the
   client-id-pinned Cedar policies** (registerHub for the orchestration M2M
   client, the publishEvent binding `sourceComponent == "orchestration"`, and
   the named-Client report grants `manageServiceOrder`/`manageProductOrder` —
   TM-ORCH-05), consuming the `m2mClientId` from ComponentIdentities as a prop
   (deployed after it, so no CFN cycle — m-1143).
7. **Smoke** — accept a CPQ order → service orders → plans built → items
   execute against a hub stub (callback completes a wait) → a scripted failure
   lands in fallout and an operator retry resumes it → jeopardy raises and
   clears → the plan graph and order status read back from the projections.

**Rollback:** undeploy `Galaxy-dev-Orchestration` and revert the additive
Identity/ComponentIdentities/EventHub/IntegrationHub entries; no delivered
component's data or behavior changes (orchestration only reads their APIs and
events).

## Open Questions

- The exact TMF701 v4 state enum values mapped to plan/item states (the
  contract pins them; no spec impact).
- The sweeper's risk threshold for timer-less items (default: due date minus
  20% of the item's total window, or the pattern's `jeopardyAfter` when
  present) — a tuning constant, not a spec change.
- Whether `rolled_over` items should surface a distinct flag in the TMF701 job
  view (cosmetic; the state is internal).

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered.

```mermaid
flowchart TD
    subgraph Callers ["Callers"]
        OPS["🛠️ Order operations / admin<br/>(Cognito JWT)"]
        TH["🧪 Test harness / demo script"]
        UI8B["🖥️ Studio cockpit + Portal status<br/>(add-vertical-slice-ui #8b, later)"]
    end

    subgraph NewSvc ["☁️ Galaxy-dev-Orchestration — [new]"]
        OAPI["🌐 orchestration HTTP API<br/>/tmf-api/processFlowManagement/v4"]
        ROUTER["🧩 router Lambda<br/>TMF701 reads + commands"]
        COORD["📥 coordinator Lambda<br/>(plain, event-driven — plan build /<br/>advance / amend / cancel / reports)"]
        DUR["⏳ plan-item durable function<br/>(1 execution per plan item, alias live)"]
        SWEEP["⏰ sweeper Lambda<br/>(jeopardy + start reconciliation)"]
        SCHED{{"⏱️ EventBridge Scheduler<br/>rate(5 min)"}}
        OQ[["📥 SQS delivery queues + DLQs<br/>(service-ordering / product-ordering /<br/>orchestration-own, maxReceiveCount 5)"]]
        ODB[("🗄️ orchestration_plan · orchestration_plan_item ·<br/>orchestration_fallout_task ·<br/>orchestration_plan_revision ·<br/>orchestration_order_status ·<br/>orchestration_outbox — DSQL")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        SO["📦 service-ordering<br/>(GET serviceOrder, fulfillmentStatusReport)"]
        PO["📦 product-ordering<br/>(GET productOrder, fulfillmentStatusReport)"]
        SC["📚 service-catalog<br/>(published pattern versions)"]
        HUB["🔌 integration-hub<br/>/invoke /poll (durable mode, ADR-0016/0017)"]
        SIM["🤖 Cosmos / OSO simulators<br/>(add-fulfillment-simulators #8, later)"]
        BUS["📨 EventBridge bus galaxy-events"]
        EH["🔌 event-hub<br/>publish boundary + outbox sweeper"]
        COG["🔑 Cognito pool"]
        VP["🛡️ Verified Permissions (Cedar)"]
        FDB[("🗄️ shared DSQL cluster")]
        IDEM[("⚡ galaxy-idempotency + event-dedupe<br/>DynamoDB")]
        SEC["🔒 Secrets Manager (M2M secret)"]
        CI["🪪 ComponentIdentities"]
    end

    OPS -->|HTTPS + Bearer JWT| OAPI
    TH -->|HTTPS + Bearer JWT| OAPI
    UI8B -.->|HTTPS + Bearer JWT| OAPI
    OAPI -->|proxy| ROUTER
    ROUTER -->|JWT verify + Cedar fail-closed| COG
    ROUTER -->|IsAuthorized orchestrationCommand| VP
    ROUTER -->|SQL via IAM auth token| ODB
    ROUTER -->|control callbacks (retry/skip/compensate/cancel)| DUR
    ROUTER -->|idempotency| IDEM
    ROUTER -->|post-commit publish, M2M| EH
    COORD -->|SQL + outbox in one txn| ODB
    COORD -->|dedupe on eventId| IDEM
    COORD -->|read service order / pattern (M2M)| SO
    COORD -->|read pattern version| SC
    COORD -->|async invoke alias live,<br/>execution name idempotent| DUR
    COORD -->|fulfillmentStatusReport + PONR facts (M2M)| SO
    COORD -->|fulfillmentStatusReport + PONR facts (M2M)| PO
    COORD -->|post-commit publish| EH
    EH -->|PutEvents validated| BUS
    BUS -->|rules component=service-ordering /<br/>product-ordering / orchestration| OQ
    OQ -->|ESM| COORD
    SCHED --> SWEEP
    SWEEP -->|jeopardy raise/clear + re-invoke unconfirmed starts| ODB
    SWEEP -->|re-invoke| DUR
    SWEEP -->|post-commit publish| EH
    DUR -->|/invoke with callbackId, idempotencyKey| HUB
    HUB -->|mapped call, SSRF guard| SIM
    SIM -.->|signed callback| HUB
    HUB -.->|durable completion {kind: result}<br/>via callbackId| DUR
    DUR -->|SQL + outbox in one txn| ODB
    DUR -->|self-invoke g+1 (rollover)| DUR
    ODB --- FDB
    CI -.->|deploys: orchestration publisher client + secret| SEC
    COORD -->|M2M secret| SEC
```

**Deployment view.** One new stack plus four additive platform entries, in the
deploy order of the Migration Plan:

```text
Foundation → Identity → ComponentIdentities → EventHub → IntegrationHub → Orchestration
```

Everything deploys to `us-east-2` with profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere —
DSQL is reached with an IAM auth token from the Lambdas.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `orchestration` **[new]** | Plan builder (decomposition output + published patterns → plan items + dependencies, stored in DSQL); event-driven plan coordinator (OCC-safe plan updates, starts eligible items, upstream reports incl. PONR facts); one durable execution per plan item (callback wait, polling fallback, jeopardy timers, saga before PONR, 1-year rollover); jeopardy sweeper; fallout tasks + actions; amendment/cancellation diffing with generation increment and PONR; event-fed status projections; TMF701 API; seven events | **TMF701** `processFlow` (plan) + `job` (plan item), v4, base path `/tmf-api/processFlowManagement/v4`, TMF630 conventions; Galaxy extensions: plan-building trigger, amendment, cancellation, hold/unhold, `falloutTask` + actions; consumes TMF641/TMF622 events and `fulfillmentStatusReport` | `orchestration` |
| `service-ordering` (delivered) | Source of `ServiceOrderCreateEvent` / `CancelServiceOrderCreateEvent`; service-order reads; receiver of fulfillment status reports incl. per-item PONR facts | TMF641 (its own API) | `service-ordering` |
| `product-ordering` (delivered) | Source of revision notifications (`ProductOrderCreateEvent` referencing an original); receiver of product-order progress reports | TMF622 (its own API) | `product-ordering` |
| `service-catalog` (delivered) | Published, immutable fulfillment-pattern versions read at plan-build time | TMF633 (its own API) | `service-catalog`, `fulfillment-patterns` |
| `integration-hub` (delivered) | All plan-item system calls and callbacks: `/invoke` (with `callbackId`, durable mode), `/poll`, HMAC-verified callback receiver, correlation store, SSRF guard | GALAXY_HUB_SEAM (ADR-0016/0017) | `integration-hub` |
| `event-hub` (delivered) | Publish boundary, envelope validation, bus delivery, per-consumer queues, outbox sweeper recovery | TMF688 | `event-hub` |
| `identity-access` (delivered) | JWT auth; Cedar decisions (`orchestrationCommand`); fail-closed | TMF672-shaped | `identity-access` |
| Simulators (#8, later) | Cosmos/OSO vendor-like behavior: callbacks, configurable delay (polling fallback), scripted failures (saga/fallout) | — | `simulators` |
| Studio / Portal UI (#8b, later) | Read TMF701 resources, projections and fallout tasks; live updates from events | — | `studio`, `project-portal` |

### Key flows

**Flow 1 — Sync path: plan building (and its async twin).** The sync REST
trigger and the `ServiceOrderCreateEvent` consumer run the same idempotent
handler keyed on the service order id (D1).

```mermaid
sequenceDiagram
    participant OPS as Order operations (JWT)
    participant R as Router Lambda
    participant BUS as EventBridge bus
    participant C as Coordinator Lambda
    participant SO as service-ordering
    participant SC as service-catalog
    participant DB as DSQL (orchestration_*)

    Note over C: async twin — ServiceOrderCreateEvent via hub queue
    BUS->>C: ServiceOrderCreateEvent (so-1)
    C->>C: dedupe on eventId
    C->>SO: GET /serviceOrder/{id} (M2M — trigger, not data source)
    C->>SC: read published pattern versions (cached)
    C->>C: galaxy_fulfillment_dsl.expand(pattern, sample)
    C->>DB: txn: INSERT orchestration_plan (unique service_order_id)<br/>+ plan items + outbox(OrchestrationPlanCreateEvent)
    C-->>BUS: publish (post-commit)
    Note over OPS,DB: sync twin — POST plan-building trigger for so-1
    OPS->>R: POST trigger (Idempotency-Key, JWT)
    R->>R: Cedar orchestrationCommand (fail closed)
    R->>DB: plan already exists for so-1 → return original plan
    R-->>OPS: 200 original plan, no second plan, no event
```

**Flow 2 — Async path: item execution and coordinator advancement (happy
path).** No execution exists at order level; the coordinator is a plain Lambda.

```mermaid
sequenceDiagram
    participant C as Coordinator Lambda
    participant DB as DSQL (orchestration_*)
    participant DUR as Plan-item durable execution
    participant HUB as integration-hub
    participant SIM as Fulfillment system (simulator)
    participant SO as service-ordering
    participant BUS as EventBridge bus

    C->>DB: txn: item A pending→running (state guard),<br/>+ outbox(PlanItemStateChangeEvent)
    C->>DUR: async invoke alias live,<br/>name = A-g1-a1 (idempotent)
    DUR->>DB: step load-context: item + pattern step (v1, immutable)
    DUR->>HUB: POST /invoke (idempotencyKey A-a1, callbackId)
    HUB->>SIM: mapped call (SSRF guard, rate limit)
    SIM-->>HUB: accepted + externalRef
    HUB-->>DUR: 200 {status: accepted, externalRef}
    DUR->>DUR: durable callback wait (timeout = jeopardyAfter)
    SIM->>HUB: signed callback (externalRef)
    HUB->>DUR: durable completion {kind: result} via callbackId
    DUR->>DB: txn: item A running→completed,<br/>+ outbox(PlanItemStateChangeEvent completed,<br/>+ PlanMilestoneReachedEvent if named step)
    BUS->>C: PlanItemStateChangeEvent (A completed)
    C->>C: dedupe on eventId
    C->>DB: txn: plan roll-up, item B pending→running,<br/>+ outbox rows
    C->>DUR: async invoke B-g1-a1
    C->>SO: fulfillmentStatusReport (firstActivity / workComplete …,<br/>+ PONR facts, Idempotency-Key)
```

**Flow 3 — Main failure path: retry exhaustion → fallout → operator retry,
and saga compensation on cancellation (pre-PONR).**

```mermaid
sequenceDiagram
    participant DUR as Plan-item durable execution
    participant HUB as integration-hub
    participant SIM as Fulfillment system
    participant DB as DSQL (orchestration_*)
    participant RTR as Router Lambda
    participant C as Coordinator Lambda
    participant OPS as Order operations (JWT)
    participant BUS as EventBridge bus

    Note over DUR,SIM: retries exhausted (durable step retries, policy from pattern)
    DUR->>DB: txn: item → fallout,<br/>INSERT orchestration_fallout_task (reason, attempts),<br/>+ outbox(PlanItemFalloutEvent)
    DUR->>DUR: durable callback wait (operator action; rollover guard applies)
    BUS->>C: PlanItemFalloutEvent
    C->>DB: roll-up: plan jeopardy/fallout state + outbox
    OPS->>RTR: POST falloutTask/{id}/actions retry (Idempotency-Key, Cedar)
    RTR->>DB: txn: action accepted (idempotent), item → running
    RTR->>DUR: control callback {kind: control, command: retry}
    DUR->>HUB: POST /invoke (idempotencyKey A-a2 — re-runs from failed step)
    HUB->>SIM: mapped call
    SIM-->>HUB: success → callback → item completes

    Note over OPS,DUR: cancellation mid-flight, item before PONR
    OPS->>C: (via CancelServiceOrderCreateEvent or sync command)
    C->>DB: txn: plan → cancelling; pending items → cancelled
    C->>DUR: control callback {kind: control, command: cancel}
    DUR->>HUB: compensations as named steps, REVERSE order (saga)
    DUR->>DB: txn: item → compensated/cancelled + outbox
    Note over C: post-PONR items are NOT cancelled in place —<br/>reported upstream (workMustStop + PONR facts),<br/>plan ends cancelled once all items are terminal
```

**Flow 4 — Amendment diffing (revision).**

```mermaid
sequenceDiagram
    participant BUS as EventBridge bus
    participant C as Coordinator Lambda
    participant SO as service-ordering
    participant DB as DSQL (orchestration_*)
    participant DUR as Plan-item durable execution

    BUS->>C: ProductOrderCreateEvent (references original → revision)
    C->>SO: GET service orders (M2M)
    Note over C: revision not yet applied upstream?<br/>transient → SQS redelivery → retry
    C->>DB: txn: plan.generation + 1,<br/>INSERT orchestration_plan_revision (diff, auditable)
    Note over C: diff: new SOI without plan item → expand + INSERT pending;<br/>changed/removed item before PONR → control callback;<br/>past PONR → follow-on items or TMF-shaped rejection
    C->>DUR: control callback {kind: control, command: amend} (pre-PONR item)
    DUR->>DUR: continues with amended inputs
    C->>DB: txn: new items pending → coordinator starts eligible ones
    Note over BUS,C: duplicate revision notification → dedupe,<br/>generation and items unchanged, no event
```

**Flow 5 — Jeopardy (timer + sweeper).** The item's wait timeout at
`jeopardyAfter` raises item jeopardy and switches to polling (hub `/poll`)
until the step timeout. The 5-minute sweeper raises jeopardy for timer-less
items past the risk threshold, clears jeopardy whose due date has passed, and
re-invokes unconfirmed starts (D3/D6); each raise/clear commits its outbox row
and the coordinator rolls it up to plan and order projections.

### Events

Produced (seven, contracted in `contracts/asyncapi/orchestration.yaml`; every
one `galaxy.orchestration.<EventType>`, `source=urn:galaxy:orchestration`,
subject the affected resource id, extensions `correlationid` **and** `orderid`
always, outbox-committed in the same transaction as the change — D12):

| Event | Subject | Producer | Consumers | Purpose |
|---|---|---|---|---|
| `OrchestrationPlanCreateEvent` | plan id | plan builder (coordinator consumer) | UI (#8b), project-management (later), audit | a plan exists for a service order |
| `OrchestrationPlanStateChangeEvent` | plan id | coordinator | UI, project-management, audit | plan state transitions (incl. cancelled) |
| `PlanItemStateChangeEvent` | item id | coordinator (start/ready) and item execution (waiting/completed/failed/skipped/compensated/rolled_over) | coordinator (own queue — plan advance), UI, project-management | item lifecycle; drives dependent starts |
| `PlanItemFalloutEvent` | item id | item execution | coordinator (roll-up), Studio fallout queue (#8b) | item failed, needs human action |
| `PlanJeopardyRaisedEvent` | item id | item execution (timer) or sweeper | coordinator (roll-up), UI, project-management | item/order at risk |
| `PlanJeopardyClearedEvent` | item id | item execution, sweeper or coordinator (recovery) | coordinator, UI, project-management | risk cleared |
| `PlanMilestoneReachedEvent` | item id | item execution | project-management (later), UI | a named (milestone) step completed |

Consumed: `ServiceOrderCreateEvent` and `CancelServiceOrderCreateEvent`
(service-ordering — plan building, cancellation); `ProductOrderCreateEvent`
(product-ordering — revision branch only); `PlanItemStateChangeEvent` /
`PlanItemFalloutEvent` (orchestration's own — the coordinator's plan-advance
trigger). Every consumer dedupes on `eventId` before any side effect.

### Data ownership

Orchestration **owns** (shared DSQL cluster, `orchestration_` prefix):
`orchestration_plan` (one row per service order; generation, state, hold,
cancellation ref), `orchestration_plan_item` (the graph: refs, pattern
version, dependencies, PONR, attempt, execution generation, current execution
ARN, external refs, jeopardy, last error, due date),
`orchestration_fallout_task`, `orchestration_plan_revision` (auditable diffs),
`orchestration_order_status` (the order-level roll-up projection),
`orchestration_outbox` (py-common `OUTBOX_DDL`, m-0027 resolution). DynamoDB:
the shared `galaxy-idempotency` and event-dedupe tables (Foundation) — no new
platform tables. The **callback correlation store stays hub-owned**
(ADR-0017); orchestration never touches it. Orchestration **references but does
not own**: service orders (service-ordering), product orders
(product-ordering), pattern documents (service-catalog), system endpoints and
secrets (integration-hub registry). The plan tables and the order-status roll-up
are the read models served to UIs — fed by events, never by execution queries
(D10).

### Integration

All plan-item system calls go through the integration hub — orchestration never
calls an external system directly. Transport per step completion mode (the
pattern's): `sync` → hub `/invoke` returns `completed`; `callback` → `/invoke`
with `callbackId` (durable mode, ADR-0017) + the durable callback wait, falling back
to `/poll` when the callback is late; `poll` → `wait-for-condition` against
`/poll`. Auth: orchestration's M2M client against the hub (`hub_caller` row,
`mode='durable'`), against service-ordering/product-ordering (report grants)
and service-catalog (read). Simulator behavior needed from #8: callbacks with
external refs, configurable callback delay (exercises the polling fallback),
scripted first-failure scenarios (exercises saga/fallout). No new connector
type and no new simulator in this change.

### Agents and MCP

No agent is delivered here (roadmap #10). The TMF701 + extension contract is
kept strictly conformant so it doubles as the AgentCore Gateway tool surface:
the future orchestration/fallout agent will use `getProcessFlow` (plan graph),
`listJobs` / `getJob`, `listFalloutTask`, and the retry/skip/compensate
actions — side-effecting tools gated by the same `orchestrationCommand` Cedar
action, with tool output treated as untrusted input.

### Security

Trust boundaries and controls:

- **User edge:** Cognito JWT verified handler-side; commands require
  `orchestrationCommand` (Cedar, fail closed — 503 on policy outage, never
  access); reads require `viewOrchestrationData` (Cedar, fail closed — m-1129);
  401/403 TMF-shaped with no state change.
- **Component edge:** M2M client credentials for hub invoke/poll, upstream
  reports and hub publish; the publisher client is bound to
  `sourceComponent == "orchestration"`; secrets only in Secrets Manager.
- **Inbound callbacks:** system callbacks are authenticated and correlated by
  the **hub** (HMAC, 5-minute replay window — delivered); orchestration's
  control callbacks are internal (Lambda IAM permissions, no public endpoint).
  Callback payloads are validated before use; unknown/late refs are the hub's
  audit path (202), never orchestration state.
- **Durable executions:** no secrets or PII in step results or callback
  payloads (the SDK checkpoints them); payloads mapped by the hub, fetched
  inside steps; the execution validates its invoke payload at entry.
- **Data:** parameterized SQL only; closed Pydantic models at every boundary;
  `X-Correlation-Id` substituted, never echoed raw; order/plan data is
  business-confidential (customer references are ids, no PII bodies); fallout
  payloads are redacted.
- **SSRF:** all outbound system traffic passes the hub's guard — orchestration
  holds no endpoint configuration of its own.

### NFRs

- **Sync API latency:** TMF701 reads p95 < 500 ms; commands (plan build,
  amendment, cancellation, fallout actions) p95 < 2 s — plan building is one
  pure expansion plus one small DSQL transaction.
- **Event propagation:** hub delivery typically < 5 s end to end; coordinator
  advancement after an item completion event < 2 s.
- **Showcase volumes:** dozens of concurrent orders; ≤ 500 plan items per plan
  (the expander's bound), ≤ 100 sites per order; callbacks within seconds to
  minutes; items waiting weeks.
- **Availability:** all serverless, multi-AZ by construction; DSQL regional;
  a coordinator outage delays advancement but loses nothing (outbox + queue +
  sweeper recovery); a durable-function outage pauses items and is recovered by
  the rollover/reconciliation paths.
- **Idle cost:** near zero. No service with an hourly charge: Lambda
  (scale-to-zero), SQS/EventBridge (pay-per-use), EventBridge Scheduler
  (~8.8k invocations/month at 5-minute cadence — within the free allowance),
  DSQL (serverless, capacity-mode), DynamoDB on-demand, API Gateway per-request.
  No VPC, no NAT, no MSK/Kinesis/ElastiCache.

### AWS fit

Services used: Lambda (incl. Durable Functions), API Gateway HTTP API, EventBridge
(custom bus + Scheduler), SQS (+ DLQ), DynamoDB, Aurora DSQL, Secrets Manager,
Cognito, Verified Permissions, CloudWatch, X-Ray — all confirmed against
AGENTS.md §7: **`us-east-2`** only; **no VPC/NAT** (DSQL via IAM-authenticated
public endpoint, Lambdas need no network placement); **no banned services**
(Lambda@Edge, StackSets, cross-Region features, MSK/Kinesis/MQ/ElastiCache);
**Free-plan compatible** (no Neptune/MemoryDB/MSK); least-privilege service and
execution roles only, `cdk-nag` clean; every resource tagged
`project=galaxy`, `env=dev`, `component=orchestration`.

### Spec traceability

Every requirement of `specs/orchestration/spec.md` maps to a design decision or
section:

| # | Requirement (spec delta) | Design locus |
|---|---|---|
| 1 | Plan built from decomposition and patterns, stored | D1 (shared expander, idempotent build), Flow 1, data ownership |
| 2 | Each plan item its own durable execution, event-driven coordinator, no order-level execution | D2, D3, D4, ADR-0020, Flow 2 |
| 3 | Callback waits with polling fallback and 1-year guardrail | D4, D5, ADR-0020, Flow 2/3 |
| 4 | PONR governs cancellation and amendment | D5 (PONR position per item), D8, Flow 3/4 |
| 5 | Jeopardy raised on timers, visible, cleared, published | D6, Flow 5, Events |
| 6 | Failed items become fallout with human actions, layered retries | D7, Flow 3 |
| 7 | Status from event-fed projections, idempotent, never execution queries | D10, data ownership |
| 8 | Order state rolled up from plan-item states, reported upstream | D9 (signals, PONR facts, idempotent reports) |
| 9 | Amendments diff against the running plan, generation increment, auditable | D8, Flow 4 |
| 10 | Cancellation stops the plan, post-PONR reported not dropped | D8, Flow 3 |
| 11 | TMF701 resources with TMF630 retrieval | D11 |
| 12 | Events in the platform convention, exactly one, rejected commands publish nothing | D12, Events |
| 13 | Commands require orchestration authorization; reads require the distinct orchestration-read authorization | D14 (m-1129) |

### For detailed design

Questions the technical designer must answer (in `## Detailed design` and
`contracts/`):

1. Exact TMF701 v4 resource schemas and state enums for `processFlow`/`job`,
   the Galaxy-extension command paths, and the `falloutTask` resource
   (`contracts/openapi/orchestration.yaml`); AsyncAPI channels for the seven
   events (`contracts/asyncapi/orchestration.yaml`).
2. DDL for the six `orchestration_*` tables (typed columns for every filtered
   or sorted field — `state`, `order_id`, `service_order_id`, `due_date`,
   `jeopardy`, `site_id`; `jsonb` only for dependencies/opaque payloads;
   partial unique index for one plan per service order; `CREATE INDEX ASYNC`).
3. Durable-execution step design against the **current** SDK docs (Context7):
   named-execution idempotency mechanics, callback naming/completion,
   `wait_for_condition` polling cadence, rollover persistence shape, the
   compensation step ordering, and the local test-runner coverage list.
4. The coordinator's transaction boundaries and OCC retry placement per
   transition (plan row vs item row splits), and the exact ready-item
   computation query.
5. Report signal mapping table (plan state → `fulfillmentStatusReport`
   signals per service order and product order), the PONR-fact computation
   (ancestor PONR propagation), and the 409/held retry policy.
6. Hub listener registration queries and queue layout for the three event
   families; `GALAXY_OUTBOX_TABLES` addition; `hub_caller` durable-mode seed.
7. IAM per function (router, coordinator, durable function, sweeper) incl.
   `SendDurableExecutionCallback*` grants and the self-invoke rollover grant;
   Cedar policy seeds for `orchestrationCommand` and the M2M report grants.
8. Error model: TMF error codes per rejection (unknown task 404, unauthorized
   403, state conflicts 409, amendment rejection report shape).

## Detailed design

This section turns the HLD into a buildable LLD. It answers the eight pinned
"For detailed design" questions (mapped at the end) and specifies contracts,
data model, durable-execution steps, coordinator logic, handlers, integration,
IAM, configuration, the error model and the test hooks. SDK shapes below were
verified against the current AWS docs (Lambda Durable Functions developer
guide + SDK reference, the Lambda `invoke` API `DurableExecutionName`
parameter, and the CDK `durableConfig` property) — not from memory (AGENTS.md
§8.9); the build re-resolves them via Context7 before writing SDK calls.

### Contracts

Two new contract files, both linted clean with `npx --yes @redocly/cli lint`:

- **`contracts/openapi/orchestration.yaml`** (OpenAPI 3.1) — the REST surface
  under `/tmf-api/processFlowManagement/v4`:
  - **Reads (TMF701 v4 + Galaxy extensions, `viewOrchestrationData` Cedar —
    m-1129):**
    `GET /processFlow` (list; `orderId`/`serviceOrderId`/`state` filters,
    `offset`/`limit`, `fields=`, `X-Total-Count`/`X-Result-Count`),
    `GET /processFlow/{id}` (plan **with the embedded `job[]` graph**),
    `GET /processFlow/{id}/job` (TMF701 sub-resource pattern), `GET /job`
    (cross-plan collection: `planId`/`orderId`/`state`/`siteId` filters),
    `GET /job/{id}`, `GET /falloutTask`, `GET /falloutTask/{id}`,
    `GET /orderStatus/{orderId}` (the roll-up projection).
  - **Commands (Galaxy extensions, `orchestrationCommand` Cedar, `Idempotency-Key`
    required):** `POST /planBuildingTrigger` (`{serviceOrderId}` → the plan,
    original when one exists), `POST /processFlow/{id}/amendment`
    (`{revisionRef}`; 409 TMF-shaped rejection past PONR),
    `POST /processFlow/{id}/cancellation` (`{cancellationRef}`),
    `POST /processFlow/{id}/hold`, `POST /processFlow/{id}/unhold`,
    `POST /falloutTask/{id}/actions` (`{action: retry|skip|compensate|cancel}`;
    404 unknown task).
  - Every operation declares `X-Correlation-Id` (request + response header),
    the TMF `Error` schema and `400/401/403/404/409/500/503` responses with
    examples. Security scheme `bearerJWT` (Cognito, handler-side RS256/JWKS).
- **`contracts/asyncapi/orchestration.yaml`** (AsyncAPI 3.0) — the seven
  `galaxy.orchestration.*` events (channels + `send` operations) and the five
  consumed channels (`receive` operations): `ServiceOrderCreateEvent`,
  `CancelServiceOrderCreateEvent` (referenced from the service-ordering
  contract), `ProductOrderCreateEvent` (revision branch, referenced from the
  product-ordering contract) and orchestration's own `PlanItemStateChangeEvent`
  / `PlanItemFalloutEvent`. Each produced message pins the envelope
  invariants (`type`, `source=urn:galaxy:orchestration`, subject, `orderid`
  **always**, `data.eventId == envelope id`) and refines `data.event` with the
  concrete body; the envelope itself is the platform contract
  (`event-hub.yaml › CloudEventsEnvelope`), not redefined.

**Versioning notes.** TMF701 **v4** is the published version used (the
`processFlow`/`taskFlow` shapes; v5 renamed them `process`/`task` and is not
adopted here). `processFlow` carries the TMF701 v4 `ProcessFlow` fields plus
documented Galaxy-extension attributes; `job` and `falloutTask`/`orderStatus`
are **Galaxy-extension resources** under the TMF701 base path (the spec and
board m-1102 name plan items `job`; TMF701 v4's published sub-resource is
`taskFlow`). `processFlow.state` extends the TMF701 v4 `ProcessFlowStateType`
(`active|hold|completed|cancelled`) additively with `partial|failed|
cancelling`. AsyncAPI is 3.0 (the platform convention); the event `type`
strings are the versioned contract (a new event is additive).

**Q1 answer (resource schemas + state enums + channels):** pinned above and in
the two files. `processFlow.state` enum: `active, hold, completed, partial,
failed, cancelling, cancelled`. `job.state` enum: `pending, running, waiting,
completed, failed, fallout, skipped, compensating, compensated, cancelled,
rolled_over` (TMF701 v4 `taskFlow` subset mapping documented in the contract).
The seven event channels are `orchestrationPlanCreate`,
`orchestrationPlanStateChange`, `planItemStateChange`, `planItemFallout`,
`planJeopardyRaised`, `planJeopardyCleared`, `planMilestoneReached`.

### Data model

Six DSQL tables (shared cluster, `orchestration_` prefix) + the component
outbox. DSQL rules applied throughout: UUID PKs (`gen_random_uuid()`), typed
columns for **every** filtered/sorted field (`jsonb` is not indexable),
`text + CHECK` enums (no `CREATE TYPE`), `CREATE INDEX ASYNC`, **no `DESC` on
index keys** (m-0756 — an ascending B-tree serves `ORDER BY … DESC` via
backward scan), one DDL statement per migration file, parameterized SQL only.
Migrations live in `services/orchestration/migrations/NNNN_*.sql` +
`services/orchestration/outbox/` (new component → numbering starts at 0001),
applied by the stack's DSQL-migration custom resource (the delivered
service-ordering pattern; idempotent via `schema_migrations`, waits for async
index jobs).

**`orchestration_plan`** (one row per service order):

```sql
CREATE TABLE IF NOT EXISTS orchestration_plan (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  service_order_id          text NOT NULL,
  product_order_id          text NOT NULL,
  state                     text NOT NULL DEFAULT 'active'
    CHECK (state IN ('active','hold','completed','partial','failed','cancelling','cancelled')),
  generation                integer NOT NULL DEFAULT 1,          -- revision generation (m-1100)
  jeopardy                  boolean NOT NULL DEFAULT false,      -- rolled-up flag
  hold_reason               text,
  cancellation_ref          text,                                -- traceable cancellation request
  last_applied_revision_ref text,                                -- revision dedupe guard
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT orchestration_plan_service_order_uk UNIQUE (service_order_id)
);
CREATE INDEX ASYNC orchestration_plan_product_order_idx ON orchestration_plan (product_order_id);
CREATE INDEX ASYNC orchestration_plan_state_idx ON orchestration_plan (state);
```

*One plan per service order* is the `UNIQUE (service_order_id)` constraint.
**Deviation from the HLD's "partial unique index" wording (deliberate):** a
plain unique constraint needs no partial predicate (one plan per service order,
unconditionally — a cancelled service order is never re-planned; revisions
increment `generation` on the same plan) and gives the strongest idempotency
guarantee. The runtime guards (event dedupe + the sync trigger's service-order
key) are the primary defense; the constraint is the backstop.

**`orchestration_plan_item`** (the graph):

```sql
CREATE TABLE IF NOT EXISTS orchestration_plan_item (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_id                    uuid NOT NULL REFERENCES orchestration_plan (id),
  service_order_id           text NOT NULL,
  product_order_id           text NOT NULL,
  service_order_item_id      text NOT NULL,
  pattern_id                 text NOT NULL,
  pattern_version            integer NOT NULL,
  step_id                    text NOT NULL,
  step_name                  text,                 -- non-empty ⇒ milestone (D13/m-1104)
  site_id                    text,                 -- per-site fan-out
  input_fingerprint          text,                 -- build-input fingerprint (D8 change detection; builder writes it, amend leg refreshes it)
  depends_on                 jsonb NOT NULL DEFAULT '[]',  -- item-id edges (opaque; computed in Python)
  state                      text NOT NULL DEFAULT 'pending'
    CHECK (state IN ('pending','running','waiting','completed','failed','fallout',
                     'skipped','compensating','compensated','cancelled','rolled_over')),
  ponr                       boolean NOT NULL DEFAULT false,   -- the step is PONR-flagged
  past_ponr                  boolean NOT NULL DEFAULT false,  -- monotonic fact
  attempt                    integer NOT NULL DEFAULT 1,
  execution_generation       integer NOT NULL DEFAULT 1,      -- rollover/restart counter (execution name)
  started_execution_generation integer,                       -- state-guard / sweeper reconciliation
  started_attempt            integer,
  execution_arn              text,                 -- current qualified execution ARN (written by the execution)
  execution_name             text,                 -- <planItemId>-g<gen>-a<attempt>
  callback_id                text,                 -- active control-callback id (written by the execution)
  external_refs              jsonb NOT NULL DEFAULT '{}',     -- opaque system refs
  jeopardy                   boolean NOT NULL DEFAULT false,
  jeopardy_raised_at         timestamptz,
  due_date                   timestamptz,
  resume_state               jsonb,                -- rollover persistence (opaque; null when not rolling over)
  last_error                 text,                 -- redacted failure reason
  state_changed_at           timestamptz NOT NULL DEFAULT now(),
  created_at                 timestamptz NOT NULL DEFAULT now(),
  updated_at                 timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ASYNC orchestration_plan_item_plan_idx ON orchestration_plan_item (plan_id);
CREATE INDEX ASYNC orchestration_plan_item_service_order_idx ON orchestration_plan_item (service_order_id);
CREATE INDEX ASYNC orchestration_plan_item_plan_state_idx ON orchestration_plan_item (plan_id, state);
CREATE INDEX ASYNC orchestration_plan_item_due_date_idx ON orchestration_plan_item (due_date);
CREATE INDEX ASYNC orchestration_plan_item_soi_idx ON orchestration_plan_item (service_order_item_id);
```

`depends_on` is `jsonb` (graph edges are never filtered/sorted in SQL — the
ready-item computation loads the plan's items and resolves edges in Python).
`external_refs` and `resume_state` are opaque `jsonb`. **`external_refs` is
external-origin data** (opaque refs returned by the hub from external-system
callbacks): `assert_no_secrets` runs **before it is persisted** (TM-ORCH-06;
the write happens in the `invoke-system` step — Workflows › Plan-item durable
execution). **`resume_state` is rollover persistence only** — it stays `null`
until the rollover guard fires, and the rollover step owns it exclusively (no
other writer, no merge discipline). Everything the API
filters or sorts (`state`, `plan_id`, `service_order_id`, `product_order_id`,
`site_id`, `due_date`, `jeopardy`) is a typed column.

**`input_fingerprint` (typed `text`, D8 change detection).** The amendment
diff (D8 / Flow 4) detects a *changed* plan item by comparing the
post-revision service-order-item fingerprint against the fingerprint the item
was **built** from. That build-time fingerprint is a stable SHA-256 over the
item's build inputs (service specification id, site id, service
characteristics — `plan_builder.input_fingerprint`) and is **not derivable
from committed state**: the plan item does not store the characteristics, and
by diff time the service order is already post-revision. It is therefore
persisted as its own typed column. **Lifecycle:** the plan builder writes it at
build time, and the **amend leg refreshes it** — a pre-PONR `amend` re-runs the
item against the amended plan and writes the amended build inputs back
(`refresh-input-fingerprint` step / `repository.update_item_input_fingerprint`),
so the column tracks the item's **current** build inputs and the next
revision's diff compares against the amended inputs instead of re-flagging an
already-amended item. The column is *not* `resume_state`: that column is
rollover-owned, and orders in this domain routinely stay open past the one-year
rollover guard **and** are amended mid-flight, so a shared slot would force the
rollover writer to merge-preserve a build-time key — a replace-instead-of-merge
would silently drop the fingerprint and make the diff see the item as unchanged.
The dedicated column removes that footgun: the **rollover writer never touches
the fingerprint column** (it persists `resume_state` only) — the "never
overwritten" guarantee binds the rollover writer, not the amend leg, which
deliberately refreshes the fingerprint.
The diff engine treats a `null` fingerprint as "not comparable → unchanged"
(defensive; a builder always writes one).

**`orchestration_fallout_task`:**

```sql
CREATE TABLE IF NOT EXISTS orchestration_fallout_task (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_id               uuid NOT NULL REFERENCES orchestration_plan (id),
  item_id               uuid NOT NULL REFERENCES orchestration_plan_item (id),
  product_order_id      text NOT NULL,
  service_order_id      text NOT NULL,
  state                 text NOT NULL DEFAULT 'open' CHECK (state IN ('open','resolved','cancelled')),
  failure_reason        text NOT NULL,
  failure_code          text,
  attempts              integer NOT NULL,
  payload               jsonb NOT NULL DEFAULT '{}',   -- redacted (never secrets/PII)
  last_action           text CHECK (last_action IN ('retry','skip','compensate','cancel')),
  action_comment        text,
  resolved_at           timestamptz,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ASYNC orchestration_fallout_task_item_idx ON orchestration_fallout_task (item_id);
CREATE INDEX ASYNC orchestration_fallout_task_state_idx ON orchestration_fallout_task (state);
CREATE INDEX ASYNC orchestration_fallout_task_order_idx ON orchestration_fallout_task (product_order_id);
CREATE UNIQUE INDEX ASYNC orchestration_fallout_task_open_uk
  ON orchestration_fallout_task (item_id) WHERE state = 'open';
```

The partial unique index enforces **one open task per item** (an item may gain
a new task after a retry falls out again — genuinely partial). `payload` is
redacted at write time (`assert_no_secrets` before insert).

**`orchestration_plan_revision`** (auditable diffs):

```sql
CREATE TABLE IF NOT EXISTS orchestration_plan_revision (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  plan_id          uuid NOT NULL REFERENCES orchestration_plan (id),
  generation       integer NOT NULL,
  revision_ref     text NOT NULL,
  diff             jsonb NOT NULL,        -- {added:[], changed:[], removed:[]} item refs
  outcome          text NOT NULL CHECK (outcome IN ('applied','rejected')),
  rejection_report jsonb,                 -- TMF-shaped report naming the item(s)
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ASYNC orchestration_plan_revision_plan_idx ON orchestration_plan_revision (plan_id, generation);
CREATE UNIQUE INDEX ASYNC orchestration_plan_revision_ref_uk
  ON orchestration_plan_revision (plan_id, revision_ref);
```

The `(plan_id, revision_ref)` unique index is the revision-dedupe backstop;
the primary guard is `orchestration_plan.last_applied_revision_ref` (the
coordinator compares before diffing — a redelivered notification finds the ref
already applied and changes nothing).

**`orchestration_order_status`** (the roll-up projection):

```sql
CREATE TABLE IF NOT EXISTS orchestration_order_status (
  product_order_id   text PRIMARY KEY,
  service_order_id   text NOT NULL,
  plan_id            uuid NOT NULL,
  state              text NOT NULL CHECK (state IN ('active','hold','completed','partial','failed','cancelling','cancelled')),
  jeopardy           boolean NOT NULL DEFAULT false,
  items_total        integer NOT NULL DEFAULT 0,
  items_completed    integer NOT NULL DEFAULT 0,
  items_running      integer NOT NULL DEFAULT 0,
  items_pending      integer NOT NULL DEFAULT 0,
  items_failed       integer NOT NULL DEFAULT 0,
  last_signal        text,
  last_reported_at   timestamptz,
  updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ASYNC orchestration_order_status_so_idx ON orchestration_order_status (service_order_id);
CREATE INDEX ASYNC orchestration_order_status_state_idx ON orchestration_order_status (state);
```

**`orchestration_outbox`** — derived statement-for-statement from py-common's
`OUTBOX_DDL` with the table renamed `outbox → orchestration_outbox` (the
m-0027 resolution; a parity unit test proves it), joined to the event-hub
sweeper's `GALAXY_OUTBOX_TABLES` registry.

**DynamoDB (Foundation — no new tables):** the shared `galaxy-idempotency`
table (Powertools `IdempotencyGateway`, principal-scoped, fixed key prefix)
and `galaxy-event-dedupe` (conditional-`PutItem` claim `{consumer}#{eventId}`,
7-day TTL, released on transient failure → SQS redelivery — the delivered
service-ordering consumer pattern). The **callback correlation store stays
hub-owned** (ADR-0017); orchestration never touches it.

**OCC hot spots and retry strategy.** The plan row is touched by every item
completion — the hot spot. Mitigation (galaxy-dsql rule 3, HLD risk): item-row
updates and the plan-row roll-up are **separate small transactions**; plan
aggregates are derived from item rows, never accumulated on the plan row. All
transactions run through `galaxy_common.db.transaction()` — whole-transaction
retry on `SQLSTATE 40001` / DSQL `OC000` with jittered exponential backoff
(50 ms initial, 2 s cap, full jitter, ≤ 5 attempts, `GALAXY_OCC_MAX_ATTEMPTS`).
Item starts use a conditional `UPDATE … WHERE state='pending'` (rowcount 0 ⇒
someone else started it — no-op), so a lost OCC race degrades to a recovered
duplicate, never a doubled item.

**Q2 answer:** the DDL above — typed columns for every filter/sort field,
`jsonb` only for `depends_on`/`external_refs`/`resume_state`/`payload`/`diff`,
`CREATE INDEX ASYNC` throughout, UUID PKs, `text+CHECK` enums, the one-plan-
per-service-order unique constraint, the outbox per the py-common contract,
and the OCC strategy above.

### Workflows

#### Plan-item durable execution (ADR-0020)

One Lambda Durable Functions execution per plan item — **never one at order
level**. Function `orchestration-plan-item`, created **with durable execution
enabled** (CDK `durableConfig: { executionTimeout, retentionPeriod }` — it
cannot be added later), managed policy
`AWSLambdaBasicDurableExecutionRolePolicy`, published version + alias **`live`**
(invocations use the **qualified alias ARN**; unqualified fails). Started
**asynchronously** (`InvocationType='Event'`, which allows up to the 1-year
durable limit; sync/ESM invocation would require `ExecutionTimeout ≤ 1800 s`).
Handler wrapped with `@durable_execution`; code outside steps is deterministic
(all I/O, time, UUIDs inside steps); no durable operations inside steps; no
`sleep` (durable waits/callbacks only).

**Invoke payload — a stable tuple.** `{planItemId, executionGeneration,
attempt}` and nothing else. The Lambda `invoke` API's `DurableExecutionName`
parameter makes the execution name (`<planItemId>-g<executionGeneration>-a<attempt>`)
the idempotency key: same name + **same payload** → idempotent start (returns
the existing execution); same name + **different payload** →
`DurableExecutionAlreadyStartedException`; closed execution + same payload →
returns the existing result. A payload carrying a per-trigger value (a
correlation id, a timestamp) would break that idempotency, so the execution
reads **everything else** (correlation id, pattern, service-order item,
policy) from DSQL inside `load-context`. The coordinator catches
`DurableExecutionAlreadyStartedException` as a benign no-op (the state guard is
the primary defense; a wrong name assumption degrades to a recovered
duplicate).

**Named steps** (every operation named — tests look them up by name):

1. **`load-context`** (step) — read the item + plan rows; resolve the service
   spec's **published** pattern version (immutable; read through
   service-catalog, cached in-memory per execution environment); fetch the
   pattern step; build the mapped payload from the service-order-item
   characteristics; compute `correlation_id` (from the item row),
   `completion_mode`, `timeout`, `jeopardyAfter`, the retry policy, the PONR
   position and the compensation list. Write `execution_arn`, `execution_name`,
   `execution_started_at` and (on a rollover resume) read `resume_state` to
   jump to the persisted phase. Returns a closed context dict — **no secrets or
   PII** (the SDK checkpoints step results).
2. **`invoke-system`** (step) — `POST {hub}/invoke` with
   `{systemId, operation, payload, idempotencyKey: "<planItemId>-a<attempt>",
   correlationId, callbackId}` — the `callbackId` is **service-issued by the
   durable SDK's `create_callback`** (a checkpointed durable operation, run
   before this step and passed into it — stable across replays, which is what
   the replay rule intends; **not** a caller-generated UUIDv4, because the
   hub's `SendDurableExecutionCallbackSuccess` only routes a result back to a
   callback id the durable service issued). The hub (durable mode, ADR-0017) records
   the correlation **before returning** and completes the wait on the system
   callback. Persists `external_ref` + `callback_id` on the item row —
   **`assert_no_secrets` runs before `external_refs` is persisted**
   (TM-ORCH-06; the hub mapping is the control keeping secrets out of the
   ref data in the first place). Result
   handling by the step's `completion_mode`:
   - `sync` → `completed` → `complete-item`;
   - `callback`/`poll` → `accepted` → the wait below;
   - `failed` + retryable → the SDK retries the step per the pattern's
     `RetryPolicy` (`maxAttempts`, `initialInterval`, `backoffCoefficient`,
     `maxInterval`, `nonRetryableErrors`);
   - `failed` + non-retryable → `fallout` (no retry — layered, never doubled).
3. **Rollover guard** (before **each** wait) — compute
   `cap = 365d − elapsed − 7d margin` (`elapsed = now − execution_started_at`).
   If the wait the step needs would exceed `cap`, run **`rollover`** instead of
   waiting (below).
4. **`wait-for-completion`** — awaits the callback **created by
   `create_callback`** (the service-issued id handed to the hub by
   `invoke-system`; `CallbackConfig(timeout = jeopardyAfter)`, or the step
   `timeout` when no jeopardy interval is declared) via `callback.result()`.
   The submitter already ran (the hub `invoke` carried the `callbackId`). The
   one active callback carries
   `{kind:"result", externalRef, confirmationId, data, error}` (the hub's
   durable completion) **or** `{kind:"control", command:"cancel|amend|retry|skip"}`
   (the coordinator / fallout action, via `SendDurableExecutionCallbackSuccess`).
   **First completion wins**; late/duplicate completions are no-ops (the hub's
   correlation store is exactly-once for system callbacks). **Every
   `{kind:"control"}` payload is re-validated against the execution's own
   phase and PONR position before it is acted on** (Control-callback
   validation below — TM-ORCH-02); the coordinator's pre-send state check is
   an optimization, not the guarantee. Payloads validated against closed
   Pydantic models at entry, and **`assert_no_secrets` runs before any
   callback/result payload is logged** (TM-ORCH-06; the hub mapping — which
   evaluates mapped data only — is the control keeping secrets out of result
   `data` in the first place).
   - `{kind:"result"}` success → `complete-item`; failure → retry/fallout;
   - `{kind:"control"}` → validated first; then `cancel`/`compensate` → the
     saga; `amend` → re-run `load-context` with amended inputs **and refresh
     `input_fingerprint` to the amended build inputs** (Data model ›
     `input_fingerprint`); `retry` →
     re-run from the failed step; `skip` → `skip`; an invalid command is a
     no-op + audit (never a state change);
   - **wait timeout** (no callback by `jeopardyAfter`) → `raise-jeopardy`, then
     switch to polling.
5. **`poll-for-completion`** (`wait_for_condition`, only when the callback was
   late or `completion_mode: poll`) — `WaitForConditionConfig` with a
   `wait_strategy` polling the hub `/poll` at the operation's `pollInterval`
   until the step `timeout`. The check function polls: `confirmed` → stop
   (result); `failed` → stop (failure); `pending` → continue. `confirmed` →
   `complete-item`; `failed` or step-timeout reached → `fallout`.
6. **`complete-item`** (step/transaction) — item → `completed`; if the item
   crossed its PONR, set `past_ponr = true` (monotonic); write the outbox row
   `PlanItemStateChangeEvent(completed)` **and**, when `step_name` is non-empty,
   `PlanMilestoneReachedEvent` (naming the milestone — D13/m-1104), in the same
   transaction. The **coordinator** consumes the event and does the plan
   roll-up, dependent starts and upstream reports (the execution never advances
   the plan itself).
7. **`raise-jeopardy`** (step/transaction) — item `jeopardy = true`,
   `jeopardy_raised_at = now()`; outbox `PlanJeopardyRaisedEvent`.
8. **`fallout`** (step/transaction) — item → `fallout`, `last_error` = the
   redacted reason; `INSERT orchestration_fallout_task`; outbox
   `PlanItemFalloutEvent` — one transaction. Then **`wait-for-operator`**
   (`create_callback` + `callback.result()`, long timeout with the rollover
   guard applying) for the operator's control callback.
9. **`wait-for-operator`** (`create_callback` + `callback.result()`; the
   service-issued id is persisted on the item row so the coordinator/fallout
   action can address it) — `{kind:"control"}`, each
   re-validated against the execution's own state first (Control-callback
   validation below — TM-ORCH-02): `retry` → re-run from the failed step
   (new attempt; **PONR-independent** — a post-PONR fallout item stays
   recoverable); `skip` → `skip`; `compensate`/`cancel` → the saga
   (pre-PONR only); an invalid command is a no-op + audit. **Wait timeout
   (the operator window expires with no operator action)** → the failure is
   finalized: item → `failed` (terminal) + outbox
   `PlanItemStateChangeEvent(failed)`; the coordinator rolls the plan up
   (`workPartial`/`workFailed`, `items_failed`). The window is bounded and
   must stay below the rollover cap (the rollover guard applies first if the
   wait would exceed it — continuation, not failure).
10. **`skip`** (step/transaction) — item → `skipped`; outbox
    `PlanItemStateChangeEvent(skipped)`; the coordinator makes dependents
    eligible.
11. **`compensate`** (saga) — the pattern's `compensation` steps run as
    **named steps `compensate-<stepId>` in reverse order** of the completed
    steps (from the `except`/cancel path), each invoking the hub `/invoke` with
    the compensation operation. Then item → `compensated`/`cancelled`; outbox.
12. **`rollover`** (step) — persist `resume_state` on the item row, increment
    `execution_generation` to `g+1`, set `started_execution_generation = g+1`
    (so the sweeper does not re-invoke), **self-invoke** via `boto3
    lambda.invoke(FunctionName=<qualified alias ARN>, InvocationType='Event',
    DurableExecutionName="<planItemId>-g<g+1>-a<attempt>", Payload=<the stable
    tuple>)` (the execution role holds `lambda:InvokeFunction` on itself), and
    finish with result `rolled_over`.

**`rolled_over` semantics (pinned).** `rolled_over` is the **execution's
terminal result**, surfaced as an internal item state: the item transitions
`running → rolled_over` (outbox-committed `PlanItemStateChangeEvent(rolled_over)`),
the coordinator treats it as **continuation** (no dependent start, no upstream
report, no re-publish), and the `g+1` execution's `load-context` transitions
`rolled_over → running` (a normal start event; the coordinator no-ops on it via
the state guard) and continues from `resume_state`. The plan shows the item as
still in progress (no duplicated work, none lost) — satisfying the spec
scenario "Wait near the one-year limit restarts safely". The TMF701 job view
surfaces `rolled_over` as a distinct state (answering the HLD open question:
yes — it is informative for operations).

**`failed` semantics (pinned, m-1155).** `failed` is a **terminal** item state
with a **single entry path: `fallout → failed`** (the failure is *finalized*).
It is entered when the operator window (`wait-for-operator`) expires with no
operator action — no further recovery is expected — and the execution commits
`failed` + `PlanItemStateChangeEvent(failed)` in one transaction; the
coordinator then rolls the plan up (`workPartial`/`workFailed`,
`orchestration_order_status.items_failed`), which is what makes the spec
requirement "items failed with no work left implies `partial` or `failed`" and
the scenario "Failed items with no work left yield a partial order" reachable.
Every other entry into `failed` is **rejected** by the item state machine:
cancellation never enters `failed` (post-PONR items are **reported upstream,
not silently cancelled**; pre-PONR items end `compensated`/`cancelled`), and a
retry that falls out again creates a **new fallout task** (the item stays in
`fallout`, genuinely partial) rather than finalizing. A post-PONR item in
fallout is finalized the same way (window expiry → `failed`) — `retry` remains
available to it regardless of PONR (m-1154), so an operator can still recover
it before the window closes. The roll-up rules count `failed` (not `fallout`):
a `fallout` item is work still in flight (an operator can act), a `failed` item
is a finalized failure.

**Compensation ordering.** Compensations are named steps run in **reverse
order** of the completed forward steps (saga), each an idempotent hub invoke
keyed `<planItemId>-a<attempt>-comp-<stepId>`.

**Control-callback validation (TM-ORCH-02 — the PONR TOCTOU rule, pinned).**
The execution is the authoritative state machine and knows its own phase and
PONR position from `load-context` (`past_ponr` is a monotonic fact). The
coordinator's pre-send state check is an **optimization** that makes the
rejection path rare — it is **not** the guarantee, because between that check
and the callback landing the item can complete and cross PONR. Therefore, on
receipt of **any** `{kind:"control"}` callback, the execution re-validates it
against its own current phase and PONR position **before** acting:

The execution knows its PONR position from `load-context` (the pattern's
PONR-flagged step), so "at PONR" is checkable in-execution: the item is
**at PONR** when its current step is the PONR-flagged step, and **past PONR**
when `past_ponr = true` (the monotonic fact — its own PONR-flagged step
completed, or a PONR-flagged ancestor completed).

| Command | Accepted only in | Rejected (no-op + audit) when |
|---|---|---|
| `cancel` | `wait-for-completion` (pre-PONR) or `wait-for-operator` | at/past PONR, or the item is already in a terminal state |
| `compensate` | `wait-for-completion` (pre-PONR) or `wait-for-operator` | at/past PONR, or the item is already in a terminal state |
| `amend` | `wait-for-completion` (pre-PONR) only | at/past PONR, terminal state, or any other phase |
| `retry` | `wait-for-operator` only (the item is in fallout) — **PONR-independent** | any other phase, or terminal state |
| `skip` | `wait-for-operator` or a pre-PONR `wait-for-completion` | at/past PONR, terminal state, or any other phase |

**`retry` is PONR-independent (pinned, m-1154).** PONR governs **cancellation
and amendment** of plan items (spec requirement "PONR governs cancellation and
amendment of plan items") — operator `retry` is neither: it re-runs the item's
own failed step, it does not change the plan's outcome or cancel it. A
post-PONR item in fallout must therefore remain recoverable; rejecting `retry`
at/past PONR would strand every post-PONR fallout item forever (retry, skip,
compensate and cancel all rejected) and the plan could never complete. This
matches the task 3.2 enumeration ("`retry` accepted only in
`wait-for-operator`", no PONR qualifier) and the security-pinned rule (m-1122:
"`retry`/`skip` accepted only in their applicable wait phase"). `skip`, by
contrast, keeps its pre-PONR requirement in both wait phases (it changes the
plan's outcome — a skipped item's dependents become eligible).

An **invalid command is a no-op + audit, never a state change**: the item
state, `past_ponr`, the plan and the outbox are untouched; the execution
writes a structured audit log entry (Powertools, correlation id, command,
reason) and **re-enters the same wait phase with a fresh callback id** (the
rollover guard applies), so the item keeps waiting instead of dying on a
mis-sequenced command. This is what makes the spec's "items past PONR MUST
NOT be changed in place" hold even when a cancel/amend control callback lands
after the item crossed PONR — the saga simply never runs.

**Local test coverage (the SDK's local runner):** happy path; replay after each
wait; callback success/failure/timeout; polling fallback; retry exhaustion →
fallout; compensation order; control callbacks (cancel/amend/retry/skip);
**invalid control commands (cancel/amend at/past PONR, retry in the wrong
phase → no-op + audit, no state change)**; the rollover guard.

#### Plan coordinator (plain, event-driven — no durable execution)

One consumer Lambda (three SQS ESMs over the three hub delivery queues —
`orchestration-so` / `-po` / `-self`, Q6) branches on
`detail.type` (D2). Every plan-level transition is **one small OCC-retried DSQL
transaction that also writes its outbox row(s)**; publication is post-commit
and the sweeper recovers stragglers.

**Envelope validation (TM-ORCH-04, pinned).** Before any branch runs, the
consumer validates the envelope against the registration it arrived on:

1. `source` must equal the **expected component** for that registration —
   `urn:galaxy:service-ordering` for the service-ordering registration,
   `urn:galaxy:product-ordering` for product-ordering,
   `urn:galaxy:orchestration` for orchestration's own;
2. `type` must be in the **known set** for that source (the contracted event
   types — `contracts/asyncapi/orchestration.yaml`);
3. any other failure (missing/unknown `source`, unknown `type`, malformed
   envelope) is a **permanent reject**: logged + acked, **never executed,
   never retried** (no DLQ loop, no state touched).

**Events are triggers, not data sources — including the coordinator's own
events (TM-ORCH-04).** The coordinator treats its own
`PlanItemStateChangeEvent` / `PlanItemFalloutEvent` exactly as it treats
service-order events (the ADR-0015 pattern): the event only says "re-evaluate
item/plan X" — the coordinator **re-reads item and plan state from DSQL** and
computes every transition from committed rows (conditional `UPDATE … WHERE
state='pending'` guards + OCC), **never from event payload data**. A spoofed
or stale event (even one that passed envelope validation) can therefore drive
no transition: the ready-item computation and roll-up derive from DSQL state,
and dedupe on `eventId` makes redelivery effect-free.

**Transaction boundaries (Q4).** Item-row updates and plan-row roll-ups are
**separate transactions** (the plan row is the OCC hot spot; aggregates derive
from item rows). Per trigger:

- **`ServiceOrderCreateEvent` → plan build.** Tx1: `INSERT orchestration_plan`
  (unique `service_order_id`) + its items + outbox `OrchestrationPlanCreateEvent`
  (a duplicate creation event / re-submitted sync trigger finds the plan and
  publishes nothing further). Tx2 (per eligible item): mark `pending → running`
  (conditional `UPDATE`, state guard) + outbox `PlanItemStateChangeEvent(running)`.
  After commit: async invoke each started item (qualified alias, execution
  name). The plan-build handler is shared with the sync REST trigger (one
  idempotent module keyed on the service order id).
- **`PlanItemStateChangeEvent` / `PlanItemFalloutEvent` (own) → advance.**
  Tx: compute ready items, mark newly eligible `pending → running` + outbox;
  roll the plan up (state/jeopardy) + outbox `OrchestrationPlanStateChangeEvent`
  when changed; upsert `orchestration_order_status`. After commit: invoke newly
  started items; send upstream reports (below).
- **`ProductOrderCreateEvent` (revision branch) → amendment.** Wait (via SQS
  redelivery) until service-ordering has applied the revision (the service
  order's applied-revision ref matches) — transient → redelivery. Tx:
  `plan.generation + 1` (OCC-guarded), `INSERT orchestration_plan_revision`
  (the diff), new items `pending` + outbox; control callbacks for pre-PONR
  changed items (after commit, `SendDurableExecutionCallbackSuccess` with the
  item's `callback_id`, checking item state first — an optimization; the
  execution re-validates the command against its own PONR position on receipt,
  TM-ORCH-02); post-PONR → follow-on items
  or a TMF-shaped rejection (a rejected command publishes nothing).
- **`CancelServiceOrderCreateEvent` → cancellation.** Tx: plan → `cancelling`,
  pending items → `cancelled` + outbox; running pre-PONR items get a `cancel`
  control callback; post-PONR items are reported upstream (`workMustStop` +
  PONR facts), not silently cancelled. The plan ends `cancelled` only once every
  item is terminal, traceable to `cancellation_ref`. Duplicates dedupe.
- **Hold/unhold + fallout actions (REST → router).** Tx: plan `hold`/`active`;
  fallout action accepted (idempotent) + item transition; control callback
  where the execution is still waiting, else a coordinator re-invoke with the
  new attempt.

**Ready-item computation (Q4).** Load the plan's items
(`SELECT … WHERE plan_id = %s`), then in Python an item is **ready** when
`state = 'pending'` **and** every id in `depends_on` is in `{completed,
skipped}` (skip makes dependents eligible) **and** `plan.state = 'active'`
(a hold freezes progress) **and** the plan is not `cancelling`. Mark ready
items `running` with a conditional `UPDATE … WHERE state='pending'` (rowcount
guard), then invoke after commit.

**State transitions.** Plan: `active → hold → active`; `active → completed`;
`active → partial|failed` (terminal-with-failures); `active → cancelling →
cancelled`. Item: `pending → running → waiting → completed`; side branches
`running → fallout → running` (retry) / `skipped` / `compensating →
compensated` / `cancelled`; `running → rolled_over → running` (rollover);
`fallout → failed` (failure finalization — the operator window expired with no
operator action; `failed` is terminal and its **only** entry, see below).

**Upstream reporting (Q5).** After the transaction commits, the coordinator
maps plan state to the delivered `fulfillmentStatusReport` signals
(`POST /serviceOrder/{id}/fulfillmentStatusReport` and
`POST /productOrder/{id}/fulfillmentStatusReport`), with an `Idempotency-Key`
`<planId>-<signal>-<generation>` (a redelivered report replays the original
result):

| Plan roll-up condition | Signal (service order + product order) |
|---|---|
| first item starts (none running before) | `firstActivity` |
| all items `completed` | `workComplete` |
| all terminal, ≥1 completed, some failed/skipped, no work left | `workPartial` |
| all terminal, 0 completed, failures, no work left | `workFailed` |
| item awaiting customer info (future step type) | `informationRequired` / `informationProvided` |
| cancellation accepted, running items exist | `workMustStop` |
| all pre-PONR items compensated/cancelled, post-PONR reported | `assessmentComplete` |
| plan `cancelled` (all items terminal) | `cancellationConfirmed` |

**PONR-fact computation (Q5).** An item is past PONR when its own step is
PONR-flagged **and** completed, **or** any transitive `depends_on` ancestor is
PONR-flagged and completed (ancestor propagation). The coordinator sets
`past_ponr` (monotonic — `true`-only) on the item and includes per-item
`items[].pastPONR = true` facts in the next report when an item crosses.

**409/held retry policy (Q5).** A report whose mapped transition the owning
component's state machine disallows (e.g. the order is `held`) returns **409**
— logged and **retried via SQS redelivery** (the dedupe claim is released on
the transient failure before the batch item is failed), never fatal. A report
never moves an order against its state machine because service-ordering /
product-ordering enforce it (D9).

### Handlers

| Lambda | Trigger | Input → output | Domain service | Idempotency | Events emitted |
|---|---|---|---|---|---|
| `orchestration.router` | API Gateway HTTP API (proxy) | HTTP → TMF701 resources / commands | plan-build trigger, amendment, cancellation, hold/unhold, fallout actions | `Idempotency-Key` (shared `IdempotencyGateway`, principal-scoped) + natural keys | post-commit publish via outbox; control callbacks |
| `orchestration.coordinator` | SQS ESM (three hub delivery queues — `orchestration-so`/`-po`/`-self`, batch 10, `ReportBatchItemFailures`) | CloudEvents envelope → plan transitions | plan build / advance / amend / cancel / roll-up / reports | dedupe claim `{coordinator}#{eventId}` + state guards + OCC | `OrchestrationPlanCreate/StateChange`, `PlanItemStateChange`, jeopardy roll-up; upstream reports |
| `orchestration.plan-item` (durable) | async invoke (qualified alias `live`, execution name) | stable tuple → item execution | the step machine above | execution name + hub idempotency key `<planItemId>-a<attempt>` | `PlanItemStateChange`, `PlanMilestoneReached`, `PlanItemFallout`, jeopardy raise |
| `orchestration.sweeper` | EventBridge Scheduler `rate(5 min)` | schedule → reconciliation | jeopardy raise/clear (timer-less items), re-invoke unconfirmed starts | state guards + OCC | `PlanJeopardyRaised/Cleared` |
| `orchestration.migrations` (CR) | CDK custom resource | — | applies `services/orchestration/migrations/` + `outbox/` | `schema_migrations` ledger | — |
| `orchestration.hub-registration` (CR) | CDK custom resource | — | deploy-time TMF688 listener registrations | ensure-idempotent (201 / 409 → done) | — |

The router and the coordinator share the **same command handlers** (one domain
service, one result) — the async entry rebuilds the acting context and runs the
same Cedar decision on every message (the delivered project-management
pattern).

### Integration

All plan-item system calls go through the integration hub — orchestration never
calls an external system directly. Transport per the pattern step's
`completion_mode`: `sync` → hub `/invoke` returns `completed`; `callback` →
`/invoke` with `callbackId` (durable mode, ADR-0017) + the durable callback wait,
falling back to `/poll` when the callback is late; `poll` → `wait_for_condition`
against `/poll`. Auth: orchestration's M2M client against the hub (`hub_caller`
row, `mode='durable'`), against service-ordering/product-ordering (report
grants) and service-catalog (read). **No new connector type and no new
simulator** in this change. **Simulator behavior needed from #8** (test hooks):
callbacks with external refs, configurable callback delay (exercises the
polling fallback), scripted first-failure scenarios (exercises saga/fallout),
and a slow timer (exercises jeopardy raise/clear).

**Hub listener registration + queue layout (Q6 — m-1253 decision: three consumers).**
**Three** pre-provisioned delivery queues — one per event family — each with a
DLQ (`maxReceiveCount` 5), and **three** deploy-time TMF688 registrations with
**distinct** callbacks/consumer_ids: `sqs:orchestration-so`
(`component=service-ordering` — the plan-build/cancellation trigger),
`sqs:orchestration-po` (`component=product-ordering` — the revision branch),
`sqs:orchestration-self` (`component=orchestration` — own item events). The hub
derives **both** the bus-rule name and the delivery-queue name from the
consumer_id (`galaxy-eventhub-<consumerId>`) and enforces **one active
registration per consumer** (migration-0008 `active_consumer_guard`), so each
event family needs its own consumer_id — one consumer cannot hold three queries
(the query grammar allows a single exact value per key, so one query cannot
match three sources). The **one coordinator Lambda** consumes all three queues
(three SQS ESMs on one function) and branches on `detail.type`; TM-ORCH-04
validates each event's `source` against the consuming queue's component.
`GALAXY_OUTBOX_TABLES` gains `orchestration_outbox` (additive event-hub entry).
The `hub_caller` registry gains an `orchestration` row with `mode='durable'`
(additive IntegrationHub entry; the hub then honors `callbackId` and completes
durable waits).

**Async entry + producer-trust invariant (m-0919/m-1106).** Orchestration's
async entry is the three hub delivery queues consumed by the coordinator (commands are
sync REST; there is no separate principal-scoped command queue). Each queue
follows the platform producer-trust invariant: it is **IAM-only** — `sqs:SendMessage`
is granted **only** to EventBridge (the hub's bus-rule target) from this account
over TLS, with an explicit Deny of non-TLS (the delivered service-ordering
queue-policy pattern); no user-facing or cross-service principal can produce.
The consumer **fails closed**: it dedupes on `eventId`, applies state guards and
OCC on every message, and a malformed envelope is a permanent reject (logged +
acked, never executed). **The validation rule is pinned (TM-ORCH-04):** the
envelope's `source` is checked against the expected component for the
registration it arrived on (service-ordering / product-ordering /
orchestration) and its `type` against the known contracted set; an unknown
`source` or `type` is a **permanent reject** — logged + acked, never executed,
never retried. Events are triggers only: the coordinator re-reads item/plan
state from DSQL for its own `PlanItemStateChangeEvent`/`PlanItemFalloutEvent`
too, never trusting event payload data (Workflows › Plan coordinator ›
Envelope validation).

### MCP and agents

No agent is delivered here (roadmap #10). The TMF701 + extension contract is
kept strictly conformant so it doubles as the AgentCore Gateway tool surface:
the future orchestration/fallout agent will use `getProcessFlow` (plan graph),
`listJob`/`getJob`, `listFalloutTask`, and the retry/skip/compensate actions —
side-effecting tools gated by the same `orchestrationCommand` Cedar action,
with tool output treated as untrusted input. No model profiles, guardrails or
evals are added by this change.

### UI

No UI is built here (Studio cockpit + Portal status screens are
`add-vertical-slice-ui` #8b). This change delivers the APIs, events and
projections they read: the plan graph (`GET /processFlow/{id}`), the fallout
queue (`GET /falloutTask`), the order status projection
(`GET /orderStatus/{orderId}`) and the seven events (live updates via AppSync
Events, fed from the bus). Authorization rules are the contract's (reads
reads gated by `viewOrchestrationData`, commands by
`orchestrationCommand` — m-1129).

### Security and IAM

Least-privilege per function (all `us-east-2`, no VPC, `cdk-nag` clean, tagged
`project=galaxy`/`env=dev`/`component=orchestration`):

| Function | Grants |
|---|---|
| router | `dsql:DbConnect` on the cluster; Verified Permissions `IsAuthorized`; DynamoDB `Get/Put/Update/ConditionCheck/DeleteItem` on `galaxy-idempotency` (the shared gateway's five verbs — m-0015); `lambda:SendDurableExecutionCallbackSuccess/Failure` on the plan-item function ARN (control callbacks); M2M secret read (hub publish) |
| coordinator | `dsql:DbConnect`; DynamoDB on `galaxy-idempotency` + `galaxy-event-dedupe` (five verbs); SQS `Receive/Delete` on the three delivery queues + DLQs; `lambda:InvokeFunction` on the plan-item qualified alias; `lambda:SendDurableExecutionCallbackSuccess/Failure` on the plan-item ARN; M2M secret read |
| plan-item (durable) | `AWSLambdaBasicDurableExecutionRolePolicy`; `dsql:DbConnect`; `lambda:InvokeFunction` on **itself** (qualified alias — rollover self-invoke); M2M secret read (hub invoke/poll). **No** `SendDurableExecutionCallback*` (it is the waiter) |
| sweeper | `dsql:DbConnect`; `lambda:InvokeFunction` on the plan-item qualified alias; M2M secret read |
| migrations (CR) | `dsql:DbConnect`/`DbConnectAdmin` on the cluster only |
| hub-registration (CR) | M2M secret read only |

**Cross-stack grant (TM-ORCH-03, pinned).** The hub's durable completion
(ADR-0017 `durable` mode) calls `SendDurableExecutionCallbackSuccess/Failure`
on the orchestration plan-item function, so the **hub's execution role** (an
IntegrationHub-stack role) holds exactly `lambda:SendDurableExecutionCallbackSuccess`
+ `lambda:SendDurableExecutionCallbackFailure` on the **orchestration
plan-item function only** — no other function, no `lambda:InvokeFunction`. The
grant resource is the plan-item function's ARN with a **version/path wildcard
scoped to the function name** (`function:galaxy-dev-orchestration-plan-item:*`)
— **required**, because the durable callback targets the **version-qualified**
execution resource (`…:plan-item:<version>/durable-execution/<execution>/<callback>`;
the execution is started via the `live` alias, whose version changes each
deploy), and a bare function ARN would not match it (IAM exact-match →
AccessDenied, m-1283). The wildcard is scoped to the plan-item function's name,
so the grant **cannot reach any other function** — the "plan-item function
ONLY" intent is preserved (no wildcard beyond the plan-item function's
version/path). Implemented as an additive IntegrationHub-stack entry
(Migration Plan step 5) built from the **deterministic function-name string** —
explicit `functionName` `galaxy-dev-orchestration-plan-item`, a shared exported
constant, **never a cross-stack token reference** (Orchestration consumes
IntegrationHub's endpoint, so a token reference would close a CFN cycle; the
delivered m-0751 precedent); the bare ARN is unchanged for the `hub_caller`
registry row (`GALAXY_HUB_CALLER_FUNCTION_ARN`) — `cdk-nag` clean;
devops-engineer implements, and the deploy smoke exercises one hub-completed
durable wait to prove the grant.

**Secrets (Secrets Manager only):** the `orchestration` M2M client secret at
`galaxy/dev/orchestration/m2m-client-secret` (ComponentIdentities registry); no
secret in code, the repo, the database, logs or step results.

**External-origin data redaction (TM-ORCH-06, pinned).** Two persistence paths
carry data that originates outside orchestration, and both are covered by the
delivered py-common redaction check `assert_no_secrets`:

1. `orchestration_plan_item.external_refs` (jsonb — opaque refs returned by
   the hub from external-system callbacks): `assert_no_secrets` runs **before
   the item row is updated** (Workflows › `invoke-system`).
2. The callback result payload (from `callback.result()`) `{kind: "result", data, error}` —
   the SDK checkpoints it as a step result, and `data` originates from the
   external system via the hub mapping: **`assert_no_secrets` runs before any
   callback/result payload is logged** (Workflows › `wait-for-completion`),
   and the **hub mapping is the control keeping secrets out of result `data`
   in the first place** — mappings evaluate mapped data only (the delivered
   hub rule), so a secret that never enters the mapping cannot reach the step
   result.

The fallout `payload` column keeps its existing rule (`assert_no_secrets`
before insert). **Callback
authentication:** system callbacks are authenticated and correlated by the
**hub** (HMAC-SHA256, 5-minute replay window — delivered); orchestration's
control callbacks are internal (Lambda IAM permissions, no public endpoint).
**Cedar seeds (pinned placement, m-1143).** Split by whether the statement
interpolates the orchestration M2M **client id**:

*Identity stack — client-id-independent entries only:*

- **Schema actions:** `orchestrationCommand` and the **new read action
  `viewOrchestrationData`** (+ their entity types).
- **Role-keyed grants:** `orchestrationCommand` → order-operations (admin rides
  the delivered `adminFullAccess` blanket); `viewOrchestrationData` →
  order-operations + **integrationEngineer** (the "internal" engineering
  persona — m-1143 (1b)); **not** customerProjectManager (a PM sees only
  assigned customers via the project-management projections, row-filtered by
  assignment — `add-vertical-slice-ui`). Both fail closed (policy service
  unavailable → 503, never access; unauthorized → 403 TMF-shaped, no data).
  Rationale for the read gate: orchestration plans/items carry no customer row
  key, so row-filtering is not implementable at this layer; token-only reads
  would expose every customer's plans to any authenticated caller
  (contradicts §8.6).

*Orchestration stack (`Galaxy-dev-Orchestration`) — client-id-pinned policies*
(consume the `m2mClientId` from ComponentIdentities as a prop; deployed after
it, so no CFN cycle — the delivered service-ordering precedent):

- `registerHub` for the orchestration M2M client.
- `publishEvent` binding pinned to `context.sourceComponent == "orchestration"`.
- **Report grants (TM-ORCH-05, pinned):** `manageServiceOrder`
  (service-ordering) and `manageProductOrder` (product-ordering) for the
  orchestration M2M client, as **named-Client permits bound to the
  orchestration M2M client id** — `permit(principal == Client::"<orchestration
  m2m client id>", action == …)` — **never a blanket `principal is Client`**
  (the project-management T14 precedent: `ProjectManagementResolveReferenceClient`
  in `party-account-stack.ts`; a test pins the named-Client form wherever the
  policies land). Another component's M2M client therefore cannot inherit the
  report path. **Action breadth recorded:** `manageServiceOrder`/`manageProductOrder`
  are the narrowest **delivered** actions covering the report path — the
  delivered handlers gate `fulfillmentStatusReport` under the same command
  action (`services/service-ordering/src/service_ordering/orders.py`
  `_MANAGE_ACTION`; product-ordering likewise), so no narrower delivered
  action exists; introducing one would be an identity-access/service-ordering
  change outside this additive change's scope.

### Configuration

Environment variables (never secrets): `GALAXY_DSQL_HOST`, `GALAXY_DSQL_REGION`,
`GALAXY_DSQL_USER=admin`, `GALAXY_HUB_URL`, `GALAXY_HUB_PUBLISH_URL`,
`GALAXY_HUB_API_URL`, `GALAXY_SERVICE_ORDERING_API_URL`,
`GALAXY_PRODUCT_ORDERING_API_URL`, `GALAXY_SERVICE_CATALOG_API_URL`,
`GALAXY_M2M_CLIENT_ID`, `GALAXY_M2M_SECRET_NAME`, `GALAXY_AUTH_TOKEN_ENDPOINT`,
`IDEMPOTENCY_TABLE_NAME=galaxy-idempotency`, `GALAXY_DEDUPE_TABLE=galaxy-event-dedupe`,
`GALAXY_PLAN_ITEM_FUNCTION_ARN` (qualified alias), `GALAXY_JEOPARDY_RISK_THRESHOLD`
(default: due date − 20% of the item's window, or the pattern's `jeopardyAfter`
when present — the HLD open question, a tuning constant),
`GALAXY_ROLLOVER_MARGIN_DAYS=7`. SSM: none beyond the delivered foundation.
Feature flags: none (the change is additive; no flag gates it).

### Error model

TMF `Error` schema throughout (`code` + `reason` required and non-empty; no
field carries exception text — the contained 500). Mapping (Q8):

| Condition | Status | `code` / `reason` |
|---|---|---|
| validation failure, missing `Idempotency-Key` | 400 | `400` / `InvalidInput`, `MissingIdempotencyKey` |
| missing/invalid token | 401 | `401` / `Unauthorized` |
| authenticated without `orchestrationCommand` (commands) or `viewOrchestrationData` (reads) | 403 | `403` / `Forbidden` |
| unknown plan / job / fallout task / service order | 404 | `404` / `NotFound` |
| state conflict (amendment rejected past PONR, disallowed transition) | 409 | `409` / `StateConflict`, `AmendmentRejectedPastPONR` |
| Cedar policy service unavailable (fail closed) | 503 | `503` / `ServiceUnavailable` |
| internal | 500 | `500` / `InternalServerError` (contained) |

**Amendment rejection report shape:** a `409` `Error` whose `message` names the
item (`"Amendment rev-2 rejected: item <id> (step <stepId>) is past its point
of no return…"`); the full auditable diff + rejection report is stored in
`orchestration_plan_revision.rejection_report`. A rejected command publishes
nothing. **Downstream mapping:** a hub `/invoke` `failed` outcome is a business
result (never an HTTP error — the delivered seam maps any HTTPError to
retryable); non-retryable codes go straight to fallout, retryable ones exhaust
the step retry policy first. Upstream report `409`s are retried via redelivery
(never fatal). Correlation ids (`X-Correlation-Id`, `traceparent`) propagate
end to end through HTTP, events, durable executions and control callbacks.

### Test design hooks

- **Simulator controls (#8):** callback with external ref; configurable
  callback delay > `jeopardyAfter` (exercises the polling fallback); scripted
  first-failure (exercises saga/fallout); slow timer (exercises jeopardy
  raise/clear). Until #8 lands, the hub stub + the SDK local runner cover the
  same paths.
- **Seed data:** a service order whose service spec references a published
  pattern with three dependent steps (one PONR-flagged, one named milestone);
  a multi-site order (per-site fan-out); a revision that adds a site; a
  cancellation mid-flight.
- **Durable-runner cases:** happy path; replay after each wait; callback
  success/failure/timeout; polling fallback; retry exhaustion → fallout;
  compensation order; control callbacks (cancel/amend/retry/skip); the rollover
  guard (execution name + `resume_state` + `rolled_over` continuation).
- **Contract tests:** Schemathesis against `contracts/openapi/orchestration.yaml`
  (TMF630 paging/headers, 404/401/403/409 shapes); AsyncAPI envelope validation
  for the seven events.

### Pinned HLD questions — answer map

| # | Question | Answered in |
|---|---|---|
| 1 | TMF701 v4 schemas, state enums, command paths, `falloutTask`, AsyncAPI channels | Contracts + Data model (enums) |
| 2 | DDL for the six tables | Data model |
| 3 | Durable-execution step design vs current SDK docs | Workflows › Plan-item durable execution |
| 4 | Coordinator transaction boundaries, OCC placement, ready-item query | Workflows › Plan coordinator |
| 5 | Report signal mapping, PONR-fact computation, 409/held retry | Workflows › Upstream reporting |
| 6 | Hub listener registrations, queue layout, `GALAXY_OUTBOX_TABLES`, `hub_caller` seed | Integration |
| 7 | IAM per function, `SendDurableExecutionCallback*`, self-invoke, Cedar seeds | Security and IAM |
| 8 | Error model, TMF codes per rejection, amendment rejection shape | Error model |