# Design: add-four-date-model

## Context

See `proposal.md` — Why. This section records only the delivered state and the constraints that shape the approach.

**Delivered state this change builds on.**

- **orchestration** — `orchestration_plan_item` carries one date, `due_date`, copied at plan build from the *service order's* `requestedCompletionDate` (`plan_builder._due_date`). Plan items already carry `depends_on` (plan-item edges), `jeopardy` (boolean, `jeopardy_raised_at`) and 11 states. Jeopardy is raised by the durable execution's step timer and by the 5-minute sweeper (`GALAXY_JEOPARDY_RISK_THRESHOLD`, default 0.2 of `due_date − created_at`; cleared when `due_date` passes via `_clear_jeopardy` and on completion). `events.py` builds seven `galaxy.orchestration.*` event types through the in-transaction outbox; the coordinator consumes three hub queues (`orchestration-so`, `orchestration-po`, `orchestration-self`), validating `source` against the queue's component and `type` against `KNOWN_EVENT_SOURCES` (TM-ORCH-04). Plan reads are served from the DSQL projection; the TMF701 job schema exposes `dueDate` and `jeopardy`.
- **product-ordering** — a ProductOrder carries `requestedCompletionDate`, `requestedStartDate` and `creationDate` (the acceptance timestamp, = `created_at`); item relationships (`reliesOn`, `dependsOn`) are stored and exposed as `productOrderItem[].productOrderItemRelationship[]`. `PATCH /productOrder/{id}` (`orders.py:update_product_order`) is limited to `_PATCHABLE_STATES` (`acknowledged`, `inProgress`, else 409), validates a closed `ProductOrderUpdate` schema, requires Cedar `manageProductOrder`, writes an `update` audit row only and **publishes no event**. `orderOperations` holds `orchestrationCommand`, `viewOrchestrationData`, `operateNotifications` and `viewProductOrderData` — **not** `manageProductOrder` (`infra/lib/identity-stack.ts`).
- **project-management** — `project_order` (order state, `requested_completion_date`), `project_order_item` (order item projection: state, jeopardy), `project_milestone` (required `due_date`, state `pending|achieved`, `achieved_at`, jeopardy), `project_site`. A "site service" is a **read-time view** over `project_order_item` (`reads._site_services`). One hub registration delivers `component=product-ordering` to the consumer (and a second delivers `component=integration-hub` flowback); **no** registration for `component=orchestration` exists, and **no scheduled Lambda** exists in the stack. The consumer dedupes on `eventId`, branches on `detail.type`, and classifies permanent vs transient failures (`ReportBatchItemFailures`, DLQ after 5).
- **notifications** — its deploy-time registrations cover `component=orchestration` and its seeded **enabled** at-risk rule listens on `PlanItemAtRiskRaisedEvent`; no code change in this change.
- **Runtime configuration precedent** — one SSM JSON parameter seeded create-once by a custom resource, read with a short in-memory TTL, changeable with no deploy (ADR-0023, document policy).
- **Constraints** — AGENTS.md §2.2 (one durable execution per plan item, event-driven coordinator, no execution at order level), §2.4 (outbox + CloudEvents envelope, per-consumer SQS+DLQ, idempotent consumers, layered retries), §5 (Aurora DSQL; DynamoDB; SQS; EventBridge Scheduler; SSM; Verified Permissions), §7 (us-east-2 only, no VPC/NAT, Free-plan services, no hourly-charged service without an ADR), §8.4 (DSQL: typed columns for every filtered/sorted field, `jsonb` not indexable, OCC retry).
- **Human decisions (2026-12-26)** — the platform default lead time is configurable, shipped at **14 days**; the default At-Risk rule is **strict `forecast > SLA basis`** with the at-risk window **defaulting to 0 (disabled)**; a window of N > 0 days is a configuration. Per-product lead time authoring is deferred to roadmap #2.

**Validator advisories folded into this design.**

- **SV-ADV-1** — orchestration extends `KNOWN_EVENT_SOURCES` with `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent → urn:galaxy:product-ordering` (it arrives on the existing `orchestration-po` queue, whose component mapping already covers product-ordering); project-management gains a **new** `component=orchestration` hub registration (new consumer id, delivery queue + DLQ + ESM + IAM) and a consumer branch for orchestration plan-item events — its only existing registrations are `component=product-ordering` and `component=integration-hub`. The proposal Impact wording ("the coordinator and the projection consume it") is corrected by the analyst; this design records the delivered consumption precisely (see Integration and Events).
- **SV-ADV-2** — the cancellation transition publishes exactly one `SiteStateChangeEvent` / `MilestoneStateChangeEvent` per affected site/milestone (derived status `cancelled`); after that no further event is ever published for cancelled items, which never derive `overdue` or `atRisk`.
- **SV-ADV-3** — At-Risk and Overdue exclude **final** plan-item states (`completed`, `failed`, `skipped`, `cancelled`, `compensated`; `rolled_over` continues); the trigger that refreshes plan-item dates is the **`ProductOrderAttributeValueChangeEvent` published by the merge-patch**, not a revision event.

## Goals / Non-Goals

**Goals:**

- One implementation of every date-derivation rule (SLA basis, lead-time fallback, dependency-driven forecast, site lead time, At-Risk / Overdue, derived-status precedence) used by both orchestration and project-management, so the two components can never disagree.
- Events only on transitions and exactly once per transition; recomputation, redelivery and repeated evaluation are effect-free.
- Committed, requested, forecast and actual dates refreshed **without a rebuild**; in-flight orders keep the lead time resolved when their plan was built.
- Event propagation and time-driven transitions bounded to a stated latency; every failure mode has a named recovery; fail-closed authorization and customer-scoped reads preserved.
- Additive data model and contracts only; zero new always-on cost; no new AWS resource type beyond one scheduled Lambda + schedule + one SSM parameter.

**Non-Goals:**

- Per-product lead time declarations, conditional lead-time rules, archetype milestone sets (roadmap #2); the resolved lead time is the configurable platform default.
- Milestone planned/actual start-end pairs (OM-PM-64), release hierarchy, bulk rescheduling, KPI board (roadmap #14), notification delivery (change 17), UI screens (portal changes), agent/MCP tools.
- Changing the plan-item durable execution lifecycle: no new durable wait, callback or rollover semantics — only the completion step's row write and the derived evaluation it already triggers.
- Retroactive edits of requested, committed or actual dates; the only operator-settable values are the order's committed date and the PM forecast override.
- Attribute-value-change events for order fields other than the two dates.

## Decisions

### D1 — Four dates are typed columns with a snapshot, not re-derived from the order at every read

`orchestration_plan_item` gains `requested_date`, `committed_date`, `forecast_date`, `actual_date`, `sla_basis_date`, `sla_basis_source` (`committed|leadTimeFallback`), `derived_status`, `at_risk`, `overdue`, and per-source jeopardy flags; `orchestration_plan` gains the order-level snapshot (`acceptance_date` = the product order's `creationDate`, `lead_time_days` = the resolved lead time at build, and the order's product dependency edges). Each plan item also captures `product_order_item_id` (already present on the service order item as `productOrderItemId`) so the product-level dependency graph from `productOrderItemRelationship[]` maps onto plan items. `due_date` is retained unchanged as the requested-completion alias for existing readers and the TMF701 contract; the at-risk/jeopardy reference becomes `sla_basis_date`.

Rationale: DSQL forbids indexing `jsonb` and requires typed columns for anything filtered or sorted on; snapshots make in-flight plans immune to later date or configuration changes without a cross-component read on every read; `due_date` retention keeps the existing TMF701 contract additive.

### D2 — Forecast, SLA basis, At-Risk, Overdue and derived status live in one shared pure module

A new shared pure module in `packages/py-common` (`galaxy_common`, working name `scheduling`) implements, with an injected clock and no I/O:

- **Product effective completion** = max over its plan items' effective completion (actual date when completed, else forecast); **product forecast** = max(acceptance date, max over dependent products' effective completion) + resolved lead time; **plan-item forecast** = max(product forecast, max over `depends_on` items' effective completion); a completed item's forecast equals its actual date.
- **SLA basis** = committed date when set, else acceptance date + resolved lead time; source `committed | leadTimeFallback`.
- **At-Risk** = incomplete, not in a final state, not Overdue, and (`forecast > basis` **or** window > 0 and `forecast > basis − window`). Strict default (window 0).
- **Overdue** = `now > basis` and not in a final state.
- **Orchestration derived date status** precedence: `complete`, `notApplicable` (cancelled/skipped/compensated), `overdue`, `atRisk`, `onTrack`.
- **Site lead time** = longest-path sum of product lead times over `reliesOn`/`dependsOn` edges (independent products counted once). **Project-management derived status** precedence: `complete`, `cancelled`, `rejected` (order rejected/failed), `jeopardyHeld` (order held), `overdue`, `atRisk`, `onTrack`.

Rationale: the specs assign the same arithmetic and precedence to both components; duplicating it in two services guarantees drift. Recorded as **ADR-0040**. Orchestration evaluates the whole plan-scoped graph inside a transaction on every trigger (plan build, item completion, date-change event, hold/release, fallout/retry, revision, sweep) and writes only rows whose values changed; project-management evaluates per order on the same triggers it consumes and on its sweep.

### D3 — Lead time and at-risk window are one shared runtime configuration; lead time is snapshotted, the window is read live

One SSM JSON parameter `/galaxy/<env>/platform/scheduling-defaults` (`{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}`), seeded **create-once** by a custom resource (orchestration stack), read by the orchestration and project-management execution roles (scoped `ssm:GetParameter` on the deterministic ARN) with the ADR-0023 short in-memory TTL (≤ 30 s). Values are validated (lead time integer 1..365; window integer 0..365); a missing, unreadable or invalid value falls back to the shipped defaults (14, 0) and logs a warning metric. The **lead time is snapshotted** at plan build (`orchestration_plan.lead_time_days`) and project ensure (`project_order.lead_time_days`) so a configuration change never alters an in-flight plan; the **at-risk window is evaluated live** at each evaluation so setting the window to N > 0 or back to 0 takes effect on the next evaluation (≤ sweep interval) without a deploy. Recorded as **ADR-0039**.

### D4 — The committed date travels as a product-ordering attribute-value-change event; no rebuild

`product_order` gains a typed `expected_completion_date` column, included in the ProductOrder resource, the PATCH allowlist and validation (date-time; malformed → 400; final state → 409 via the existing state guard). A merge-patch that **changes** `expectedCompletionDate` or `requestedCompletionDate` writes **one** `ProductOrderAttributeValueChangeEvent` outbox row in the same transaction (payload carries the changed dates), published post-commit with absorbed failure; a patch that changes no date value, a rejected patch and an idempotency-key replay publish nothing. Contract-first: `contracts/openapi/product-ordering.yaml` and `contracts/asyncapi/product-ordering.yaml` change before code.

- **Orchestration** consumes it on the existing `orchestration-po` queue by adding the type to `KNOWN_EVENT_SOURCES`, then in one transaction updates `committed_date`/`requested_date` on every item of the order, recomputes basis and derived values (forecasts are unchanged by a date change), diffs, and writes outbox rows: one `PlanItemDateChangeEvent` per item whose dates changed and any at-risk/jeopardy transition events. No second plan is built. The event id dedupe claim makes redelivery a no-op.
- **Project-management** consumes it on its existing `component=product-ordering` queue, refreshes committed/requested on the order's site services and milestones from the payload, recomputes derived statuses and emits transition events.

### D5 — Committed-date authorization is a dedicated Cedar action, fail closed

A new Cedar action `setProductOrderCommitmentDate` on resource `ProductOrder` is added to the policy store schema (reference-only, validation off, as delivered) and permitted to User principals holding the `orderOperations` role (admins ride the delivered `adminFullAccess` blanket). In `PATCH /productOrder/{id}`: field presence is parsed first; if `expectedCompletionDate` is present the commitment action is decided, and if any **other** patchable field is present the existing `manageProductOrder` decision is also required (a mixed patch needs both — no escalation through a mixed payload). Decisions run on the platform policy service and fail closed: deny → 403, policy service unavailable/timeout → 503, no valid token → 401, each TMF-shaped with no change and no event; authorization stays before the load so an unauthorized caller learns nothing about order existence. `requestedCompletionDate` keeps the delivered `manageProductOrder` authorization. Recorded as **ADR-0041**.

### D6 — Jeopardy is the OR of persisted reason sources; transitions are emitted once

`plan_item.jeopardy` remains the effective flag, now the OR of persisted sources: `stepTimer` (delivered timer/jeopardy-threshold), `slippage` (`forecast > basis` while not Overdue), `hold` (order/plan held), `fallout` (item state `fallout`). `PlanJeopardyRaisedEvent` / `PlanJeopardyClearedEvent` are emitted only when the **effective flag** flips — an item already in jeopardy from its step timer gets no second event. Time-derived sources (`stepTimer`, `slippage`) clear when the SLA basis date arrives (the item becomes Overdue) or on recovery/completion; `hold` clears on release; `fallout` clears on recovery/completion. The sweeper's threshold reference switches from `due_date` to `sla_basis_date`; the delivered timer-raise, clear-on-arrival and clear-on-completion behaviour is preserved. Recorded as **ADR-0043**.

### D7 — Time-driven transitions come from each owner's scheduled evaluation; reads compute the same rules exactly

At-Risk/Overdue transitions caused by the clock (basis date passing, window boundary) or by a window configuration change cannot be event-driven. Each owner evaluates its own tables:

- **orchestration sweeper** (existing scheduled Lambda, rate 5 min) gains a derived-date pass over in-flight plan items: evaluate statuses, persist changes, write outbox events. It also **reconciles** the committed/requested dates and the acceptance/lead-time snapshot of active plans by reading the product order once per active order (bounded by the showcase's active orders) — the safety net for a missed date-change event and the lazy backfill for plans built before this model.
- **project-management evaluator** (new scheduled Lambda, EventBridge Scheduler rate 5 min) evaluates incomplete site services and milestones, persists derived-status/date changes, writes outbox `SiteStateChangeEvent` / `MilestoneStateChangeEvent`.

Resource **reads** recompute the derived status with the same shared pure function from stored facts and the current clock/config, so a read at any moment is exact and writes nothing. The **persisted** derived-status columns (maintained by mutations and the sweeps) back collection filters (milestone `derivedStatus` filter) and transition detection. Bundled in **ADR-0042**.

### D8 — Events only on transitions; cancellation announces once

Every orchestration and project-management event is written in the same transaction as the row change and is emitted only when a value differs from the stored value: recomputation, unchanged inputs, redelivered events, rejected commands and repeated evaluation publish nothing. Events have subject = resource id, extensions `correlationid` and `orderid`, and payloads carry the identifiers the consumer needs to map (`planId`, `orderId`, `productOrderItemId`, `siteId` where applicable) plus the changed dates/basis/derived status. A cancellation transition of an order publishes exactly one site and/or milestone event per affected resource (derived status `cancelled`), after which cancelled items are excluded from active roll-up and derivation — no later events.

### D9 — Project-management keeps the derivation inputs it needs

`project_order` gains `acceptance_date`, `lead_time_days`, `expected_completion_date` and the order's product dependency edge snapshot (captured from the order read at project ensure); `project_order_item` (the site-service view row) and `project_milestone` gain the four dates, SLA basis, source, derived status and override columns (override date, reason, actor, timestamp); `project_site` dates are computed from its services and site lead time. The milestone's existing `due_date` is retained as the requested completion date and `achieved_at` as its actual date. Site services and milestones are recomputed from events (order state/attribute events on the existing registration; orchestration plan-item date/state/jeopardy events on the **new** `component=orchestration` registration). The PM forecast override is a command on a site service or milestone (idempotency required, reason mandatory, audited, managed through the delivered `manageProjectData` action with the assignment-context check — unassigned PM 403, no token 401), persists on the row, takes precedence over recomputation and drives the derived status; clearing restores the computed forecast.

## Risks / Trade-offs

- **Event-driven propagation can lose a date change** (publish failure, DLQ, missed consumer) → outbox sweeper republish; consumers dedupe; the orchestration sweeper's reconciliation pass re-reads the order per active plan and repairs the committed/requested dates and snapshot within one sweep interval (≤ 5 min); DLQ redrive stays the explicit operator path.
- **Persisted derived status can lag a time boundary** (filters and announcements) → reads recompute exactly; sweeps run every 5 min, so the stored column, the filter and the announcement trail the boundary by at most one interval; announced once per transition.
- **Two services deriving related statuses could diverge** → one shared pure module (ADR-0040) with shared fixture tests consumed by both services; orchestration's forecast remains authoritative for plan items, project-management's effective forecast is its own (possibly overridden) value.
- **Live at-risk window changes cause a burst of transition events** when widened (one per affected item, bounded by the owning order's items) → accepted; events per transition only; the sweep evaluates bounded in-flight sets.
- **Config tampering or outage of the scheduling parameter** → validated bounds, shipped defaults on invalid/missing, last-known-good in-memory cache (the ADR-0023 caveat: a loosening is never delayed), scoped read grants, warning metric on fallback.
- **Change to delivered jeopardy semantics** (sweeper threshold now keyed to the SLA basis; clears at basis arrival) → reason-source model preserves the delivered scenarios (timer raise, clear on arrival, clear on completion); existing sweeper tests are re-pointed to the basis date.
- **DSQL OCC hot spots** when one date-change event updates many plan items → updates are plan-scoped rows in one short transaction with bounded jittered retry; a conflict rolls back and reprocesses the idempotent event.
- **Order item relationships added after plan build** are not reflected in the plan's snapshot until a rebuild → accepted; relationships are normally created at intake; recorded limitation.
- **Late lead-time authoring (roadmap #2)** — every product resolves to the platform default until then; no schema or contract change is needed to add per-product declarations later.

## Migration Plan

1. **Contract-first**: update `contracts/openapi/product-ordering.yaml`, `contracts/openapi/orchestration.yaml`, `contracts/openapi/project-management.yaml`, `contracts/asyncapi/product-ordering.yaml`, `contracts/asyncapi/orchestration.yaml`, `contracts/asyncapi/project-management.yaml`; lint; regenerate clients.
2. **Deploy order (all additive, no downtime)**: identity-access (new Cedar action + `orderOperations` policy) → product-ordering (column, resource, PATCH, event) → orchestration (columns, shared snapshot, coordinator/execution/sweeper/reads, new events, `KNOWN_EVENT_SOURCES`, seed the scheduling parameter) → project-management (columns, consumer branch, new registration + queue, evaluator + schedule, reads, override, events).
3. **Backfill is lazy and needs no data migration**: new columns are nullable; the orchestration and project-management sweeps populate `acceptance_date` (from the product order's `creationDate`) and the lead-time snapshot for pre-existing in-flight records on first evaluation.
4. **No spec-visible behaviour is enabled by a flag**; the two config values ship at their documented defaults (14 days, window 0).
5. **Rollback**: redeploy the previous component versions; additive columns stay and are inert; consumers ignore unknown event types; remove the PM orchestration registration CR (unregisters) and the evaluator schedule; the seeded parameter is harmless.

## Open Questions

- Exact PM override command route/shape and whether the `derivedStatus` filter parameter is named `derivedStatus` — contract detail for the technical designer; the spec fixes the behaviour only.
- Whether the delivered legacy "orchestration jeopardy signal" branch in the project-management consumer is retained alongside the new orchestration event branch or retired — implementation detail with no spec effect.
- Whether the TMF701 job keeps `dueDate` as the requested-date alias or the contract merely adds the four new date fields — contract detail; the spec requires `dueDate` retention only for the PM milestone.

## High-level design

### Component view

```mermaid
flowchart LR
    OPS["Order operations<br/>(Galaxy Studio, Cognito JWT)"] --> POAPI
    CPM["Customer PM<br/>(Project Portal, Cognito JWT)"] --> PMAPI

    subgraph GAL["Galaxy 2.0 components"]
        POAPI["product-ordering API<br/>MODIFIED: expectedCompletionDate,<br/>attribute-change event, Cedar action"]
        ORCHAPI["orchestration reads (TMF701)<br/>MODIFIED: four dates, SLA basis,<br/>derived status"]
        COORD["orchestration coordinator<br/>MODIFIED: date-change branch,<br/>forecast + derived evaluation"]
        ITEM["plan-item durable execution<br/>MODIFIED: records actual date,<br/>date-change event"]
        OSWEEP["orchestration sweeper (5 min)<br/>MODIFIED: derived-date pass,<br/>date reconciliation"]
        PMAPI["project-management API<br/>MODIFIED: dates, derived status,<br/>filter, forecast override"]
        PMCONS["project-management consumer<br/>MODIFIED: date + state branches"]
        PMEVAL["project-management evaluator<br/>NEW scheduled Lambda (5 min)"]
        PMPROJ["project-management projection<br/>MODIFIED: four dates, recompute"]
        VP["identity-access /<br/>Verified Permissions<br/>MODIFIED: new Cedar action + grant"]
        HUB["event-hub — EventBridge bus,<br/>TMF688 hub and queues<br/>MODIFIED: new PM registration"]
        NOTIF["notifications<br/>UNCHANGED: enabled at-risk rule"]
        CFG["SSM parameter<br/>scheduling defaults<br/>NEW"]
    end

    subgraph STORES["Data stores"]
        PDB[("product-ordering DSQL<br/>MODIFIED: expected_completion_date")]
        ODB[("orchestration DSQL<br/>MODIFIED: dates, basis, derived,<br/>snapshots, dependency edges")]
        MDB[("project-management DSQL<br/>MODIFIED: dates, basis, derived,<br/>overrides, dependency snapshot")]
        DEDUPE[("DynamoDB event dedupe<br/>EXISTING")]
    end

    POAPI --> PDB
    POAPI --> VP
    POAPI --> HUB
    ORCHAPI --> ODB
    COORD --> ODB
    COORD --> DEDUPE
    ITEM --> ODB
    ITEM --> HUB
    COORD --> HUB
    OSWEEP --> ODB
    OSWEEP --> CFG
    OSWEEP -.->|order read, M2M| POAPI
    PMAPI --> MDB
    PMAPI --> VP
    PMCONS --> DEDUPE
    PMCONS --> PMPROJ
    PMPROJ --> MDB
    PMPROJ --> HUB
    PMEVAL --> MDB
    PMEVAL --> CFG
    PMEVAL --> HUB
    HUB -.->|ProductOrderAttributeValueChangeEvent| COORD
    HUB -.->|ProductOrderAttributeValueChangeEvent| PMCONS
    HUB -.->|PlanItemDateChangeEvent, state, jeopardy| PMCONS
    HUB -.->|PlanItemAtRiskRaisedEvent| NOTIF

    classDef mod fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef new fill:#fff3e0,stroke:#ef6c00,color:#4e2600
    classDef exist fill:#eceff1,stroke:#607d8b,color:#263238
    class POAPI,ORCHAPI,COORD,ITEM,OSWEEP,PMAPI,PMCONS,PMPROJ,VP,HUB,PDB,ODB,MDB mod
    class PMEVAL,CFG new
    class NOTIF,DEDUPE exist
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `product-ordering` | `expectedCompletionDate` (FOC) on the order: column, merge-patch while `acknowledged`/`inProgress`, 400 malformed / 409 final, exposed on reads; one `ProductOrderAttributeValueChangeEvent` per date-changing patch; commitment-date authorization | TMF622 `ProductOrder`, `PATCH /productOrder/{id}`, `ProductOrderAttributeValueChangeEvent` | `product-ordering` |
| `orchestration` | Four dates, SLA basis + source, forecast recomputation, At-Risk/Overdue/jeopardy derivation and events on plan items; committed/requested refresh from the order event; reads expose dates, basis, derived status; sweeper derived-date pass + date reconciliation | TMF701 `processFlow` / job (read fields), TMF688 events; consumed TMF622 attribute-change event | `orchestration` |
| `project-management` | Four dates, SLA basis + source, derived status on site, site service and milestone; site lead time over product dependencies; event-fed forecast recomputation; PM forecast override; milestone derived-status filter; site and milestone events | TMF701 `processFlow`, TMF697-shaped milestone view, custom `projectSite` / site service / `milestone` resources | `project-management` |
| `identity-access` | Additive least-privilege Cedar policy: new `setProductOrderCommitmentDate` action for `orderOperations` (admin via blanket), fail closed | TMF672 role/permission policy data | `identity-access` |
| `event-hub` | New `component=orchestration` registration for project-management; delivery queue + DLQ; existing bus and outbox sweeper unchanged | TMF688 hub | `event-hub` |
| `notifications` | Consumer of `PlanItemAtRiskRaisedEvent` through its existing orchestration registration (no change) | TMF688 listener, TMF646-shaped notification | `notifications` |

### Key flows

**Sync path — order operations sets the committed date.**

```mermaid
sequenceDiagram
    autonumber
    participant OPS as Order operations
    participant PO as product-ordering router
    participant VP as Verified Permissions
    participant DB as product-ordering DSQL
    participant HUB as event-hub
    participant C as orchestration coordinator
    participant PM as project-management consumer
    OPS->>PO: PATCH /productOrder/{id} (expectedCompletionDate)
    PO->>PO: parse fields, detect date-bearing fields
    PO->>VP: IsAuthorized setProductOrderCommitmentDate
    alt denied
        VP-->>PO: deny
        PO-->>OPS: 403 TMF Error, no change, no event
    else allowed
        VP-->>PO: allow
        PO->>DB: one transaction — state guard, update order, audit row, outbox ProductOrderAttributeValueChangeEvent
        DB-->>PO: committed
        PO-->>OPS: 200 (order carries expectedCompletionDate)
        PO->>HUB: publish outbox row (post-commit, failure absorbed)
        HUB--)C: ProductOrderAttributeValueChangeEvent (orchestration-po queue)
        C->>DB: one transaction — update committed/requested on all items, recompute basis and derived values, diff, outbox
        C->>HUB: PlanItemDateChangeEvent per item + at-risk / jeopardy transition events
        HUB--)PM: PlanItemDateChangeEvent / state / jeopardy (project-management-orch queue)
        PM->>PM: recompute site service, milestone and site forecasts and derived status
        PM->>HUB: SiteStateChangeEvent / MilestoneStateChangeEvent (transition only)
    end
```

**Async path — completion and slippage recomputation through coordinator, durable execution and events.**

```mermaid
sequenceDiagram
    autonumber
    participant EXT as Simulated fulfillment system
    participant ITEM as plan-item durable execution
    participant DB as orchestration DSQL
    participant HUB as event-hub
    participant C as orchestration coordinator
    participant PM as project-management projection
    participant NOTIF as notifications
    EXT-->>ITEM: callback (work completed)
    ITEM->>DB: complete-item transaction — state completed, actualDate, forecastDate = actualDate, derived status complete, outbox PlanItemStateChangeEvent + PlanItemDateChangeEvent (+ jeopardy cleared if held)
    ITEM->>HUB: publish committed rows
    HUB--)C: PlanItemStateChangeEvent (completed)
    C->>DB: load plan items and dependency graph, apply trigger, recompute product effective completion and downstream forecasts in one transaction
    Note over C,DB: downstream forecasts slip; unchanged items are not written
    C->>DB: persist changed rows + outbox rows (transaction commit)
    C->>HUB: PlanItemDateChangeEvent, PlanItemAtRiskRaisedEvent, PlanJeopardyRaisedEvent (one each per item, transitions only)
    HUB--)PM: PlanItemDateChangeEvent / at-risk / jeopardy (project-management-orch)
    PM->>DB: recompute site service, milestone and site forecasts and derived status; persist; outbox
    PM->>HUB: SiteStateChangeEvent, MilestoneStateChangeEvent
    HUB--)NOTIF: PlanItemAtRiskRaisedEvent (notifications-orch)
    NOTIF->>NOTIF: enabled at-risk rule evaluates and notifies the assigned PM
```

**Failure path — policy outage, publish failure, transient consumer failure and DLQ.**

```mermaid
sequenceDiagram
    autonumber
    participant OPS as Order operations
    participant PO as product-ordering router
    participant VP as Verified Permissions
    participant DB as product-ordering DSQL
    participant HUB as event-hub
    participant SW as outbox sweeper
    participant Q as SQS queue + DLQ
    participant C as orchestration coordinator
    OPS->>PO: PATCH /productOrder/{id} (expectedCompletionDate)
    PO->>VP: IsAuthorized setProductOrderCommitmentDate
    alt policy service unavailable or timeout
        VP--xPO: error
        PO-->>OPS: 503 TMF Error, no change, no event (fail closed)
    else allowed
        VP-->>PO: allow
        PO->>DB: commit order update + audit + outbox row
        PO-->>OPS: 200
        PO->>HUB: publish outbox row
        HUB--xC: publish fails (5xx / timeout)
        Note over PO,DB: request unaffected; row stays unpublished
        DB-->>SW: sweep finds unpublished row older than 1 minute
        SW->>HUB: republish row, mark published
        HUB--)Q: event delivered
        Q--)C: message
        alt transient failure (OCC exhausted, upstream read 5xx)
            C-->>Q: batch item failure, dedupe claim released
            Q--)C: redelivery up to 5 attempts
            Q--)Q: after 5 attempts the message moves to the DLQ
            Note over Q: DLQ visible in Studio, redrive after fix
        else poison message (malformed envelope, unknown type)
            C->>C: log and ack, no partial write, no event
        end
    end
```

**Scheduled evaluation path — time-driven transitions and reconciliation.**

```mermaid
sequenceDiagram
    autonumber
    participant SCH as EventBridge Scheduler (5 min)
    participant OSW as orchestration sweeper
    participant PE as project-management evaluator
    participant CFG as SSM scheduling defaults
    participant ODB as orchestration DSQL
    participant MDB as project-management DSQL
    participant PO as product-ordering API
    participant HUB as event-hub
    SCH->>OSW: periodic trigger
    OSW->>CFG: read defaults (cached at most 30 s)
    OSW->>PO: read order dates for active plans (reconciliation, lazy backfill)
    OSW->>ODB: list in-flight plan items, evaluation, diff, persist, outbox
    OSW->>HUB: overdue / at-risk / jeopardy transition events
    SCH->>PE: periodic trigger
    PE->>CFG: read defaults (cached at most 30 s)
    PE->>MDB: list incomplete site services and milestones, evaluation, diff, persist, outbox
    PE->>HUB: SiteStateChangeEvent / MilestoneStateChangeEvent on transition
```

### Events and interfaces

CloudEvents 1.0 envelope as delivered: `type = galaxy.<component>.<EventType>`, `source = urn:galaxy:<component>`, `subject = <resource id>`, extensions `correlationid` and `orderid`; outbox row written in the same transaction as the change; published post-commit; consumers dedupe on `eventId`.

**Produced**

| Type | Producer | Consumers | Purpose |
|---|---|---|---|
| `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` (new) | product-ordering | orchestration coordinator (`orchestration-po`), project-management consumer, notifications (component registration, no rule) | Refresh committed/requested dates on plan items, site services and milestones |
| `galaxy.orchestration.PlanItemDateChangeEvent` (new) | orchestration | project-management (new `project-management-orch` queue), notifications | A plan item's requested/committed/forecast/actual date changed → PM recompute |
| `galaxy.orchestration.PlanItemAtRiskRaisedEvent` (new) | orchestration | notifications enabled at-risk rule (existing `notifications-orch`), project-management | Item entered At-Risk |
| `galaxy.orchestration.PlanItemAtRiskClearedEvent` (new) | orchestration | notifications, project-management | Item left At-Risk |
| `galaxy.orchestration.PlanJeopardyRaisedEvent` / `PlanJeopardyClearedEvent` (existing types, new raise/clear conditions and reasons) | orchestration | project-management (jeopardy roll-up), notifications | Jeopardy on slippage, hold, fallout; cleared on recovery, basis arrival, hold release |
| `galaxy.orchestration.PlanItemStateChangeEvent`, `OrchestrationPlanStateChangeEvent` (existing) | orchestration | project-management (new branch) | Completion, cancellation (one announcement per affected site/milestone, then none), final states |
| `galaxy.project-management.SiteStateChangeEvent` (new) | project-management | notifications (`component=project-management`), portal (later) | Site date or derived-status change |
| `galaxy.project-management.MilestoneStateChangeEvent` (existing type, expanded payload) | project-management | notifications, portal (later) | Milestone date or derived-status change |

**Consumed**

| Type | Consumer | Producer | Purpose |
|---|---|---|---|
| `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` | orchestration coordinator (via `orchestration-po`; `KNOWN_EVENT_SOURCES` extended, source `urn:galaxy:product-ordering`) | product-ordering | Committed/requested refresh on plan items (trigger: the merge-patch event, not a revision) |
| `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` | project-management consumer (existing `component=product-ordering` queue) | product-ordering | Committed/requested refresh on site services and milestones |
| `galaxy.orchestration.PlanItemDateChangeEvent`, `PlanItemStateChangeEvent`, `PlanJeopardyRaisedEvent`, `PlanJeopardyClearedEvent`, `OrchestrationPlanStateChangeEvent`, `PlanItemAtRiskRaisedEvent`, `PlanItemAtRiskClearedEvent` | project-management consumer (new `component=orchestration` queue) | orchestration | Event-fed forecast recomputation, derived status, cancellation and jeopardy roll-up |

Interfaces: `contracts/openapi/product-ordering.yaml` (field, PATCH allowlist, authorization note), `contracts/openapi/orchestration.yaml` (job/process-flow read fields: four dates, SLA basis + source, derived status, atRisk/overdue), `contracts/openapi/project-management.yaml` (site/site-service/milestone fields, `derivedStatus` filter, forecast override command), `contracts/asyncapi/product-ordering.yaml` (new channel + body), `contracts/asyncapi/orchestration.yaml` (three new types, consumed attribute-change channel, jeopardy reason vocabulary), `contracts/asyncapi/project-management.yaml` (new `SiteStateChangeEvent`, expanded milestone payload, consumed attribute-change channel).

### Data ownership

| Owner | Data | Notes |
|---|---|---|
| `product-ordering` | `product_order.expected_completion_date`; `creation_date` (acceptance date) | Source of truth for the FOC and order acceptance |
| `orchestration` | `orchestration_plan` (acceptance date, lead-time snapshot, product dependency snapshot), `orchestration_plan_item` (four dates, SLA basis + source, derived status, at-risk/overdue, jeopardy sources, `product_order_item_id`), tight dependency edges | TMF701 plan/job reads are a projection over these tables |
| `project-management` | `project_order` (acceptance date, lead-time snapshot, committed/requested dates, dependency snapshot), `project_order_item` (site-service dates, basis, derived status, override), `project_milestone` (dates, basis, derived status, override, `due_date` = requested, `achieved_at` = actual), `project_site` (dates computed from services), audit records | Site × service matrix and milestone reads are read models over these tables |
| `identity-access` | Cedar policy store (new action and grant) | Policy data, not domain data |
| Platform config | SSM `/galaxy/<env>/platform/scheduling-defaults` | Configuration, not domain data; seeded create-once |

No component reads another component's tables: cross-component data arrives by event or by the product-ordering read API (M2M).

### Integration

| Touch point | Transport | Authentication | Notes / test doubles |
|---|---|---|---|
| product-ordering → event-hub | outbox + hub publish | component M2M client with publish binding (existing) | no simulator change |
| event-hub → orchestration coordinator, project-management consumer | EventBridge bus → SQS + DLQ | queue is the boundary (IAM only), consumers no JWT | new PM queue + registration; hub stubbed in service tests; local DSQL for integration tests |
| orchestration sweeper → product-ordering | sync REST read (GET order) | orchestration M2M client (existing client, auth-only read) | order read stubbed in sweeper tests |
| project-management → product-ordering | sync REST read (existing `order_client`, at project ensure) | PM M2M client | existing stub |
| orchestration / project-management → SSM | `GetParameter` | Lambda execution role, scoped ARN | parameter absent/invalid path covered by tests |
| orchestration / project-management → Verified Permissions | `IsAuthorized` | Lambda execution role | fail-closed 503 path covered by tests |
| External systems | none touched | — | no simulator behavior needed |

### Agents and MCP

No agent, gateway or MCP tool changes in this change. The new read fields (four dates, SLA basis, derived status) become available to future orchestration and project-management agent tools through the existing OpenAPI-backed gateway; the PM forecast override command is an ordinary REST command that a future tool could wrap. Agents continue to act only through gateway tools, never the database.

### Security

**Trust boundaries.**

1. **Callers → API Gateway HTTP API → component routers.** Cognito JWT verified handler-side (RS256, cached JWKS): missing/invalid token → 401 TMF Error. Every decision goes through the platform policy service (Verified Permissions) and **fails closed** (deny → 403, policy unavailable/timeout → 503), audited.
2. **Committed-date write (product-ordering PATCH).** New dedicated Cedar action `setProductOrderCommitmentDate` on `ProductOrder`, permitted to User principals with the `orderOperations` role (admins via the delivered blanket). Decided **before** the order load (no existence disclosure). A patch carrying the commitment date plus any other patchable field requires both this action and `manageProductOrder`; `requestedCompletionDate` stays under `manageProductOrder`. Fail-closed on policy outage. Audit records actor, old/new dates, correlation id.
3. **Project-management writes (forecast override).** Reuses the delivered `manageProjectData` decision with the `assignedCustomers` context check: assigned PM allowed, unassigned PM → 403, no token → 401, policy outage → 503; `Idempotency-Key` required; actor, time and mandatory reason audited; other project-management commands unchanged.
4. **Reads.** Orchestration plan/job reads require `viewOrchestrationData` (a caller holding only the PM role gets 403, unauthenticated 401, no data in the error body). Project-management reads keep the delivered row filter and per-item decision for assigned customers; the site × service matrix is scoped the same way. Filters and `fields=` never bypass scoping.
5. **Events.** Only the component's M2M client (pinned to `sourceComponent`) can publish on the hub; queues are IAM-only and are the consumer boundary (no JWT); the orchestration coordinator validates envelope source against the consuming queue's component and type against `KNOWN_EVENT_SOURCES` (TM-ORCH-04); consumers dedupe on `eventId`; `assert_no_secrets` guards every envelope.
6. **Internal reads.** Orchestration and project-management read product orders with their own M2M identities over the fixed, environment-supplied base URL (no SSRF surface; no new host).
7. **Configuration.** The scheduling-defaults parameter is readable only by the orchestration and project-management execution roles (scoped `GetParameter` on the deterministic ARN) and writable by operators with SSM rights; values are validated and bounded, invalid or missing falls back to shipped defaults (14 days, window 0) with a warning metric; the in-memory cache may serve last-known-good during an SSM outage (one-directional caveat, ADR-0023).
8. **Data classification.** Dates, order/project/item identifiers and derived statuses — no new PII; the override reason is free text treated as untrusted (length-bounded, stored, escaped when rendered by the portal). Logs carry identifiers and correlation id, never secrets; no secrets or PII in step results, event payloads or callbacks.
9. **Input and SQL hygiene.** Parameterized SQL only, validated identifier composition (ADR-0033); Pydantic v2 closed-payload validation at the boundaries; no new cryptography.

Threat-model starting points for the security reviewer: bypassing the commitment-date authorization through a mixed or malformed patch; overriding an unassigned project's forecast; tampering with the scheduling parameter; event spoofing or replay; enumeration via error order; data exposure through the derived-status filter or `fields=` selection; amplification by repeated transition events.

### NFRs

| Aspect | Target |
|---|---|
| Sync API latency | `PATCH /productOrder/{id}` p95 ≤ 1.5 s (authz + one DSQL transaction + audit + outbox); orchestration plan/job read p95 ≤ 1 s; project-management site/milestone read p95 ≤ 1.5 s (derived status computed in-process, no extra hop) |
| Event propagation | committed-date PATCH commit → orchestration items refreshed p95 ≤ 30 s (outbox publish + SQS + coordinator); orchestration date-change → project-management sites/milestones p95 ≤ 30 s; at-risk event → notifications delivery ≤ 30 s |
| Time-driven transitions | stored derived status, filter and announcement ≤ 5 minutes after a boundary or window-configuration change (sweeper/evaluator cadence); single-resource reads exact at request time |
| Expected volumes (showcase) | ≤ 100 active orders, ≤ 5,000 in-flight plan items, ≤ 500 projects, ≤ ~100,000 events per month; recompute cost is O(items in the plan) (≤ a few hundred), sweep cost is O(in-flight items) with pagination, reconciliation is one order read per active order per sweep |
| Resource budgets | coordinator transaction bounded to the plan's items + outbox rows (well inside DSQL limits); sweeper/evaluator Lambdas ≤ 512 MB, 60 s timeout, paginated; configuration cache holds one entry per environment; queue retention 4 days, DLQ 14 days (delivered settings) |
| Availability | scale-to-zero components; degradation modes: policy outage → 503 fail closed; hub/publish outage → outbox sweeper republish; SSM outage/invalid → shipped or last-known-good defaults; lost event → DLQ redrive and the orchestration reconciliation pass; DSQL OCC conflict → bounded jittered retry |
| Idle cost | **near zero** — no new always-on resource: Lambda, API Gateway, DSQL (usage-based), DynamoDB on-demand, SQS, EventBridge bus and EventBridge Scheduler, SSM standard parameter and Verified Permissions are free-tier or usage-based; **no hourly-charged service is added** and no VPC/NAT is introduced. The only recurring work is two 5-minute schedules (≈ 288 invocations/day each) |

### Failure recovery

| Failure | Behaviour | Recovery |
|---|---|---|
| Policy service unavailable on PATCH or override | 503 TMF Error, no change, no event | caller retries; fail closed |
| Event publish fails after commit | request succeeds; outbox row unpublished | shared outbox sweeper republishes (≤ 1 min + pass) |
| Date-change event lost or DLQ'd | orchestration items keep the old dates | SQS redelivery ×5 → DLQ → Studio redrive; orchestration sweeper reconciliation re-reads the order per active plan and repairs within one interval; redelivery is dedupe-safe |
| Consumer transient failure (OCC exhausted, upstream read 5xx) | dedupe claim released, batch item failure reported | SQS redelivery up to 5, then DLQ, then redrive |
| Poison message (malformed envelope, unknown type) | logged and acked, no partial write, no event | none needed |
| Scheduling parameter missing, invalid or SSM unavailable | shipped defaults (14 days, window 0) or last-known-good cache; warning metric | fix the parameter; next evaluation or cache expiry applies it |
| Sweeper/evaluator overlap or restart | evaluation is a pure diff → idempotent | next pass converges; events only on transitions |
| Durable execution rollover/redo | completion write is inside the execution's named step | unchanged (delivered rollover guard) |

### AWS fit

- **Region** `us-east-2` for every resource; no cross-Region feature; the CloudFront/us-east-1 exception is untouched.
- **No VPC, no NAT**; DSQL reached with IAM auth tokens from Lambdas (delivered pattern).
- **Services used:** Lambda, API Gateway HTTP API, Aurora DSQL, DynamoDB (dedupe), SQS + DLQ, EventBridge custom bus, EventBridge Scheduler, SSM Parameter Store, Amazon Verified Permissions, CloudWatch Logs/Metrics. All satisfy AGENTS.md §7: none is hourly-charged, none is banned or Free-plan-excluded (no MSK/Kinesis/Neptune/MemoryDB/ElastiCache/MQ, no VPN/Direct Connect/TGW).
- **IAM:** execution roles only, least privilege per function (new evaluator role: DSQL connect, publisher secret read, scoped `ssm:GetParameter`, queue consume if applicable); no IAM users or team role assignments; `cdk-nag` clean; tags `project=galaxy`, `env=<env>`, `component=<component>`.
- **Contracts and standards:** OpenAPI 3.1 and AsyncAPI 3.0 changes are additive and TMF630/TMF688 conformant; `npx openspec validate add-four-date-model --strict` passes.

### For detailed design

The technical designer must answer:

1. **DSQL DDL and migrations per component** — exact columns, `CHECK` enums as `text`+`CHECK`, indexes (`CREATE INDEX ASYNC`) for the new typed columns (item dates, derived status, at-risk/overdue, `product_order_item_id`; project order accepted/committed dates; milestone derived status), lockstep with DSQL limits (no `CREATE TYPE`, no `jsonb` indexing, one DDL per transaction) and the ordering of migrations.
2. **Shared module API in `galaxy_common`** — function signatures, clock injection, input/output types, the fixture set shared by orchestration and project-management tests.
3. **Exact event payload schemas and contract edits** — per type: required fields (plan id, order id, `productOrderItemId`, `siteId`, dates, basis, derived status, reason vocabulary), the AsyncAPI channel/message definitions, OpenAPI schema additions and the PATCH allowlist entry, examples, and regenerated clients.
4. **Coordinator transaction composition** — load/recompute/diff/persist/outbox sequence, OCC retry bounds, which events are written on which trigger, how the completion step and the coordinator split the write without double events.
5. **Jeopardy source representation** and the sweeper's new raise/clear rules (time sources vs hold vs fallout), including re-pointed existing tests.
6. **Sweeper and evaluator details** — pagination, batch sizes, timeout, evaluation of inactive/final rows, reconciliation read bounds, the EventBridge Scheduler target and its IAM, metrics/logs.
7. **Scheduling parameter wiring** — name, JSON schema, validation bounds, seed custom resource, execution-role grants, cache TTL and fallback behaviour, operator change procedure.
8. **Cedar policy text and schema entry** for `setProductOrderCommitmentDate`, the PATCH authorization composition and error precedence (401/403/503/400/404/409), and the override authorization reuse (`manageProjectData`).
9. **Project-management consumer branch and projection** — mapping orchestration payloads to `project_order_item`/`milestone` (payload fields vs stored mapping), new registration, queue, DLQ, ESM, IAM, and whether the legacy jeopardy-signal branch is retired.
10. **PM forecast override command** — route, request/response shape, `Idempotency-Key`, audit entity/action, persistence and precedence, clear semantics, and the `derivedStatus` filter parameter on the milestone list.
11. **Read computation vs persisted columns** — where derived status is recomputed on read, which fields are persisted, and how the filter stays consistent with reads.
12. **Observability** — structured logs, metrics for transitions, fallbacks, reconciliation repairs, sweep counts; correlation id propagation end to end.
13. **Test doubles** — product-ordering read stub, hub/SSM stubs, fixed-clock harness, and the traceability matrix to the spec scenarios.

### Test criteria

- Every scenario in the orchestration, project-management and product-ordering deltas maps to at least one passing automated test (traceability matrix in `factory/test-report.md`).
- Shared-rule tests: property/fixture tests on the shared module for SLA basis and fallback, strict default At-Risk (window 0), configured window, Overdue never At-Risk, final-state and cancelled exclusion, derived-status precedence for both components, site lead time over `reliesOn`/`dependsOn`.
- Contract tests: OpenAPI/AsyncAPI lint clean; Schemathesis on the PATCH and override commands; AsyncAPI payload schemas validate the emitted events.
- Integration/durable tests: event → coordinator → projection with the local DSQL/Postgres subset and hub stub; durable local runner test proving completion records the actual date and publishes one date-change event; replay/redelivery produces no duplicate event; rejected commands publish nothing; cancellation publishes once then nothing.
- Authorization tests: order operations and admin allowed on the committed date; a caller without the role 403; no token 401; policy outage 503; PM unassigned 403; unauthenticated override 401; plan read by a PM-role caller 403.
- Budgets and cost: CDK assertions for us-east-2, no VPC/NAT, no hourly-charged resource, tagging and `cdk-nag` clean; latency and sweep-bound checks where practical in the local harness.
- Lint, `mypy --strict`, `tsc --strict`, contract lint, coverage ≥ 80 % on changed packages, and `npx openspec validate add-four-date-model --strict`.

## Detailed design

This section answers the HLD `For detailed design` questions Q1–Q13. The contracts in `contracts/**` are normative for every payload, field, status and operation named here. Every new column is nullable with no `DEFAULT` (DSQL rejects `NOT NULL`/`DEFAULT` on `ALTER TABLE ADD COLUMN`; the 0029/0115 precedent), so builds are additive and backfill is lazy (Migration Plan step 3).

### Contracts

| File | Change | Version | Operations / messages |
|---|---|---|---|
| `contracts/openapi/product-ordering.yaml` | `ProductOrder.expectedCompletionDate` (nullable `date-time`, exposed on reads); `ProductOrderUpdate` allowlist gains `expectedCompletionDate`; PATCH description states the field-scoped authorization, the mixed-patch rule, the event rule and the check order; new request/response examples | 1.3.0 → 1.4.0 | `updateProductOrder` (PATCH), `getProductOrder`, `listProductOrder` |
| `contracts/asyncapi/product-ordering.yaml` | Fifth event type `ProductOrderAttributeValueChangeEvent` (channel `productOrderAttributeValueChange`, message, body schema `ProductOrderAttributeValueChangeEventBody`, operation `publishProductOrderAttributeValueChange`); envelope invariants (order-scoped, `orderid` required) | 1.0.0 → 1.1.0 | publish |
| `contracts/openapi/orchestration.yaml` | `Job` gains `productOrderItemId`, `jeopardySources[]`, `requestedDate`, `committedDate`, `forecastDate`, `actualDate`, `slaBasisDate`, `slaBasisSource`, `derivedStatus`, `atRisk`, `overdue`; `dueDate` retained as requested-date alias; `ProcessFlow` gains `acceptanceDate`, `leadTimeDays`; read descriptions and example updated; no new command | 1.1.0 → 1.2.0 | `retrieveJob`, `listJob`, `listProcessFlowJob`, `listProcessFlow`, `retrieveProcessFlow` (read fields) |
| `contracts/asyncapi/orchestration.yaml` | Three new produced types `PlanItemDateChangeEvent`, `PlanItemAtRiskRaisedEvent`, `PlanItemAtRiskClearedEvent` (channels, messages, bodies, publish operations); consumed channel `productOrderAttributeValueChange` + operation `consumeProductOrderAttributeValueChange`; `PlanJeopardyEventBody` gains `productOrderItemId`, `slaBasisDate` and the grown reason vocabulary; `PlanItemStateChangeEventBody` and `PlanItemFalloutEventBody` gain `productOrderItemId` | 1.0.0 → 1.1.0 | publish ×3, consume |
| `contracts/openapi/project-management.yaml` | `ProjectSite` gains four dates, `slaBasisDate`/`slaBasisSource`, `siteLeadTimeDays`, `derivedStatus`; `SiteService` gains `id`, `href`, `siteId`, four dates, `computedForecastDate`, `slaBasisDate`/`slaBasisSource`, `derivedStatus`, `forecastOverridden`, `forecastOverride`; `Milestone` gains the same plus `forecastOverridden`/`forecastOverride` (`dueDate`/`achievedDate` retained); new `ForecastOverride`/`ForecastOverrideSet` schemas; milestone list gains `derivedStatus` filter (`MilestoneDerivedStatusFilter`) and `MilestoneFields`/`ProjectSiteFields` enums extended; four new routes: `PUT`/`DELETE /milestone/{id}/forecastOverride` (`setMilestoneForecastOverride`, `clearMilestoneForecastOverride`) and `PUT`/`DELETE /siteService/{id}/forecastOverride` (`setSiteServiceForecastOverride`, `clearSiteServiceForecastOverride`) | 1.4.0 → 1.5.0 | `listMilestone`, `getMilestone`, `listProjectSite`, `getProjectSite`, `set/clear*ForecastOverride` |
| `contracts/asyncapi/project-management.yaml` | New produced `SiteStateChangeEvent` (channel, message, body, publish operation); `MilestoneStateChangeEventBody` expanded with dates, basis, derived status, override flag; consumed channels `productOrderAttributeValueChange` and `orchestrationPlanItemEvents` (8 messages referenced from `orchestration.yaml`) + consume operations | 1.2.0 → 1.3.0 | publish, consume |

**Versioning notes.** All six files are additive minor bumps; no operation, field or event is removed or re-shaped. `dueDate` on `Job` stays and equals `requestedDate`; the milestone `dueDate` stays and equals `requestedDate`; `achievedDate` stays and equals `actualDate`. Clients in `packages/api-clients` are regenerated in build from the updated contracts (hand-written drift is a defect). Every contract was linted with `npx --yes @redocly/cli lint` — all six pass (the only warnings are the delivered `security-defined` warnings on the pre-existing/consumed AsyncAPI `receive` operations; zero errors).

### Data model

**Rules applied (AGENTS.md §8.4 / `galaxy-dsql`):** UUID PKs unchanged; every filtered, joined or sorted value is a typed column; `jsonb` only for opaque payloads (never indexed); enum vocabularies are `text` + `CHECK` (no `CREATE TYPE`); `CREATE INDEX ASYNC`; one DDL statement per migration file; no `TRUNCATE`, no temp tables; parameterized SQL only.

**Migration ranges allocated to this change (disjoint from every delivered number):**

| Component | Allocated range | Used | Next free |
|---|---|---|---|
| `product-ordering` | 0026–0034 | 0026–0027 | 0035 |
| `orchestration` | 0025–0054 | 0025–0035 | 0055 |
| `project-management` | 0123–0152 | 0123–0144 | 0153 |

#### product-ordering DDL

```sql
-- 0026_product_order_expected_completion_date.sql (one ALTER, one action)
ALTER TABLE product_order ADD COLUMN expected_completion_date timestamptz;

-- 0027_idx_product_order_expected_completion_date.sql
CREATE INDEX ASYNC product_order_expected_completion_date_idx
ON product_order (expected_completion_date);
```

No new table and no CHECK (a `timestamptz` cannot be an enum). `repository._ORDER_COLUMNS`, `_order_from_row`, `_INSERT_ORDER` and `_PATCHABLE_COLUMNS`/`_PATCHABLE_ORDER` gain `expected_completion_date`/`expectedCompletionDate`; `order_to_resource` emits `expectedCompletionDate` (ISO) when non-null; `orders._ALLOWED_FIELDS` gains `expectedCompletionDate`. The outbox table `product_ordering_outbox` and the existing idempotency/DynamoDB tables are unchanged (no TTL change).

#### orchestration DDL

```sql
-- 0034_alter_orchestration_plan_four_dates.sql (snapshot; all nullable)
ALTER TABLE orchestration_plan
  ADD COLUMN acceptance_date timestamptz,
  ADD COLUMN lead_time_days integer,
  ADD COLUMN product_dependencies jsonb;

-- 0035_alter_orchestration_plan_item_four_dates.sql (all nullable)
ALTER TABLE orchestration_plan_item
  ADD COLUMN product_order_item_id text,
  ADD COLUMN requested_date timestamptz,
  ADD COLUMN committed_date timestamptz,
  ADD COLUMN forecast_date timestamptz,
  ADD COLUMN actual_date timestamptz,
  ADD COLUMN sla_basis_date timestamptz,
  ADD COLUMN sla_basis_source text,
  ADD COLUMN at_risk boolean,
  ADD COLUMN overdue boolean,
  ADD COLUMN derived_status text,
  ADD COLUMN step_timer_jeopardy boolean,
  ADD COLUMN slippage_jeopardy boolean,
  ADD COLUMN hold_jeopardy boolean,
  ADD COLUMN fallout_jeopardy boolean,
  ADD COLUMN jeopardy_reason text;

-- 0036_ck_orchestration_plan_item_sla_basis_source.sql
ALTER TABLE orchestration_plan_item
  ADD CONSTRAINT ck_orchestration_plan_item_sla_basis_source
  CHECK (sla_basis_source IN ('committed','leadTimeFallback')) NOT VALID;

-- 0037_validate_ck_orchestration_plan_item_sla_basis_source.sql
ALTER TABLE ASYNC orchestration_plan_item
  VALIDATE CONSTRAINT ck_orchestration_plan_item_sla_basis_source;

-- 0038_ck_orchestration_plan_item_derived_status.sql
ALTER TABLE orchestration_plan_item
  ADD CONSTRAINT ck_orchestration_plan_item_derived_status
  CHECK (derived_status IN ('complete','notApplicable','overdue','atRisk','onTrack')) NOT VALID;

-- 0039_validate_ck_orchestration_plan_item_derived_status.sql
ALTER TABLE ASYNC orchestration_plan_item
  VALIDATE CONSTRAINT ck_orchestration_plan_item_derived_status;

-- 0040_ck_orchestration_plan_lead_time_days.sql
ALTER TABLE orchestration_plan
  ADD CONSTRAINT ck_orchestration_plan_lead_time_days
  CHECK (lead_time_days IS NULL OR (lead_time_days >= 1 AND lead_time_days <= 365)) NOT VALID;

-- 0041_validate_ck_orchestration_plan_lead_time_days.sql
ALTER TABLE ASYNC orchestration_plan
  VALIDATE CONSTRAINT ck_orchestration_plan_lead_time_days;

-- 0042_idx_orchestration_plan_item_sla_basis_date.sql
CREATE INDEX ASYNC orchestration_plan_item_sla_basis_date_idx
ON orchestration_plan_item (sla_basis_date);

-- 0043_idx_orchestration_plan_item_derived_status.sql
CREATE INDEX ASYNC orchestration_plan_item_derived_status_idx
ON orchestration_plan_item (derived_status);

-- 0044_idx_orchestration_plan_item_product_order_item.sql
CREATE INDEX ASYNC orchestration_plan_item_product_order_item_idx
ON orchestration_plan_item (product_order_item_id);
```

`product_dependencies` is opaque `jsonb` (a list of `{itemId, dependsOnItemId, relationshipType}`) resolved in Python, never filtered in SQL. `due_date` is retained and written as the requested date alongside `requested_date`. Null booleans read as `false` (`COALESCE` at read time and `bool(row[...] or False)` in `_item_from_row`). Existing `orchestration_outbox` and DynamoDB tables (`galaxy-event-dedupe`, callback correlation, idempotency) are unchanged.

#### project-management DDL

```sql
-- 0123_alter_project_order_four_dates.sql (nullable)
ALTER TABLE project_order
  ADD COLUMN acceptance_date timestamptz,
  ADD COLUMN lead_time_days integer,
  ADD COLUMN expected_completion_date timestamptz,
  ADD COLUMN product_dependencies jsonb;

-- 0124_ck_project_order_lead_time_days.sql / 0125_validate (bounds 1..365, NULL allowed)
-- 0126_alter_project_order_item_four_dates.sql (nullable)
ALTER TABLE project_order_item
  ADD COLUMN requested_date timestamptz,
  ADD COLUMN committed_date timestamptz,
  ADD COLUMN computed_forecast_date timestamptz,
  ADD COLUMN actual_date timestamptz,
  ADD COLUMN sla_basis_date timestamptz,
  ADD COLUMN sla_basis_source text,
  ADD COLUMN derived_status text,
  ADD COLUMN forecast_override_date timestamptz,
  ADD COLUMN forecast_override_reason text,
  ADD COLUMN forecast_override_actor text,
  ADD COLUMN forecast_override_at timestamptz;

-- 0127 ck_project_order_item_sla_basis_source NOT VALID / 0128 ASYNC VALIDATE
-- 0129 ck_project_order_item_derived_status NOT VALID / 0130 ASYNC VALIDATE
-- 0131_alter_project_milestone_four_dates.sql (same column set as 0126)
-- 0132 ck_project_milestone_sla_basis_source NOT VALID / 0133 ASYNC VALIDATE
-- 0134 ck_project_milestone_derived_status NOT VALID / 0135 ASYNC VALIDATE
-- 0136_alter_project_site_four_dates.sql (nullable)
ALTER TABLE project_site
  ADD COLUMN requested_date timestamptz,
  ADD COLUMN committed_date timestamptz,
  ADD COLUMN computed_forecast_date timestamptz,
  ADD COLUMN actual_date timestamptz,
  ADD COLUMN sla_basis_date timestamptz,
  ADD COLUMN sla_basis_source text,
  ADD COLUMN site_lead_time_days integer,
  ADD COLUMN derived_status text;

-- 0137 ck_project_site_sla_basis_source NOT VALID / 0138 ASYNC VALIDATE
-- 0139 ck_project_site_derived_status NOT VALID / 0140 ASYNC VALIDATE

-- 0141_idx_project_milestone_derived_status.sql
CREATE INDEX ASYNC project_milestone_derived_status_idx
ON project_milestone (derived_status);

-- 0142_idx_project_order_item_derived_status.sql
CREATE INDEX ASYNC project_order_item_derived_status_idx
ON project_order_item (derived_status);

-- 0143_idx_project_site_derived_status.sql
CREATE INDEX ASYNC project_site_derived_status_idx
ON project_site (derived_status);

-- 0144_idx_project_order_expected_completion.sql
CREATE INDEX ASYNC project_order_expected_completion_idx
ON project_order (expected_completion_date);
```

Derived-status CHECKs use the seven-value project-management vocabulary `('complete','cancelled','rejected','jeopardyHeld','overdue','atRisk','onTrack')` on all three tables; SLA-source CHECKs use `('committed','leadTimeFallback')`. `project_order.requested_completion_date` stays as-is; `expected_completion_date` carries the committed date; `product_dependencies` is opaque `jsonb` (same shape as orchestration). `project_order_item.id` (already the PK) is the site service `id` exposed in the contract. `project_milestone.due_date` stays (requested) and `achieved_at` stays (actual); `project_site` gets the site-level aggregates.

**No audit-table CHECK change.** The forecast override is audited through the delivered `project_audit_record` entity types to avoid re-adding a CHECK: entity_type `projectSite`, action `update`, `entity_id` the owning site (for a site service its site; for a milestone one entry per site of the milestone's order — the delivered milestone-due-date precedent), `context` `{targetType: "milestone"|"siteService", targetId, field: "forecastDate", oldValue, newValue, reason, overrideAction: "set"|"clear"}`. `PROJECT_MANAGEMENT_ENTITY_TYPES` / `PROJECT_MANAGEMENT_ACTIONS` in `galaxy_common.audit` are unchanged. Product-ordering's existing `update` audit entry gains `expectedCompletionDate` in its old/new maps.

#### Outbox, DynamoDB and consistency

- **Outbox:** every emitted event is one row in the component's existing outbox table, inserted in the same DSQL transaction as the row change (`orchestration_outbox`, `product_ordering_outbox`, `project_outbox`), published post-commit with absorbed failure, republished by the event-hub outbox sweeper. Envelope `id` = outbox row id = `data.eventId` (dedupe key).
- **DynamoDB `galaxy-event-dedupe`:** unchanged. Claims `orchestration-coordinator#<eventId>` (coordinator, 7-day TTL, claim before work, released on transient failure — delivered pattern), `project-management#<eventId>` (consumer, claim after commit — RC-2 — so a hard kill reprocesses idempotently). No new table, key or TTL.
- **OCC hot spots and retries:** the plan row (`orchestration_plan`) stays out of item evaluation transactions (it is rolled up in its own small transaction, delivered pattern). All item updates for one plan run in one plan-scoped transaction (≤ a few hundred rows), all project rows for one order in one order-scoped transaction; `galaxy_common.db.transaction` retries `40001`/`OC000` with jittered backoff ≤ 5 attempts. A conflict aborts the whole transaction (outbox rows roll back with it — no duplicate event) and reprocesses from committed state (idempotent event/trigger), so no partial event set can escape.
- **Lazy backfill:** new columns are NULL on legacy rows. Plan snapshots are backfilled by the sweeper's reconciliation (reads the order once per active plan); project snapshots are backfilled by the consumer on the next order event and by the evaluator using `project_order.created_at` (UTC date) as the acceptance anchor and the current default lead time for `lead_time_days`; then evaluated. Spec assumption: orders predating the model use the creation date as the acceptance date.

### Workflows

**Shared derivation module (`galaxy_common.scheduling`, ADR-0040).** A pure module in `packages/py-common/src/galaxy_common/scheduling.py`: no I/O, no ambient clock; every function takes `now` (UTC `datetime`), `at_risk_window_days`, and plain dataclasses. Public API (signatures are the contract between both services):

```python
class DateSource(str, Enum): committed = "committed"; lead_time_fallback = "leadTimeFallback"
class PlanDateStatus(str, Enum): on_track="onTrack"; at_risk="atRisk"; overdue="overdue"; complete="complete"; not_applicable="notApplicable"
class ProjectDerivedStatus(str, Enum): complete; cancelled; rejected; jeopardy_held="jeopardyHeld"; overdue; at_risk="atRisk"; on_track="onTrack"

@dataclass(frozen=True)
class Basis: basis_date: datetime | None; source: DateSource | None
@dataclass(frozen=True)
class PlanItemFacts: state: str | None; acceptance_date: datetime | None; lead_time_days: int
                             committed_date: datetime | None; forecast_date: datetime | None
                             actual_date: datetime | None
@dataclass(frozen=True)
class PlanItemDerived: effective_forecast_date; sla_basis_date; sla_basis_source
                              at_risk: bool; overdue: bool; derived_status: PlanDateStatus | None
@dataclass(frozen=True)
class ProductFacts: key: str; depends_on: tuple[str, ...]; lead_time_days: int
                    effective_completion: datetime | None   # actual if complete else forecast
@dataclass(frozen=True)
class ServiceFacts: key: str; depends_on: tuple[str, ...]; computed_forecast_date: datetime | None
                    forecast_override_date: datetime | None; actual_date: datetime | None; complete: bool
@dataclass(frozen=True)
class ProjectFacts: order_state: str; acceptance_date: datetime | None; lead_time_days: int
                    committed_date: datetime | None; complete: bool   # milestone achieved / service complete
                    computed_forecast_date: datetime | None; forecast_override_date: datetime | None

CLASSIFIED_FINAL_PLAN_ITEM_STATES = frozenset({"completed","failed","skipped","cancelled","compensated"})
COMPLETED_STATES = frozenset({"completed"})
NOT_APPLICABLE_STATES = frozenset({"failed","skipped","cancelled","compensated"})

def sla_basis(*, acceptance_date, lead_time_days, committed_date) -> Basis
def effective_completion(*, actual_date, effective_forecast_date) -> datetime | None
def derive_plan_item(*, facts: PlanItemFacts, now: datetime, at_risk_window_days: int) -> PlanItemDerived
def product_forecasts(*, acceptance_date, products: Sequence[ProductFacts], lead_time_days: int) -> dict[str, datetime | None]
def plan_item_forecasts(*, acceptance_date, lead_time_days, dependencies: Mapping[str, Sequence[str]],
                        products: Mapping[str, Sequence[str]], items: Sequence[ItemFacts]) -> dict[str, datetime | None]
def site_lead_time_days(*, products: Sequence[ProductFacts]) -> int
def derive_project_status(*, facts: ProjectFacts, now: datetime, at_risk_window_days: int) -> ProjectDerivedStatus
def site_and_milestone_forecast(*, services: Sequence[ServiceFacts]) -> datetime | None   # latest effective completion
def aggregate_site_status(*, service_statuses: Sequence[ProjectDerivedStatus]) -> ProjectDerivedStatus
```

**Rules (exact).** All arithmetic is on tz-aware UTC instants; the acceptance anchor is the UTC calendar date of the order's `creationDate` at `00:00:00Z`; a lead time adds `timedelta(days=N)`; comparisons are strict (`>`).
- SLA basis: `committed` when `committed_date` is set (source `committed`), else `acceptance_date + lead_time_days` (source `leadTimeFallback`).
- Plan-item/product forecast: `effective_completion(item)` = `actual_date` when the item is `completed` (and has an actual date), else its forecast. `product_effective_completion(P)` = max over P's plan items of `effective_completion`; `product_forecast(P)` = `max(acceptance_date, max over prerequisite products Q of product_effective_completion(Q)) + lead_time_days` (a prerequisite with no items contributes its own `product_forecast`, cycle-safe topological walk). `item_forecast` = `max(product_forecast(P), max over depends_on items of effective_completion)`; a completed item's forecast equals its `actual_date`. Forecasts never move earlier than the product floor (the same-product early-completion scenario).
- Project-management service forecast: `computed_forecast(service P)` = `max(acceptance_date, max over prerequisite services Q of effective_completion(Q)) + lead_time_days`, where `effective_completion(Q)` = `actual_date` if complete else effective forecast `(override or computed)`; a completed service's forecast equals its actual date. Site/milestone computed forecast = latest effective completion of its services. Override: `effective_forecast = override_date if set else computed_forecast`; the override replaces the item's effective completion in the site/milestone roll-up and in dependent services' recomputation; the stored computed forecast is always preserved and restored on clear. Dependency recomputation never rewrites the stored computed forecast with an override.
- Site lead time: longest-path sum of node lead times over the order's product edges `itemId -> relatedItemId` for `relationshipType IN ('reliesOn','dependsOn')` (independent products count once); `site_lead_time_days = longest_path * per_product_lead_time` (all products currently resolve to the same snapshot lead time).
- Overdue (plan item): `state` not in `CLASSIFIED_FINAL_PLAN_ITEM_STATES` and `now > sla_basis_date`. Overdue is never At-Risk.
- At-Risk (plan item): not completed, not final, not Overdue, and (`forecast > basis` or (`window > 0` and `forecast > basis - timedelta(days=window)`)). Strict default (window 0).
- Plan-item derived status precedence: `complete` (state `completed`), `notApplicable` (final non-completed: `failed`, `skipped`, `compensated`, `cancelled`; `rolled_over` continues as in-flight — SV-ADV-3), `overdue`, `atRisk`, `onTrack`.
- Project derived status precedence: `complete` (milestone `achieved` / service complete), `cancelled` (`order_state == 'cancelled'`), `rejected` (`order_state IN ('rejected','failed')`), `jeopardyHeld` (`order_state == 'held'`), `overdue` (not complete and `now > basis`), `atRisk` (not complete, not overdue, `effective_forecast > basis` or within window), `onTrack`. Cancelled items never derive `overdue`/`atRisk`. Site derived status aggregates its services in the same precedence: `complete` when all complete, else `cancelled` when all cancelled, else `rejected` if any rejected, else `jeopardyHeld` if any held, else `overdue` if any overdue, else `atRisk` if any at-risk, else `onTrack`.
- Jeopardy sources (orchestration, ADR-0043): `effective_jeopardy = (stepTimer or slippage or hold or fallout)` with completion/final-state exclusion — `stepTimer` = non-final and `now >= basis - fraction*(basis - created_at)` (delivered `GALAXY_JEOPARDY_RISK_THRESHOLD`, default 0.2; `wait-timeout` sets it too), `slippage` = non-final, not Overdue and `forecast > basis`, `hold` = plan state `hold` and item not completed, `fallout` = state `fallout`. Time sources clear when the basis date arrives (Overdue) and on completion; `hold` clears on release (and on completion by exclusion); `fallout` clears on recovery/completion. The effective flag is the OR; events name the source that flipped it (`forecast-slippage`, `order-held`, `fallout`, `hold-released`, `recovered`, `overdue-basis-arrived`, `wait-timeout`, `sweeper-threshold`, `completed-within-due-date`, `completed`).

**Plan-item durable execution (`orchestration.item_execution`) — modified complete-item step only.** Invocation stays async (`InvocationType=Event`) against the qualified alias `live`, execution name `<planItemId>-g<generation>-a<attempt>`; no new durable wait, callback, compensation, PONR or rollover semantics. Named steps remain `load-context → invoke-system → wait-for-completion → complete-item`; the `complete-item` step (and its suffix variants) writes, in one DSQL transaction:
1. `state='completed'`, `past_ponr` as delivered, `actual_date = now` (clock read inside the step), `forecast_date = actual_date`, `sla_basis_date`/`source` recomputed if null, `derived_status='complete'`, `at_risk=false`, `overdue=false`, `step_timer_jeopardy=false`, `slippage_jeopardy=false`, `hold_jeopardy=false`, `fallout_jeopardy=false`, `jeopardy=false` (effective);
2. outbox: `PlanItemStateChangeEvent(completed)` (unchanged), `PlanMilestoneReachedEvent` if the step has a name (unchanged), `PlanItemDateChangeEvent` (actual/forecast changed — always on completion), `PlanItemAtRiskClearedEvent` (reason `completed`) if the item was At-Risk, and `PlanJeopardyClearedEvent` if the effective flag flipped (reason `completed-within-due-date` when `now <= basis`, else `completed`);
3. existing audit `stateChange` (+ `jeopardyCleared` if applicable).

Because the whole write is inside the checkpointed named step, replay returns the checkpointed result and writes nothing twice. The step never touches downstream items — the coordinator does.

**Coordinator (`orchestration.coordinator`) — two changes.**

*Trigger: `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` (new branch).* `KNOWN_EVENT_SOURCES` gains the type mapped to `urn:galaxy:product-ordering` (it arrives on the existing `orchestration-po` queue). Flow: dedupe claim → read the current product order over M2M (`get_product_order(orderid)`; event is a trigger, ADR-0015) → find the plan by `product_order_id` (none → log+ack `no-plan`) → load items → **one plan-scoped transaction**: update `requested_date`/`due_date` from `requestedCompletionDate` and `committed_date` from `expectedCompletionDate` on every item, recompute basis, `at_risk`, `overdue`, `derived_status`, and all jeopardy sources (forecasts are unchanged by a date change), diff against stored values, update only changed rows, and write per item: `PlanItemDateChangeEvent` if any of requested/committed/basis/derived changed, `PlanItemAtRiskRaised`/`ClearedEvent` on an At-Risk flip, `PlanJeopardyRaised`/`ClearedEvent` on an effective-jeopardy flip, plus the existing jeopardy audit entries. No second plan is built; a redelivered event is deduped. A transient failure (order read 5xx/OCC exhausted) releases the claim → redelivery → DLQ after 5; malformed envelope/unknown type is a permanent reject (log+ack).

*Trigger: own item events (`PlanItemStateChangeEvent`, `PlanItemFalloutEvent`).* `_advance_plan` keeps its sequence (load plan+items → compute ready/crossed → start transaction → **new evaluation transaction** → rollup/order-status transaction → invoke started items → upstream reports). The new plan-scoped evaluation transaction runs after `start_work` and before `rollup_work`: load the plan's items and snapshot; recompute product effective completions and all downstream item forecasts with the shared module (only items whose forecast changed are written), then derived status, At-Risk/Overdue and jeopardy sources for every non-final item; diff; write changed rows + outbox (`PlanItemDateChangeEvent` per changed forecast, `PlanItemAtRisk*`, `PlanJeopardy*` on effective flip) + jeopardy audit in the same transaction. The completion step already owns the trigger item's own date/status events; the coordinator's diff sees the trigger item unchanged and writes nothing for it, so no double event. The plan row and `orchestration_order_status` stay in the separate small rollup transaction (OCC hot spot avoided). OCC conflicts inside `db.transaction` retry the whole transaction ≤ 5 times.

*Hold / unhold (`commands.apply_hold` / `apply_unhold`) and fallout (`item_execution` fallout state, `commands.apply_fallout_action` retry/skip/compensate/cancel).* Each mutation transaction also evaluates the items' jeopardy sources with the new state (plan held/released; item in fallout/recovered/final), diff and write `PlanJeopardyRaised`/`ClearedEvent` on an effective flip (reason `order-held`, `hold-released`, `fallout`, `recovered`), plus the existing audit. Cancellation (`commands.apply_cancellation`) sets final items to `cancelled`, clears At-Risk/Overdue and time sources (an At-Risk item flips → one `PlanItemAtRiskClearedEvent` reason `not-applicable`), derived status `notApplicable`.

**Orchestration sweeper (`orchestration.sweeper`, existing schedule rate 5 min, timeout 5 min).** Three passes in order, each per-active-plan transaction: (1) **reconciliation and lazy backfill** over plans in `active`/`hold` (keyset pagination on `id`, page 50): read the current product order once per plan (M2M `get_product_order`; bounded by the showcase's ≤ 100 active orders), update the plan snapshot (`acceptance_date` from `creationDate`, `lead_time_days` from the SSM default when NULL, `product_dependencies` from `productOrderItemRelationship[]`) and the items' requested/committed dates when they differ from the order (repairs a missed date-change event within one interval); write the same transition events as the date-refresh branch. A read failure for one plan is logged/absorbed (next pass). (2) **derived-date and jeopardy pass** over the same plans' non-final items: evaluate with the shared module and the live at-risk window, persist only changed values, write `PlanItemDateChangeEvent`/`PlanItemAtRisk*`/`PlanJeopardy*` and jeopardy audits; the timer threshold uses `sla_basis_date` (not `due_date`) and the existing `GALAXY_JEOPARDY_RISK_THRESHOLD`; clears time sources when the basis arrives. The delivered sweeper raise/clear scans are replaced by this diff pass; existing sweeper tests are re-pointed to `sla_basis_date` and to the source model. (3) **re-invoke unconfirmed starts** unchanged. Metrics: `SweeperPlansEvaluated`, `SweeperTransitions` (per event type), `SweeperReconciliationRepairs`, `SweeperReinvokes`, `SchedulingConfigFallbacks`; structured logs carry correlation id, plan id, counts.

**Project-management evaluator (`project_management.evaluator`, NEW Lambda, EventBridge Scheduler rate 5 min, timeout 60 s, memory 512 MB).** Ignores its event; reads scheduling config (cached ≤ 30 s); iterates `project_order` rows in `order_state NOT IN ('completed','failed','partial','cancelled','rejected')` ordered by `id` keyset (page 100). For each order in **one order-scoped transaction**: lazy-backfill snapshot if NULL (`acceptance_date = created_at` UTC date, `lead_time_days = current default`, `product_dependencies = []`); load items, milestone and sites; compute service forecasts and derived statuses, site rollup (lead time, basis, forecast, actual, derived) and milestone (forecast, basis, derived, jeopardy roll-up) with the shared module; diff against persisted columns; update only changed rows; write `SiteStateChangeEvent` / `MilestoneStateChangeEvent` outbox rows for each transition (one per affected resource per transition); publish post-commit. Complete/cancelled/rejected orders are skipped (they never transition further; SV-ADV-2). Errors per order are absorbed; the next pass converges (pure diff). Metrics: `ProjectEvaluatorOrders`, `ProjectDerivedStatusTransitions`, `ProjectEvaluatorTransitions`, `SchedulingConfigFallbacks`.

**Project-management consumer (`project_management.consumer`).** Two ESMs on the same function (existing batch 10, `ReportBatchItemFailures`, timeout 60 s): the existing `component=product-ordering` queue and the **new** `project-management-orch` queue (`galaxy-eventhub-project-management-orch` + `-dlq`, `maxReceiveCount` 5, EventBridge bus rule derived from source `urn:galaxy:orchestration`, queue policy, `grantConsumeMessages`, second deploy-time hub-registration CR reusing the delivered registration function/provider and the existing `projectManagementRegisterHub` grant). `_process` branches: `galaxy.product-ordering.*` → existing branch plus the new `ProductOrderAttributeValueChangeEvent` case (`projection.refresh_order_dates(orderid)`: read current order, refresh committed/requested/acceptance/lead-time/dependencies snapshot, recompute); `galaxy.orchestration.*` → validate `detail.source == "urn:galaxy:orchestration"` and the known type set (unknown/malformed → permanent ack), map `detail.orderid` + `data.event.planItem.productOrderItemId` to the `project_order_item` (order not linked yet → transient, RC-3; unknown item → permanent ack), then:
- `PlanItemDateChangeEvent`: record `actual_date = max(existing, payload.actualDate)` when present; recompute order's service forecasts/site/milestone/derived statuses; persist; announce transitions only.
- `PlanItemStateChangeEvent`: `completed` triggers recomputation; `cancelled`/`skipped`/`compensated` trigger recomputation (a cancelled plan item does not cancel the order); plan-level cancellation comes from `OrchestrationPlanStateChangeEvent(cancelled)` and `CancelProductOrderStateChangeEvent`.
- `PlanItemAtRiskRaised/ClearedEvent`, `PlanJeopardyRaised/ClearedEvent`, `PlanItemFalloutEvent`: set/clear the `project_order_item.jeopardy`/`jeopardy_reason` (and recompute the milestone jeopardy roll-up via the delivered `domain.milestone_jeopardy`), recompute derived status, announce transitions.
- `OrchestrationPlanStateChangeEvent`: `cancelled` → `projection.refresh_rollup(orderid)` (items cancelled, one cancellation announcement per site/milestone, then never again — SV-ADV-2).
The legacy non-prefixed jeopardy-signal branch is **retained as the fallback `else`** (inert on the bus; keeps the delivered `apply_jeopardy` seam and its tests) — it never receives `galaxy.orchestration.*` messages because that prefix is handled first. Dedupe claim after commit (RC-2). Malformed/unknown → permanent ack; 5xx/OCC/order-not-linked → batch item failure → DLQ after 5.

**PM forecast override command (`project_management.overrides`, routes dispatched by `router.py`).** `PUT`/`DELETE /milestone/{id}/forecastOverride` and `/siteService/{id}/forecastOverride` wrapped in `IdempotencyGateway(IdempotencySpec(required=True))`. Sequence: auth (401) → load target (`milestone` by id or `project_order_item` by id; unknown → 404) → resolve its project's `customer_external_id` → `authorize(action="manageProjectData", resource="ProjectRecord", resource_id=target_id, target_customer=customer, principal/roles/assignedCustomers)` (deny → 403, VP error → 503, fail closed) → validate closed payload `ForecastOverrideSet` (`forecastDate` required valid date-time; `reason` required, stripped non-empty, ≤ 500, control characters rejected → 400 `InvalidInput`; unknown keys → 400 naming the key) → **one transaction**: set (or NULL on clear) `forecast_override_date/reason/actor/at` (`actor` = verified caller subject), write audit (`projectSite`/`update` as above), recompute effective forecast, derived status and site/milestone roll-up with the shared module, diff against stored values, persist changed rows, write the transition event (`MilestoneStateChangeEvent` or `SiteStateChangeEvent` — exactly one when the effective forecast or derived status changed; a clear with no active override returns 200 unchanged and publishes nothing) → publish post-commit. The response is the updated resource (200). The override drives effective forecast and derived status; the stored `computed_forecast_date` is preserved; recomputation from events never clears an override; clearing restores the computed forecast. A rejected command stores nothing, audits nothing-as-change and publishes nothing.

### Handlers

| Handler (Lambda) | Trigger | Input / output | Domain logic | Idempotency | Events emitted |
|---|---|---|---|---|---|
| `product_ordering.router` → `updateProductOrder` | API Gateway HTTP API `PATCH /productOrder/{id}` | `ProductOrderUpdate` (closed) → 200 `ProductOrder` | field-scoped authorization; state guard; apply via `orders.update_product_order`; audit; outbox | optional `Idempotency-Key` (replay returns original, no event) | `ProductOrderAttributeValueChangeEvent` (one per date-changing patch) |
| `orchestration.coordinator` | SQS ESM: `orchestration-so`, `orchestration-po`, `orchestration-self` (batch 10) | EventBridge envelope → outcome log + `batchItemFailures` | `KNOWN_EVENT_SOURCES` extended; date-refresh branch; advance core with evaluation transaction; hold/fallout/cancellation sources | dedupe claim `orchestration-coordinator#<eventId>` (7-day TTL) | `PlanItemDateChangeEvent`, `PlanItemAtRiskRaised/ClearedEvent`, `PlanJeopardyRaised/ClearedEvent`, `PlanItemStateChangeEvent`, `OrchestrationPlanStateChangeEvent` (existing) |
| `orchestration.item_execution` (durable, async invoke, qualified alias `live`) | Coordinator invoke, execution name `<itemId>-g<gen>-a<attempt>` | plan-item payload → checkpointed result | modified `complete-item` step; flag/fallout writes update sources | execution name + state guards; step replay | `PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`, `PlanItemAtRiskClearedEvent`, `PlanJeopardyClearedEvent`, `PlanMilestoneReachedEvent` |
| `orchestration.sweeper` | EventBridge Scheduler rate 5 min | scheduler event → counts | reconciliation + lazy backfill; derived/jeopardy diff pass; re-invoke | pure diff; dedupe on publish | `PlanItemDateChangeEvent`, `PlanItemAtRiskRaised/ClearedEvent`, `PlanJeopardyRaised/ClearedEvent` |
| `orchestration.router` reads | API Gateway HTTP API `GET /processFlow`, `/processFlow/{id}`, `/job`, `/processFlow/{id}/job` | query → `ProcessFlow`/`Job` | `job_to_resource` adds the four dates, basis+source, `derivedStatus`, `atRisk`, `overdue`, `jeopardySources` (derived values recomputed on read); `plan_to_resource` adds `acceptanceDate`/`leadTimeDays` | n/a | none |
| `project_management.router` | API Gateway HTTP API (`milestone`, `projectSite`, new override routes) | query/path/body → resource | milestone `derivedStatus` filter; override commands; reads recompute derived status/effective forecast | `Idempotency-Key` required on override commands | `MilestoneStateChangeEvent`, `SiteStateChangeEvent` |
| `project_management.consumer` | SQS ESM ×2: `galaxy-eventhub-project-management` (product-ordering) + `galaxy-eventhub-project-management-orch` (orchestration) | EventBridge envelope → outcome log + `batchItemFailures` | `refresh_order_dates`, orchestration-event branch, recompute | dedupe claim after commit `project-management#<eventId>` (7-day TTL) | `SiteStateChangeEvent`, `MilestoneStateChangeEvent`, `CustomerProjectCreateEvent` (existing) |
| `project_management.evaluator` (NEW) | EventBridge Scheduler rate 5 min | scheduler event → counts | per-order evaluation, lazy backfill, diff/persist, events | pure diff | `SiteStateChangeEvent`, `MilestoneStateChangeEvent` |
| `identity-access` stack (no Lambda) | CDK deploy | Cedar schema entry + policy | `setProductOrderCommitmentDate` for `orderOperations` | n/a | n/a |

Event envelope invariants are unchanged (CloudEvents 1.0, `type = galaxy.<component>.<EventType>`, `source = urn:galaxy:<component>`, `subject` = resource id, extensions `correlationid` + `orderid`, `data.eventId` = envelope `id`, outbox row in the same transaction, publish post-commit with absorbed failure, consumers dedupe). `assert_no_secrets` guards every envelope. Correlation id: from the request on the sync path; preserved from the trigger event on both consumer paths; generated by the sweeper/evaluator per pass (`new_correlation_id()`) and carried through every row/event it writes.

### Integration

- **Connectors / mappings / simulators:** none touched (`integration-hub` registry, JSONata mappings and simulators unchanged — proposal "Simulators: none").
- **Outbound reads (existing):** orchestration coordinator and sweeper read the product order over M2M `GET /tmf-api/productOrderingManagement/v5/productOrder/{id}` (fixed `PRODUCT_ORDERING_BASE_URL` env — no SSRF surface; 2 s connect / 5 s read, no request-path retries); project-management consumer continues its existing `order_client` read and uses it in `refresh_order_dates`/`ensure_project`.
- **Hub registrations:** project-management gains the `component=orchestration` registration (consumer `project-management-orch`, callback `sqs:project-management-orch`, queue `galaxy-eventhub-project-management-orch` + DLQ, bus rule source prefix `urn:galaxy:orchestration`) via a third deploy-time registration CR in `project-management-stack.ts` reusing the delivered registration function/provider. No change to the delivered `product-ordering` / `integration-hub` registrations or to event-hub.
- **Notifications:** unchanged; its existing `component=orchestration` registration already delivers `PlanItemAtRiskRaisedEvent` to its enabled at-risk rule.
- **Test doubles / simulators for tests:** fake product-order client returning an order resource (creationDate, requestedCompletionDate, expectedCompletionDate, productOrderItem[], productOrderItemRelationship[]); fake SSM client (valid/missing/invalid parameter + failure); fake hub publisher capturing envelopes; fake policy client (ALLOW/DENY/error); fake DynamoDB dedupe; fixed-clock harness; expected outbound HTTP to product-ordering stubbed by the existing order-client transport protocol.

### MCP and agents

No agent, AgentCore Gateway tool or model-profile change in this change. The new read fields (four dates, SLA basis + source, derived status, `atRisk`/`overdue`, `siteLeadTimeDays`, `forecastOverride`) become available to future orchestration and project-management agent tools through the existing OpenAPI-backed gateway in a later change; the override commands are ordinary REST commands a future tool can wrap. Agents continue to act only through gateway tools, never the database; no model profile names or model ids are introduced.

### UI

No route, screen or component in this change (screens belong to the portal changes that consume this contract). The contract is the normative interface carried forward: `ProjectSite.services[]`, `milestone`, and the milestone `derivedStatus` filter expose the four dates, SLA basis + source and derived status to the Project Portal site × service matrix, project views and milestone list; the `PUT`/`DELETE .../forecastOverride` commands are the forecast-override action. Live updates continue to arrive through the portal's existing event-fed path (the new `SiteStateChangeEvent` / expanded `MilestoneStateChangeEvent` feed the future AppSync Events subscription); states (loading, empty, error) and authorization (assigned-customer scoping via `readProjectData`/`manageProjectData`) remain those of the delivered portal. No delivered screen is altered by this change.

### Security and IAM

**Cedar (identity-access stack `infra/lib/identity-stack.ts`).**
- Schema (`buildCedarSchema`, reference-only, validation off): add `setProductOrderCommitmentDate: { appliesTo: { principalTypes: ['User'], resourceTypes: ['ProductOrder'] } }` under `GalaxyIdentity.actions`.
- Policy (`cedarPolicies`): `setProductOrderCommitmentDateAccess` = `permit(principal, action == GalaxyIdentity::Action::"setProductOrderCommitmentDate", resource) when { principal is User && principal.roles.contains("orderOperations") };` (admins ride the delivered `adminFullAccess` blanket: `principal is User && roles.contains("admin")`). No other principal is granted it (implicit deny → 403). Deployed as a `CfnPolicy` like the delivered role-keyed permits.

**PATCH authorization composition (`product_ordering.orders.update_product_order`).** Order of checks: authenticate (401, `tmf_handler`, handler-side JWT before dispatch) → `fields=` parse (400) → field-scoped authorization (403/503) → load (404) → state guard (409) → closed-payload validation (400 naming the key / the malformed date) → apply + audit + outbox → 200. Field presence is read from `request.json` keys before the load: if the body is a dict and contains `expectedCompletionDate`, decide `setProductOrderCommitmentDate`; if it contains any other allowlisted patchable field (`description`, `category`, `priority`, `requestedStartDate`, `requestedCompletionDate`, `place`, `relatedParty`, `billingAccount`) or contains no `expectedCompletionDate`, also decide `manageProductOrder`; if the body is not a JSON object, decide `manageProductOrder` (the existing path) then let validation return 400. A mixed patch with `expectedCompletionDate` + another field that lacks `manageProductOrder` is denied 403 (no escalation). Both decisions run before the load (an unauthorized caller learns nothing about order existence) through `galaxy_common.policy.authorize` (3 s timeout, no retry, fail closed): deny/EXPLICIT_DENY/IMPLICIT_DENY → 403 TMF `Error`, VP timeout/throttle/error → 503, both audited `denied`/`failed` by the shared helper; no state change, no audit-as-change, no event. `requestedCompletionDate` stays under `manageProductOrder`.

**Reads/commands preserved.** Orchestration reads keep `viewOrchestrationData` (a PM-role caller 403, no data in the error body); project-management reads/writes keep `readProjectData`/`manageProjectData` with the assigned-customer context (override: unassigned PM 403, no token 401, policy outage 503, before any write); the consumer/evaluator/sweeper run no Cedar step (queue/schedule is the boundary; IAM only). No callback endpoint is added or changed (no new secret, no HMAC surface). Secrets: none new; the existing M2M secret (`GALAXY_M2M_SECRET_NAME` / Secrets Manager) is read at runtime by the functions that publish or read orders; the scheduling parameter is non-secret SSM configuration. The override reason is untrusted free text: length-bounded (≤ 500), control-character-rejected at the boundary, stored, escaped by the rendering portal, never logged with PII.

**New/updated IAM (least privilege, exact ARNs, `cdk-nag` clean, tags unchanged).**
- identity-access: none beyond policy/store data.
- product-ordering: no new IAM (same role; new Cedar decision only).
- orchestration: coordinator + sweeper + evaluator-side roles get `ssm:GetParameter` on `arn:aws:ssm:<region>:<account>:parameter/galaxy/<env>/platform/scheduling-defaults` (exact ARN, no wildcard); sweeper retains plan-item alias invoke + M2M secret read and gains `PRODUCT_ORDERING_BASE_URL` (no new IAM for HTTP); seed CR role gets `ssm:GetParameter`, `ssm:PutParameter`, `ssm:DeleteParameter` on the exact parameter ARN.
- project-management: API function + consumer + new evaluator get `ssm:GetParameter` on the same exact ARN; evaluator role gets DSQL connect, M2M secret read (publisher), `ssm:GetParameter`, hub publish over HTTPS (no VP, no SQS, no idempotency table); new orchestration queue + DLQ policy allows EventBridge `sqs:SendMessage` and `grantConsumeMessages` to the consumer; no new Cedar policy for the registration (existing `projectManagementRegisterHub` covers it).

### Configuration

**SSM parameter `/galaxy/<env>/platform/scheduling-defaults`** (ADR-0039, precedent ADR-0023): JSON `{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}`, seeded create-once by a new custom resource in `orchestration-stack.ts` (`infra/lambda/orchestration-scheduling-defaults-seed`; `GetParameter` existence check, `PutParameter` without `Overwrite`, no-op on Update, `DeleteParameter` on Delete). Closed Pydantic model: `defaultLeadTimeDays` integer 1..365, `atRiskWindowDays` integer 0..365, `extra=forbid`, booleans rejected. Reader (shared helper, `galaxy_common` or a small per-service module matching `upload_policy.py`): in-memory TTL ≤ 30 s (`SCHEDULING_DEFAULTS_TTL_SECONDS`, default 30), monotonic clock; on read/parse failure serves last-known-good if cached, else the shipped defaults (14, 0), logs a warning and increments `SchedulingConfigFallbacks`. Lead time is snapshotted at plan build (`orchestration_plan.lead_time_days`) and project ensure/backfill (`project_order.lead_time_days`); the window is read live at every evaluation and read. Operator procedure (no deploy): `aws ssm put-parameter --name /galaxy/dev/platform/scheduling-defaults --type String --overwrite --value '{"defaultLeadTimeDays":21,"atRiskWindowDays":10}' --profile aws-toolkit --region us-east-2`; effective within one cache TTL for the window and after the next evaluation; lead-time changes affect only plans/orders built afterwards. Missing/invalid falls back to (14, 0).

Environment variables (added/changed): `SCHEDULING_DEFAULTS_PARAMETER` (default `/galaxy/dev/platform/scheduling-defaults`) and `SCHEDULING_DEFAULTS_TTL_SECONDS` (default `30`) on orchestration coordinator, orchestration sweeper, project-management API function, consumer and evaluator; `PRODUCT_ORDERING_BASE_URL` on orchestration sweeper (coordinator already has the product-ordering read client); `GALAXY_JEOPARDY_RISK_THRESHOLD` unchanged (sweeper). No feature flag: the model is always on; the shipped config (14 days, window 0) is the documented default. No new secret.

### Error model

| Situation | HTTP / handling | TMF `Error` code / reason |
|---|---|---|
| Unknown `fields=` attribute, unknown patch key, malformed `expectedCompletionDate`, missing `reason`, invalid `forecastDate`, reason > 500 / control chars, closed-payload violation | 400 | `400` / `InvalidInput` (message names the field) |
| Missing/invalid/expired token (all APIs) | 401 | `401` / `Unauthorized` |
| Cedar deny (PATCH `setProductOrderCommitmentDate` or `manageProductOrder`; override `manageProjectData`; plan read `viewOrchestrationData`; PM read) | 403 | `403` / `Forbidden`, no change, no event, no data in body |
| Unknown order / milestone / site service / plan item / plan | 404 | `404` / `NotFound` |
| PATCH on a non-`acknowledged`/`inProgress` order (`held`, final states, cancellation states) | 409 | `409` / `StateConflict`, order unchanged, no event |
| Verified Permissions unavailable/timeout | 503 | `503` / `PolicyServiceUnavailable` (fail closed), no change, no event |
| product-ordering read unavailable on consumer/coordinator trigger | 503 (consumer: batch item failure → redelivery → DLQ after 5; coordinator: transient → redelivery → DLQ after 5) | `503` / `DependencyUnavailable` (internal classification) |
| Downstream/projection/OCC exhausted | transient: SQS batch item failure → redelivery → DLQ after 5, operator redrive; sweeper/evaluator absorb and retry next pass | n/a to caller |
| Malformed envelope, unknown event type/source, poison message | consumer/coordinator: log + ack (permanent), no partial write, no event | n/a |
| Duplicate override submission under same `Idempotency-Key` | 200 original result | n/a |
| Duplicate event delivery | deduped, no effect | n/a |

Downstream errors map into TMF errors only on the sync API surface: the override command and PATCH never call downstream systems in-request (DSQL only; authorization via VP → 503). Consumer/coordinator downstream failures never surface as API errors; they become redelivery then DLQ, and DLQ redrive is the operator path. Idempotency replay returns the original status and body; a failed command does not consume its key.

### Test design hooks

- **Shared fixture set (ADR-0040):** `packages/py-common/src/galaxy_common/fixtures/scheduling_cases.json` loaded by `galaxy_common.testing.scheduling_cases()`; both service suites iterate the same cases — SLA basis/fallback, strict default At-Risk (window 0), configured 10-day window (and reset to 0), Overdue-never-At-Risk, final-state and cancelled exclusion, plan-item derived-status precedence, project derived-status precedence, site lead time over `reliesOn`/`dependsOn` (independent = 14, chain = 28), early/late completion, dependent-product forecast, override precedence/clear, `notApplicable` for failed/skipped/compensated/cancelled, `rolled_over` continues.
- **Fixed clock:** every derivation helper takes `now`; tests pass fixed UTC instants (2027-01-15 acceptance, 2027-02-20 basis, 2027-02-21 overdue boundary). The sweeper/evaluator expose a clock injector (or `galaxy_common.testing` freeze helper) so evaluation runs at a chosen instant.
- **Seed data:** orchestration fixtures insert `orchestration_plan` (`acceptance_date`, `lead_time_days`, `product_dependencies`) + `orchestration_plan_item` rows (requested/committed/forecast/actual, states, `depends_on`, `product_order_item_id`); project fixtures insert `project_order` (state, requested/expected completion, snapshot), `project_order_item`, `project_milestone`, `project_site`; fixtures for a multi-site order and a dependent-product pair (A→B) plus an independent C.
- **Fakes/controls:** fake product-order client (`get_order` returns the fixture order; 404/503 paths injectable); fake SSM (`GetParameter` returns valid/missing/invalid JSON or raises); fake hub publisher capturing envelopes (assert exactly one per transition, `orderid`/`correlationid` populated, no event on unchanged/redelivered/rejected); fake policy client (ALLOW / IMPLICIT_DENY / error → 403/503); fake DynamoDB dedupe (claim/skip); fake DP idempotency store; local PostgreSQL (DSQL subset) for integration tests and the durable local runner for `complete-item` replay tests; the dev DSQL cluster as source of truth for SQL.
- **Simulator controls:** none required (no simulator touched).
- **Traceability:** every scenario of `specs/orchestration/spec.md`, `specs/project-management/spec.md` and `specs/product-ordering/spec.md` maps to at least one automated test in `factory/test-report.md`; contract tests validate emitted payloads against the AsyncAPI body schemas and Schemathesis exercises the PATCH and override commands; authorization tests cover 200/401/403/503 on PATCH, override and (403/401) plan read; CDK assertions cover the exact SSM ARN grants, the new queue/DLQ/ESM/registration, us-east-2, no VPC/NAT, no hourly-charged resource, `cdk-nag` clean; `pytest`/`mypy --strict` coverage ≥ 80 % on changed packages; `npx openspec validate add-four-date-model --strict`.

**HLD question resolution map.** Q1 DDL/migrations → *Data model*; Q2 shared module → *Workflows* (API + rules) / *Test design hooks*; Q3 event payloads & contract edits → *Contracts* + contract files; Q4 coordinator transaction composition → *Workflows*; Q5 jeopardy sources & sweeper rules → *Workflows* (rules + sweeper); Q6 sweeper/evaluator details → *Workflows*; Q7 scheduling parameter wiring → *Configuration*; Q8 Cedar policy text & PATCH authorization → *Security and IAM* / *Error model*; Q9 PM consumer branch & registration → *Workflows* + *Integration* / *Handlers*; Q10 PM override command → *Workflows* / *Contracts* / *Handlers* / *Security and IAM*; Q11 read computation vs persisted columns → *Workflows* (rules) + *Handlers* (read handlers; reads recompute derived status/effective forecast, persisted columns back the milestone `derivedStatus` filter and transitions); Q12 observability → *Workflows* (metrics/logs) + *Handlers*; Q13 test doubles & traceability → *Test design hooks*.

## ADR references

- [ADR-0039](../../../docs/adr/0039-shared-scheduling-defaults-ssm-parameter.md) — scheduling defaults (default lead time, at-risk window) as one shared runtime SSM parameter.
- [ADR-0040](../../../docs/adr/0040-shared-four-date-derivation-rules.md) — one shared pure derivation module for four-date and derived-status rules.
- [ADR-0041](../../../docs/adr/0041-dedicated-cedar-action-for-committed-date.md) — dedicated Cedar action for setting the product order's committed date.
- [ADR-0042](../../../docs/adr/0042-per-component-scheduled-derived-date-evaluation.md) — scheduled derived-date evaluation owned per component.
- [ADR-0043](../../../docs/adr/0043-jeopardy-as-or-of-reason-sources.md) — plan-item jeopardy as the OR of persisted reason sources.
