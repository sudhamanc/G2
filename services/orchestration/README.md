# `services/orchestration` — the orchestration component (TMF701)

The Galaxy catalog-driven orchestration core (change `add-orchestration`,
change 6 of the order-walking-skeleton initiative). It turns catalog data into
running fulfillment: decomposition output (delivered service-ordering) plus
each service item's **published** fulfillment pattern (delivered
service-catalog) build a persisted **orchestration plan** — the dependency
graph of **plan items** — and **each plan item runs as its own AWS Lambda
Durable Functions execution** (the repository's first durable function,
ADR-0020). A plain, event-driven **plan coordinator** starts newly eligible
items, rolls order state up from committed rows and reports progress upstream;
**no execution lives at order level**, so an order can stay open past 12
months. Waits use callbacks with a polling fallback, a one-year rollover
guard restarts long waits as a fresh generation, failures land in **fallout**
with human actions, and jeopardy is raised on timers and a scheduled sweeper.

This is the heart of Galaxy: **new products need catalog data and patterns,
not code** — the plan builder runs the same pure expander
(`galaxy_fulfillment_dsl.expand()`) the dry run uses, so preview and execution
cannot drift.

Change `add-capability-registry` adds **capability resolution and pinning**
(a fulfillment-pattern `callSystem` step may invoke an abstract capability
instead of a fixed system operation; orchestration resolves it through the
integration hub at plan-item creation and pins the resolved routing on the
item for its lifetime) and **manual tasks** (a capability resolved to the
built-in generic manual adapter runs as a `manualTask` completed by order
operations through a synchronous, idempotent completion command — no external
system is called; see
[Capability resolution and pinning](#capability-resolution-and-pinning-add-capability-registry)
and [Manual tasks](#manual-tasks-add-capability-registry)).

Change `add-four-date-model` adds the **four-date model**: every plan item
exposes `requestedDate` (the order's requested completion date),
`committedDate` (the order's `expectedCompletionDate`), `forecastDate`
(computed) and `actualDate` (recorded at completion), an **SLA basis date**
with its source (`committed`, else `leadTimeFallback` — acceptance date plus
the configured default lead time, shipped at 14 days), a derived date status
(`complete`, `notApplicable`, `overdue`, `atRisk`, `onTrack`), dependency-driven
forecast recomputation, At-Risk/Overdue derivation, jeopardy as the OR of
reason sources, three new event types and a three-pass sweeper — see
[The four-date model and derived status](#the-four-date-model-and-derived-status-add-four-date-model).

Contracts: [`contracts/openapi/orchestration.yaml`](../../contracts/openapi/orchestration.yaml)
1.2.0 (the API) and [`contracts/asyncapi/orchestration.yaml`](../../contracts/asyncapi/orchestration.yaml)
1.1.0 (the ten produced + six consumed event types). Spec deltas:
[`openspec/changes/archive/2026-12-12-add-orchestration/specs/orchestration/spec.md`](../../openspec/changes/archive/2026-12-12-add-orchestration/specs/orchestration/spec.md)
and [`openspec/changes/archive/2026-12-28-add-four-date-model/specs/orchestration/spec.md`](../../openspec/changes/archive/2026-12-28-add-four-date-model/specs/orchestration/spec.md).
Design: [`openspec/changes/archive/2026-12-12-add-orchestration/design.md`](../../openspec/changes/archive/2026-12-12-add-orchestration/design.md)
and [`openspec/changes/archive/2026-12-28-add-four-date-model/design.md`](../../openspec/changes/archive/2026-12-28-add-four-date-model/design.md).
ADRs: [`docs/adr/0020-plan-item-durable-execution-lifecycle.md`](../../docs/adr/0020-plan-item-durable-execution-lifecycle.md)
(the plan-item durable execution) and [`docs/adr/0039-shared-scheduling-defaults-ssm-parameter.md`](../../docs/adr/0039-shared-scheduling-defaults-ssm-parameter.md)
– [`docs/adr/0043-jeopardy-as-or-of-reason-sources.md`](../../docs/adr/0043-jeopardy-as-or-of-reason-sources.md)
(the four-date model decisions, listed in Links).
Demo: [`docs/demo/add-orchestration.md`](../../docs/demo/add-orchestration.md).

Contracts: [`contracts/openapi/orchestration.yaml`](../../contracts/openapi/orchestration.yaml)
(the API, 1.2.0) and [`contracts/asyncapi/orchestration.yaml`](../../contracts/asyncapi/orchestration.yaml)
(the seven produced + five consumed event types — additive `planItem` payload
fields). Spec deltas:
[`openspec/changes/archive/2026-12-12-add-orchestration/specs/orchestration/spec.md`](../../openspec/changes/archive/2026-12-12-add-orchestration/specs/orchestration/spec.md)
and
[`openspec/changes/archive/2026-12-29-add-capability-registry/specs/orchestration/spec.md`](../../openspec/changes/archive/2026-12-29-add-capability-registry/specs/orchestration/spec.md).
Designs: [`openspec/changes/archive/2026-12-12-add-orchestration/design.md`](../../openspec/changes/archive/2026-12-12-add-orchestration/design.md),
[`openspec/changes/archive/2026-12-29-add-capability-registry/design.md`](../../openspec/changes/archive/2026-12-29-add-capability-registry/design.md).
ADRs: [`docs/adr/0020-plan-item-durable-execution-lifecycle.md`](../../docs/adr/0020-plan-item-durable-execution-lifecycle.md),
[`docs/adr/0038-orchestration-pins-capability-routing-manual-task-completion.md`](../../docs/adr/0038-orchestration-pins-capability-routing-manual-task-completion.md).
Demo: [`docs/demo/add-orchestration.md`](../../docs/demo/add-orchestration.md),
[`docs/demo/add-capability-registry.md`](../../docs/demo/add-capability-registry.md).

## API surface — 18 operations (base path `/tmf-api/processFlowManagement/v4`)

TMF701 **v4** (the published version): plans are `processFlow` resources and
plan items `job` resources; `job`, `falloutTask`, `orderStatus` and
`manualTask` are **Galaxy-extension resources** under the TMF701 base path.
Every operation follows TMF630 conventions (`id`/`href`/`@type`, TMF `Error`
bodies, `offset`/`limit` + `X-Total-Count`/`X-Result-Count` on collections,
`fields=` allow-list, TMF-shaped 404). Authentication is handler-side (Cognito
JWT, RS256/JWKS) on **every** route; the **Cedar gate runs on all 18** and both
gates **fail closed** (policy service unavailable → `503 ServiceUnavailable`,
never access).

**Reads — gated by `viewOrchestrationData`** (granted to order-operations +
integrationEngineer + admin; deliberately **not** customerProjectManager —
orchestration exposes no customer-scoped read surface; the Project Portal's
customer-scoped status comes from project-management projections, change
`add-vertical-slice-ui`):

| Operation | Method + path | Notes |
|---|---|---|
| `listProcessFlow` | `GET /processFlow` | filters `orderId`/`serviceOrderId`/`state`; paging + totals headers; `fields=` allow-list; carries `acceptanceDate`, `leadTimeDays` |
| `retrieveProcessFlow` | `GET /processFlow/{id}` | the plan **with the embedded `job[]` graph** — dependencies, item states, pattern version, PONR positions, jeopardy flags, four dates/basis/derived status |
| `listProcessFlowJob` | `GET /processFlow/{id}/job` | TMF701 sub-resource pattern |
| `listJob` | `GET /job` | cross-plan collection; filters `planId`/`orderId`/`state`/`siteId` |
| `retrieveJob` | `GET /job/{id}` | service-order-item ref, pattern version, attempt, external refs, last error, `rolled_over` surfaced; the four dates, SLA basis + source, `derivedStatus`, `atRisk`/`overdue`, `jeopardySources[]`, `productOrderItemId` |
| `listFalloutTask` | `GET /falloutTask` | the fallout queue |
| `retrieveFalloutTask` | `GET /falloutTask/{id}` | failure reason, attempts, redacted payload |
| `retrieveOrderStatus` | `GET /orderStatus/{orderId}` | the order-level roll-up projection (`orchestration_order_status`) |
| `listAuditRecord` | `GET /auditRecord` (**Galaxy extension** — read-only audit trail of plans and plan items; write methods → TMF-shaped 405) | filters `entityId`/`entityType`/`action`/`actorId`/`actorType`/`createdFrom`/`createdTo` **+ `orderId`**; paging + totals headers; `fields=` allow-list |
| `listManualTask` | `GET /manualTask` (**Galaxy extension**, `add-capability-registry`) | filters `state` (`open\|completed\|cancelled`), `orderId`, `capability`; paging (offset ≥ 0, limit 1..100, default 50); order `created_at DESC, id DESC`; `fields=` allow-list; gated by `viewOrchestrationData` on `ManualTask` |
| `retrieveManualTask` | `GET /manualTask/{id}` (**Galaxy extension**) | one task with its capability, plan-item, order and site refs and the order item's characteristics snapshot; unknown/malformed id → TMF `404`; gated by `viewOrchestrationData` on `ManualTask` |

**Four-date read fields (add-four-date-model, contract 1.2.0).** Each `Job`
exposes `productOrderItemId`, `jeopardySources[]`, `requestedDate`,
`committedDate`, `forecastDate`, `actualDate`, `slaBasisDate`,
`slaBasisSource`, `derivedStatus`, `atRisk` and `overdue` (`dueDate` is
retained as the requested-date alias); the `ProcessFlow` exposes
`acceptanceDate` and `leadTimeDays`. Derived status, At-Risk and Overdue are
recomputed exactly at read time from the stored facts, the clock and the live
at-risk window with `galaxy_common.scheduling` (writes nothing). No new
command exists — the four dates are never caller-settable.

**Commands — gated by `orchestrationCommand`** (order-operations + admin;
`Idempotency-Key` **required** — resubmission returns the original result;
closed payloads, `additionalProperties: false`, no PATCH surface):

| Operation | Method + path | Payload | Notes |
|---|---|---|---|
| `triggerPlanBuilding` | `POST /planBuildingTrigger` | `{serviceOrderId}` | the sync entry; returns the plan, the **original** when one already exists (one plan per service order) |
| `submitAmendment` | `POST /processFlow/{id}/amendment` | `{revisionRef}` | diffs the revision against the running plan; past-PONR → `409 AmendmentRejectedPastPONR` naming the item, **publishes nothing** |
| `submitCancellation` | `POST /processFlow/{id}/cancellation` | `{cancellationRef}` | stops the plan; post-PONR items are reported upstream, not silently cancelled |
| `holdProcessFlow` | `POST /processFlow/{id}/hold` | — | `active → hold`; a held plan is **frozen** (no new item starts) |
| `unholdProcessFlow` | `POST /processFlow/{id}/unhold` | — | `hold → active` |
| `actOnFalloutTask` | `POST /falloutTask/{id}/actions` | `{action: retry\|skip\|compensate\|cancel, comment?}` | unknown task → TMF `404` with non-empty `code`/`reason` |
| `completeManualTask` | `POST /manualTask/{id}/completion` | `{completionData: {…}}` (`minProperties: 1`, ≤ 100 keys, ≤ 64 KiB, `extra="forbid"`) | completes the open manual task and its waiting plan item; `401`/`403`/`503`/`400`/`404`/`409`, `Idempotency-Key` **required**; gated by `orchestrationCommand` on `ManualTask` — see [Manual tasks](#manual-tasks-add-capability-registry) |

Reads are served from the plan tables and the order-status roll-up **only,
never by querying durable executions** (design D10). Error model: `400`
`InvalidInput`/`MissingIdempotencyKey`/`UnknownCapability`/`UnknownReference`,
`401` `Unauthorized`, `403` `Forbidden`, `404` `NotFound`, `409`
`StateConflict`/`AmendmentRejectedPastPONR`, `503`
`ServiceUnavailable`/`PolicyServiceUnavailable`/`DependencyUnavailable`
(fail closed), contained `500`.

## State machines

**Plan** (`orchestration_plan.state`): `active ↔ hold`, `active → completed`,
`active → partial | failed` (terminal-with-failures), `active → cancelling →
cancelled`. A hold freezes progress; `cancelling` reaches `cancelled` only once
every item is terminal, traceable to `cancellation_ref`.

**Plan item** (`orchestration_plan_item.state`, 11 states — the pinned machine
in `domain.py › ITEM_TRANSITIONS`):

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> running: coordinator starts it (state guard)
    pending --> cancelled: cancellation before any item starts
    running --> waiting: callback / poll wait
    running --> completed: sync completion
    running --> rolled_over: 1-year rollover guard
    running --> compensating: cancel control callback (pre-PONR)
    running --> cancelled: cancel control callback (pre-PONR)
    running --> fallout: retries exhausted
    rolled_over --> running: g+1 execution continues from resume_state
    waiting --> completed: result callback / poll confirmed
    waiting --> fallout: retries exhausted / polling timed out
    waiting --> skipped: skip (pre-PONR)
    waiting --> compensating: cancel control callback (pre-PONR)
    waiting --> cancelled: cancel control callback (pre-PONR)
    fallout --> running: operator retry (new attempt, PONR-independent)
    fallout --> skipped: operator skip (dependents eligible)
    fallout --> compensating: operator compensate (pre-PONR)
    fallout --> cancelled: operator cancel (pre-PONR)
    fallout --> failed: operator window expired, no action (terminal)
    compensating --> compensated: saga ends
    compensating --> cancelled: saga ends
    completed --> [*]
    failed --> [*]
    skipped --> [*]
    compensated --> [*]
    cancelled --> [*]
```

`rolled_over` continuation (ADR-0020): `rolled_over` is the **execution's
terminal result**, surfaced as an internal item state. The item transitions
`running → rolled_over` (outbox-committed), the coordinator treats it as
**continuation** (no dependent start, no upstream report, no re-publish), and
the `g+1` execution's `load-context` transitions `rolled_over → running` and
continues from `resume_state` — no duplicated work, none lost. `failed` is
**terminal** with a single entry path (`fallout → failed`, the failure
finalized when the operator window expires); the roll-up counts `failed` (a
finalized failure), not `fallout` (work still in flight).

## Capability resolution and pinning (`add-capability-registry`)

A fulfillment-pattern `callSystem` step may declare a **capability target**
(`capability`, optional `mappingId`/`parameters`) instead of a fixed system
operation. The shared plan builder resolves that capability through the
integration hub **at plan-item creation** — plan build or amendment-add — and
pins the result on the plan item for its lifetime. Resolution never runs from
item execution, the coordinator's advance, the sweeper, a retry, a rollover or
an amend re-entry (design D4/ADR-0038).

- **Order context** (per service order item, derived by `order_context` in
  `plan_builder.py`):
  - `customerId` — the service order `relatedParty` entry with role `customer`
    (`id`);
  - `productSpecificationId` — the product order item matching the service
    order item's `productOrderItemId`, its `product.productSpecification.id`
    (the product order is read **once** per build, only when at least one
    expanded item is a capability step);
  - `region` — the service order item's `serviceCharacteristic` named
    `country`;
  - `vendor` — the service order item's `serviceCharacteristic` named
    `vendor`.
  An absent attribute — and any invalid value (empty, non-string or over 256
  characters, F-3) — is **omitted** from the context, so it matches only rules
  that do not declare it and the hub query stays valid.
- **One instant, one call per distinct pair** — `plan_builder` captures one
  `resolution_instant` (now UTC, RFC 3339 `Z`) per plan build / amendment
  batch and passes it as `instant` to every resolution query and as
  `resolved_at` on every pinned item; identical `(capability, canonical
  context JSON)` pairs are deduped to **one** hub call. An existing plan is
  returned by the pre-check **before** any read or resolution (zero hub calls
  on a duplicate trigger / re-submitted sync trigger).
- **Pinned routing columns** (typed, nullable on `orchestration_plan_item`,
  written only by `insert_item`): `capability_name`, `adapter_kind`
  (`automated` | `manual`), `adapter_id`, `routing_rule_id`,
  `resolved_system_id`, `resolved_operation`, `resolved_completion_mode`
  (`sync` | `callback` | `poll`), `resolved_at`. A **manual** result pins
  `adapter_kind = manual` with the ids/system/operation/mode null; a
  **fixed-system** call step leaves every routing column null (delivered
  behavior unchanged). No backfill — pre-existing rows read NULL.
- **Amendment-add** — `apply_amendment` resolves only `diff.added` items at one
  `amendment_instant` before the revision transaction; existing, amended-in-
  place, removed and past-PONR items keep their pinned routing and are never
  re-resolved. Past-PONR in-place changes remain rejected with the pinned
  routing unchanged.
- **Hub client** — `HubClient.resolve_capability` calls
  `GET {GALAXY_HUB_URL}/tmf-api/integrationHubManagement/v5/capabilityResolution`
  with percent-encoded, allow-listed context keys and `instant`, the
  orchestration M2M bearer, connect 2 s / read 5 s budgets, **no in-request
  retry**, a 1 MiB response bound and a closed response model
  (`extra="ignore"`). Error mapping: hub `404` → `400 UnknownCapability` naming
  the capability (raised before any transaction — no plan, no outbox row, no
  event); hub `400` → `400 InvalidInput`; an automated result missing
  `completionMode` → `400 UnknownReference` naming adapter/system/operation;
  hub `401`/`403`/timeout/transport/5xx/malformed → `503 DependencyUnavailable`.
  On the async coordinator path a permanent `400 UnknownCapability` is logged
  as a TMF-shaped rejection naming the capability and **acked** (no
  redelivery, no plan, no event), while a transient hub failure releases the
  dedupe claim and redelivers (SQS, up to `maxReceiveCount` 5 → DLQ).
- **Execution** — `load-context` reads the pinned target: `automated` uses
  `resolved_system_id` / `resolved_operation` / `resolved_completion_mode`
  through the delivered hub `/invoke` + `/poll` seam; `manual` makes **no
  external call**; a NULL `adapter_kind` falls back to the delivered pattern
  step fields (fixed-system behavior).

### Resolved routing on job reads

`GET /job`, `GET /job/{id}`, `GET /processFlow/{id}` (embedded `job[]`) and
`GET /processFlow/{id}/job` map these additive `Job` fields only when the item
row carries them:

| Field | Present when |
|---|---|
| `capability` | the step invoked a capability (fixed-system items report none) |
| `adapterKind` | `automated` or `manual` for a capability item |
| `adapterId`, `routingRuleId`, `systemId`, `operation` | automated capability items only |
| `manualTaskId` | manual items (the task created for the item) |
| `completionData` | once a manual task recorded it — returned only by these authorized reads |

All eight names are in the `Job` `fields=` allow-list (an unknown attribute is
a TMF `400`). `completionData` is business-confidential and is returned only
through these `viewOrchestrationData`-gated job/processFlow reads — never in
logs, events, audit values, callback payloads or durable step results.

## Manual tasks (`add-capability-registry`)

When a plan item resolves to the built-in generic manual adapter it runs as a
**manual task** and calls no external system (design §7/§8/ADR-0038).

### Durable manual wait (plan-item execution)

- `create-manual-task` (one OCC-guarded transaction): inserts the open
  `orchestration_manual_task` (one **open** task per plan item, enforced by the
  partial unique index `orchestration_manual_task_open_uk`; capability,
  plan-item/order/site refs, the order item's characteristics snapshot guarded
  by `assert_no_secrets`), transitions the item `running → waiting` recording
  `manual_task_id`, writes the `manualTask` + `planItem` audits and **exactly
  one** `PlanItemStateChangeEvent` (waiting, payload naming the capability,
  `adapterKind: manual` and `manualTaskId`) outbox row. The outbox row is
  published by the event-hub sweeper (no in-step publish). A replayed
  `create-manual-task` on an already-waiting item with the same open task
  reuses the task and re-enters the wait using `task.created_at` (no second
  task or event — F-1).
- **Wait** — `wait-for-manual-task` uses `wait_for_callback` only (no polling,
  nothing to poll). The wait chunks are bounded by the step's `jeopardyAfter`
  and `timeout`; a threshold passed before completion raises jeopardy
  (`PlanJeopardyRaisedEvent` + audit, guarded). Timeout → item `waiting →
  fallout`, the open manual task **cancelled**, a delivered fallout task and
  `PlanItemFalloutEvent`; operators act with the delivered fallout actions (a
  fallout retry creates a fresh attempt and fresh task). Pre-PONR cancel/
  compensate cancels the open task in the same transaction as the item's
  cancelled/compensated transition; past PONR the item is not cancelled and
  the task remains open and completable. Skip cancels the open task; amend
  re-enters the wait keeping the pinned routing and refreshing the task's
  characteristics.
- **Rollover** — the 1-year guard persists state and restarts as generation
  `g+1`; the resumed execution re-enters the wait **reusing the open manual
  task** and resumes timers from `task.created_at` (no second task or event).
  Completion wake re-reads item state in a read-only `finalize-manual-result`
  step: an already-completed item finalizes as a no-op (no second transition or
  event); if the completion signal is lost, the committed item row and outbox
  event stay authoritative.

### `manualTask` reads and the completion command

`GET /manualTask` (filters `state`, `orderId`, `capability`; paging; order
`created_at DESC, id DESC`), `GET /manualTask/{id}` and
`POST /manualTask/{id}/completion` live under the existing
`/tmf-api/processFlowManagement/v4` base. Reads are `viewOrchestrationData`
gated against `ManualTask`; completion is `orchestrationCommand` gated against
`ManualTask` (`resource_id = task_id`). `customerProjectManager` holds neither
(`403`); deny → `403` + audit, policy store unavailable → `503` (fail closed).

**The completion command** (`POST /manualTask/{id}/completion`):

- **Validation order** — authentication `401` → authorization `403`/`503` →
  `Idempotency-Key` (`400 MissingIdempotencyKey`) → **early raw-body /
  `Content-Length` 64 KiB pre-check** (`400`, before JSON parse — F-4) → JSON
  parse → `completionData` validation (non-empty JSON object, ≤ 100 keys,
  ≤ 64 KiB, `extra="forbid"`; else `400`) → task id parse/load (`404`) →
  open-state check (`409` for a completed/cancelled task).
- **One OCC-guarded transaction** owns the transition: task `open → completed`
  (`WHERE state='open'`), item `waiting → completed` (`WHERE state='waiting'`),
  `completion_data` written on the **plan item only**, state-only audit rows
  for `manualTask` and `planItem` (never the data value), **exactly one**
  `PlanItemStateChangeEvent` (`completed`, no completion data) plus the
  delivered milestone and jeopardy-clear side effects. A rowcount-0 guard
  raises `409` and rolls the whole transaction back.
- **Post-commit** — publish the outbox rows (failure absorbed; the sweeper
  recovers), then signal the waiting execution through the item's `callback_id`
  (read from the item row) with the fixed **data-free** payload
  `{"kind":"result","source":"manualTask","manualTaskId":"<id>"}`; a send
  failure is absorbed. Rejections write no outbox row, publish nothing and
  send no callback.
- **Idempotency** — `Idempotency-Key` is **required**, principal-scoped: a
  resubmission with the same key returns the original `200` result without a
  second completion, event or dependent start; a failed command does not
  consume the key.
- **Completion-data confinement** — `completionData` exists only in
  `orchestration_plan_item.completion_data` (jsonb, never indexed, never
  filtered): it never appears in logs, published events, audit old/new/context
  values, durable step results, callback payloads, the `ManualTask` resource
  (`GET /manualTask`, `GET /manualTask/{id}` and the `200` completion body
  omit it) or any list filter. It is returned only by authorized `job`/
  `processFlow` reads (above). The response guard is fail-closed for a
  secret-shaped characteristic (F-5); the committed completion and single
  event remain correct.

### Manual-task storage and events

- **Migrations** `0025`–`0033`: nullable routing + `completion_data` columns
  on `orchestration_plan_item` (`adapter_kind` CHECK `automated|manual`,
  `resolved_completion_mode` CHECK `sync|callback|poll`); the
  `orchestration_manual_task` table (`state` CHECK `open|completed|cancelled`,
  `characteristics` jsonb); the one-open-task partial unique index; async
  indexes on `(state)`, `(product_order_id, created_at)` and
  `(capability, created_at)`; and the audit `entity_type` CHECK widened to
  `plan | planItem | manualTask`. `completion_data` exists only on
  `orchestration_plan_item`.
- **Events** — no new event type; the existing `PlanItemStateChangeEvent`,
  `PlanItemFalloutEvent` and `PlanJeopardyRaisedEvent`/`PlanJeopardyClearedEvent`
  payloads gain optional `capability`, `adapterKind` and `manualTaskId` on the
  `planItem` body when the item row carries `capability_name` (manual items
  add `manualTaskId`; automated capability items add `capability` +
  `adapterKind`; fixed-system items are unchanged). Completion data is never
  read by any event builder; `assert_no_secrets` still guards the full outbox
  envelope, which keeps its `correlationid` and `orderid` extensions.

## Item-start protocol and the two generation counters

**Start protocol (design D3 / ADR-0020):** transaction first, named async
invoke second, reconciliation sweeper as the safety net.

1. The coordinator marks an eligible item `pending → running` in the **same
   DSQL transaction** that writes its outbox row — a conditional
   `UPDATE … WHERE state='pending'` state guard (rowcount 0 ⇒ someone else
   started it — no-op).
2. **After commit**, it asynchronously invokes the plan-item durable function
   (qualified alias `live`) with **execution name
   `<planItemId>-g<executionGeneration>-a<attempt>`** and the stable-tuple
   payload `{planItemId, executionGeneration, attempt}` — the execution name is
   the idempotency key, so a duplicate invoke is a no-op at the Lambda layer
   (`DurableExecutionAlreadyStartedException` is caught as benign).
3. If a crash leaves an item `running`-unconfirmed, the scheduled sweeper
   re-invokes it; the name and the state guard make the re-invoke safe.

**Two generation counters (ADR-0020 decision 2):**
`orchestration_plan.generation` is the **revision** generation (incremented on
each accepted revision — one plan per service order = one product order
revision); `orchestration_plan_item.execution_generation` counts **execution
restarts** of that item (rollover, and what the execution name uses).
Conflating them would let a revision re-open an already-started item or let a
rollover collide with a revision's name.

## Control-callback validation (the PONR TOCTOU rule, TM-ORCH-02)

Each wait exposes **one active callback** carrying `{kind:"result", …}` (the
hub's durable completion, ADR-0017) **or** `{kind:"control", command}` (the
coordinator / fallout action). First completion wins; late duplicates are
no-ops. The coordinator's pre-send state check is an **optimization, not the
guarantee** — between that check and the callback landing the item can complete
and cross PONR. Therefore **the execution re-validates every control callback
against its own phase and PONR position on receipt** before acting. "At PONR" =
the current step is the PONR-flagged step; "past PONR" = the monotonic
`past_ponr` fact (its own PONR-flagged step completed, or a PONR-flagged
ancestor completed).

| Command | Accepted only in | Rejected (no-op + audit) when |
|---|---|---|
| `cancel` | `wait-for-completion` (pre-PONR) or `wait-for-operator` | at/past PONR, or terminal state |
| `compensate` | `wait-for-completion` (pre-PONR) or `wait-for-operator` | at/past PONR, or terminal state |
| `amend` | `wait-for-completion` (pre-PONR) only | at/past PONR, terminal state, or any other phase |
| `retry` | `wait-for-operator` only — **PONR-independent** (a post-PONR fallout item stays recoverable) | any other phase, or terminal state |
| `skip` | `wait-for-operator` or a pre-PONR `wait-for-completion` | at/past PONR, terminal state, or any other phase |

An **invalid command is a no-op + structured audit, never a state change** —
the item state, `past_ponr`, the plan and the outbox are untouched, and the
execution re-enters the same wait with a fresh callback id. This is what makes
"items past PONR MUST NOT be changed in place" hold even when a cancel/amend
callback lands after the item crossed PONR — the saga simply never runs.

## The four-date model and derived status (add-four-date-model)

Every plan item now carries the four dates and the SLA basis with its
derivation; the rules live in one shared pure module, `galaxy_common.scheduling`
(packages/py-common, ADR-0040), used by both orchestration and
project-management so the two components can never disagree. Design:
`openspec/changes/archive/2026-12-28-add-four-date-model/design.md`.

### Four dates and the SLA basis

| Date (job field) | Source | Notes |
|---|---|---|
| `requestedDate` | the order's `requestedCompletionDate` | refreshed from `ProductOrderAttributeValueChangeEvent` without a rebuild; `dueDate` retained as its alias |
| `committedDate` | the order's `expectedCompletionDate` (the FOC set by order operations) | refreshed the same way; applies to every item of the order |
| `forecastDate` | computed | product forecast = max(acceptance date, prerequisite products' effective completion) + lead time; item forecast = max(product forecast, `depends_on` items' effective completion); equals `actualDate` once completed; never settable |
| `actualDate` | recorded at completion | clock read inside the durable `complete-item` named step; never settable |

- **SLA basis** — `slaBasisDate` is the committed date when set (source
  `committed`), otherwise the order acceptance date plus the resolved lead
  time (`leadTimeFallback`). The acceptance anchor is the UTC calendar date of
  the order's `creationDate` at `00:00:00Z`; a lead time adds
  `timedelta(days=N)`; comparisons are strict (`>`). The requested date is
  **not** the SLA basis.
- **Lead time (snapshotted)** — until catalog lead-time declarations exist
  (roadmap #2) every product resolves to the platform default lead time from
  the shared SSM parameter `/galaxy/<env>/platform/scheduling-defaults`
  (`galaxy_common.scheduling_config`, ADR-0039): shipped at **14 days**, bounds
  1..365. The resolved value is snapshotted per plan
  (`orchestration_plan.lead_time_days`) at plan build, so a configuration
  change never alters an in-flight plan. The order-level snapshot
  (`acceptance_date`, `lead_time_days`, `product_dependencies` jsonb) lives on
  `orchestration_plan`.
- **At-risk window (live)** — `atRiskWindowDays` ships at **0 (disabled)**,
  bounds 0..365; when set to N > 0 an item whose forecast lies within N days
  before the SLA basis is also At-Risk. It is read live at every evaluation
  and read (≤ 30 s in-memory cache; a missing/invalid parameter or SSM failure
  serves the last-known-good value or the shipped defaults (14, 0) and
  increments `SchedulingConfigFallbacks`).
- **Derived status** — precedence `complete` (item `completed`),
  `notApplicable` (final non-completed: `failed`, `skipped`, `cancelled`,
  `compensated`; `rolled_over` continues as in-flight), `overdue`
  (`now > slaBasisDate` and not final — never entered, never At-Risk),
  `atRisk` (not complete/final/overdue and `forecast > basis`, or within the
  configured window), else `onTrack`. Final states are excluded from At-Risk
  and Overdue.
- **Forecast recomputation** — a late completion recomputes every downstream
  item's forecast from the dependency graph; an early completion never moves
  the forecast earlier than the product floor; unchanged inputs write nothing.
- **Jeopardy (ADR-0043)** — `jeopardy` stays the effective flag and is the OR
  of persisted reason sources: `stepTimer` (threshold now keyed to
  `sla_basis_date`), `slippage` (forecast past basis while not Overdue),
  `hold` (plan held) and `fallout` (item state `fallout`).
  `PlanJeopardyRaisedEvent` / `PlanJeopardyClearedEvent` are emitted only when
  the effective flag flips, and the reason names the flipping source
  (`forecast-slippage`, `order-held`, `fallout`, `hold-released`, `recovered`,
  `overdue-basis-arrived`, `completed-within-due-date`, `wait-timeout`,
  `sweeper-threshold`, `due-date-arrived`). The plan item's
  `jeopardySources[]` is exposed on the read.

### Where the rules run

- **Plan builder** — captures the snapshot and initial dates from one product
  order read (`creationDate` → `acceptance_date`, `requestedCompletionDate`,
  `expectedCompletionDate`, `productOrderItemRelationship[]`
  (`reliesOn`/`dependsOn`) → `product_dependencies`, item id →
  `product_order_item_id`), snapshots `lead_time_days`, computes requested/
  committed/forecast, SLA basis and source and the initial `derived_status`,
  writing `due_date` = the requested date.
- **Coordinator — date-refresh branch** — consumes
  `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` on the
  existing `orchestration-po` queue (`KNOWN_EVENT_SOURCES` extended with the
  type → `urn:galaxy:product-ordering`). Dedupe claim → read the current
  product order over M2M (the event is a trigger only, ADR-0015) → one
  plan-scoped transaction updating `requested_date`/`due_date` and
  `committed_date` on every item, recomputing basis, At-Risk, Overdue, derived
  status and jeopardy sources, diffing, writing only changed rows plus
  `PlanItemDateChangeEvent`, `PlanItemAtRisk*` and `PlanJeopardy*` on flips.
  No second plan is built; a redelivered event publishes nothing.
- **Coordinator — evaluation transaction** — after `start_work` and before
  `rollup_work` in `_advance_plan`, the plan's items and snapshot are
  evaluated in one plan-scoped transaction: product effective completion,
  downstream forecasts, derived status, At-Risk/Overdue and jeopardy sources,
  diff-only writes and outbox rows. The trigger item is not re-announced.
  Hold/unhold, fallout capture and fallout actions, and cancellation evaluate
  the jeopardy sources in their mutation transactions (reasons `order-held`,
  `hold-released`, `fallout`, `recovered`; cancellation sets `notApplicable`,
  clears At-Risk/Overdue and emits one `PlanItemAtRiskClearedEvent` reason
  `not-applicable`).
- **Plan-item durable execution** — only the `complete-item` step changed:
  inside the named step and one DSQL transaction it records
  `actual_date = now` (clock read inside the step), sets
  `forecast_date = actual_date`, `derived_status = 'complete'`, clears the
  at-risk/overdue/jeopardy flags and writes
  `PlanItemStateChangeEvent(completed)`, `PlanMilestoneReachedEvent` if named,
  `PlanItemDateChangeEvent`, `PlanItemAtRiskClearedEvent` (reason `completed`)
  when the item was At-Risk, and `PlanJeopardyClearedEvent` on an effective
  flip. Replay returns the checkpointed result and writes nothing twice; no
  new wait, callback, compensation, PONR or rollover semantics.
- **Sweeper — three passes (existing 5-minute schedule)** — over active/hold
  plans with keyset pagination (page 50, 60 s / 512 MB budget):
  1. **reconciliation and lazy backfill** — reads the product order once per
     active plan (M2M) and repairs the snapshot (`acceptance_date`,
     `lead_time_days` when NULL, `product_dependencies`) and the items'
     requested/committed dates when they differ (the safety net for a missed
     date-change event), writing the same transition events;
  2. **derived-date and jeopardy diff pass** — evaluates non-final items with
     the shared module and the live window, persists only changed values,
     writes `PlanItemDateChangeEvent`/`PlanItemAtRisk*`/`PlanJeopardy*` and
     jeopardy audits; the timer threshold is keyed to `sla_basis_date`;
  3. **re-invoke unconfirmed starts** — unchanged.
  Metrics: `SweeperPlansEvaluated`, `SweeperTransitions` (and per-event
  `SweeperTransitions_<eventType>`), `SweeperReconciliationRepairs`,
  `SweeperReinvokes`, `SchedulingConfigFallbacks`.
- **Reads** — recompute derived status, At-Risk and Overdue exactly at
  request time and write nothing; the persisted columns and the coordinator/
  sweeper writes trail a time boundary by at most one 5-minute sweep interval.

```mermaid
flowchart LR
    PO["product-ordering PATCH expectedCompletionDate"] --> EV["ProductOrderAttributeValueChangeEvent"]
    EV --> COORD["coordinator date-refresh branch"]
    COORD --> ITEMS["plan items: committedDate, slaBasisDate, derivedStatus"]
    COMP["plan-item complete-item step"] --> ACT["actualDate = now; forecastDate = actualDate"]
    ACT --> EVAL["coordinator evaluation transaction"]
    EVAL --> DOWN["downstream forecasts, At-Risk, overdue, jeopardy"]
    SWEEP["5-minute sweeper"] --> ITEMS
    SWEEP --> DOWN
```

### Data model and migrations

The eleven migrations are `0034`–`0044` (next free `0045`), one DDL statement per file, all columns nullable with
no `DEFAULT`:

- `0034` — `orchestration_plan` snapshot: `acceptance_date`, `lead_time_days`,
  `product_dependencies` (opaque jsonb, never filtered).
- `0035` — `orchestration_plan_item`: `product_order_item_id`,
  `requested_date`, `committed_date`, `forecast_date`, `actual_date`,
  `sla_basis_date`, `sla_basis_source`, `at_risk`, `overdue`,
  `derived_status`, `step_timer_jeopardy`, `slippage_jeopardy`,
  `hold_jeopardy`, `fallout_jeopardy`, `jeopardy_reason`.
- `0036`–`0041` — `CHECK` enums `sla_basis_source IN
  ('committed','leadTimeFallback')`, `derived_status IN
  ('complete','notApplicable','overdue','atRisk','onTrack')` and
  `lead_time_days IS NULL OR (1..365)`, each added `NOT VALID` then validated
  asynchronously (`ALTER TABLE ASYNC ... VALIDATE CONSTRAINT`).
- `0042`–`0044` — `CREATE INDEX ASYNC` on `sla_basis_date`, `derived_status`
  and `product_order_item_id` (20 async indexes in total).

Legacy rows have NULL snapshot columns; the sweeper and coordinator backfill
them lazily (no data migration). The outbox and DynamoDB tables are unchanged.

- **No new surface:** no new command, no new secret, no agent/MCP, UI or
  simulator change; `packages/api-clients` is regenerated from contract 1.2.0.

## Events — ten produced, envelope invariants

All ten are CloudEvents 1.0, `type = galaxy.orchestration.<EventType>`,
`source = urn:galaxy:orchestration`, written through the transactional outbox
(`orchestration_outbox`, same DSQL transaction as the change) and published
after commit through the hub boundary with the dedicated `orchestration`
publisher client bound to `sourceComponent == "orchestration"`.

| Event | Subject | Producer |
|---|---|---|
| `OrchestrationPlanCreateEvent` | plan id | plan builder |
| `OrchestrationPlanStateChangeEvent` | plan id | coordinator |
| `PlanItemStateChangeEvent` | item id | coordinator (start) + item execution (waiting/completed/failed/skipped/compensated/rolled_over) |
| `PlanItemFalloutEvent` | item id | item execution |
| `PlanJeopardyRaisedEvent` | item id | item execution (timer), coordinator, hold/fallout/cancellation commands or sweeper |
| `PlanJeopardyClearedEvent` | item id | item execution, sweeper, coordinator or commands |
| `PlanMilestoneReachedEvent` | item id | item execution (a **named** step completed — D13/m-1104) |
| `PlanItemDateChangeEvent` | item id | coordinator (date refresh, evaluation), item execution (completion) or sweeper |
| `PlanItemAtRiskRaisedEvent` | item id | coordinator or sweeper |
| `PlanItemAtRiskClearedEvent` | item id | item execution (completion), coordinator, sweeper or cancellation command |

**Envelope invariants (contract-pinned):** `subject` = the affected resource
id; the `correlationid` extension is **always** present (the acting request's
correlation id, preserved end to end); the `orderid` extension is **always**
present and equals the **product order** id (every orchestration event is
order-scoped); `data.eventId` equals the envelope `id` (consumers deduplicate
on it). Exactly one event per effect, **zero for a rejected command**.

**Additive capability fields** (`add-capability-registry`, asyncapi 1.0.0
→ 1.1.0, no new event types): the `planItem` body of
`PlanItemStateChangeEvent`, `PlanItemFalloutEvent` and
`PlanJeopardyRaisedEvent`/`PlanJeopardyClearedEvent` gains optional
`capability`, `adapterKind` (`automated` | `manual`) and `manualTaskId` when
the item row carries `capability_name` — manual items add `manualTaskId`,
automated capability items add `capability` + `adapterKind`, and fixed-system
items are unchanged. Completion data is **never** in any event payload.

`add-four-date-model` adds the three new types above and extends the existing
payloads: `PlanJeopardyEventBody` gains `productOrderItemId` and
`slaBasisDate` and the grown reason vocabulary (`forecast-slippage`,
`order-held`, `fallout`, `hold-released`, `recovered`,
`overdue-basis-arrived`, `wait-timeout`, `sweeper-threshold`,
`completed-within-due-date`, `due-date-arrived`); `PlanItemStateChangeEventBody`
and `PlanItemFalloutEventBody` gain `productOrderItemId`; `PlanItemDateChangeEventBody`
and `PlanItemAtRiskEventBody` carry the item id, plan id, dates/basis and the
transition reason (`forecast-past-basis`, `forecast-within-window`,
`committed-date-extended`, `basis-arrived-overdue`, `window-reconfigured`,
`completed`, `not-applicable`). Each event is emitted only on a transition —
one per transition, none on unchanged recomputation, redelivery, rejected
command or idempotency replay. The notifications service's enabled at-risk
rule consumes `PlanItemAtRiskRaisedEvent` on its existing `component=orchestration`
registration.

**Consumed** (triggers, not data sources — the coordinator re-reads item/plan
state from DSQL for every branch, including its own item events):
`ServiceOrderCreateEvent` and `CancelServiceOrderCreateEvent`
(service-ordering), `ProductOrderCreateEvent` revision branch
(product-ordering), `ProductOrderAttributeValueChangeEvent` (product-ordering
— the committed/requested date refresh on the existing `orchestration-po`
queue), and orchestration's own `PlanItemStateChangeEvent` /
`PlanItemFalloutEvent`. Envelope validation is pinned (TM-ORCH-04): `source`
must equal the expected component for the registration it arrived on and
`type` must be in the known contracted set — any other failure is a **permanent
reject** (logged + acked, never executed, never retried).

## Upstream reporting seam (design D9)

Orchestration **reports, never writes**, order state (board m-1100). The
coordinator maps plan roll-up to the delivered `fulfillmentStatusReport`
signals — `POST /serviceOrder/{id}/fulfillmentStatusReport` and
`POST /productOrder/{id}/fulfillmentStatusReport` — with an `Idempotency-Key`
`<planId>-<signal>-<generation>` (a redelivered report replays the original
result):

| Plan roll-up condition | Signal |
|---|---|
| first item starts | `firstActivity` |
| all items `completed` | `workComplete` |
| all terminal, ≥1 completed, some failed/skipped, no work left | `workPartial` |
| all terminal, 0 completed, failures, no work left | `workFailed` |
| cancellation accepted, running items exist | `workMustStop` |
| all pre-PONR items compensated/cancelled, post-PONR reported | `assessmentComplete` |
| plan `cancelled` (all items terminal) | `cancellationConfirmed` |

**PONR facts:** an item is past PONR when its own step is PONR-flagged and
completed, or any transitive `depends_on` ancestor is PONR-flagged and
completed; the coordinator sets `past_ponr` (monotonic, true-only) and includes
per-item `items[].pastPONR = true` facts in the next report when an item
crosses. A report whose transition the owning component's state machine
disallows returns **409** — logged and retried via SQS redelivery, never fatal
(a report never moves an order against its state machine).

## Entity audit trail (add-entity-audit-trail)

Plans and plan items carry the same immutable audit trail as the
order-side entities — append-only, written **in the same DSQL transaction** as
the state change, PII-redacted and secret-guarded by the shared
`galaxy_common.audit` library (see `packages/py-common/README.md` › audit).
Audit observes transitions; it never gates or alters them — the coordinator's
roll-up rules, eligibility, PONR positions and the control-command matrix are
unchanged.

- **Tables:** `orchestration_audit_record` (migrations `0021`–`0023`: the
  table + `CREATE INDEX ASYNC (entity_type, entity_id, recorded_at)` +
  `CREATE INDEX ASYNC (order_id, recorded_at)` — the latter backs the spec'd
  `orderId` filter) and one additive column
  `orchestration_plan_item.input_values jsonb` (migration `0024`, nullable,
  no DEFAULT — no back-fill). No foreign keys on the audit table.
  Vocabularies: `entityType` ∈ `plan | planItem`, `action` ∈ the 12-value set
  `stateChange | retry | skip | compensate | cancel | jeopardyRaised |
  jeopardyCleared | revisionUntouched | revisionAdded | revisionAmended |
  revisionCancelled | revisionRejected` (the `cancel` value audits the
  delivered fourth fallout action), `actorType` ∈ `human | system | agent`.
  `entity_id` is the resource uuid the APIs expose (plan = `processFlow` id,
  item = `job` id); `order_id` mirrors `orchestration_plan_item.product_order_id`.
- **`input_values` lifecycle:** the plan builder and the amendment
  expand-and-add path write the item's build inputs with the **same lifecycle
  as `input_fingerprint`** — including the amend leg's refresh
  (`item_execution._run_amend`), so the next revision compares against the
  amended inputs. The coordinator's revision transaction diffs the stored
  values against the post-revision service-order-item characteristics to
  compute the per-field old/new pairs for `revisionAmended`. Pre-existing
  rows are NULL → old values read `{}` with `context {oldValuesRecorded:
  false}`. The column is **never read-exposed by any API**.
- **Write hooks** (`src/orchestration/audit.py` — one `audit.write()` call
  inside each existing OCC-guarded transaction; no new durable steps, no
  execution-shape change):

  | Transaction | Entry |
  |---|---|
  | `coordinator.py` — `_plan_build_branch`, `_advance_plan` (incl. the add-four-date-model evaluation transaction) / `_advance_item_event`, `_date_refresh_branch`, `_cancellation_branch`, hold/unhold, roll-up plan-state changes | `stateChange` (plan + item; actor = component/`system` — no JWT on the event path; `order_id` populated), plus `jeopardyRaised` / `jeopardyCleared` on an effective flip (date refresh, hold/fallout/cancellation). Event-redelivery dedup reuses the two delivered layers unchanged (`{consumer}#{eventId}` claim + the OCC state guard) — no third layer |
  | `commands.apply_amendment` — the revision transaction (same one that increments the plan generation and stores the revision report) | one classification entry **per plan item**: `revisionUntouched` (no fabricated field changes), `revisionAdded`, `revisionAmended` (per-field old/new from `input_values`), `revisionCancelled` (removed pre-PONR items), `revisionRejected` (post-PONR, with the stable reason code the 409 report carries). HTTP amendment path records the **verified caller**; the event-driven `OrderRevisionReceived` path records the component as `system` with `context {amendmentTrigger: "event"}` |
  | `commands.apply_fallout_action` | `retry` / `skip` / `compensate` / `cancel` — actor = the verified operator, `context {failureReason, falloutTaskId, comment}`; old/new item states are the **actual delivered states** (skip records `fallout → skipped`). `Idempotency-Key` replays return the original result without re-entering → one entry per accepted action |
  | `sweeper.py` derived-date pass (`_pass_derive` → `_apply_item`) | `jeopardyRaised` / `jeopardyCleared` per affected item when the effective flag flips — actor = component/`system` (no human named), `context` = the raise reason, risk threshold and `slaBasisDate` (raise) or the clear reason (clear) |
  | `item_execution.py` durable-step transactions (complete-item, finalize-failed, fallout, skip, operator-window-expired, compensation finalize, 1-year rollover, rollover-resume, jeopardy clear, **wait-timeout raise-jeopardy** `_make_raise_jeopardy`) | item `stateChange` per transition; the wait-timeout raise-jeopardy step (fired when a step's `jeopardyAfter` wait expires before the item completes) writes `jeopardyRaised` — system actor, `context` = the expired wait (reason `wait-timeout`, step id, wait seconds), old/new jeopardy flag — riding the step's **existing** DSQL transaction (m-2087/m-2106). The retry-item leg is a documented non-mutating site (the coordinator's `apply_fallout_action` owns `fallout → running` and its entry) |

- **Read surface:** `GET /auditRecord` (`listAuditRecord`, contract 1.1.0) —
  `recorded_at` descending, filters `entityId` / `entityType` / `action` /
  `actorId` / `actorType` / `createdFrom` / `createdTo` **+ `orderId`**
  (served by the typed `(order_id, recorded_at)` index), TMF630 paging and
  `fields=` selection (post-query projection). **Write methods are refused
  router-side with a TMF-shaped 405** (`MethodNotAllowed`, TMF `Error` body).
  Validation order: `fields=`/filter validation (400) → authorize (403/503) →
  entity existence (404 — plan/job row, otherwise 404) → query (200).
- **Authorization — inherited:** the delivered `viewOrchestrationData`
  plan-read gate (fail closed — VP outage → 503, deny → 403, **zero entries
  disclosed**). No new policy template, no new role.

## Configuration (environment variables, design › Configuration)

Set by the `Galaxy-dev-Orchestration` stack; no secret values in config. The
only SSM parameter read is the platform scheduling defaults (non-secret, seeded
create-once by the stack's scheduling-defaults custom resource; read-only on
the exact ARN). The JWT/Cedar/idempotency vars are the **router's**; the
coordinator, sweeper and the durable plan-item function read only the DSQL /
dedupe / function-ARN / client vars (and, for coordinator + sweeper, the
scheduling defaults — the delivered service-ordering split). `GALAXY_HUB_URL`:
the router and coordinator resolve capability routing at plan build, the
plan-item function uses it for the delivered `/invoke` + `/poll` seam.

| Variable | Set on | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | all four | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | router | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | router | JWT verification; audience = PKCE web client + the orchestration M2M client id |
| `IDEMPOTENCY_TABLE_NAME` | router + coordinator | shared `galaxy-idempotency` table |
| `GALAXY_DEDUPE_TABLE` | coordinator | shared `galaxy-event-dedupe` table (claim `{coordinator}#<eventId>`) |
| `GALAXY_HUB_PUBLISH_URL` | router + coordinator + plan-item | hub-boundary publish endpoint (ADR-0001) |
| `GALAXY_HUB_URL` | router + coordinator + plan-item | the hub base URL — the resolution query (`GET /tmf-api/integrationHubManagement/v5/capabilityResolution`, plan builder on the router and coordinator paths) and the seam (`/invoke` with `callbackId`, `/poll`, plan-item) — fixed target, no SSRF surface |
| `GALAXY_SERVICE_ORDERING_API_URL` | coordinator | service-order read + `fulfillmentStatusReport` receiver (fixed base) |
| `GALAXY_PRODUCT_ORDERING_API_URL` | coordinator | product-order progress reports and the date-refresh branch order read (fixed base) |
| `GALAXY_SERVICE_CATALOG_API_URL` | coordinator + plan-item | published-pattern read (fixed base) |
| `GALAXY_M2M_CLIENT_ID` | all four | the dedicated client (hub publish, reports, catalog read, order read) |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | all four | client-credentials token exchange |
| `GALAXY_M2M_SECRET_NAME` | all four | the M2M secret's name (value never an env var) |
| `GALAXY_PLAN_ITEM_FUNCTION_ARN` | coordinator + sweeper | the plan-item **qualified alias** ARN (async invoke target; unqualified fails for durable functions) |
| `GALAXY_JEOPARDY_RISK_THRESHOLD` | sweeper | the jeopardy risk fraction (default `0.2` — the timer threshold is keyed to `sla_basis_date`: basis − 20% of the item's window, or the pattern's `jeopardyAfter` when present) |
| `SCHEDULING_DEFAULTS_PARAMETER` | coordinator + sweeper | the platform scheduling-defaults SSM parameter name (default `/galaxy/dev/platform/scheduling-defaults`; read-only, exact-ARN `ssm:GetParameter`) |
| `SCHEDULING_DEFAULTS_TTL_SECONDS` | coordinator + sweeper | the scheduling-defaults in-memory cache TTL (default `30`, capped at 30 s) |
| `PRODUCT_ORDERING_BASE_URL` | sweeper | product-order read base URL for the reconciliation pass (fixed — no SSRF surface) |
| `GALAXY_ROLLOVER_MARGIN_DAYS` | plan-item | the 1-year rollover guard margin (`cap = 365d − elapsed − 7d`) |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

**Secrets (by name only):** `galaxy/dev/orchestration/m2m-client-secret`
(Secrets Manager; provisioned by the `Galaxy-dev-ComponentIdentities` registry,
read at run time by `m2m.py`, never logged, cached or returned). **External-origin
data redaction (TM-ORCH-06):** `assert_no_secrets` runs before `external_refs`
is persisted and before any callback/result payload is logged.

## Module layout (design › Handlers)

```text
src/orchestration/
  config.py             env-var configuration (API base path, auth config)
  deps.py               injectable seams (DSQL provider, VP client, secrets,
                        publisher, hub/upstream/catalog clients, Lambda client)
  router.py             path dispatch → per-route tmf_handlers (18 operations)
  reads.py              the TMF701 read surface (plan graph, job with resolved capability routing + completionData, fallout, order status, auditRecord)
  manual_tasks.py       manualTask reads + the completion command (add-capability-registry)
  commands.py           command handlers (trigger, amendment, cancellation, hold, fallout actions)
  audit.py              the audit-trail writer + actor helpers (add-entity-audit-trail)
  plan_builder.py       the shared idempotent plan-building module (D1) + order context, capability resolution and pinning
  coordinator.py        the SQS ESM coordinator (envelope validation, TM-ORCH-04)
  item_completion.py    the four-date facts a completion records (automated and manual)
  item_execution.py     the plan-item durable execution (ADR-0020) + manual-task wait choreography
  sweeper.py            three passes: reconciliation + lazy backfill, derived-date/jeopardy diff, unconfirmed-start re-invoke
  domain.py             pure state machines, roll-up, rule tables
  repository.py         parameterized SQL work functions (OCC-retried; four-date + snapshot columns)
  events.py             the ten galaxy.orchestration.* events + outbox
  hub_client.py         the hub seam (/invoke with callbackId, /poll) + capability resolution query
  upstream_client.py    service-ordering + product-ordering clients (reports + plan-build product order read)
  catalog_client.py     published-pattern resolution (cached, immutable)
  m2m.py                the dedicated M2M token provider
migrations/             orchestration_* tables + the audit table + async indexes + input_values + plan-item routing/completion columns + orchestration_manual_task (0025–0033) + the four-date/snapshot columns (0034–0044)
outbox/                 orchestration_outbox (derived from py-common OUTBOX_DDL)
tests/                  unit tests; tests/workflows/ for the durable local runner
```

## Build entry points

- `orchestration.router.handler` — the API Lambda (HTTP API proxy).
- `orchestration.coordinator.handler` — the consumer Lambda (SQS ESM,
  `ReportBatchItemFailures`, batch 10).
- `orchestration.item_execution.handler` — the plan-item **durable** function
  (`@durable_execution`, alias `live`, async invoke).
- `orchestration.sweeper.handler` — the EventBridge Scheduler sweeper
  (`rate(5 min)`: reconciliation + lazy backfill, derived-date/jeopardy diff
  pass, unconfirmed-start re-invoke).

## Run and test locally

Lint, typecheck and the unit/durable suites run from the component directory
(the repo's per-workspace convention — `npm run lint` / `npm run typecheck`
drive these; the mypy overrides for the boto3/botocore stubs live in this
component's `pyproject.toml`, so run mypy here, not from the repo root):

```bash
uv sync                                        # repo root (uv workspace)
cd services/orchestration
uv run ruff check .
uv run ruff format --check .
uv run mypy --strict src
uv run pytest tests -q                          # unit + durable local runner (no AWS)
uv run pytest tests/workflows -q                # the durable plan-item tests alone
```

The contract, AsyncAPI-envelope, security and integration suites live at the
repo root (they drive the real handlers across components):

```bash
# from the repo root
uv run --with schemathesis pytest tests/contract/test_orchestration_contract.py -q
uv run --with schemathesis pytest tests/contract/test_orchestration_asyncapi.py -q
uv run --with cedarpy pytest tests/security/test_orchestration_security.py -q
GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_orchestration_dev.py -q   # after deploy
```

The unit suite runs entirely against fakes (no AWS, no network).
`tests/workflows/` drives the `@durable_execution` handler through the
Durable Functions SDK's `DurableFunctionTestRunner` (`skip_time=True` — the
virtual clock advances waits instantly) and looks the named steps up by name;
it covers the happy path, replay after each wait, callback success/failure/
timeout, the polling fallback, retry exhaustion → fallout, compensation order,
the control-callback legs (including invalid commands → no-op + audit) and the
rollover guard. For `add-capability-registry` the suites also cover capability
context derivation/resolution/pinning (unit plan-builder, coordinator and
command tests), the `manualTask` reads and completion matrix
(`test_manual_tasks.py`, `test_router.py`) and the manual-task durable
choreography (create/reuse, wait, jeopardy, timeout → fallout, cancellation,
skip, amend re-entry, rollover, no-op finalize and zero external calls —
`tests/workflows/test_item_execution.py`). The `add-four-date-model` suites are
`tests/test_four_date_evaluation.py` (coordinator evaluation and date-refresh
branches), `tests/test_sweeper.py` / `tests/test_four_date_sweeper.py` (the
three passes, re-pointed to `sla_basis_date`) and `tests/test_reads.py` (the
four-date read fields and exact read-time derivation).
The integration suite (deploy-gated)
seeds catalog and order data through the delivered APIs and exercises
hub-completed durable waits against the deployed stack. The operator-gated
capability-routing deploy smoke and performance harness is
`scripts/smoke_capability_routing.py` (run after the approved dev deploy; see
[`docs/demo/add-capability-registry.md`](../../docs/demo/add-capability-registry.md)).

## Links

- Contracts: [`contracts/openapi/orchestration.yaml`](../../contracts/openapi/orchestration.yaml) (1.2.0 — includes the read-only `auditRecord` collection, `manualTask` reads/completion and resolved capability routing on `job`), [`contracts/asyncapi/orchestration.yaml`](../../contracts/asyncapi/orchestration.yaml) (1.1.0)
- Contracts touched by `add-four-date-model`:
  `contracts/openapi/product-ordering.yaml` (1.4.0),
  `contracts/asyncapi/product-ordering.yaml` (1.1.0),
  `contracts/openapi/orchestration.yaml` (1.2.0),
  `contracts/asyncapi/orchestration.yaml` (1.1.0),
  `contracts/openapi/project-management.yaml` (1.5.0),
  `contracts/asyncapi/project-management.yaml` (1.3.0)
- Spec deltas: [`openspec/changes/archive/2026-12-12-add-orchestration/specs/orchestration/spec.md`](../../openspec/changes/archive/2026-12-12-add-orchestration/specs/orchestration/spec.md) · [`add-entity-audit-trail` audit delta](../../openspec/changes/archive/2026-12-23-add-entity-audit-trail/specs/orchestration/spec.md) · [`add-capability-registry` delta](../../openspec/changes/archive/2026-12-29-add-capability-registry/specs/orchestration/spec.md)
- Design: [`openspec/changes/archive/2026-12-12-add-orchestration/design.md`](../../openspec/changes/archive/2026-12-12-add-orchestration/design.md) · [`add-entity-audit-trail` audit design](../../openspec/changes/archive/2026-12-23-add-entity-audit-trail/design.md) · [`add-capability-registry` design](../../openspec/changes/archive/2026-12-29-add-capability-registry/design.md)
- ADRs: [`0020`](../../docs/adr/0020-plan-item-durable-execution-lifecycle.md) (the plan-item durable execution), [`0021`](../../docs/adr/0021-per-component-transactional-audit-trail.md) (the per-component transactional audit trail), [`0038`](../../docs/adr/0038-orchestration-pins-capability-routing-manual-task-completion.md) (capability resolution pinning and manual-task completion)
- `add-four-date-model`: [proposal and design](../../openspec/changes/archive/2026-12-28-add-four-date-model/design.md) · ADRs 0039–0043 in [`docs/adr/`](../../docs/adr/)
- Demo notes: [`docs/demo/add-orchestration.md`](../../docs/demo/add-orchestration.md), [`docs/demo/add-entity-audit-trail.md`](../../docs/demo/add-entity-audit-trail.md)
- Deploy/teardown runbook: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md)