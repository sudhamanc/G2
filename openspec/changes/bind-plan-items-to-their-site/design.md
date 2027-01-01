# Design — bind-plan-items-to-their-site

## Context

See `proposal.md` › Why and `specs/orchestration/spec.md` for motivation and the five
added requirements. The repository facts this design must respect were verified on
2027-01-01 at base revision `8e2f56b6`:

- **The expansion gives a site only to fan-out members.** `expand()` gives an instance of
  a non-group step `site_id=None` and a fan-out member its branch site
  (`packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/expand.py:120-128, 158-162,
  171-178`); `validate_sample` runs on every sample, so every site passed to the expander
  matches `^[A-Za-z0-9._-]{1,64}$` and a sample carries at most 100 distinct sites
  (`:39-41`). The expander is shared with the `service-catalog` dry-run preview
  (ADR-0006 decision 2).
- **Both insert paths copy the expander's site.** `plan_builder._expand_item` expands each
  service order item with `Sample.of(sites_of(soi))` and `insert_item` stores
  `site_id=prepared_item.item.site_id` (`services/orchestration/src/orchestration/plan_builder.py:206-217,
  414-432, 753-763`); the amendment path expands added service order items the same way
  and stores `site_id=plan_item.site_id` (`commands.py:1050-1072, 1195-1219`). So every
  ordinary item of a single-site service order item is stored without a site.
- **`sites_of` is the site source.** It reads the service order item's `service.place[]`,
  taking `id` or `code`, de-duplicated and order-preserving (`plan_builder.py:206-217`).
  Service ordering emits one place per per-site decomposition item.
- **Every observable surface already reads the stored column.** Job reads emit `siteId`
  when the row has one and the collection is filterable by `siteId`
  (`reads.py:583-584, 821, 872`; `siteId` is in the `fields=` allow-list at `:136`). The
  plan-item events that declare `siteId` emit it when the row has one
  (`events.py:191-192, 307-308, 338-339`). The manual task is created with the item's
  site (`item_execution.py:1007-1018`; read at `manual_tasks.py:207-208`). The call-step
  payload carries the item's site (`item_execution.py:421-425`:
  `{"serviceOrderItemId", "siteId": item.get("site_id"), "serviceCharacteristic"}` — the
  key is always present, its value may be null).
- **The stored site is never written after creation.** In-place amendment refreshes only
  `input_fingerprint` and `input_values` (`item_execution.py:836-871`); no `UPDATE`
  touches `site_id` (`repository.py:562` is the amend column map).
- **A missing site fails at the vendor, not at the hub.** The hub returns a target's
  failure unchanged (`services/integration-hub/src/integration_hub/invoke.py:332-334`);
  `target-4xx` is non-retryable (`integration_hub/domain.py:44, 57-63`), and the durable
  execution takes a non-retryable failure straight to `_handle_fallout`
  (`item_execution.py:1848-1941`), which writes item `fallout`, one open fallout task and
  `PlanItemFalloutEvent` in one transaction and waits for an operator. Cosmos and OSO
  require a non-empty `siteRef` and answer 400 `siteRef is required`
  (`contracts/openapi/simulators/cosmos.yaml:1117, 1132`).
- **Contracts are description-only here.** `Job.siteId` and `ManualTask.siteId` say "the
  site for per-site fan-out items" (`contracts/openapi/orchestration.yaml:1932, 2213`);
  `siteId` in `PlanItemStateChangeEventBody` (`asyncapi:1412-1449`),
  `PlanItemDateChangeEventBody` (`:1616-1643`) and `PlanItemAtRiskEventBody` (`:1674-1701`,
  the shared body of raised and cleared) carries the same description. The fallout,
  jeopardy, milestone and plan-level bodies declare no `siteId`
  (`:1356, 1389, 1473, 1531, 1587`).
- **`processFlowSpecification` is optional and absent.** The contract marks it optional
  (`openapi:1815`) and `reads.plan_to_resource` (`reads.py:632-673`) does not emit it;
  `scripts/demo-walking-skeleton.py:2934-2936` asserts it and fails.
- **Data and limits.** `orchestration_plan_item.site_id` and
  `orchestration_manual_task.site_id` are existing typed columns (no DDL change). A plan
  build is one OCC-guarded DSQL transaction (`plan_builder.py:711-835`); an amendment is
  one revision transaction with a compare-and-set on `last_applied_revision_ref`
  (`commands.py:1166-1193`). The durable step idempotency key is
  `<planItemId>-a<attempt>`.

Constraints: AGENTS.md §2.2 (a plan item's facts are stored; orders outlive 12 months),
§5 (stack, no new dependency), §7 (us-east-2, no VPC, Free-plan, no always-on charge),
§8.4 (typed columns, no `jsonb` filtering, no DDL needed).

## Goals / Non-Goals

**Goals (design-level)**

- Bind the site at item creation with one pure rule, applied at both insert paths, so
  build and amendment-added items cannot drift; the value comes only from the order
  (`service.place`) and a fan-out branch, never invented.
- Write the stored site once and never rewrite it: an amendment neither sets nor clears
  an existing item's site; stored plans get no back-fill.
- Reach the nine observable surfaces (job read, `siteId` filter, the four site-declaring
  events, manual task, outbound work payload, and — through the hub mapping — the
  vendor's `siteRef`) with no new read, event, mapping, projection or UI code.
- Keep the dry-run preview and the shared expander unchanged; keep `processFlowSpecification`
  absent and correct the demo instead.
- State measurable budgets, trust boundaries, failure recovery and the questions the
  technical designer must answer, all inside AGENTS.md §2/§5/§7.

**Non-Goals**

- No contract schema, operation, event name, channel, DDL, index, migration, mapping or
  simulator change; no new AWS resource, IAM permission, secret or dependency.
- No site for an item whose service order item names several sites or none; no inferred,
  default or first-place site.
- No back-fill or rewrite of plans stored by the first live run; no `processFlowSpecification`
  value; no UI, agent, MCP tool or dry-run change.

## Decisions

- **D1 — One site-binding rule, in orchestration, after expansion.** For an expanded item
  with fan-out branch site `b` of service order item `soi`: `b` when the item is a branch
  member (`b is not None`); else the sole entry of `sites_of(soi)` when that de-duplicated
  list has exactly one entry; else `None`. Applied by one pure helper in
  `plan_builder` and called from both insert paths (`build_plan_for_service_order` and
  `apply_amendment`'s additions), before the transaction. *Rejected:* deriving the site at
  read or execution time from the current service order (would change after an amendment
  and query upstream on every read); changing `expand()` to give every item the sample
  site (changes the dry-run preview, which the spec forbids, and makes the pure expander
  order-dependent); inferring a site for several/none. **ADR-0053**.
- **D2 — The recorded site is immutable for the item's lifetime.** It is written only by
  the two insert paths. Amendment-added items bind by the rule; an item that already
  exists keeps the site recorded at its creation (the in-place amend leg refreshes
  `input_fingerprint`/`input_values`, never `site_id`); duplicate build triggers and
  duplicate revision notifications return the original result and write nothing. No
  back-fill of stored rows. *Rejected:* recomputing on amend; a back-fill migration or
  sweep. **ADR-0053**.
- **D3 — No new consumer-side code.** Job reads, the `siteId` filter, the four
  site-declaring events, the manual task and the call payload already emit the stored
  column (Context); the hub's `cosmos`/`oso` request mappings already render
  `payload.siteId` into `siteRef` (proposal A3, no mapping change). The change is the
  write plus description text. *Rejected:* adding `siteId` to the fallout, jeopardy,
  milestone and plan-level events (contract change outside the row, A5); a new projection;
  a mapping edit.
- **D4 — The dry run and the shared expander stay unchanged.** The site binding is an
  order-binding fact on the plan item, not a pattern-expansion fact; preview and plan
  still expand the same function (ADR-0006 decision 2 is qualified for the site field
  only, ADR-0053). *Rejected:* widening `Sample`/`expand` so a single-site sample sets
  the site on non-fan-out items (would change the preview the spec pins to `siteId` null).
- **D5 — No-site is not an error at build or amendment.** Such an item is stored without
  a site and executed; the refusal surfaces at the system that requires one and becomes
  fallout through the delivered non-retryable path (`target-4xx`). No placeholder site, no
  auto-skip. *Rejected:* refusing to build or amend the plan (the spec builds it);
  inventing a default.
- **D6 — Duplicates and idempotency stay as delivered.** The `UNIQUE (service_order_id)`
  plan backstop plus pre-check, the revision compare-and-set, and the step idempotency key
  `<planItemId>-a<attempt>` are unchanged; no new idempotency store or key. *Rejected:*
  re-deriving sites on a duplicate trigger (would rewrite stored rows).
- **D7 — `processFlowSpecification` stays absent.** No service change; the demo script and
  the tests and docs that mirror it are corrected (proposal A4). *Rejected:* fabricating
  a value.
- **D8 — Release only, no infrastructure.** No CDK change, no DDL, no migration, no index,
  no secret. The deploy of this change releases the simulator settings fix already on main
  (`6c858055`) and the demo registration fix (proposal A6). Contract edits are
  description-only; regenerating `packages/api-clients/src/generated/orchestration.ts` for
  comment parity is outside row 10's writes (proposal A7).

## Risks / Trade-offs

- **[An item whose service order item names several sites or none stays without a site
  and fails at Cosmos/OSO on every attempt]** → it fails visibly into fallout (not
  silent); choosing or splitting a site is a later change (proposal › Out of scope).
- **[The hub payload keeps `siteId` with a null value, so a literal reading of "carries no
  `siteId`" could fail a test]** → tests assert the observable result the delta's scenario
  pins: no usable `siteRef` reaches the vendor, the vendor answers 400, the item becomes
  fallout (spec-validator ADV-2 noted; wording only).
- **[An item amended in place keeps the site recorded at creation even when a revision
  changes the service order item's `place`]** → required by the spec; the change is
  recorded in the existing `revisionAmended` audit old/new `input_values` (`siteId`), not
  on the item row.
- **[A single-site service order item under a pattern with a fan-out group: the join item
  now records the single site, while the dry-run preview still shows null on it]** →
  accepted by D4 and the spec ("the dry-run preview does not change"); the preview and
  the plan agree on structure, not on the bound site.
- **[Duplicate `place` entries naming the same site count as one site because `sites_of`
  de-duplicates; a service order item naming `site-a` twice records `site-a`]** →
  consistent with the delivered sample semantics; a unit test pins it.
- **[Plans stored by the first live run keep NULL sites]** → no back-fill (A9); the demo
  creates fresh run-suffixed artifacts each run.
- **[The description-only contract edit leaves generated-client comments stale]** →
  proposal A7; no behaviour depends on the comments; director decides the write scope.
- **[A no-site refusal that the simulator accepts (a system that does not require a site)
  would let the item complete without a site]** → the rule still stores no site and the
  request carries none; this is correct — the change never invents one.

## Migration Plan

1. **No data migration, no schema change, no infrastructure change.** The orchestration
   service is redeployed with the new binding; the deploy also releases the simulator
   settings fix (`6c858055`) and the demo registration fix that are already on main
   (proposal A6). Plans and items already stored are not touched.
2. **Configuration (operator, after the deploy):** run
   `AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py` against dev; it
   builds fresh run-suffixed catalog/pattern/rule artifacts and a new three-site order
   whose 12 items must record `site-a`, `site-b` and `site-c`; Cosmos and OSO accept the
   work and the order completes (fallout retry leg included).
3. **Rollback:** redeploy the previous orchestration build. Plan items written under the
   new rule keep their `site_id` values as data (no schema to reverse); plans built before
   the change are unaffected. Nothing in AWS is provisioned by this change, so there is no
   resource to tear down.

## Open Questions

- Whether the director has the generated client
  `packages/api-clients/src/generated/orchestration.ts` regenerated for comment parity
  (proposal A7) — deferrable, no behaviour depends on it.
- Whether the demo's new site assertions read the plan's embedded jobs or the `GET /job`
  collection — the detailed design decides; both stay within the row 9 request budget.

## High-level design

### Component view

Green = new by this change; yellow = changed by this change; blue = existing, consumed or
observed unchanged; grey = existing and untouched.

```mermaid
flowchart LR
  subgraph intake["Order intake (existing, unchanged)"]
    cpq["CPQ simulator (EXISTING)"]
    po["product-ordering (EXISTING)"]
    so["service-ordering (EXISTING: service.place per per-site item)"]
    sc["service-catalog (EXISTING: pattern, dry-run preview unchanged)"]
  end
  subgraph orch["orchestration, us-east-2"]
    helper["bind_item_site helper (NEW, pure)"]
    pb["plan builder (CHANGED: binds item site at insert)"]
    am["amendment item additions (CHANGED: binds added item site)"]
    coord["plan coordinator (EXISTING, unchanged)"]
    exe["plan-item durable execution (EXISTING, unchanged)"]
    rd["job and plan reads (EXISTING, unchanged)"]
    ev["plan-item event builders (EXISTING, unchanged)"]
    mt["manual task creation (EXISTING, unchanged)"]
  end
  subgraph bus["Messaging (existing, unchanged)"]
    eb["EventBridge bus galaxy-events"]
    sq["SQS delivery queues and DLQs"]
  end
  subgraph south["Southbound (existing, unchanged)"]
    ih["integration-hub (EXISTING: invoke and JSONata mappings)"]
    cos["Cosmos simulator (EXISTING: requires siteRef)"]
    oso["OSO simulator (EXISTING: requires siteRef)"]
  end
  subgraph cons["Consumers (existing, unchanged)"]
    pm["project-management"]
    ui["Studio and Project Portal projections"]
  end
  subgraph data["Data (existing, no schema change)"]
    dsql[("Aurora DSQL: orchestration_plan_item.site_id, orchestration_manual_task.site_id")]
    ddb[("DynamoDB: callback correlation, idempotency")]
    sm[("Secrets Manager")]
  end
  subgraph change["Change surface (tests, contracts, demo)"]
    tests["service, contract, integration, security tests (NEW)"]
    demo["scripts/demo-walking-skeleton.py (CHANGED: site and plan checks)"]
    con["Job, ManualTask and event descriptions (CHANGED, text only)"]
  end
  cpq --> po
  po --> eb
  so --> eb
  sc --> pb
  sc --> am
  so --> pb
  so --> am
  eb --> sq
  sq --> coord
  coord --> pb
  coord --> am
  coord --> exe
  pb --> helper
  am --> helper
  pb --> dsql
  am --> dsql
  pb --> ev
  exe --> ih
  ih --> cos
  ih --> oso
  cos --> ih
  oso --> ih
  ih --> ddb
  ih --> sm
  exe --> dsql
  exe --> mt
  mt --> dsql
  ev --> eb
  eb --> sq
  sq --> pm
  sq --> ui
  rd --> dsql
  rd --> ui
  demo --> rd
  tests --> pb
  tests --> am
  classDef new fill:#d2f5d6,stroke:#2e7d32
  classDef changed fill:#fff4cc,stroke:#b26a00
  classDef existing fill:#f3f3f3,stroke:#666
  class helper,tests new
  class pb,am,demo,con changed
  class cpq,po,so,sc,coord,exe,rd,ev,mt,eb,sq,ih,cos,oso,pm,ui,dsql,ddb,sm existing
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability (spec folder) | Change type |
|---|---|---|---|---|
| `orchestration` — plan builder | Bind every item's site after expansion (branch site, else the single site of its service order item) and insert it in the one plan-build transaction | TMF701 `processFlow`, `job`; TMF641 read of `serviceOrderItem.service.place` | `orchestration` | **changed** |
| `orchestration` — amendment additions | Apply the same rule to items added by an accepted revision; leave existing items' recorded sites untouched | TMF701 `processFlow/{id}` amendment (`POST /processFlow/{id}/amendment`), `orchestration_plan_revision` | `orchestration` | **changed** |
| `orchestration` — reads, events, manual tasks, durable execution | Consume the stored column unchanged: job `siteId` and the `siteId` filter, the four site-declaring plan-item events, the manual task's `siteId`, the call payload's `siteId` | TMF701 `GET /job`, `GET /job/{id}`, `GET /processFlow/{id}/job`, `GET /processFlow/{id}`; TMF688 event payloads (`PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`, `PlanItemAtRiskRaisedEvent`, `PlanItemAtRiskClearedEvent`) | `orchestration` | unchanged (now receives a value) |
| `service-ordering` | Source of the site: `service.place[]` on each per-site service order item | TMF641 `serviceOrder` | `service-ordering` | consumed, unchanged |
| `service-catalog` | Published pattern resolution for build and amendment; dry-run preview unchanged (`siteId` null outside a fan-out group) | TMF633 `serviceSpecification`, `fulfillmentPattern` (`dryRun`) | `service-catalog`, `fulfillment-patterns` | consumed, unchanged |
| `integration-hub` | Carries `payload.siteId` through the registered `cosmos`/`oso` request mappings to the vendor's `siteRef`; returns the vendor's 400 as a non-retryable `target-4xx` | southbound TMF652/TMF640 where supported; `POST /invoke` | `integration-hub` | consumed, unchanged |
| `simulators` (cosmos, oso) | Require a non-empty `siteRef`; refuse a request without it with 400 `siteRef is required` | vendor `/v1/workOrders`, `/v1/provisioningJobs` | `simulators` | consumed, unchanged |
| `product-ordering` | Publishes the revision notification that drives the amendment diff | TMF622 `productOrder` (+ `ProductOrderAttributeValueChangeEvent`) | `product-ordering` | consumed, unchanged |
| `project-management` | Consumes the plan-item and jeopardy events with the item's `siteId` | TMF701/TMF697/TMF646 shapes + `customerProject`, `projectSite`, `milestone` | `project-management` | consumed, unchanged |
| `event-hub` | Delivers the existing events and queues; no new subscription or channel | TMF688 `hub` | `event-hub` | consumed, unchanged |
| `identity-access` | Unchanged Cedar actions `viewOrchestrationData` / `orchestrationCommand` | TMF672; Verified Permissions | `identity-access` | consumed, unchanged |
| `apps/studio`, `apps/project-portal` | Show `siteId` where the API already returns it; no change | reads orchestration / project-management APIs | `studio`, `project-portal` | unchanged |
| `contracts/openapi/orchestration.yaml`, `contracts/asyncapi/orchestration.yaml` | Widen the `siteId` descriptions of `Job`, `ManualTask` and the three event bodies | TMF701 `Job`, `ManualTask`; the four plan-item events | — | **changed (text only)** |
| `scripts/demo-walking-skeleton.py` | Assert the plan's carried attributes (state, 12 items with sites, pattern version, states) and drop the `processFlowSpecification` assertion | TMF701 `GET /processFlow/{id}`, `GET /job` | not a component (demo harness) | **changed** |

### Key flows

#### Flow 1 — Sync path: plan-building trigger and the site rule

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller (Studio operator or API client)
    participant R as Orchestration router (EXISTING)
    participant PB as Plan builder + bind_item_site (CHANGED)
    participant SO as Service ordering (EXISTING)
    participant SC as Service catalog (EXISTING)
    participant DB as Aurora DSQL (EXISTING)
    participant BUS as Outbox and EventBridge (EXISTING)
    C->>R: POST /planBuildingTrigger serviceOrderId with Idempotency-Key
    R->>PB: build_plan_for_service_order (shared with the coordinator)
    PB->>SO: GET service order
    SO-->>PB: 3 serviceOrderItem, each with service.place naming one site (site-a, site-b, site-c)
    PB->>SC: resolve published pattern version
    SC-->>PB: pattern with steps pilot-check, cosmos-activate, oso-activate, service-live (no fan-out group)
    PB->>PB: expand each service order item with Sample.of(sites_of(soi))
    Note over PB: bind_item_site takes the branch site when the item is a fan-out member,<br/>else the sole site of its service order item, else none
    PB->>DB: one transaction: plan, 12 items with site_id, plan-create outbox row
    DB-->>PB: plan and items
    PB->>BUS: publish OrchestrationPlanCreateEvent post-commit
    R-->>C: 201 ProcessFlow with embedded jobs carrying siteId
    C->>R: GET /job?siteId=site-a
    R->>DB: existing siteId predicate on the stored column
    DB-->>R: 4 jobs of site-a
    R-->>C: 200, X-Total-Count 4, X-Result-Count 4, each job siteId site-a
```

#### Flow 2 — Async path: event-driven build, coordinator and durable item execution

```mermaid
sequenceDiagram
    autonumber
    participant SO as Service ordering (EXISTING)
    participant EB as EventBridge bus and SQS queue (EXISTING)
    participant CO as Plan coordinator (EXISTING)
    participant PB as Plan builder + bind_item_site (CHANGED)
    participant EX as Plan-item durable execution (EXISTING)
    participant IH as Integration hub (EXISTING)
    participant SIM as Cosmos or OSO simulator (EXISTING)
    participant PM as Project management (EXISTING)
    SO->>EB: ServiceOrderCreateEvent (outbox, component=service-ordering)
    EB->>CO: SQS delivery to the orchestration queue
    CO->>PB: build plan for the service order (shared handler, idempotent)
    PB->>PB: expand and bind the site of every item
    PB-->>CO: plan of 12 items recording site-a, site-b, site-c
    CO->>EX: async invoke ready items with execution name planItemId-g1-a1
    EX->>EX: load-context reads item.site_id
    EX->>IH: POST /invoke payload with serviceOrderItemId, siteId site-a, serviceCharacteristic
    IH->>SIM: mapped work request with siteRef site-a and X-Api-Key
    SIM-->>IH: 201 work reference with siteRef site-a
    IH-->>EX: accepted with externalRef
    EX->>IH: wait_for_callback (timeout = jeopardyAfter)
    SIM->>IH: signed callback POST /callbacks/cosmos (HMAC-SHA256)
    IH->>EX: completes the durable wait
    EX->>CO: PlanItemCompleted (outbox)
    CO->>EB: PlanItemStateChangeEvent carrying siteId site-a, order roll-up events
    EB->>PM: component=orchestration delivery, milestone jeopardy and state
    CO->>EX: start dependent items as their dependencies complete
```

#### Flow 3 — Amendment path: added items bind by the rule, existing items are not rewritten

```mermaid
sequenceDiagram
    autonumber
    participant PO as Product ordering (EXISTING)
    participant EB as Event bus and SQS (EXISTING)
    participant CO as Plan coordinator (EXISTING)
    participant AM as Amendment diff + item additions (CHANGED)
    participant DB as Aurora DSQL (EXISTING)
    participant C as Caller (sync amendment command)
    PO->>EB: ProductOrderAttributeValueChangeEvent (revision)
    EB->>CO: SQS delivery (component=product-ordering)
    CO->>AM: apply_amendment planId, revisionRef
    AM->>AM: load plan, items, current service order
    AM->>AM: diff: unchanged items untouched, changed pre-PONR items amended in place
    AM->>AM: expand added service order items, bind_item_site per added item (site-d)
    AM->>DB: one revision transaction, CAS revisionRef, generation increment, added items with site_id, revision row, outbox
    DB-->>AM: committed
    AM-->>CO: applied
    C->>AM: POST /processFlow/id/amendment with the same revisionRef
    AM->>AM: revision_already_applied
    AM-->>C: original result, no second diff, added items keep site-d
    Note over AM,DB: an in-place amend refreshes input_fingerprint and input_values only, never site_id
    CO->>EB: revision applied events (PlanItemDateChangeEvent and At-Risk carry the item's site)
```

#### Flow 4 — Failure path: no-site item refused by the system, fallout and operator action

```mermaid
sequenceDiagram
    autonumber
    participant EX as Plan-item durable execution (EXISTING)
    participant IH as Integration hub (EXISTING)
    participant SIM as Cosmos simulator (EXISTING)
    participant DB as Aurora DSQL (EXISTING)
    participant EB as Event bus and SQS (EXISTING)
    participant CO as Plan coordinator and commands (EXISTING)
    participant OP as Operator in Studio (EXISTING)
    Note over EX: item of a service order item naming several sites, site_id NULL, nothing invented
    EX->>IH: POST /invoke payload with serviceOrderItemId, siteId null, serviceCharacteristic
    IH->>SIM: mapped work request without a usable siteRef
    SIM-->>IH: 400 InvalidInput reason siteRef is required
    IH-->>EX: failed with error target-4xx, retryable false
    EX->>DB: one transaction: item fallout, one open fallout task, PlanItemFalloutEvent outbox row
    EX->>EB: PlanItemFalloutEvent (carries no siteId)
    EX->>EX: waits on the operator control callback
    EB->>CO: self delivery (component=orchestration)
    OP->>CO: POST /falloutTask/id/actions retry with Idempotency-Key
    CO->>EX: retry control callback, attempt 2, new idempotency key
    EX->>IH: POST /invoke with siteId null again
    IH->>SIM: mapped work request without a usable siteRef
    SIM-->>IH: 400 InvalidInput
    IH-->>EX: failed with error target-4xx, retryable false
    EX->>DB: fallout again, one open fallout task
    OP->>CO: POST /falloutTask/id/actions compensate (pre-PONR, empty saga ends the item cancelled)
```

#### Flow 5 — Duplicate and no-rewrite path

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller or event bus (EXISTING)
    participant CO as Plan coordinator or router (EXISTING)
    participant PB as Plan builder or amendment (CHANGED)
    participant DB as Aurora DSQL (EXISTING)
    C->>CO: ServiceOrderCreateEvent redelivered, or POST /planBuildingTrigger resubmitted
    CO->>PB: build plan for the service order
    PB->>DB: pre-check existing plan, or insert that hits UNIQUE service_order_id
    DB-->>PB: original plan and items
    PB-->>CO: original plan, created false, no write, no event
    CO-->>C: original ProcessFlow with the items still stored without a site
    Note over PB,DB: no back-fill, no second plan, no second event, no site recomputed
```

#### Flow 6 — Dry-run preview stays unchanged (service catalog)

```mermaid
sequenceDiagram
    autonumber
    participant D as Service designer (browser)
    participant SC as Service catalog (EXISTING)
    participant EX as expand() in galaxy_fulfillment_dsl (EXISTING, unchanged)
    D->>SC: POST fulfillmentPattern/id/dryRun with sample naming site-a
    SC->>EX: expand pattern with Sample.of([site-a])
    EX-->>SC: one preview item per step, siteId null outside a fan-out group
    SC-->>D: 200 preview with siteId null on every non-fan-out item
    D->>SC: dry run with sample naming site-A, site-B, site-C
    SC->>EX: expand pattern with the three-site sample
    EX-->>SC: one item per site for the repeated fan-out step, each with its site
    SC-->>D: 200 preview with per-site items
```

### Events and interfaces

No event, channel, operation or envelope is added, removed or renamed. The four
site-declaring plan-item events carry `siteId` when the item row has one and omit the
attribute when it does not; the other orchestration events are unchanged (proposal A5).

**Produced by `orchestration`** (`type = galaxy.orchestration.<EventType>`, `source =
urn:galaxy:orchestration`, `subject` = item or plan id, extensions `orderid` and
`correlationid`; `siteId` sits on the TMF payload object, `data.event.planItem.siteId`):

| CloudEvents `type` | Producer | Consumers (delivered registration) | Purpose in this change | Carries `siteId` |
|---|---|---|---|---|
| `galaxy.orchestration.PlanItemStateChangeEvent` | orchestration | coordinator (`component=orchestration` self queue), project-management, Studio projection | item state transitions, dependents advance, projections | yes, when the item has a site (builder unchanged, `events.py:191-192`) |
| `galaxy.orchestration.PlanItemDateChangeEvent` | orchestration | project-management, Studio projection | date changes of an item (incl. amendment-adds) | yes, when the item has a site (`events.py:307-308`) |
| `galaxy.orchestration.PlanItemAtRiskRaisedEvent`, `galaxy.orchestration.PlanItemAtRiskClearedEvent` | orchestration | project-management, Studio projection | At-Risk raise/clear | yes, when the item has a site (shared body, `events.py:338-339`) |
| `galaxy.orchestration.PlanItemFalloutEvent` | orchestration | coordinator roll-up, Studio fallout projection, project-management | item fallout and fallout task | no (unchanged, `events.py:205-234`) |
| `galaxy.orchestration.PlanJeopardyRaisedEvent`, `galaxy.orchestration.PlanJeopardyClearedEvent` | orchestration | project-management (milestone jeopardy) | item/milestone jeopardy | no (unchanged) |
| `galaxy.orchestration.PlanMilestoneReachedEvent` | orchestration | project-management, Studio projection | named milestone reached | no (unchanged) |
| `galaxy.orchestration.OrchestrationPlanCreateEvent`, `galaxy.orchestration.OrchestrationPlanStateChangeEvent` | orchestration | coordinator, Studio plan projection | plan created / state change | no (unchanged) |

**Consumed by `orchestration`:**

| CloudEvents `type` | Producer | Consumer registration | Purpose in this change |
|---|---|---|---|
| `galaxy.service-ordering.ServiceOrderCreateEvent` | service-ordering | coordinator (`component=service-ordering`) | triggers plan build, which now binds each item's site |
| `galaxy.service-ordering.CancelServiceOrderCreateEvent` | service-ordering | coordinator | cancellation (unchanged; PONR rules) |
| `galaxy.product-ordering.ProductOrderCreateEvent` | product-ordering | coordinator (`component=product-ordering`) | revision branch that leads to the amendment |
| `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` | product-ordering | coordinator | revision notification; the diff adds items that bind their site |
| `galaxy.orchestration.PlanItemStateChangeEvent`, `galaxy.orchestration.PlanItemFalloutEvent` | orchestration (self) | coordinator (`component=orchestration`) | advance dependents, roll-up, fallout actions |

**Interfaces consumed (unchanged):** TMF701 `GET /processFlow/{id}`,
`GET /processFlow/{id}/job`, `GET /job`, `GET /job/{id}` (`siteId` filter on the two
collections), `POST /planBuildingTrigger`, `POST /processFlow/{id}/amendment`,
`POST /falloutTask/{id}/actions`, `GET /manualTask`, `GET /manualTask/{id}`; TMF641
`GET` of the service order from service-ordering; TMF633 published pattern resolution from
service-catalog (`dryRun` for the unchanged preview); integration-hub
`POST /invoke` and its `callback` receiver; simulator `cosmos`/`oso` vendor APIs.

**Contracts touched (description-only):** `contracts/openapi/orchestration.yaml`
(`Job.siteId` line 1932, `ManualTask.siteId` line 2213) and
`contracts/asyncapi/orchestration.yaml` (`PlanItemStateChangeEventBody` line 1449,
`PlanItemDateChangeEventBody` line 1643, `PlanItemAtRiskEventBody` line 1701). Text widens
from "the site for per-site fan-out items" to the site the item's work is for. No schema
type, requiredness, enum, maxLength or example change.

### Data ownership

| Data | Owner | Store | Read / written in this change |
|---|---|---|---|
| Plan item's recorded site (`orchestration_plan_item.site_id`) | orchestration (bound at item creation; immutable afterwards) | Aurora DSQL (existing typed column) | **written** by the plan builder and the amendment-add insert; read by job reads, the `siteId` filter, the event builders, manual-task creation and `load-context` |
| Manual task's site (`orchestration_manual_task.site_id`) | orchestration | Aurora DSQL | copied from the item at task creation (unchanged code reads the item's new value) |
| Plan, items, dependencies, states, PONR, revision rows | orchestration | Aurora DSQL | unchanged writes; the site is written in the same transaction as the item |
| Outbound work request payload (`siteId` → mapped `siteRef`) | orchestration (payload) → integration-hub (mapping, request) | request in flight; simulator work record stores `siteRef` | payload built from the stored column at `load-context`; no new field |
| Event payloads (`planItem.siteId`) | orchestration | EventBridge + SQS (delivery) | built from the stored column; no change to the builders |
| Service order item's site (`serviceOrderItem.service.place`) | service-ordering (with product-ordering/CPQ upstream) | service-ordering DSQL | **source** read by orchestration; never modified |
| Customer project, sites, milestones, site services | project-management | DSQL projections fed by events | consumer of the item events; unchanged |
| Job, plan, fallout, manual-task read models | orchestration | served from the plan tables at read time (`reads.py`) | derived: every `siteId` on a read is the stored column, recomputed derived dates are unchanged |
| Callback correlation, idempotency records | shared DynamoDB | DynamoDB | unchanged |

**Derived views (read models):** `Job.siteId` and the `siteId` filter (stored column),
the plan-item events' `siteId` (stored column), the manual task's `siteId` (copied once),
the hub's `siteRef` (JSONata over the payload's `siteId`), the Studio plan graph, fallout
queue and the Portal project/site views (existing projections). No new projection or
materialised view is created; a stored site is never derived from a later order state.

### Integration

| System | Transport | Authentication | Simulator / test double behaviour |
|---|---|---|---|
| orchestration → service-ordering (service order read, `service.place`) | HTTPS REST sync, internal API | orchestration component identity / forwarded caller token (delivered) | fake upstream service order in `services/orchestration/tests` (`upstream` fixture) returns per-site `serviceOrderItem`s, including multi-site and no-site items |
| orchestration → service-catalog (pattern resolution) | HTTPS REST sync | orchestration component identity (delivered) | fake catalog client returning a published pattern (no fan-out group, and a fan-out group variant) |
| orchestration → integration-hub (`POST /invoke`) | HTTPS REST sync, 20 s read budget, no in-request retry | hub M2M bearer + platform `invoke` contract | fake hub seam (`hub` fixture) returning `accepted`/`completed`/`failed`; `failed` with `{retryable: false, code: "target-4xx"}` exercises the fallout path |
| integration-hub → cosmos / oso (vendor work request) | HTTPS REST sync with JSONata request/response mappings; `callback` completion | `X-Api-Key` from the registry secret (`galaxy/dev/integration-hub/registry/<sys>/api-key`, Secrets Manager) | unchanged simulators; the simulator harness (`tests/contract/cosmos_simulator_wsgi.py`, `tests/contract/fulfillment_simulator_wsgi.py`) answers 400 `siteRef is required` when the mapped `siteRef` is missing or null, and 201 with the work reference when `siteRef` is present |
| simulator → integration-hub callback receiver | HTTP POST `/callbacks/<sys>` | HMAC-SHA256 (`callback-hmac` secret) | signed callback fixture (delivered); unchanged |
| integration-hub ↔ orchestration waits | hub records the correlation; the durable execution waits | durable callback primitive | local durable test runner with recorded callback completions |
| event bus ↔ consumers (orchestration, project-management, Studio) | EventBridge custom bus + SQS queues and DLQs (component rules) | hub M2M publish, per-queue policies | EventBridge/CloudEvents fixture assertions against the AsyncAPI contracts |
| callers → orchestration API | HTTPS REST `/tmf-api/processFlowManagement/v4` | Cognito JWT (user) or M2M client credentials; Cedar | WSGI harness `tests/contract/orchestration_wsgi.py` with fake DB/principals; security tests with a PM-only principal |
| demo script → dev APIs | HTTPS REST sync, `https://*.execute-api.us-east-2.amazonaws.com` | Cognito JWT (`galaxy-admin`, `galaxy-pm`) | in-process fake management API (delivered pattern in `tests/contract/test_walking_skeleton_demo.py` / `tests/integration/test_walking_skeleton_demo.py`) |

**Test doubles needed:** (1) an orchestration unit fixture for service order items with
one, several and no `place` entries (extend the existing `upstream` fixture); (2) the
existing fake hub seam returning an `accepted` result with an external ref and a `failed`
non-retryable `target-4xx`; (3) the existing simulator WSGI harness for the 400
`siteRef is required` refusal and the 201 acceptance (no new stub); (4) the durable local
runner (`services/orchestration/tests/workflows`) for the no-site refusal → fallout path;
(5) the orchestration WSGI harness for reads/filter/403; (6) the demo fake management API,
extended so the plan projection returns items with `siteId` and no
`processFlowSpecification`.

### Agents and MCP

None. No MCP tool, AgentCore Gateway route, ADK agent, model profile, eval or tracing
change. The orchestration agent's tools read the same `GET /job` and
`GET /processFlow/{id}` responses, which now carry `siteId` without a tool change.

### Security

The security reviewer builds the threat model from this section.

**Trust boundaries**

| Boundary | Path | Authentication | Controls in this change |
|---|---|---|---|
| TB-1 Caller → orchestration API (reads and commands) | HTTPS `/tmf-api/processFlowManagement/v4` | Cognito access JWT (user) or M2M client credentials; Cedar decision at the API | Authorization unchanged: `viewOrchestrationData` for job/plan reads and the `siteId` filter, `orchestrationCommand` for the plan-building trigger, amendment and fallout actions. A PM-only caller gets 403 with a TMF `Error` and no site, item or plan data. The site is returned only to authorized readers |
| TB-2 Orchestration → upstream reads (service order, catalog) | HTTPS internal REST | orchestration component identity / forwarded caller token (delivered) | `service.place` ids are untrusted external data: treated as opaque identifiers, passed through the expander's `validate_sample` (`^[A-Za-z0-9._-]{1,64}$`, ≤ 100 distinct sites per item, always run), stored as a typed `text` column, never interpreted as HTML, URL or SQL, never used to build a host |
| TB-3 Orchestration → integration-hub → registered external systems | HTTPS `/invoke`; hub outbound to the registry host | hub M2M bearer; registry `auth` (`X-Api-Key` from Secrets Manager); HMAC on inbound callbacks | The hub's SSRF guard and registry-host allow-list are unchanged; the site rides as a payload value, mapped to `siteRef`. Where a mapping substitutes the site into a query parameter or path (e.g. `listWork`), the hub's parameter substitution and percent-encoding apply (ADR-0025) and the site grammar excludes delimiter characters. No secret in the payload: the site is an identifier |
| TB-4 Event bus → consumers | EventBridge → SQS queues | hub M2M publish, queue policies | The site is written to the outbox in the same transaction as the item state change; the existing envelope secret guard (`assert_no_secrets`) is unchanged; no secret or credential rides the event |
| TB-5 Simulator → hub callback receiver | HTTPS `POST /callbacks/<sys>` | HMAC-SHA256 signature | Unchanged; the callback result is data only and never carries a new field |

**Authentication and authorization**

- No new Cognito user, group, role, M2M scope, Cedar action, permit or IAM permission.
  The site is a property of data already authorized: whoever may read a job or plan item
  may read its `siteId`; whoever may not gets 403 and no data (`viewOrchestrationData`,
  the delivered rule, spec scenario "A caller without orchestration read authorization
  learns no site").
- Commands that write a site (plan build trigger, amendment) keep their delivered
  authorization (`orchestrationCommand`); the event-driven paths keep the component
  identity. The site never widens access to anything: no new endpoint or filter.
- The hub's registry entry, secret namespace and SSRF guard are unchanged; a new site id
  on a payload does not change the target host.

**Secrets (existing only; none created or read by this change)**

- No secret is added, rotated or read by the new code. The registry api-key and callback
  HMAC secrets stay in Secrets Manager and are used only by the integration hub as
  delivered. The site id is not a secret and never a credential.

**Data classification**

| Data | Class | Handling in this change |
|---|---|---|
| Plan item's `siteId` (a customer site identifier/`place` id, e.g. `site-a`) | Internal / confidential customer-project data; **not** PII (an identifier, no address or contact) | Stored in the existing typed column; returned on authorized job and plan reads and in the item events; sent only to a registered external system through the hub; never logged as a secret, never in a URL host |
| Outbound work request (service order item id, `siteId`/`siteRef`, characteristics) | Confidential customer project data | Same payload shape as delivered; one identifier added by the binding; the hub's logging and redaction rules unchanged |
| Plan-item events, fallout/revision audit rows | Confidential customer project data | Same payloads as delivered, `siteId` on the four that declare it; `assert_no_secrets` unchanged; audit `input_values` already holds `siteId` |
| Tokens, api keys, callback HMAC secrets | Secret | Untouched; in memory or Secrets Manager only; never printed, logged, committed or put in tests or docs |

**Security controls to verify (for reviewers and tests):** a PM-only caller gets 403 with
no `siteId`, item or plan data on `GET /job/{id}`, `GET /job?siteId=` and
`GET /processFlow/{id}`; a site id outside `^[A-Za-z0-9._-]{1,64}$` is rejected by the
expander before storage (400 `InvalidSample`, no item written); no secret in the outbound
payload or the events (sentinel redaction test); no new endpoint, Cedar action or IAM
permission (infra diff empty); the outbound host is still the registered one (SSRF guard
test unchanged); the site is never interpolated into a log message or a URL host by the
new code.

### Failure recovery

| Failure | Behaviour | Recovery |
|---|---|---|
| An item without a recorded site reaches a system that requires one (Cosmos/OSO 400 `siteRef is required`) | The hub returns the vendor's 400 as `target-4xx`, `retryable: false`; the durable execution takes the delivered non-retryable path: one transaction writes item `fallout`, one open fallout task and the `PlanItemFalloutEvent` outbox row, then waits on the operator control callback. No site is inferred; the item does not complete | Operator acts on the fallout task from Studio: `retry` (attempt+1, new idempotency key — refused again unless the order or the mapping names a site), `compensate` (pre-PONR, existing saga) or the cancellation flow; no silent retry loop |
| Retry of a no-site item | Refused again at the vendor, stays fallout, one open fallout task (the previous attempt's task is closed as delivered) | Same operator actions; a later change that gives the item a site resolves the root cause |
| Duplicate plan-build trigger or redelivered `ServiceOrderCreateEvent` | The pre-check or the `UNIQUE (service_order_id)` backstop returns the original plan with `created=False`; no write, no event; stored sites stay exactly as they are (no back-fill) | None needed; the response is the original plan |
| Duplicate revision notification or a sync amendment command after the async branch | `revision_already_applied` (compare-and-set on `last_applied_revision_ref`): the plan is not diffed twice, added items keep `site-d`, no further item is added | None needed; the original result is returned |
| An amendment amends an item in place | Only `input_fingerprint` and `input_values` are refreshed; the item's recorded `site_id` is not set, cleared or recomputed; the site change (if any) is visible in the `revisionAmended` audit old/new values | None; required by the spec |
| A plan or item stored before this change (site NULL) | Read as stored; duplicate triggers and amendments do not fill it in; no migration, sweep or back-fill exists | Fresh run-suffixed artifacts for the demo; an operator who needs a site on an old plan builds a new order |
| A service order item naming several sites or none | Build and amendment succeed and store no site (no placeholder, no first-place pick); the item runs and fails at the vendor as above | Operator fallout actions; a later change splits or selects the site |
| Service order item with an invalid or missing site for a fan-out pattern | Delivered behaviour unchanged: `InvalidSample` 400 (no plan or no added items, no outbox row) | Correct the order or the rule; the command or event does not retry a permanent 400 |
| Mapping failure on the way out (e.g. `mapping-error`) | Non-retryable hub error, item fallout, as delivered | Existing fallout actions |
| Read of a plan with `fields=processFlowSpecification` | 200 with the plan's identity attributes and no `processFlowSpecification` value; absence is normal | Consumers must not require the attribute; the demo script is corrected |

### NFRs

| Budget | Target | Where asserted |
|---|---|---|
| Sync read latency (unchanged path) | `GET /job/{id}`, `GET /processFlow/{id}`, `GET /job?siteId=` p95 ≤ 300 ms, p99 ≤ 600 ms — one row read and the existing predicate, no new join, column, index or projection | contract/integration tests against the WSGI harness; operator `perf` run of `scripts/smoke_capability_routing.py` (inherited budgets) |
| Plan build and amendment latency | No additional SQL statement, network call or transaction: the binding is one in-memory comparison per expanded item. Build keeps one transaction and one plan-build p95 overhead ≤ 500 ms for 10 contexts; amendment keeps one revision transaction; the plan-build p95/p99 budget of the inherited `perf` run is unchanged | unit tests assert one transaction and zero extra hub/upstream calls; inherited `perf` run |
| Item execution latency | Unchanged: the site is read from the item row in `load-context`; no extra hub call. Completion p95 ≤ 700 ms, p99 ≤ 1500 ms (inherited) | `tests/integration` and the durable local runner; inherited `perf` run |
| Expected showcase volumes | 3-site order → 12 plan items (4 per site); per service order item at most 100 distinct sites (`MAX_SITES`) and at most 500 expanded items (`MAX_EXPANDED_ITEMS`); per site string ≤ 64 characters (`^[A-Za-z0-9._-]{1,64}$`); one `siteId` per item event and per outbound payload | unit and integration tests at the limits; contract `maxLength` checks |
| Payload growth | ≤ 64 characters per item event, outbound payload and `Job`/`ManualTask` read; no new event, field or endpoint | contract tests comparing payloads |
| Storage growth | 0 new tables, columns, indexes, DynamoDB tables or buckets; the existing `site_id` column holds one bounded string per item | no DDL / no infra diff (check: `git diff 8e2f56b6 -- infra services/**/migrations` empty) |
| Availability | No new runtime component or failure mode: the rule is pure and inside the existing transactions; a no-site refusal is a normal fallout, not an outage; no new retry layer (retry ownership stays layered: durable step retries, SQS redelivery, fallout) | design constraint; unit/integration tests |
| Consistency | The site is written in the same transaction as the item and read back from the same row (read-your-write); stored once, never updated | unit tests on build and amendment transactions; an assertion that no `UPDATE` maps `site_id` (repository column map) |
| Demo run wall clock | Unchanged row-9 budget: target ≤ 5 min typical, hard cap 8 min; the new site assertions add no API calls (they read the plan/job payload the script already fetches) | demo integration test (fake) and the operator run |
| **Idle cost** | **0**: no new AWS resource, nothing provisioned, no service with an hourly charge added, no schedule. Existing fixed charge (CloudFront/WAF web ACL ≈ 8 USD/month, ADR-0048) is pre-owned and unchanged; the change pays only per-request/per-storage use of already-running services | design constraint; no CDK diff in the change |

### AWS fit (AGENTS.md §7)

- **Region `us-east-2` only**: no resource in any other Region; the existing us-east-1
  CloudFront/WAF exception is untouched.
- **No new AWS resource at all**: no CDK change, no IAM or `cdk-nag` impact, no secret,
  table, bucket, queue, rule, schedule, function or API; no new VPC, NAT, VPN, Direct
  Connect, Transit Gateway or IAM Identity Center.
- **Free-plan safe**: no banned or Free-plan-excluded service is added (no MSK, Kinesis,
  MQ, ElastiCache, Neptune, MemoryDB).
- **No cross-Region feature**; **no always-on or hourly charge** (idle cost 0).
- **Services exercised (existing)**: API Gateway HTTP API, Lambda (orchestration and the
  durable execution), Aurora DSQL, DynamoDB, EventBridge, SQS, Secrets Manager, the
  integration-hub Lambda, the Cosmos and OSO simulators.
- **Dependencies**: none new — Python 3.13 with the existing packages; no npm change.
  `ruff`, `mypy --strict`, `pytest` and Redocly CLI run as delivered.
- **Existing permissions suffice**: orchestration already reads the service order and
  calls the hub; no IAM change.

### Test criteria

**1. Spec delta traceability (5 requirements, 26 scenarios)**

| ID | Requirement / scenario (short) | Unit (`services/orchestration/tests`) | Contract (`tests/contract`) | Integration (`tests/integration`) | Security (`tests/security`) | Demo |
|---|---|---|---|---|---|---|
| R1.1 | Single-site service order items: 12 items, 4 per site with `site-a`/`site-b`/`site-c` | `test_plan_builder.py` | `test_plan_item_sites.py` | `test_plan_item_sites.py` | — | `test_walking_skeleton_demo.py` |
| R1.2 | Async build and sync trigger record the same sites; no second plan | `test_plan_builder.py` (build + pre-check) | — | `test_plan_item_sites.py` | — | — |
| R1.3 | Fan-out branch site takes precedence; join of a multi-site item has no site | `test_plan_builder.py` | — | `test_plan_item_sites.py` | — | — |
| R1.4 | Service order item naming several sites: every item has no site | `test_plan_builder.py` | — | `test_plan_item_sites.py` | — | — |
| R1.5 | Service order item naming no site: items have no site, nothing invented | `test_plan_builder.py` | — | `test_plan_item_sites.py` | — | — |
| R2.1 | Amendment-added items record their site (`site-d`), existing keep theirs, generation incremented | `test_commands.py` | `test_plan_item_sites.py` | `test_plan_item_sites.py` | — | — |
| R2.2 | Amendment-added item for several sites has no site | `test_commands.py` | — | `test_plan_item_sites.py` | — | — |
| R2.3 | Amendment does not rewrite the recorded site of an existing item (in place) | `test_commands.py` | — | `test_plan_item_sites.py` | — | — |
| R2.4 | Duplicate revision notification and repeated sync amendment change nothing | `test_commands.py` | — | `test_plan_item_sites.py` | — | — |
| R3.1 | Reading a plan item reports its recorded site | `test_reads.py` | `test_plan_item_sites.py`, `test_orchestration_contract.py` | — | — | — |
| R3.2 | Plan items filterable by site: `X-Total-Count` 4, `X-Result-Count` 4 | `test_reads.py` | `test_plan_item_sites.py` | `test_plan_item_sites.py` | — | `test_walking_skeleton_demo.py` |
| R3.3 | Item without a recorded site reports no site | `test_reads.py` | `test_plan_item_sites.py` | — | — | — |
| R3.4 | `PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`, `AtRiskRaised`, `AtRiskCleared` carry `siteId` with subject and extensions | `test_events.py` | `test_plan_item_sites.py`, `test_orchestration_contract.py` | `test_plan_item_sites.py` | — | — |
| R3.5 | Item without a site publishes `PlanItemStateChangeEvent` completed with no `siteId` | `test_events.py` | `test_plan_item_sites.py` | — | — | — |
| R3.6 | Manual task carries its item's site | `test_manual_tasks.py` | `test_manual_task_contract.py`, `test_plan_item_sites.py` | `test_plan_item_sites.py` | — | — |
| R3.7 | Work request sent to `cosmos` carries `siteRef site-a`, accepted 201 | `workflows/test_item_execution.py` | `test_plan_item_sites.py` | `test_plan_item_sites.py` | — | — |
| R3.8 | Item with no site: no usable `siteRef`, vendor 400, item becomes fallout | `workflows/test_item_execution.py` | — | `test_plan_item_sites.py` | — | — |
| R3.9 | PM-only caller learns no site (403 both reads, no data) | — | `test_plan_item_sites.py` | — | `test_plan_item_sites.py` | — |
| R4.1 | Stored plan without sites keeps its items as they are on read | `test_reads.py` | — | `test_plan_item_sites.py` | — | — |
| R4.2 | Duplicate build does not fill in a missing site | `test_plan_builder.py` | — | `test_plan_item_sites.py` | — | — |
| R4.3 | Dry-run preview of a pattern with no fan-out step is unchanged (`siteId` null) | `services/service-catalog` tests (unchanged suite) | `test_plan_item_sites.py` (dry-run response) | `test_plan_item_sites.py` | — | — |
| R4.4 | Dry-run preview still expands a fan-out per site | `services/service-catalog` tests (unchanged suite) | `test_plan_item_sites.py` | — | — | — |
| R5.1 | Reading a plan reports its attributes and no `processFlowSpecification` | `test_reads.py` | `test_plan_item_sites.py` | — | — | — |
| R5.2 | Selecting only `processFlowSpecification` returns no value | `test_reads.py` | `test_plan_item_sites.py` | — | — | — |
| R5.3 | Caller without orchestration read authorization is refused on the plan | — | `test_plan_item_sites.py` | — | `test_plan_item_sites.py` | — |
| R5.4 | Walking-skeleton demo's plan check needs no `processFlowSpecification` | — | `test_walking_skeleton_demo.py` | `test_walking_skeleton_demo.py` | `test_walking_skeleton_demo.py` | `scripts/demo-walking-skeleton.py` |

The new suite files named by the proposal are `tests/contract/test_plan_item_sites.py`,
`tests/integration/test_plan_item_sites.py`, `tests/security/test_plan_item_sites.py`;
`tests/contract/test_orchestration_contract.py` and the three walking-skeleton demo test
files are extended. Unit tests live beside the code:
`services/orchestration/tests/test_plan_builder.py`, `test_commands.py`, `test_events.py`,
`test_reads.py`, `test_manual_tasks.py`, `workflows/test_item_execution.py`.

**2. Edge cases the suite must pin**

- A service order item naming the same site in two `place` entries records that site
  (`sites_of` de-duplicates); three distinct sites record none.
- A single-site service order item under a pattern with a fan-out group: branch items
  record the site, the join item records the service order item's single site.
- An in-place amended item whose service order item's `place` changed keeps the old
  recorded site; the audit old/new `siteId` shows the change; no `UPDATE` writes
  `site_id`.
- A site id outside `^[A-Za-z0-9._-]{1,64}$` is refused by the expander (`InvalidSample`
  400) before any item is stored — no unbounded or delimiter-bearing value reaches the
  column, the events or the hub payload.
- `PlanItemFalloutEvent`, `PlanJeopardyRaised/Cleared`, `PlanMilestoneReachedEvent` and
  the plan-level events never carry `siteId`.
- `GET /job?siteId=site-a` on the stored-without-site plan returns `X-Total-Count` 0.

**3. Acceptance criteria (AGENTS.md §8.7)**

- `uv run --directory services/orchestration pytest tests -q` passes with ≥ 80% line
  coverage on the changed modules (`plan_builder.py`, `commands.py`); `ruff` and
  `mypy --strict` clean.
- `uv run pytest tests/contract/test_plan_item_sites.py tests/integration/test_plan_item_sites.py tests/security/test_plan_item_sites.py tests/contract/test_orchestration_contract.py -q`
  passes locally without cloud access.
- `npx --yes @redocly/cli lint contracts/openapi/orchestration.yaml` and the AsyncAPI
  contract check (`tests/contract/test_orchestration_asyncapi.py`) pass after the
  description-only edit.
- `npx openspec validate bind-plan-items-to-their-site --strict` passes.
- Operator on dev: `scripts/demo-walking-skeleton.py` exits 0, the plan check asserts
  state, 12 items with `site-a`/`site-b`/`site-c`, pattern version and states, Cosmos and
  OSO accept the work, the scripted site failure is recovered from the fallout queue and
  the order completes; the dry run of the pattern still shows `siteId` null.
- The demo guide, runbook and `docs/demo/bind-plan-items-to-their-site.md` state the rule,
  the no-site fallout behaviour and the unchanged dry run.

### For detailed design

The technical designer must answer, against the code and the contracts:

1. **Helper shape and placement** — the name and signature of the binding helper (pure,
   in `plan_builder`), its arguments (branch site and service order item), whether the
   "exactly one site" test is `len(sites_of(soi)) == 1` (de-duplicated, order-preserving),
   and confirmation that `site_of(soi)` (first place, used by `input_values["siteId"]` and
   `ServiceOrderItemView`) stays unchanged so build fingerprints and the amendment diff do
   not move.
2. **Call sites** — the exact lines in `plan_builder.build_plan_for_service_order` (the
   prepared-item copy, without mutating the frozen `PlanItem`) and in
   `commands.apply_amendment`'s additions loop, and confirmation that item ids,
   `depends_on` resolution and `prepared_item.item.site_id` for fan-out members are
   untouched.
3. **Rule precedence cases** — the enumerated result for the 12-item three-site order,
   for a fan-out join of a single-site item, for a multi-site item with and without a
   fan-out group, and for a no-site item; state explicitly that a fan-out member keeps
   its branch site.
4. **Amend path** — confirmation that `_run_amend` writes no `site_id` (the repository
   `UPDATE` column map has only the columns it lists), and the exact audit context of
   `revisionAmended` when `input_values.siteId` changes while the recorded site does not.
5. **Reads and filter** — confirm the `siteId` filter remains the existing predicate, the
   `fields=` allow-list entry, and that `GET /processFlow/{id}` embedded jobs use the same
   mapping; no new SQL, index or DDL.
6. **Contracts** — the exact new wording for `Job.siteId`, `ManualTask.siteId` and the
   three AsyncAPI bodies, whether the OpenAPI top-level description (line 21) also needs
   a phrase, the Redocly and AsyncAPI contract checks to run, and the A7 decision on
   `packages/api-clients/src/generated/orchestration.ts`.
7. **Outbound payload and refusal** — confirm the payload keeps `siteId: null` when the
   item has none, the `cosmos`/`oso` mappings render that as an absent/null `siteRef` and
   the simulator answers 400; the test fixture that asserts the refusal and the fallout
   outcome; whether any mapping change is required (design says none).
8. **Failure-path mechanics** — the exact hub error (`target-4xx`, `retryable: false`) and
   execution path into `_handle_fallout`, the fallout task fields and the single
   `PlanItemFalloutEvent`, the operator action sequence the tests drive, and the
   absence of a retry loop.
9. **Events** — confirm the four site-declaring builders emit `siteId` only when
   non-null, the JSON path of `siteId` in the payload (`planItem.siteId`), the envelope
   extensions `orderid`/`correlationid`, and that the other events stay untouched.
10. **Manual task** — confirm `insert_manual_task` receives the item's `site_id` at
    creation and that a fallout retry creates a fresh task with the same site (or none).
11. **Tests and doubles** — the exact fixtures and seams for the 26 scenarios (fake
    upstream service order with one/several/no place entries, fake hub accepted and
    `target-4xx`, simulator WSGI for `siteRef is required`, durable local runner for the
    fallout path, WSGI harness for reads/filter/403), which scenarios are unit, contract,
    integration or security, and the coverage exclusions (if any).
12. **Demo script and docs** — the exact edit removing the `processFlowSpecification`
    assertion (`scripts/demo-walking-skeleton.py:2934-2936`), the new plan assertions
    (state, 12 items and their sites, pattern version, states) computed from the plan read
    or the job collection, the unchanged request count, and the wording changes in
    `docs/demo/wire-walking-skeleton-demo.md`, `docs/runbooks/walking-skeleton-demo.md`
    and the new `docs/demo/bind-plan-items-to-their-site.md`.

## Detailed design

Scope of the implementation: one pure binding rule in `services/orchestration/src/orchestration/plan_builder.py`
applied at the two insert paths (plan build and amendment additions), and text-only
updates to the `siteId` descriptions of `contracts/openapi/orchestration.yaml` and
`contracts/asyncapi/orchestration.yaml`. No other module, migration, simulator, mapping,
UI, agent, CDK file or generated client changes. All code references are to base revision
`8e2f56b6` (the code is unchanged by this stage; contract line numbers shift by the
description edits).

### 1. Site binding: helper and call sites (HLD Q1–Q3)

**Module and helper contract.** Added to `services/orchestration/src/orchestration/plan_builder.py`
beside `site_of`/`sites_of` (lines 192–217), exported in `__all__`:

```python
def bound_site(branch_site: str | None, soi: dict[str, Any]) -> str | None:
    """The site a plan item for ``soi`` records (ADR-0053 rule D1): the
    per-site fan-out branch site when the expanded item is a member of a
    branch (``branch_site is not None``), else the single de-duplicated site
    of its service order item, else None."""

def bind_item_site(item: PlanItem, soi: dict[str, Any]) -> PlanItem:
    """The frozen ``PlanItem`` with its site bound by :func:`bound_site`
    (``dataclasses.replace`` — returns a copy; never mutates the expander's
    item)."""
```

- Both functions are **pure**: no I/O, no clock, no randomness, no logging, no
  mutation. `plan_builder.py` adds `replace` to its `dataclasses` import and keeps the
  existing `PlanItem` import from `galaxy_fulfillment_dsl.expand` (line 69).
- The "exactly one site" test is `len(sites_of(soi)) == 1` on the **de-duplicated,
  order-preserving** list `sites_of` already returns (`plan_builder.py:206–217`): a
  service order item naming `site-a` twice yields `["site-a"]` (one entry) and binds
  `site-a`; three distinct sites yield a length of 3 and bind nothing; an item with no
  `place` entry yields `[]` and binds nothing. The value is `sites[0]` — only when the
  list has exactly one entry, so no choice is made among several.
- `site_of(soi)` (`plan_builder.py:192–204`, first `place` entry's `id` or `code`) is
  **unchanged**. It remains the source of `input_values(soi)["siteId"]`
  (`plan_builder.py:219–240`) and of `ServiceOrderItemView.site_id` in the amendment
  diff (`commands.py:875–888`), so plan-build `input_fingerprint`s and every existing
  revision diff result do not move. `bound_site` reuses `sites_of`, not `site_of`.
- `expand()` in `packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/expand.py` and
  `_expand_item` (`plan_builder.py:414–432`) are untouched (D4, ADR-0006 #2 qualified
  for the site field only). `bind_item_site` replaces only `site_id`; `item_id`,
  `step_id`, `kind`, `role`, `compensates`, `depends_on`, `ponr`, `timeout`,
  `jeopardy_after`, `retry_policy` and `attributes` are carried unchanged, so item ids,
  dependency-edge resolution, numeric/boolean assertions at the limits, PONR positions
  and pinned capability routing are unaffected.

**Call site 1 — `plan_builder.build_plan_for_service_order` (line 513).** Immediately
after expansion, inside the `for soi in order.get("serviceOrderItem")` loop:

```python
resolved = deps.get_catalog_client().resolve_published_pattern(str(spec_id))   # 586
preview_items, step_names = _expand_item(soi, resolved)                        # 587
preview_items = [bind_item_site(item, soi) for item in preview_items]         # 588 (new)
soi_key = str(soi["id"])                                                       # 589
```

- Values passed: `item` = each `PlanItem` returned by `expand(resolved.document,
  Sample.of(sites_of(soi)))`; `soi` = the same service order item dict used to build
  the sample. The produced `item.site_id` is `bound_site(item.site_id, soi)`.
- Everything downstream reads the bound list: `expansions` (`plan_builder.py:590–600`),
  the `ItemFacts`/`dependencies` loop (`:601–621`, keys use `plan_item.item_id` — kept
  by `replace`), the capability resolution/pinning keyed by
  `_plan_item_key(soi_key, plan_item.item_id)` (`:624–650`), and the `_PreparedItem`
  loop (`:649–704`, `item=plan_item` at `:685`). `_PreparedItem.soi_key` is unchanged.
- `repository.insert_item(... site_id=prepared_item.item.site_id ...)` at
  `plan_builder.py:763` is **unchanged**: the value it receives is the bound site
  (`prepared_item.item` is the copy returned by `bind_item_site`). A fan-out member
  already had `plan_item.site_id == branch_site` from the expander, so `bound_site`
  returns that branch site unchanged and `:763` writes the same value as before for
  fan-out members.
- `_expand_item` still raises `InvalidSampleError` → `TmfApiError(VALIDATION,
  reason="InvalidSample")` (400) at `:422–425` before any item exists; the binding
  never sees an invalid site.

**Call site 2 — `commands.apply_amendment` (line 897), additions loop.** In the
`for entry in diff.added` loop, after `expand` and the `step_names` loop:

```python
sites = plan_builder.sites_of(soi)                                   # 1060
preview = expand(resolved.document, Sample.of(sites))                # 1061
...
additions.append(                                                  # 1072 (changed)
    (soi, [plan_builder.bind_item_site(item, soi) for item in preview.items],
     step_names, resolved)
)
```

- `commands.py` already imports `plan_builder` (line 67); the call is
  `plan_builder.bind_item_site(item, soi)` with the same `item`/`soi` pairing as the
  plan builder. `InvalidSampleError` → 400 `InvalidSample` (`commands.py:1062–1066`)
  runs before binding, as delivered.
- Downstream consumers of `additions` read bound items but only `item_id`, `attributes`,
  `depends_on`, `ponr` and `site_id`: capability resolution/pinning keyed by
  `(addition_index, plan_item.item_id)` (`:1091–1122`), `_added_item_dates` keyed by
  `f"{soi_key}:{plan_item.item_id}"` (`:1130–1141`), and the insert loop
  (`:1195–1240`). `repository.insert_item(... site_id=plan_item.site_id ...)` at
  `commands.py:1219` is **unchanged** and now receives the bound value.
- Existing items (unchanged, amended in place, removed, past-PONR) are not in
  `additions`; nothing in `apply_amendment` writes `site_id` for them (see §2 and §4).

**Rule precedence (Q3), enumerated.** `b = expander site_id`, `S = sites_of(soi)`:

| Case | `S` (de-duplicated) | Item position | `b` | Resulting site |
|---|---|---|---|---|
| Three-site order `po-1` (3 soi, one site each), four-step non-fan-out pattern | `["site-a"]` (resp. b, c) | any step | `None` | `site-a`/`site-b`/`site-c` on all 4 items of each soi → 12 items, 4 per site |
| Fan-out member of a multi-site soi | `["site-a","site-b","site-c"]` | member `activate@<site>` | `site-a`/`site-b`/`site-c` | branch site `b` (branch wins; `bound_site` returns `b` without reading `S`) |
| Fan-out member of a single-site soi | `["site-a"]` | member `activate@site-a` | `site-a` | `site-a` |
| Fan-out **join** (`fanOut` step) of a single-site soi | `["site-a"]` | join `provisioned` | `None` (expand.py:171–178) | `site-a` (falls through to the sole `S` entry) |
| Fan-out join of a multi-site soi | `["site-a","site-b","site-c"]` | join `provisioned` | `None` | `None` (no branch; `len(S) != 1`) |
| Non-fan-out item of a multi-site soi | three distinct sites | any step | `None` | `None` — no site chosen from the three |
| Item of a no-site soi (`place` absent/empty) | `[]` | any step | `None` | `None` — nothing invented |
| Duplicate `place` entries naming the same site (`{"id":"site-a"}`,`{"code":"site-a"}`) | `["site-a"]` | non-fan-out | `None` | `site-a` |
| Fan-out pattern with a no-site soi | `[]` | — | — | `expand` raises `InvalidSampleError` → 400 `InvalidSample` before binding (delivered) |

A fan-out member keeps its branch site in every case; the service order item's sites
never override a branch.

### 2. Contracts (HLD Q6)

**Files and versions.** `contracts/openapi/orchestration.yaml` (OpenAPI 3.1.0,
`info.version` 1.2.0 — unchanged) and `contracts/asyncapi/orchestration.yaml` (AsyncAPI
3.0, `info.version` 1.1.0 — unchanged). Version notes: description-only, backward
compatible, no version bump.

**Operations/channels touched.** None. The 18 OpenAPI operations (`GET /processFlow`,
`GET /processFlow/{id}`, `GET /processFlow/{id}/job`, `GET /job`, `GET /job/{id}`,
`POST /planBuildingTrigger`, `POST /processFlow/{id}/amendment`, `POST
/processFlow/{id}/cancellation`, `POST /processFlow/{id}/hold`, `POST
/processFlow/{id}/unhold`, `GET /falloutTask`, `GET /falloutTask/{id}`, `POST
/falloutTask/{id}/actions`, `GET /manualTask`, `GET /manualTask/{id}`, `POST
/manualTask/{id}/completion`, `GET /orderStatus/{orderId}`, `GET /auditRecord`), every
path, parameter, parameter schema, request body, response, `security` scheme,
`Idempotency-Key` and `X-Correlation-Id` header are unchanged. The 10 AsyncAPI messages
and their 14 channels, operation actions, envelope `required` lists (`orderid`,
`correlationid`) and payload `required` lists are unchanged.

**Change table — `contracts/openapi/orchestration.yaml`:**

| Schema › property | Base line | Before | After |
|---|---|---|---|
| `Job.siteId` | 1932–1934 | `description: The site for per-site fan-out items.` | `description: >` "The site the item's work is for: the per-site fan-out branch site when the item is a member of a fan-out branch, otherwise the single site its service order item names; absent/null when the service order item names several sites or none. Bound when the item is created and never rewritten." |
| `ManualTask.siteId` | 2213–2214 | no `description` | `description: >` "The site the task's plan item recorded when it was created, copied when the task is created; absent/null when the item has none." |

**Change table — `contracts/asyncapi/orchestration.yaml`:**

| Schema › property | Base line | Before | After |
|---|---|---|---|
| `PlanItemStateChangeEventBody.planItem.siteId` | 1449–1450 | no `description` | `description: >` "The site the item's work is for (the item's recorded site): the per-site fan-out branch site when the item is a member of one, otherwise the single site its service order item names; absent when the item has none." |
| `PlanItemDateChangeEventBody.planItem.siteId` | 1643–1645 | `description: The site for per-site fan-out items.` | same new text as above |
| `PlanItemAtRiskEventBody.planItem.siteId` | 1701–1703 | `description: The site for per-site fan-out items.` | same new text as above |

**Unchanged fields confirmed.** `type: ["string", "null"]` on every one of the five
properties, every `required` list, every enum, `maxLength`, `format`, every example and
every `$ref` are untouched; the patch touches only `description` lines (`git diff` shows
5 description edits). Structural proof: a description-stripped deep-equality comparison
of each contract at `HEAD` vs the working tree returned `identical=true` for both files.
The two properties that gain a description (`ManualTask.siteId`,
`PlanItemStateChangeEventBody.planItem.siteId`) already existed with the same type, so no
generated type changes.

**Top-level description (`info.description`, base line 21) — decision: no change.** It
describes the API surface and resource mapping; it carries no per-attribute text, and the
proposal's Impact names exactly the `Job.siteId`, `ManualTask.siteId` and three event-body
descriptions. Adding a phrase there would widen the declared contract delta without
changing any wording a consumer reads. Alternative rejected: a sentence about site
binding in the info description (not required by any scenario, not in Impact).

**Checks to run on the contracts:** `npx --yes @redocly/cli lint
contracts/openapi/orchestration.yaml` (PASS at this stage), `npx --yes @redocly/cli lint
contracts/asyncapi/orchestration.yaml` (valid; 6 pre-existing `security-defined`/style
warnings unrelated to descriptions, 0 errors), `uv run --with schemathesis pytest
tests/contract/test_orchestration_asyncapi.py -q` (23 passed), a subset of
`tests/contract/test_orchestration_contract.py` (8 passed), and `npx openspec validate
bind-plan-items-to-their-site --strict` (valid).

**A7 — generated client.** `packages/api-clients/src/generated/orchestration.ts` is
outside row 10's reserved writes and is **not edited**. Its `Job`/`ManualTask` and event
`siteId?: string | null` types (:683, :856, :1167, :1214) are unchanged by the
description edit; only doc comments repeated from the contract would differ. Comment
parity is an advisory item for the director; no behaviour depends on it.

### 3. Data model (HLD Q4–Q5)

**DSQL DDL: none.** No migration file is added; `services/orchestration/migrations/`
ends at `0048`. Columns and constraints confirmed:

| Table › column | Definition (existing) | Use in this change |
|---|---|---|
| `orchestration_plan_item.site_id` | `text`, nullable, no default, no CHECK (`migrations/0002_orchestration_plan_item.sql:29`); typed column, not `jsonb` | written once by `insert_item` from the bound site (plan build, amendment adds); read by the job reads/filter, the four event builders, manual-task creation, `load-context` |
| `orchestration_manual_task.site_id` | `text`, nullable (`migrations/0026_orchestration_manual_task.sql:16`) | copied from `ctx["site_id"]` (= the item's stored column) at task creation; no write path changes |

- **No new index.** The `siteId` filters use the existing `_ITEM_LIST_CONDITIONS["site_id"]
  = "site_id = %s"` (`repository.py:562`) as a bound parameter, composed by `_list_page`
  over `_SELECT_...` statements; existing async indexes (0008 plan, 0009 service order,
  0010 plan+state, 0011 due date, 0012 soi, 0042–0044) are unchanged. No DDL, no
  `CREATE INDEX ASYNC`, no `CREATE TYPE`, no back-fill `UPDATE`, no `TRUNCATE`.
- **Value validity at the boundary.** The bound value is an element of `sites_of(soi)`,
  and every expansion runs `validate_sample(Sample.of(sites))` unconditionally
  (`expand.py:137`): regex `^[A-Za-z0-9._-]{1,64}$` (`:41`), ≤ 100 distinct sites
  (`MAX_SITES`, `:39, 122`), unique (`:124`). An invalid or over-long site fails with
  400 `InvalidSample` before any item row exists. The value is inserted as a bound
  parameter (`repository.py:1488`), never interpolated into SQL.
- **Write-once in the repository.** `insert_item` (`repository.py:1403–1443`, `site_id`
  parameter at `:1414`) is the only writer of the column. The update statements are
  `_START_ITEM` (`:250–258`), `_UPDATE_ITEM_STATE` (`:260–266`), `_SET_ITEM_PAST_PONR`
  (`:268–274`), `_UPDATE_ITEM_EXECUTION` (`:276–282`), `_UPDATE_ITEM_CALLBACK`
  (`:284–289`), `_UPDATE_ITEM_INPUT_FINGERPRINT` (`:296–299`), `_UPDATE_ITEM_EXTERNAL_REFS`
  (`:301–305`), `_UPDATE_ITEM_ROLLOVER` (`:307–313`), `_SET_ITEM_JEOPARDY` (`:315–320`),
  `_UPDATE_ITEM_FOUR_DATES` (`:322–327`), `_UPDATE_ITEM_DERIVED_STATUS` (`:329–333`),
  `_UPDATE_ITEM_JEOPARDY_SOURCES` (`:335–340`), plus the guarded manual-task/fallout-task
  updates — none names `site_id`. The string `"site_id": "site_id = %s"` at
  `repository.py:562` is an entry of `_ITEM_LIST_CONDITIONS` (a `WHERE` literal for
  `list_items`), not an `UPDATE` column map; the only other `site_id` occurrences in
  `repository.py` are column lists, placeholders and row mappers.
- **Outbox rows.** `orchestration_outbox` (py-common `OUTBOX_DDL`) is unchanged; the
  plan-build transaction writes its existing `OrchestrationPlanCreateEvent` row and the
  initial `PlanItemAtRiskRaisedEvent` rows from the stored rows (now with the bound
  site); no new outbox row type. The outbox payload schema is unchanged.
- **DynamoDB.** Idempotency table (Powertools `IdempotencyGateway`, six commands),
  coordinator dedupe table (`claim {coordinator}#<eventId>`), callback-correlation table
  — unchanged keys, TTL and write paths. No new table.
- **OCC hot spots and retry.** No new transaction and no new write. Plan build remains
  one OCC-guarded transaction (`plan_builder.py:711–835`) with the `UNIQUE
  (service_order_id)` backstop; the amendment remains one transaction with the
  `compare_and_set_revision_ref` CAS and generation increment raising
  `SerializationFailure` for whole-transaction retry (`commands.py:1166–1193`). The site
  is one more bound parameter on the existing item `INSERT`; the item rows are not a
  shared hot row (the plan row is the existing hot spot and is untouched by this change).
  `galaxy_common.db.transaction()` keeps its jittered backoff, ≤ 5 attempts, on
  `SQLSTATE 40001`/`OC000`.

### 4. Workflows (durable functions, coordinator, amendment)

**Durable execution — unchanged** (`services/orchestration/src/orchestration/item_execution.py`;
function `galaxy-dev-orchestration-plan-item`, handler `orchestration.item_execution.handler`,
published version + qualified alias `live`, invoked asynchronously with
`InvocationType='Event'` via `GALAXY_PLAN_ITEM_FUNCTION_ARN`, execution name
`<planItemId>-g<generation>-a<attempt>`). Steps keep their names; the site is read once in
`load-context`.

| Step (name as delivered) | Change | Where the site appears |
|---|---|---|
| `load-context` (initial and every fresh generation) and `load-context-amend{suffix}` | none | `_make_load_context` loads the item row and returns `"site_id": item.get("site_id")` (`item_execution.py:518`); the mapped payload is built in the same step as `{"serviceOrderItemId": item["service_order_item_id"], "siteId": item.get("site_id"), "serviceCharacteristic": ...}` (`:421–425`) — key always present, value null when the item has none |
| `rollover-guard{suffix}` / `rollover-guard-operator*` | none | 1-year guard unchanged (cap = 365 d − elapsed − 7 d margin); `resume_state` carries the phase, never the site — a `g+1` execution re-reads `item.site_id` in its `load-context`, so the recorded site survives the rollover |
| `invoke-system{suffix}` | none | payload from `load-context`; idempotency key `<planItemId>-a<attempt>` (+ `-r<reentry>` on amend/retry re-entries); hub `POST /invoke` |
| `create-manual-task` transition | none | `repository.insert_manual_task(... site_id=ctx.get("site_id") ...)` (`item_execution.py:1007–1018`); `ctx["site_id"]` is the stored column |
| `wait-for-completion{suffix}` | none | callback (`wait_for_callback` with timeout = `jeopardyAfter`/timeout) or wait-for-condition polling; jeopardytimers unchanged (event payload builders unchanged) |
| `fallout{suffix}` (`fallout`; `fallout-r<k>` on a re-entry, `_suffix`) | none | one transaction: item state `fallout`, one fallout task, `PlanItemFalloutEvent` outbox row (no `siteId`), audit; `failure_code=None` as delivered (`item_execution.py:1958–2004`, `insert_fallout_task` at `:1974–1984`), `failure_reason = _redact(reason)` (≤ 500 chars), `attempts = attempt` |
| `wait-for-operator` control callback | none | operator commands `retry | skip | compensate | cancel`; rollover guard applies to the wait and every re-entry |
| `refresh-input-fingerprint{suffix}` (amend leg) | none | writes only `input_fingerprint` and `input_values` (`_make_update_input_fingerprint`, `:853–870`; `repository.update_item_input_fingerprint` at `:1601–1610`, `update_item_input_values` at `:1618–1626`) — never `site_id` |
| compensation steps (reverse order, named) | none | cancel mapping uses `serviceOrderItemId` as the work ref (`scripts/demo-walking-skeleton.py:1080–1082`); no site in compensation requests |

**The immutable-site rule on in-place amend.** `_run_amend` (`item_execution.py:803–871`)
re-runs `load-context-amend{suffix}` (which reads the unchanged stored `site_id`) and the
fingerprint refresh, then re-invokes and re-waits. `apply_amendment` on the coordinator
path touches no existing item row at all: it inserts added items, the revision row, and
increments the generation; the amend leg is the only refresh of an existing item, and its
columns are exactly `input_fingerprint` and `input_values`. No `UPDATE` in `repository.py`
names `site_id` (§3). The site change a revision may cause (a changed
`serviceOrderItem.service.place`) appears only in the `revisionAmended` audit entry — see
the audit context below — never on the item row.

**`revisionAmended` audit context (Q4).** In `apply_amendment`: `new_inputs =
plan_builder.input_values(soi)` (`commands.py:1158`), which includes `"siteId":
site_of(soi)`; `domain.diff_build_inputs(stored, new_inputs)` produces the per-field
old/new maps (`:1159–1165`); `audit.write(conn, entity_type="planItem", entity_id=item_id,
action="revisionAmended", actor=actor, correlation_id=..., order_id=..., old_values=old_map,
new_values=new_map, context={...amendment_context, "generation": generation,
"revisionRef": revision_ref})` (`:1265–1278`). When a revision changes the soi's `place`
for an item amended in place, `old_values["siteId"]` is `site_of(old soi)` and
`new_values["siteId"]` is `site_of(new soi)` while the plan item's stored `site_id` stays
as created. The `input_values` refresh in the amend leg then stores the new `siteId` on the
item as a build input (same column as the rest of the build inputs), not as the recorded
site.

**Plan coordinator — unchanged.** `orchestration.coordinator.handler` (three SQS ESMs,
batch 10, `ReportBatchItemFailures`, dedupe claim on `eventId`, branches on
`detail.type`). State transitions (`pending → running → waiting → completed | failed |
fallout | skipped | compensating → compensated | cancelled`, `rolled_over`) are unchanged.
Plan-item eligibility is unchanged: a `pending` item is eligible when every id in its
`depends_on` is `completed` and the plan is `active` (not `hold`); the coordinator marks
it `running` and asynchronously invokes the plan-item `live` alias with the deterministic
execution name. The plan-build branch calls `plan_builder.build_plan_for_service_order`;
the revision branch calls `commands.apply_amendment`; both now bind sites through the
helper. No coordinator branch reads or writes `site_id`.

**Amendment diff rules — unchanged.** Unchanged items are untouched; added items are
inserted `pending` with their bound site; changed pre-PONR items are amended through the
control callback; removed pre-PONR items are cancelled; post-PONR changes are rejected or
realised as follow-on items; duplicate revision notifications return
`revision_already_applied` via the CAS. No back-fill, no recompute.

### 5. Handlers

Every handler keeps its trigger, input/output models, idempotency key and emitted events.
The site enters through one of the two insert paths; no handler adds a field to a request
or response model (the existing `Job`/`ManualTask` serialisers already emit the stored
column).

| Handler / Lambda | Trigger | Inputs → outputs | Domain call and site role | Idempotency | Events emitted |
|---|---|---|---|---|---|
| `orchestration.router.handler` (`RouterFunction`, API Gateway HTTP API proxy) | HTTPS `/tmf-api/processFlowManagement/v4/{proxy+}`; JWT/M2M + Cedar per route | TMF requests → `TmfResponse`; `POST /planBuildingTrigger` `{serviceOrderId}` (+ `Idempotency-Key`) → 200 `ProcessFlow` with embedded `job[]`; `POST /processFlow/{id}/amendment` `{revisionRef}` → 200 plan; `POST /falloutTask/{id}/actions` `{action}` → 200 task; reads `GET /job`, `GET /job/{id}`, `GET /processFlow`, `GET /processFlow/{id}`, `GET /processFlow/{id}/job`, `GET /manualTask`, `GET /manualTask/{id}` | trigger → `plan_builder.build_plan_for_service_order` (binds every item, §1); amendment → `commands.apply_amendment` (binds added items); fallout actions → control callback; reads → `reads.*` (emit `siteId` when stored non-null) | `Idempotency-Key` (Powertools DynamoDB gateway, six commands, principal-scoped); plan natural key `UNIQUE (service_order_id)`; revision CAS `last_applied_revision_ref` | `OrchestrationPlanCreateEvent` (+ initial `PlanItemAtRiskRaisedEvent` as delivered) on build; revision `PlanItemDateChangeEvent`/`PlanItemAtRisk*` as delivered; `PlanItemFalloutEvent` on fallout; no `siteId` on fallout/jeopardy/milestone/plan-level |
| `orchestration.coordinator.handler` (`CoordinatorFunction`) | SQS ESM × 3 (hub delivery queues, batch 10) | SQS records with CloudEvents envelope → batch item failures | plan-build branch → `build_plan_for_service_order`; revision branch → `apply_amendment`; advance/cancel/hold branches unchanged; async-invokes the plan-item alias | dedupe table claim `{coordinator}#<eventId>`; idempotent state guards | same events as delivered (`PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`, `PlanItemAtRisk*`, `PlanJeopardy*`, `PlanMilestoneReachedEvent`, plan-level, order roll-up) |
| `orchestration.item_execution.handler` (`PlanItemFunction`, durable) | async invoke of the qualified `live` alias (coordinator, sweeper, router control path) | plan item id, execution name/ARN → item outcome; `load-context` reads the stored `site_id` | §4 | execution name `<planItemId>-g<generation>-a<attempt>`; step idempotency key `<planItemId>-a<attempt>` (+ `-r<reentry>`) | outbox rows in the same transaction as state changes: `PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`, `PlanItemAtRisk*`, `PlanItemFalloutEvent`, `PlanItemStateChangeEvent` on completion/cancel/rollover |
| `orchestration.sweeper.handler` (`SweeperFunction`, EventBridge Scheduler `rate(5 minutes)`) | schedule | due/jeopardy scan and unconfirmed-start reconciliation | unchanged; re-invokes the plan-item alias for `execution_arn`-null starts; no site write | execution name + state guard | jeopardy raise/clear, date-change/at-risk as delivered |

**Events produced and consumed — the same set as the HLD.** Produced by `orchestration`:
`OrchestrationPlanCreateEvent`, `OrchestrationPlanStateChangeEvent`,
`PlanItemStateChangeEvent` (`siteId` when present), `PlanItemDateChangeEvent` (`siteId`
when present), `PlanItemAtRiskRaisedEvent`/`PlanItemAtRiskClearedEvent` (`siteId` when
present), `PlanItemFalloutEvent`, `PlanJeopardyRaisedEvent`/`PlanJeopardyClearedEvent`,
`PlanMilestoneReachedEvent` — envelope `type = galaxy.orchestration.<EventType>`,
`source = urn:galaxy:orchestration`, `subject` = item or plan id, extensions
`correlationid` and `orderid`, `data.event.planItem.siteId`. Consumed:
`galaxy.service-ordering.ServiceOrderCreateEvent`, `galaxy.service-ordering.CancelServiceOrderCreateEvent`,
`galaxy.product-ordering.ProductOrderCreateEvent`,
`galaxy.product-ordering.ProductOrderAttributeValueChangeEvent`, and the self-delivered
`galaxy.orchestration.PlanItemStateChangeEvent`/`PlanItemFalloutEvent`. No event type,
channel, payload `required` list or envelope field is added or removed; the outbox row is
written in the same transaction as the state change (`events.write_outbox`,
`events.py:419–443`); `assert_no_secrets` runs on the full envelope; consumers dedupe on
`eventId`.

**Observable read paths (no code change; value now present):**

| Surface | Code | Behaviour with a recorded site | Behaviour without one |
|---|---|---|---|
| `GET /job/{id}`, embedded `job[]` of `GET /processFlow/{id}` | `reads.job_to_resource` (`reads.py:583–584`) | `siteId` present | attribute absent (no null emitted) |
| `GET /job?siteId=`, `GET /processFlow/{id}/job?siteId=` | `reads.py:821, 837, 872, 883`; `repository.list_items` predicate `site_id = %s` (`repository.py:562`) | exact predicate on the stored column; `X-Total-Count`/`X-Result-Count` reflect matches | filter matches no item of that plan |
| `fields=` allow-list | `_JOB_FIELDS` includes `"siteId"` (`reads.py:136`); `_MANUAL_TASK_FIELDS` includes `"siteId"` (`manual_tasks.py:136`) | selection unchanged | selection unchanged |
| Manual task read | `manual_tasks.manual_task_to_resource` (`manual_tasks.py:207–208`) | `siteId` present | absent |
| Outbound call payload | `item_execution.py:421–425`; hub mapping renders `siteId` → `siteRef` | `siteId` set, `siteRef` set, vendor 201 | `siteId: null` (key present), `siteRef: null`, vendor 400 → fallout |
| Site-declaring events | `events.py:191–192` (state change), `:307–308` (date change), `:338–339` (`_item_at_risk_body` for raised/cleared) | `data.event.planItem.siteId` = stored value (string) | attribute omitted |

### 6. Integration

**Connector type and mappings — unchanged.** The outbound work request uses the delivered
`rest` transport through integration-hub `POST /invoke` (idempotency key
`<planItemId>-a<attempt>`). The `cosmos` and `oso` request mappings the demo registers
(`scripts/demo-walking-skeleton.py:1085–1090`) are JSONata
`{ "workType": <type>, "orderItemRef": serviceOrderItemId, "siteRef": siteId }` over the
payload this change fills; `listWork` uses `queryParams {"siteRef": "siteId"}` (`:1073`).
No mapping, operation, connector plug-in or simulator contract changes.

**Answer to Q7 (null site through the hub).** The payload keeps the key `siteId` with the
value `null` when the item has none (`item_execution.py:421–425`). The JSONata expression
yields `{"siteRef": null}` (or omits the key on a JSONata null result — either way no
usable `siteRef` reaches the vendor); the vendor `WorkRequest` model requires
`siteRef: str = Field(min_length=1)` (`packages/fulfillment-core/src/fulfillment_core/models.py:82`),
so the simulator answers 400 `{"error": {"code": "INVALID_REQUEST", "reason": "siteRef is
required"}}` (`models.py:70–83`; `accept.py:147, 539`; contract
`contracts/openapi/simulators/cosmos.yaml:1117–1132`, `oso.yaml` same shape) and creates no
work item. No mapping change is required; the observable assertion for the "no site" leg
is: no usable `siteRef` in the request, vendor 400, item becomes fallout (not the absence
of the JSON key).

**Simulator scenarios needed (all delivered).** `happy-path` (accept 201 with `siteRef`),
`partial-failure` (the demo's site-c refusal/fallout leg), `late-callback` (OSO jeopardy
leg); the site refusal itself needs no scenario — any item without a site gets the 400
under every scenario. Simulator controls for tests: `tests/contract/cosmos_simulator_wsgi.py`
and `tests/contract/fulfillment_simulator_wsgi.py` body with `siteRef` present → 201 and
with `siteRef` absent/null → 400 `siteRef is required`.

**Test doubles and seams** (see §12 for the scenario mapping): unit `upstream`
(`FakeUpstreamClient`), `catalog` (`FakeCatalogClient`), `publisher`, `lambda_client`,
`dsql` with `seed_plan`/`seed_item`/`seed_fallout_task`/`seed_manual_task` in
`services/orchestration/tests/conftest.py`; the hub seam (`install_hub` in
`test_plan_builder.py`, the `hub` recorder in `workflows/test_item_execution.py`) with
`HubError(retryable=False, code="target-4xx", message="siteRef is required")`
(`hub_client.py:84–90`); the durable local runner (`workflows/test_item_execution.py`);
the WSGI contract harness `tests/contract/orchestration_wsgi.py`; the simulator WSGI
harnesses; the demo fake management API in `tests/integration/test_walking_skeleton_demo.py`.

### 7. MCP and agents

None. No MCP tool is added, removed or re-described; no AgentCore Gateway route, ADK
agent, model profile name, eval case, prompt or Langfuse tracing change. The orchestration
agent (and `galaxy-copilot`) reads the same `GET /job` / `GET /processFlow/{id}` tools;
their schemas and tool descriptions are unchanged and the tool output now carries
`siteId` where the item has one (documented in the contract description at `Job.siteId`).
The site id is an opaque validated identifier in tool output — same untrusted-input
handling as delivered; no new side-effecting tool.

### 8. UI

None. `apps/studio` and `apps/project-portal` are unchanged: no route, screen, component
(`packages/ui-kit`), loading/empty/error state, AppSync Events channel, projection or
authorization rule changes. Studio's order-operations cockpit and plan graph read the
same orchestration resources and receive `siteId` from the API; Project Portal's site
views read the project-management projections, which consume the unchanged item events
(`PlanItemStateChangeEvent`, `PlanItemDateChangeEvent`, `PlanItemAtRisk*` already carry
`siteId` when present). No Playwright selector or test id changes.

### 9. Security and IAM

**IAM: unchanged — no CDK diff, no new or widened statement, `cdk-nag` stays clean.** The
least-privilege grants that the two changed call sites rely on are already in
`infra/lib/orchestration-stack.ts`; per function, the actions are:

| Function | Actions (existing) | Resource scope |
|---|---|---|
| `RouterFunction` `orchestration.router.handler` | `dsql:DbConnect`, `dsql:DbConnectAdmin`; `verifiedpermissions:IsAuthorized`; `dynamodb:GetItem`, `dynamodb:PutItem`, `dynamodb:UpdateItem`, `dynamodb:ConditionCheckItem`, `dynamodb:DeleteItem`; `lambda:SendDurableExecutionCallbackSuccess`, `lambda:SendDurableExecutionCallbackFailure`; `secretsmanager:GetSecretValue`; `ssm:GetParameter` | DSQL cluster ARN; policy store ARN; idempotency table ARN; `function:<plan-item>:*` (version-qualified durable-execution resource); `secret:galaxy/dev/orchestration/m2m-client-secret*`; exact scheduling-defaults parameter ARN. No `events:PutEvents` (hub HTTP publish). |
| `CoordinatorFunction` `orchestration.coordinator.handler` | `dsql:DbConnect`, `dsql:DbConnectAdmin`; `dynamodb:GetItem/PutItem/UpdateItem/ConditionCheckItem/DeleteItem`; `lambda:SendDurableExecutionCallbackSuccess/Failure`; `lambda:InvokeFunction` (via `alias.grantInvoke`); SQS consume via `grantConsumeMessages` (`sqs:ReceiveMessage`, `sqs:ChangeMessageVisibility`, `sqs:GetQueueUrl`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes`) on the three delivery queues + their DLQs; `secretsmanager:GetSecretValue`; `ssm:GetParameter` | DSQL cluster ARN; idempotency + dedupe table ARNs; `function:<plan-item>:*`; plan-item `live` alias; three queues + DLQs only; `secret:galaxy/dev/orchestration/m2m-client-secret*`; exact parameter ARN. No `events:PutEvents`. |
| `PlanItemFunction` `orchestration.item_execution.handler` (durable) | `dsql:DbConnect`, `dsql:DbConnectAdmin`; `lambda:InvokeFunction`; `secretsmanager:GetSecretValue`; `AWSLambdaBasicDurableExecutionRolePolicy` (managed, attached by `GalaxyDurableFunction` because `durableConfig` is set) | DSQL cluster ARN; own `:live` alias ARN (rollover continuation); `secret:galaxy/dev/orchestration/m2m-client-secret*`. No `SendDurableExecutionCallback*` (it is the waiter). |
| `SweeperFunction` `orchestration.sweeper.handler` | `dsql:DbConnect`, `dsql:DbConnectAdmin`; `lambda:InvokeFunction` (via `alias.grantInvoke`); `secretsmanager:GetSecretValue`; `ssm:GetParameter` | DSQL cluster ARN; plan-item `live` alias; `secret:galaxy/dev/orchestration/m2m-client-secret*`; exact parameter ARN. |

**Secrets (names only, none created or read by the new code):**
`galaxy/dev/orchestration/m2m-client-secret`; the integration-hub registry secrets under
the `galaxy/dev/integration-hub/registry/` namespace (`<systemId>/<field>`, e.g. the
`api-key` of the `cosmos` and `oso` entries); the per-component callback HMAC secrets
`galaxy/dev/<component>/callback-hmac` (e.g. `galaxy/dev/inventory-sync/callback-hmac`,
`galaxy/dev/billing-bridge/callback-hmac`) read by the hub callback receiver. The bound
site is an identifier, never a secret, never a credential.

**Input validation.** The bound value is one of `sites_of(soi)`, validated on every
expansion by `validate_sample` (`^[A-Za-z0-9._-]{1,64}$`, unique, ≤ 100 sites; invalid →
400 `InvalidSample`, no item row) — the same guard already applied to fan-out sites. It
is written by a parameterized `INSERT` and read as data; the new code never interpolates
it into SQL, a URL host, a log message or HTML. The hub's registry allow-list and SSRF
guard are unchanged (no new outbound host; the site rides as a payload value mapped by
the delivered JSONata). `assert_no_secrets` on the outbox envelope and on `external_refs`
is unchanged.

**Authorization.** Cedar actions unchanged: `viewOrchestrationData` gates the job/plan
reads and the `siteId` filter; `orchestrationCommand` gates the plan-building trigger,
amendment and fallout actions. A caller lacking read authorization receives 403 with a
TMF `Error` and no site, item or plan data (the gate runs before any query, `reads.py`
module docstring). Possession of the data already implies access to the item's site id.

**Callback authentication.** Hub → Lambda system callbacks keep HMAC-SHA256 verification
in the integration-hub callback receiver (unchanged). Control callbacks keep the
`lambda:SendDurableExecutionCallbackSuccess/Failure` grant scoped to the plan-item
function's version-qualified durable-execution resource. This change adds no callback
endpoint, payload field or signing path.

### 10. Configuration

No new environment variable, SSM parameter, secret or feature flag. Existing settings the
unchanged paths use keep their delivered values: `GALAXY_PLAN_ITEM_FUNCTION_ARN`, `GALAXY_DSQL_HOST`,
`GALAXY_DSQL_REGION`, `GALAXY_DSQL_USER`, `GALAXY_HUB_URL`, `GALAXY_HUB_PUBLISH_URL`,
`GALAXY_SERVICE_ORDERING_API_URL`, `GALAXY_SERVICE_CATALOG_API_URL`,
`GALAXY_PRODUCT_ORDERING_API_URL`, `SCHEDULING_DEFAULTS_PARAMETER`,
`SCHEDULING_DEFAULTS_TTL_SECONDS`, `GALAXY_ROLLOVER_MARGIN_DAYS`,
`GALAXY_JEOPARDY_RISK_THRESHOLD`, `GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT`,
`GALAXY_M2M_SECRET_NAME`, `IDEMPOTENCY_TABLE_NAME`, `GALAXY_DEDUPE_TABLE`. No feature flag
or kill switch: the binding always applies; a flag to restore the previous behaviour would
leave every ordinary item without a site and the vendor refusal in place.

### 11. Error model

| Situation | Response / outcome | Mapping and source |
|---|---|---|
| Caller without `viewOrchestrationData`/`orchestrationCommand` | 403 TMF `Error` (`code`, `reason`), no data | delivered Cedar gate; unchanged; asserted for `GET /job/{id}`, `GET /job?siteId=`, `GET /processFlow/{id}` and plan read |
| Unknown plan, job, fallout task or manual task | 404 TMF `Error` | delivered `TmfApiError(NOT_FOUND)`; unchanged |
| Service order item's site fails `^[A-Za-z0-9._-]{1,64}$`, > 100 distinct sites, or an unmatched fan-out sample | 400 TMF `Error` reason `InvalidSample`; no plan, no added items, no outbox row | `InvalidSampleError` → `TmfApiError(VALIDATION)` (`plan_builder.py:422–425`, `commands.py:1062–1066`); unchanged |
| Service order item carries no service specification ref; malformed command body; mass-assignment key; unknown `fields=`; `siteId` filter longer than 128 chars; missing `Idempotency-Key` | 400 TMF `Error` (`InvalidInput` / `MissingIdempotencyKey` / named key) | delivered validators (`plan_builder.py:578–584`; `reads._text_filter` `reads.py:384–397`; commands); unchanged |
| Plan conflicted state (amendment on cancelled plan; action on a non-fallout item) | 409 TMF `Error` | delivered; unchanged |
| Policy service unavailable / upstream unavailable | 503 TMF `Error` | delivered fail-closed; unchanged |
| Item without a recorded site reaches Cosmos or OSO | Not an orchestration HTTP error. Vendor 400 `siteRef is required` → hub `error {code: "target-4xx", retryable: false}` → orchestration `HubError(retryable=False, code="target-4xx", message=...)` → `_is_retryable_failure` false → `_handle_failure` → `_handle_fallout`: item state `fallout`, `last_error` = redacted message (≤ 500 chars), one open fallout task (`failureReason` = the redacted message, `failureCode` null on this delivered path, `attempts` = attempt, `payload = {"stepId", "reason"}`, no secrets), one `PlanItemFalloutEvent` outbox row (no `siteId`) and one audit `stateChange`, all in one transaction | `services/integration-hub/src/integration_hub/domain.py:44, 57–63` (`target-4xx` not in `RETRYABLE_CODES`); `integration_hub/invoke.py:332–334` (target failure returned unchanged); `item_execution.py:1848–2005`; visible on `GET /falloutTask` and the event; operator recovers with `retry` (same refusal, no loop), `skip`, `compensate` (pre-PONR) or `cancel` from Studio |
| Item with no recorded site on any read | 200 with no `siteId` attribute | `reads.job_to_resource`, `manual_tasks.manual_task_to_resource`, event builders emit only when non-null |
| Plan read (`GET /processFlow/{id}`, `fields=processFlowSpecification`) | 200 with identity attributes and no `processFlowSpecification`; absence is normal | `reads.plan_to_resource` (`reads.py:632–673`); demo corrected (D7) |
| Repeated/duplicate build, duplicate revision, duplicate operator action | Original result (200, `created=False`, `revision_already_applied`, replayed response); no write, no event, no site recomputed | `UNIQUE (service_order_id)`, revision CAS, Powertools idempotency; unchanged |

Downstream errors keep their delivered mapping: retryable hub codes (`connection-error`,
`target-timeout`, `target-429`, `target-5xx`, `rate-limited`, `mapping-timeout`,
`mapping-error`, `hub-unavailable`) are retried by the durable step per the pattern's
`retryPolicy` and then fall out; non-retryable codes (`target-4xx`, `mapping-error` when
flagged, `mapping-not-active`, `unknown-system`, `unknown-operation`, `ssrf-blocked`,
`missing-path-param`, `duplicate-external-ref`) go straight to fallout. This change adds
no error code and changes no mapping.

### 12. Test design hooks

**Seed data.** Shared shapes for the suite (unit fixtures and the WSGI harness already
build them):

- Three-site order: `service_order(items=[service_order_item(item_id="soi-a",
  spec_id=SPEC_ID, sites=["site-a"]), … "site-b", … "site-c"])` with the published four-step
  pattern `pilot-check`, `cosmos-activate`, `oso-activate`, `service-live` (no fan-out
  group; `pilot-check` → both activations, `oso-activate` → `service-live`) → 12 items,
  4 per site.
- Fan-out pattern: `_fan_out_steps()` in `services/orchestration/tests/test_plan_builder.py:157–190`
  (`notify` manual → `per-site` fanOut repeating `activate`); the join item is
  `per-site`. Variants: single-site soi (`sites=["site-a"]`) and multi-site soi
  (`sites=["site-a","site-b","site-c"]`).
- Multi-site non-fan-out: one soi with `sites=["site-a","site-b","site-c"]` and
  `default_steps()` (`conftest.py:373–415`) → every item `site_id` None.
- No-site: one soi with `sites=None`/`[]` (no `place` key / empty `place`) → every item
  None.
- Duplicate place: a soi whose `service.place` is `[{"id": "site-a"},
  {"code": "site-a"}]` → `sites_of` `["site-a"]` → non-fan-out item binds `site-a`.
- Stored-without-site plan: rows seeded with `site_id=None` (extend `seed_item` calls) for
  the R4.1/R4.2 no-rewrite and duplicate-build checks.
- Default inventory for contract tests (`orchestration_wsgi.seed_default_inventory`,
  `:724`): `service_order_item(sites=["site-a"])`, pattern `resolved_pattern()`;
  items seeded with `site_id: "site-a"`.

**Seams and controls.**

| Double / seam | Location | Control used by the tests |
|---|---|---|
| `upstream` (`FakeUpstreamClient`), `service_order_item(sites=…)` | `services/orchestration/tests/conftest.py:328–347`, fixture `:467` | `upstream.orders[SERVICE_ORDER_ID] = service_order(...)`; one/several/no/duplicate `place`; `raises=` for 503 |
| `catalog` (`FakeCatalogClient`), `resolved_pattern(version=1, steps=…)` | `conftest.py:351–415`, fixture `:488` | `catalog.spec_refs`, `catalog.patterns` (no fan-out, fan-out); `raises=` for 500/503 |
| hub seam (`install_hub`, `HubOutcome`/`HubResult`) | `test_plan_builder.py`; `workflows/test_item_execution.py` | accepted/completed result with `external_ref`; `failed` with `HubError(retryable=False, code="target-4xx", message="siteRef is required")`; `retryable=True` codes for the layered-retry leg |
| `lambda_client` (`FakeLambdaClient`) | `conftest.py:102–120`, fixture `:495` | records `send_durable_execution_callback_success` (control callback `{"kind": "control", "command": "retry"|"compensate"|"cancel"|"skip"}`) and async `invoke` |
| `dsql` (`FakeDSQL`) + `seed_plan` / `seed_item` / `seed_fallout_task` / `seed_manual_task` | `services/orchestration/tests/fakedb.py`, `conftest.py:542–710` | seed stored `site_id` (value or None); read back item and manual-task rows; assert no `UPDATE` names `site_id` |
| durable local runner | `services/orchestration/tests/workflows/test_item_execution.py` | recorded hub results, control callbacks, rollover guard, fallout path |
| WSGI contract harness | `tests/contract/orchestration_wsgi.py` | `service_order(items=…)`, `service_order_item(sites=…)`, `call(method, path, json_body=…, headers=…)`, `reset_harness()`, `set_caller(PM_CALLER)`, `set_policy(decision="EXPLICIT_DENY")`, `set_upstream(raises=…)`, `set_catalog(raises=…)`, `catalog.patterns[PATTERN_ID]` |
| simulator WSGI harness | `tests/contract/cosmos_simulator_wsgi.py`, `tests/contract/fulfillment_simulator_wsgi.py` | body with `siteRef` → 201 with `siteRef` echoed; body with `siteRef: null`/absent → 400 `siteRef is required`, no work record |
| demo fake management API | `tests/integration/test_walking_skeleton_demo.py:575–607` (`_jobs` already returns per-site jobs), `:670–680` (plan view), `:2457` | drop `processFlowSpecification` from the fake plan view and the assertion; keep `job[]` with `siteId` per site (12 jobs), `state` completed at the end |

**Test levels per scenario** (the 26 scenarios of the delta; the full matrix is in the
HLD's "Test criteria" table): unit — `services/orchestration/tests/test_plan_builder.py`
(R1.1–R1.5, R4.2, helper precedence table), `test_commands.py` (R2.1–R2.4),
`test_reads.py` (R3.1–R3.3, R4.1, R5.1–R5.2), `test_events.py` (R3.4–R3.5),
`test_manual_tasks.py` (R3.6), `workflows/test_item_execution.py` (R3.7–R3.8); contract —
`tests/contract/test_plan_item_sites.py` (all read/event/manual-site/build shapes and the
dry-run R4.3–R4.4), `test_orchestration_contract.py` (extended), `test_manual_task_contract.py`
(extended); integration — `tests/integration/test_plan_item_sites.py`,
`test_walking_skeleton_demo.py` (R5.4); security — `tests/security/test_plan_item_sites.py`
(R3.9, R5.3), `tests/security/test_walking_skeleton_demo.py` (R5.4).

**Existing tests to update.** `services/orchestration/tests/test_plan_builder.py:323`
(`join["site_id"] is None` for the **multi-site** fan-out case) stays valid; any build
test whose single-site service order asserted a null `site_id` on ordinary items is
aligned to the rule. `tests/integration/test_walking_skeleton_demo.py:676` (fake plan
view `processFlowSpecification`) and `:2457` (assertion) drop the field. No other suite
asserts `processFlowSpecification` on the orchestration plan (verified by grep of
`tests/contract/test_walking_skeleton_demo.py` and the orchestration contract tests).
Unit coverage gate: ≥ 80 % line coverage on the changed modules (`plan_builder.py`,
`commands.py`); no coverage exclusion is needed — `bound_site` has two branches and the
`replace` wrapper is reached at both call sites.

### 13. Demo script and docs (HLD Q12)

**`scripts/demo-walking-skeleton.py`.** At the Act 3 plan check (lines 2925–2967):

1. Remove the `processFlowSpecification` expectation block (lines 2933–2938:
   `expect(plan.get("processFlowSpecification") == cfs_name, "plan
   processFlowSpecification is the CFS", ...)`). Keep the `"orchestration plan active"`
   (state `active`, jobs 12) and `"plan item count 12"` checks (lines 2927–2932, 2939–2944).
2. Keep the per-site assertion `observed_pairs == expected_pairs` (`(siteId, stepId)` over
   `MAIN_ORDER_SITE_LIST × PATTERN_STEP_IDS`, lines 2945–2956) and the
   `patternId`/`patternVersion` check (lines 2957–2967).
3. Add one job-state assertion over the same `jobs`: every job carries a `state` present
   and a member of the delivered item-state vocabulary (`pending`, `running`, `waiting`,
   `completed`, `failed`, `fallout`, `skipped`, `compensating`, `compensated`, `cancelled`,
   `rolled_over`), reporting the distinct states in its detail string. States advance
   during the run, so membership is asserted here and the terminal `completed` is already
   asserted later by the main-order leg.
4. Source of the assertions: the **plan read's embedded `job[]`** — `_read_plan(rt, cfg,
   admin, plan_id)` → `_plan_jobs(plan)` (the script already performs this read at this
   step; `GET /processFlow/{id}` and `GET /job` use the same `job_to_resource` mapping).
   No `GET /job?siteId=` call is added, so the request count and the row-9 request budget
   are unchanged. This resolves the HLD's second Open Question in favour of the embedded
   jobs; it is the same payload the assertions already read for `patternId`, `siteId` and
   `state` in the waiting/jeopardy/milestone legs (`:3002`, `:3011`, `:3254`).

**Docs.**
- `docs/demo/wire-walking-skeleton-demo.md`: replace the PASS list line `PASS  plan
  processFlowSpecification is the CFS  — specification=… expected=…` (line 404) with the
  plan check lines this change keeps/adds (plan active, item count 12, decomposition per
  site `sites=site-a,site-b,site-c pairs=12 expected=12`, pattern id and version, job
  states); the dry-run lines (line 297 `siteId: null` on every item, line 327 `PASS …
  dry run siteId null`) stay unchanged because the preview does not change; add a
  sentence in the Act 3 narrative that the 12 items carry `site-a`/`site-b`/`site-c` and
  that the work requests carry `siteRef`.
- `docs/runbooks/walking-skeleton-demo.md`: the plan statements (e.g. "Main order (12 plan
  items, `completed`)" line 231) gain that the 12 items carry `site-a`/`site-b`/`site-c`
  and that the Cosmos/OSO work requests carry their `siteRef`; the runbook has no
  `processFlowSpecification` reference to remove (verified by grep).
- `docs/demo/bind-plan-items-to-their-site.md` (new, row-10 owner): the site rule
  (fan-out branch site first, else the single site of the service order item; several or
  none → no site), the no-site path (vendor 400 → fallout, operator retry/compensate),
  the unchanged dry-run preview, the description-only contract change, and the demo
  command (`AWS_PROFILE=aws-toolkit python3 scripts/demo-walking-skeleton.py`).

### 14. Resolution of the HLD's "For detailed design" questions

| HLD question | Resolution | Section |
|---|---|---|
| Q1 Helper shape and placement | `bound_site(branch_site, soi) -> str \| None` (pure rule, `len(sites_of(soi)) == 1`) and `bind_item_site(item, soi) -> PlanItem` (`dataclasses.replace`) in `plan_builder.py`, exported in `__all__`; `site_of` unchanged so fingerprints and the diff do not move | §1 |
| Q2 Call sites | `plan_builder.py:588` (immediately after `_expand_item(soi, resolved)` at `:587`), `commands.py:1072` (in the `additions.append`); inserts at `plan_builder.py:763` and `commands.py:1219` keep `site_id=<bound value>`; ids, `depends_on`, PONR and pinned routing untouched | §1 |
| Q3 Rule precedence cases | table for the 12-item order, fan-out member, join of single- and multi-site items, multi-site and no-site items, duplicate `place`; fan-out member keeps its branch site | §1 |
| Q4 Amend path | `_run_amend` writes only `input_fingerprint` and `input_values` (`item_execution.py:803–871`); no `UPDATE` in `repository.py` names `site_id` (`:562` is a `WHERE` filter); `revisionAmended` `old_values`/`new_values` carry the old/new `siteId` from `input_values` (`commands.py:1155–1165, 1265–1278`) | §2, §4 |
| Q5 Reads and filter | `site_id = %s` predicate on the stored column, `_JOB_FIELDS`/`_MANUAL_TASK_FIELDS` include `siteId`; `job_to_resource` shared by `GET /job/{id}` and the embedded jobs of `GET /processFlow/{id}`; no new SQL, index or DDL | §3, §5 |
| Q6 Contracts | Exact new wording for `Job.siteId`, `ManualTask.siteId` and the three AsyncAPI bodies (§2 tables); `info.description` (line 21) unchanged; Redocly lint both files, `test_orchestration_asyncapi.py`, `test_orchestration_contract.py` subset, `npx openspec validate --strict`; A7: generated client not edited, comment parity advisory | §2 |
| Q7 Outbound payload and refusal | Payload keeps `siteId: null`; `siteRef: null` in the mapped body; `WorkRequest.siteRef` `min_length=1` → 400 `siteRef is required`; simulator WSGI harness covers 400 and 201; no mapping change | §5, §6, §11 |
| Q8 Failure-path mechanics | `target-4xx`, `retryable: false` (not in `RETRYABLE_CODES`) → `HubError` → `_is_retryable_failure` false → `_handle_fallout` (item `fallout`, one fallout task with `failureReason` the redacted message, `failureCode` null, `attempts`; one `PlanItemFalloutEvent`; audit; wait for operator); operator sequence retry → 400 → fallout again, then compensate; no retry loop | §4, §11 |
| Q9 Events | `events.py:191–192, 307–308, 338–339` emit `siteId` only when non-null; path `data.event.planItem.siteId`; envelope `type = galaxy.orchestration.<EventType>`, `source = urn:galaxy:orchestration`, `subject = item id`, extensions `correlationid`/`orderid`; fallout, jeopardy, milestone, plan-level builders untouched | §5 |
| Q10 Manual task | `insert_manual_task(... site_id=ctx.get("site_id"))` at creation (`item_execution.py:1007–1018`); a retry creates a fresh task with the same stored site or none; one open task per item via the partial unique index | §4, §5 |
| Q11 Tests and doubles | Seed shapes, fixtures/seams and controls (§12), scenario-to-level mapping, existing test updates; ≥ 80 % coverage on the two changed modules, no exclusions | §12 |
| Q12 Demo script and docs | Remove the `processFlowSpecification` expect block (`scripts/demo-walking-skeleton.py:2933–2938`); keep/add the plan-state, item-count, per-site pairs, pattern version and job-state assertions over the embedded `job[]`; no added API call; docs wording changes listed | §13 |
