# ADR-0036: Orchestration resolves and pins capability routing at plan-item creation; the manual fallback runs as a manual task whose completion command owns the atomic transition and keeps completion data in DSQL only

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-capability-registry, HLD stage)
- **Change:** add-capability-registry
- **Applies to:** `services/orchestration` (plan builder, plan coordinator,
  plan-item durable execution, reads/commands, DSQL migrations) and
  `packages/fulfillment-dsl` consumption. Extends the callback vocabulary of
  ADR-0020 (the one callback per wait now also carries a human manual-task
  completion result) without changing its shape or guarantees.

## Context

OM-TTM-09/11/13 require: manual fallback when no automated adapter matches
(executed as a manual task capturing completion data, workflow unchanged);
switching a product from manual to automated is an effective-dated routing
change and **in-flight orders keep their routing**; routing is resolved per
capability. The orchestration delta pins: resolution at plan-item creation with
order context; determinism and rejection of unregistered capabilities; pinning
for the item's lifetime (including amendment-added and past-PONR items);
resolved-target exposure on plan-item reads; manual-task fallback with
completion-data capture; validation/authorization/idempotency; existing events
and timing/jeopardy/fallout/PONR rules.

Constraints that shape the decision:

- ADR-0020: one durable execution per plan item; named-execution idempotency
  (`<planItemId>-g<g>-a<a>`); one callback per wait carrying result or control,
  first completion wins; 1-year rollover guard; layered retries never doubled;
  the execution re-validates control callbacks against its own state/PONR.
- ADR-0021/0022: transactional append-only audit; completion data must not be
  smeared into audit/event/log surfaces.
- AGENTS.md §2.2/§8.3/§8.4/§8.5: resolutions happen before DSQL transactions;
  never put secrets or PII in step results or callback payloads; DSQL
  typed-column rules; event outbox in the same transaction as the state change.
- Delivered orchestration: the shared plan builder resolves pattern + expands
  before the transaction, inserts plan + items + outbox in one transaction with
  `UNIQUE (service_order_id)`; the plan-item execution's `load-context` reads
  the pattern step's `system`/`operation`/`completionMode`; the coordinator
  starts eligible items and advances dependents from item events; cancellation
  sends the cancel control callback to pre-PONR in-flight items (including
  `waiting`); fallout actions route to the waiting execution or re-invoke.
- `service-ordering` exposes `relatedParty` (role `customer`) and item
  `serviceCharacteristic`; `product-ordering` exposes the product order item's
  `product.productSpecification.id`. No site master with a country and no vendor
  API exist in the delivered base.

## Decision

1. **Resolution and pinning at plan-item creation.** The shared plan builder
   derives order context per service order item — `customerId` from the service
   order `relatedParty` entry with `role == "customer"`; `productSpecificationId`
   from the referenced product order item's `product.productSpecification.id`
   (one product-ordering read per build when capability steps exist);
   `region` from the service order item's `serviceCharacteristic` named
   `country` (expected ISO 3166-1 alpha-2); `vendor` from the characteristic
   named `vendor`; an absent attribute is omitted (matches only rules not
   declaring it). It captures **one resolution instant for the whole plan build**
   (the plan creation instant) and passes it explicitly as `instant` to every
   resolution query, calling the hub resolution query once per distinct
   `(capability, context)` pair. The builder persists the pinned target as
   nullable typed columns on `orchestration_plan_item`: `capability_name`,
   `adapter_kind` (`automated|manual`, text + CHECK), `adapter_id`,
   `routing_rule_id`, `resolved_system_id`, `resolved_operation`,
   `resolved_completion_mode` (`sync|callback|poll`, text + CHECK),
   `resolved_at`; no backfill; fixed-system and other steps leave them null. The
   builder short-circuits on an existing plan for the service order **before any
   resolution**, so a re-submitted sync trigger returns the original plan
   without a second resolution; `UNIQUE (service_order_id)` remains the
   backstop. Resolution columns are written only by the plan-item insert path
   (build and amendment-add) and never recomputed on retry, rollover, fallout
   retry or execution restart.
2. **Resolution failure handling.** Unregistered capability (hub 404) → TMF-shaped
   400 naming the capability, raised before the transaction: no plan stored, no
   outbox row, no event. On the async path (coordinator consuming
   `ServiceOrderCreateEvent`) the delivered permanent-`TmfApiError`
   classification logs the TMF-shaped rejection and acks (no redelivery, no
   plan, no event). Hub unavailable/timeout/5xx → transient: sync path 503
   TMF-shaped; async path transient exception → SQS redelivery; no partial plan,
   no event; the build is idempotent. Resolution client read timeout 5 s, connect
   2 s, no in-request retries.
3. **Amendments.** Items added by an accepted amendment resolve when they are
   added (at the amendment instant, before the revision transaction, with the
   same context derivation and failure handling); existing items — including
   items amended in place — keep their pinned routing (OM-TTM-11; "keeps its
   resolved routing for its lifetime"); past-PONR in-place changes remain
   rejected and leave the pinned routing unchanged.
4. **Pinned routing drives the durable execution.** `load-context` reads the
   pinned columns for capability items (system, operation, completion mode from
   the resolved operation) and falls back to the pattern step's
   `system`/`operation`/`completionMode` only when `adapter_kind` is null
   (fixed-system items and pre-existing rows). Because the values live on the
   item row, replay and rollover are deterministic without re-resolving.
5. **Manual fallback executes as a manual task (no external call).** When
   `adapter_kind` is `manual`, the durable execution's `create-manual-task`
   transaction inserts `orchestration_manual_task` (state `open`; capability,
   plan-item, order, site and item refs, the order item's characteristics
   snapshot), moves the item `running → waiting`, and writes the audit entry
   and the single `PlanItemStateChangeEvent` (waiting; payload names capability
   and adapter kind) outbox row; it publishes post-commit and then waits on the
   existing callback primitive with the pattern step's `jeopardyAfter`/`timeout`
   (no polling — nothing to poll) and the 1-year rollover guard (rollover
   re-enters the wait without a second task or event). Jeopardy threshold →
   `PlanJeopardyRaisedEvent`; step timeout → item `fallout` with the timeout
   reason, manual task `cancelled`, fallout task and `PlanItemFalloutEvent`
   (delivered fallout machinery; a fallout retry starts a fresh attempt and a
   fresh manual task). Pre-PONR cancellation: the coordinator's existing cancel
   control callback drives the execution to cancel the manual task in the same
   transaction as the item's `cancelled`/`compensated` transition (compensations
   unchanged). Past PONR: item not cancelled, reported; manual task remains open
   and completable. `orchestration_manual_task`: one row per plan item
   (`plan_item_id` unique), typed columns for map/filter (`plan_id`,
   `product_order_id`, `service_order_id`, `service_order_item_id`, `site_id`,
   `capability`, `state`), `characteristics` `jsonb` (never filtered;
   `assert_no_secrets` before write), `CREATE INDEX ASYNC` on `state` and order
   ids. Reads `GET /manualTask`, `GET /manualTask/{id}` require the delivered
   `viewOrchestrationData` authorization.
6. **Manual task completion is a synchronous command that owns the authoritative
   transition.** `POST /manualTask/{id}/completion` (Galaxy extension on the
   existing orchestration base, TMF630/TMF-extension style; `Idempotency-Key`
   required like the other orchestration commands; `orchestrationCommand`
   authorization; 401/403/400/404/409 per the delta) validates `completionData`
   as a non-empty JSON object (size-bounded) and commits in **one OCC-guarded
   DSQL transaction**: guarded manual-task `open → completed`, guarded plan-item
   `waiting → completed`, `completion_data` stored on the plan-item row, audit
   entries (state changes only — the completion-data value is not written), and
   exactly one `PlanItemStateChangeEvent` (completed; no completion data) outbox
   row. It publishes post-commit and responds 200. It then signals the waiting
   execution through the existing callback primitive
   (`SendDurableExecutionCallbackSuccess`) with a minimal result-kind payload
   carrying **no completion data**. The execution on wake re-reads the item
   state (a step) and finalizes as a no-op when already completed (no second
   transition or event). If the signal is lost, the committed row and event stay
   authoritative: the coordinator advances dependents from the event, and the
   execution re-checks item state before raising jeopardy or falling out, so no
   spurious timer fires. Duplicate submission with the same key returns the
   original result; a different key on a non-open task is 409; rejections write
   nothing and publish nothing. Completion is sync-only (no asynchronous source
   for a human action; delivered operator-action precedent).
7. **Completion data confinement.** `completionData` exists only in
   `orchestration_plan_item.completion_data` (`jsonb`, never indexed/filtered);
   it is never placed in logs, published events, audit old/new values, callback
   payloads or durable step results, and is returned only by authorized
   plan-item/job reads (`completionData` field, subject to orchestration-read
   authorization).
8. **Read exposure.** TMF701 job reads (`GET /job`, `GET /job/{id}`,
   `GET /processFlow/{id}/job`) add `capability`, `adapterKind`, `adapterId`,
   `routingRuleId`, `systemId`, `operation`, `manualTaskId` and `completionData`
   (when recorded); fixed-system steps report none; the `fields=` allow-list is
   extended additively; existing `viewOrchestrationData` authorization is
   unchanged. No new projection: the plan tables remain the read model (delivered
   precedent); status projections continue to be fed by the existing events.

## Consequences

### Positive

- In-flight orders keep their routing (OM-TTM-11); deterministic, audit-traceable
  resolution per item; amendment-added items pick up current routing without
  touching existing items.
- No new execution type: the existing durable function and its single callback
  carry the manual-task wait; timing, jeopardy, encroachment, compensation and
  PONR rules are reused unchanged.
- Completion is atomic and synchronous (the 200 observes completed task and
  item), the workflow continues with the same pattern version and steps, and
  exactly one completed event is published.
- Completion data stays in one DSQL column — out of logs, events, audit values,
  callback payloads and step results.
- No new infrastructure, event type, queue or schedule; all additive.

### Negative / trade-offs

- New nullable columns and one table in the orchestration DSQL database, with
  additive migration steps and audit CHECK additions; migration sequencing and
  indexes must respect §8.4 (LLD).
- Two writers can touch an item's state (completion command and execution);
  resolved structurally by the guarded transitions, the command-owned event and
  the execution's state re-check/no-op finalize — tests must cover lost
  callback, concurrent wake and duplicate key.
- A fallout manual task is cancelled on timeout, so completing it after fallout
  is refused by state; the operator uses the existing fallout actions (retry
  starts a fresh attempt/task). Accepted as the coherent state model.
- Context derivation depends on the `country`/`vendor` characteristic convention
  until a site master/vendor registry exists; an absent attribute means the item
  cannot match rules declaring it (falls back to manual/automated default —
  visible, not silent).
- The hub is on the plan-build critical path (see ADR-0035 consequences).

## Alternatives rejected

- **Resolve routing at first execution or on every call** — breaks in-flight
  retention (OM-TTM-11) and determinism, and leaves no per-item audit trail
  (rejected by m-2844/m-2845).
- **Resolve inside orchestration by reading registry configuration** — duplicates
  the matcher and couples orchestration to hub tables (rejected by ADR-0035).
- **Carry completion data in the durable callback payload** — checkpoints it in
  the durable execution history and callback surface, outside the DSQL-only
  boundary; rejected (data confinement, AGENTS.md §8.3).
- **Let the durable execution own the completion transition, with the command
  only queueing a signal** — the synchronous 200 could not observe the completed
  task and item; asynchronous lag; rejected against the delta's behavior.
- **A separate durable execution or service per manual task** — another execution
  type and lifecycle for no gain; the existing plan-item execution waits
  correctly.
- **Store completion data in S3 or DynamoDB** — breaks same-transaction atomicity
  with the item state; DSQL is the system of record.
- **An async (queue) entry for manual completion** — no asynchronous source for
  a human action; the sync command matches the delivered operator-action
  precedent.
