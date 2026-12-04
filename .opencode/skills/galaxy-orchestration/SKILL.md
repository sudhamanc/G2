---
name: Galaxy catalog-driven orchestration
description: How Galaxy turns catalog data into running fulfillment. Covers decomposition rules, the fulfillment-pattern DSL, orchestration plans and plan items, the plan coordinator, plan-item durable executions, amendments and PONR, jeopardy, fallout, the 1-year rollover and status projections. Load for any orchestration, catalog or workflow work.
---

# Catalog-driven orchestration

This is the **baseline model**. The first changes that build orchestration formalize it in specs. Later changes may evolve it through OpenSpec + ADR.

## 1. Catalog layers

```
ProductSpecification (TMF620, versioned, published)
  └─ decomposition rules ──► CFS specs (TMF633) ──► RFS specs (TMF633)
                                                       └─ FulfillmentPattern (versioned, data)
```

- Orders reference a **published** product spec version. Published versions are immutable, so cache them freely.
- **Decomposition rules** are data. Each has a condition (JSONata over the order item and characteristics), target service specs and a characteristic mapping. Example: product `MANAGED_SDWAN` with `securityTier=premium` decomposes into `CFS_SDWAN_SITE` per site plus `CFS_OTT_SECURITY` per site.

## 2. Fulfillment pattern DSL (reference shape)

```yaml
apiVersion: galaxy/v1
kind: FulfillmentPattern
metadata: { id: sdwan-site-activation, version: 3, serviceSpec: CFS_SDWAN_SITE }
spec:
  inputs:
    siteId: "$.serviceOrderItem.service.place[0].id"
    bandwidth: "$.characteristics.bandwidthMbps"
  steps:
    - id: design-connectivity
      type: call                 # call | waitEvent | manualTask | approval | timer | forEach | subPattern
      system: oso                # integration-hub registry id
      operation: createDesign
      mapping: oso/create-design # JSONata mapping id
      completion: callback       # sync | callback | poll
      timeout: P10D
      jeopardyAfter: P7D
      retry: { maxAttempts: 5, initialInterval: PT30S, backoffCoefficient: 2.0, maxInterval: PT15M, nonRetryable: [VALIDATION_ERROR, NOT_AUTHORIZED] }
      compensate: { operation: cancelDesign }
    - id: activate-security
      type: call
      system: cosmos
      operation: activateService
      dependsOn: [design-connectivity]
      completion: callback
      ponr: true                 # past this step: no in-place cancel/amend
    - id: start-billing
      type: call
      system: nrm
      operation: startCharging
      dependsOn: [activate-security]
      completion: sync
  milestones:
    design-connectivity: "Design complete"
    activate-security: "Service live"
    start-billing: "Billing started"
```

Patterns are validated against a JSON Schema when saved in Studio. **Dry run** expands a pattern against a sample order to show the resulting plan without executing anything.

## 3. Orchestration plan (stored in DSQL)

- **`orchestration_plan`:** one per product order revision. Holds order id, revision, status and the generation of the last applied revision.
- **`plan_item`:**
  - id, plan id, order item and service order item refs, pattern id/version and step id;
  - status, depends_on (array of item ids), PONR flag;
  - attempt, current execution name, external refs, due date, jeopardy flag, last error.
- **Plan-item states:** `pending → ready → running → waiting → completed`. There are also side branches:
  - `jeopardy` (a flag that can be set while `waiting` or `running`);
  - `fallout`, then `running` again (on retry) or `skipped` / `compensating → compensated` / `cancelled`.

## 4. Plan coordinator (plain Lambda, event-driven)

- **Triggers:** `PlanCreated`, `PlanItemCompleted`, `PlanItemFailed`, `PlanItemFallout`, `OrderRevisionReceived`, `CancelRequested`, and fallout actions from Studio.
- **Algorithm** (one DSQL transaction, retried on OCC conflict):
  1. Load the plan and its items.
  2. Apply the triggering transition.
  3. Compute **ready** items: `pending` items whose `depends_on` are all `completed`.
  4. Mark them `running` and write outbox rows.
  5. After commit, start one durable execution per ready item: an async invoke of the qualified alias, with **execution name = `<planItemId>-g<generation>-a<attempt>`**, so duplicate starts are idempotent.
  6. Roll the order state up and emit TMF events plus milestone events for project-management.
- **Order state rollup (TMF622):**
  - any item running or waiting → `inProgress`;
  - all completed → `completed`;
  - some failed with no work left → `partial` or `failed`;
  - manual hold → `held`;
  - waiting on customer info → `pending`;
  - cancel flow → `assessingCancellation → pendingCancellation → cancelled`.

**No execution exists at order level**, so an order can stay open indefinitely (well past 12 months).

## 5. Plan-item durable execution

Named steps:
1. **load-context**: plan item, pattern step, mapped payload.
2. **invoke-system**: through the integration-hub connector, with idempotency key `<planItemId>-a<attempt>`.
3. **wait for completion:**
   - `completion: callback`: create a callback, store `{callbackId, planItemId, externalRef}` in the DynamoDB **callback-correlation** table, then `wait_for_callback` with timeout = `jeopardyAfter`. On timeout, emit jeopardy and switch to polling (wait-for-condition) until `timeout`, then fall out.
   - `completion: poll`: wait-for-condition against the system's status operation.
4. **One active callback per wait point** carries either a system result or a **control command**. The payload looks like `{ kind: "result", ... }` or `{ kind: "control", command: "cancel|amend|retry|skip" }`. The integration hub (system callback) and the coordinator/Studio (control) both complete the *same* callback, and the first one wins.
5. **On terminal failure after retries → fallout:** emit `PlanItemFallout`, then wait for a control callback (a human action in Studio: retry, skip, compensate or cancel).
6. **On cancel before PONR:** run the compensation steps (named, reverse order) and finish as `compensated` / `cancelled`. **After PONR:** reject the in-place cancel. The coordinator creates follow-on items instead (for example, disconnect).
7. **1-year rollover guard:** before each wait, cap it at `365d − elapsed − 7d margin`. If the cap is reached, persist state, start generation `g+1` as a fresh execution, and finish this one as `rolled-over`. The coordinator treats that as continuing.
8. Emit `PlanItemCompleted` or `PlanItemFailed` through the outbox and update the plan item.

## 6. Amendments (revisions / supplements)

On `OrderRevisionReceived`, the coordinator diffs the new revision's decomposition against the plan:
- **Unchanged items:** untouched.
- **New items:** added as `pending`.
- **Removed or changed items before PONR:** control callback `cancel` or `amend` (re-plan the item).
- **Changed items after PONR:** the change is rejected with a TMF error, or follow-on items are created per pattern rules.

Every revision increments the plan generation and is audited.

## 7. Jeopardy, fallout, SLAs

- **Jeopardy:** due dates come from requested dates and pattern SLAs. Jeopardy is flagged by step timers (`jeopardyAfter`) and by a scheduled sweeper (EventBridge Scheduler) for items without timers.
- **Fallout queue in Studio:** item, error, attempts, payloads (redacted) and actions. Every action is audited.

## 8. Status projections

The project-management and UI read models are fed by events (order, plan item, milestone and jeopardy events). The PM portal never queries durable executions or the plan tables directly.
