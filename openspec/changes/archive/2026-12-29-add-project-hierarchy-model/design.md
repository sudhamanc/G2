# Design

## Context

See proposal.md — Why. The delivered model is order-derived and flat: an accepted
order creates or joins the customer's single active project, its `place[]` entries
become `project_site` rows, and there is no umbrella order, no sub-project, no
execution batch and no site release gate. The delivered TMF622 state machine
(`services/product-ordering/src/product_ordering/domain.py`, `ALLOWED_TRANSITIONS`)
lacks the two transitions the product-ordering delta declares as umbrella roll-up
exceptions (`acknowledged → failed`, `inProgress → cancelled`). Intake routing
(ADR-0019) already splits orders into transactional and agreement paths, and the
agreement reference is already validated at intake (delivered product-ordering
spec). Cross-component reads follow the M2M HTTP client pattern (project-management's
`order_client.py`, ADR-0015 event-as-trigger); the reverse edge (product-ordering
reading project-management at intake) is new. Binding constraints: AGENTS.md §2
(components and events), §5 (stack), §7 (us-east-2, Free plan, no VPC/NAT, no
always-on compute), §8.4 (DSQL limits), and the spec deltas in
`specs/{product-ordering,service-ordering,project-management}/spec.md`.

## Goals / Non-Goals

**Goals:**

- A model-level restructure only: umbrella roll-up, child-order references,
  rollout groups with own PM, releases as execution batches, site release
  lifecycle states and the live revision paths — exactly as the three spec deltas
  state.
- Keep every delivered behaviour intact: transactional-path orders, the delivered
  decomposition/orchestration chain for child and transactional orders, project
  feed mechanics, idempotency, outbox events, Cedar scoping.
- Carry the two umbrella roll-up transitions through the state machine, contract
  and code as internal-only transitions (ADR-0034).

**Non-Goals (design-level boundaries):**

- No release execution (child-order generation per released site), no readiness
  or serviceability gating, no bulk operations, no multi-level hierarchy — all
  out of scope per the proposal and deferred to later roadmap changes.
- No change to orchestration: it builds plans from service orders only, and an
  umbrella order produces none (ADR-0034 decision 4).
- No new event type on product-ordering; the parent roll-up rides the existing
  `ProductOrderStateChangeEvent`.
- No new agent, no new external system, no new transport.

## Decisions

1. **Umbrella roll-up is computed synchronously inside product-ordering, in the
   same DSQL transaction as the triggering child state change, acceptance or
   own-flow transition**, with the two declared exceptions carried as
   internal-only transitions (`ALLOWED_TRANSITIONS` stays the command set; a
   roll-up-only set adds `acknowledged → failed` and `inProgress → cancelled`).
   Command-driven transitions to those targets still reject with 409.
   → [ADR-0034](../../docs/adr/0034-umbrella-rollup-synchronous-internal-transitions.md).
   Alternatives rejected: event-driven roll-up consumer (latency, ordering,
   duplicate-delivery risk); scheduled sweeper (stale parent states); order-level
   durable execution (banned, AGENTS.md §2.2).
2. **Child-order intake validates the hierarchy references with a synchronous,
   fail-closed read of project-management** through a new `ProjectClient` in
   product-ordering (own M2M token, no cache, no retries in the request path;
   503 on unavailability, caller retries under the same `Idempotency-Key`). The
   base URL comes from a **component-neutral SSM configuration seam** — the PM
   stack writes `/galaxy/<env>/project-management/api-endpoint` from its own
   endpoint output; PO receives only the parameter name and resolves it at
   invocation (Parameters mechanism) — so there is **no stack-level PO → PM
   reference** and the delivered deploy order is unchanged (board m-4084,
   ADR-0035 revision). The umbrella-final 409 check is a local read.
   Only umbrella-order revisions read site release state; the revision-customer
   guard (present and intersecting the supplemented order's customer ids) is a
   local check applied to both umbrella revisions and child-order revisions.
   → [ADR-0035](../../docs/adr/0035-intake-hierarchy-reference-lookup-sync-project-management.md).
   Alternatives rejected: a local projection of project/site state (staleness
   would accept unreleased sites); post-acceptance validation (spec forbids a
   created-then-rejected order and its events); routing the read through the
   integration-hub `/invoke` seam (external-system boundary, extra hop, hub
   error model — ADR-0035 Alternatives); `Fn.importValue` cycle bypass
   (breaks fresh bootstrap).
3. **The release-driven hierarchy is new project-management tables**
   (`project_rollout_group`, `project_release`, `project_release_site`, plus a
   typed `release_state` and `rollout_group_id` on `project_site`), with the
   change path (`inPlace`/`inFlightChange`/`changeOrder`) and `live` **derived at
   read time, never stored**, and releasing as one atomic DSQL transaction with
   transactional-outbox events. Pre-existing sites are backfilled `released` by
   the migration — no event, no audit entry.
   → [ADR-0036](../../docs/adr/0036-release-driven-hierarchy-pm-tables-derived-change-path.md).
   Alternatives rejected: storing the change path or a `live` flag (drift);
   modelling the hierarchy in product-ordering (ownership); a jsonb hierarchy
   blob (not indexable in DSQL).
4. **product-ordering stamps the order classification** (umbrella / child /
   transactional) and the parent/agreement/project references as declared Galaxy
   extensions on the ProductOrder resource and its events; service-ordering
   reads the classification event-as-trigger (ADR-0015) and skips decomposition
   for umbrellas and umbrella revisions, rejecting the synchronous decomposition
   command with 409. Exact field names and shapes are contract decisions for the
   detailed design (the proposal leaves them open).
5. **New project-management commands are TMF630 REST** with `Idempotency-Key`,
   customer-scoped Cedar authorization (new actions for `rolloutGroup` and
   `release` commands, fail-closed 503 on policy outage) and the delivered
   per-component audit trail. Group/release/site-state changes publish exactly
   one event each via the transactional outbox; rejected and duplicate commands
   publish nothing.
6. **The roll-up mapping is Galaxy's** (TMF622 v5 has no native parent roll-up):
   zero children never map to a completion outcome; own-flow states
   (`pending`, `held`, cancellation states, `cancelled`, `rejected`) are never
   overwritten by the roll-up; a final roll-up state (`completed`, `failed`,
   `partial`) is final and blocks later child orders with a 409. This mapping is
   fixed by the spec deltas; the design only places it (decision 1).

## Risks / Trade-offs

- **Hot-umbrella OCC contention** (many children completing at once update one
  parent row) → jittered-backoff OCC retry in the same transaction (AGENTS.md
  §8.4); showcase volumes (≤ 20 children per umbrella) bound it.
- **Intake availability coupled to project-management** for child orders →
  fail-closed 503, idempotent retry, DLQ on the async entry; transactional and
  umbrella acceptance unaffected (ADR-0035).
- **Residual workflow limitation (human-accepted):** a child order naming an
  umbrella in an own-flow final state (`cancelled`/`rejected`) is not explicitly
  rejected at intake; the roll-up simply never runs for it. Recorded in the
  proposal; no spec change.
- **Revision scope-change detection** (products, quantities, characteristics,
  places per site) is the most intricate new logic → confined to umbrella-order
  revisions; child/transactional revisions keep delivered rules; date-only
  revisions unaffected (spec scenarios).
- **Backfill migration correctness** (pre-existing sites `released`, no events,
  no audit) → migration test asserting no outbox rows and no audit entries for
  the backfill; re-runnable guard.
- **Contract drift risk:** the state machine contract must carry the two
  internal-only exceptions or Schemathesis/contract tests will contradict the
  spec delta → contract change is a task; reviewers check command paths still
  409.

## Migration Plan

1. **project-management artifacts:** migrations (new tables; `release_state` +
   `release_state` + `rollout_group_id` on `project_site`; backfill `released`),
   contracts (`rolloutGroup`, `release`, extended `projectSite`), new commands,
   events, Cedar actions, MCP tools, and the SSM parameter
   `/galaxy/<env>/project-management/api-endpoint` written from the stack's own
   `ApiEndpoint` output. Additive only.
2. **product-ordering artifacts:** migrations (typed `parent_order_id`,
   `project_external_id` reference columns; classification), `ProjectClient`
   (base URL resolved at invocation from the SSM parameter name), intake
   validation, roll-up, state machine exceptions, contracts (ProductOrder
   extensions, 409 responses, state machine documentation).
3. **service-ordering artifacts:** decomposition exclusion reading the stamped
   classification (no contract change).
4. **UIs last:** Project Portal hierarchy views, Studio cockpit umbrella view.
5. **Stack deploy order is unchanged** (delivered runbook: ProductOrdering
   before ProjectManagement — the PM stack consumes the PO `ApiEndpoint`
   output). The SSM seam breaks the reverse edge instead of reordering the
   stacks: until the PM stack has deployed and written the parameter,
   child-order intake fails closed with 503 (ADR-0035 semantics); smoke checks
   run after both stacks.
6. **Rollback:** every migration is additive; rollback drops the added
   columns/tables. No delivered behaviour depends on the new structures, so a
   component can roll back independently (product-ordering first, then
   project-management).
7. CPQ simulator gains umbrella/child order templates (demonstration mechanism
   only, baseline §0).

## Open Questions

(none — the proposal's open items are design decisions recorded above; exact
contract field names are deferred to the detailed design without changing any
spec.)

## High-level design

### Component view

```mermaid
flowchart LR
    CPQ["CPQ simulator<br/>(existing; new umbrella/child templates)"]

    subgraph galaxy["Galaxy (us-east-2, serverless)"]
        PO["product-ordering<br/>MODIFIED: classification, hierarchy refs,<br/>roll-up, ProjectClient, state machine exceptions"]
        SO["service-ordering<br/>MODIFIED: skips umbrella decomposition"]
        ORCH["orchestration<br/>(existing, unchanged)"]
        PM["project-management<br/>MODIFIED: rollout groups, releases,<br/>site release state, 5 new events"]
        EH["event-hub<br/>(existing, unchanged)"]
        IA["identity-access<br/>MODIFIED: new Cedar actions"]
        PORTAL["Project Portal<br/>MODIFIED: hierarchy views"]
        STUDIO["Galaxy Studio<br/>MODIFIED: umbrella cockpit view"]
    end

    BUS[("EventBridge custom bus<br/>+ SQS/DLQ per consumer<br/>(existing)")]
    DSQL_PO[("DSQL product-ordering<br/>product_order + refs<br/>(existing table, new columns)")]
    DSQL_PM[("DSQL project-management<br/>+ rollout_group, release,<br/>release_site (new tables)")]
    DDB[("DynamoDB idempotency<br/>(existing)")]
    SM[("Secrets Manager<br/>M2M tokens (existing)")]

    CPQ -->|"TMF622 sync REST / async SQS"| PO
    PO -->|"acceptance + state events (outbox)"| BUS
    BUS -->|"ProductOrderStateChangeEvent"| SO
    BUS -->|"order events"| PM
    PO -->|"sync M2M read: project, sites,<br/>release state (NEW edge)"| PM
    SO -->|"service orders"| ORCH
    PM -->|"group/release/site events (outbox)"| BUS
    BUS -->|"live updates"| PORTAL
    BUS -->|"ops views"| STUDIO
    IA -.->|"Cedar decisions"| PM
    IA -.->|"Cedar decisions"| PO
    PO --> DSQL_PO
    PM --> DSQL_PM
    PO --> DDB
    PM --> DDB
    PO -.-> SM
    PM -.-> SM
```

New: the `project_rollout_group` / `project_release` / `project_release_site`
tables, the product-ordering → project-management sync read edge (a **runtime**
edge — the base URL arrives through the SSM config seam, board m-4084; there is
no stack-level PO → PM reference), the five new project-management event types.
Everything else is modified or unchanged.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| product-ordering | Classify orders (umbrella/child/transactional); validate child references and released-site gate; compute and apply the umbrella roll-up (internal transitions incl. the two declared exceptions); reject child orders against final roll-ups; revision classification and umbrella-revision path check; stamp classification + references on resource and events | TMF622 `ProductOrder` (extended), TMF651 agreement read (delivered) | `product-ordering` |
| service-ordering | Skip decomposition for umbrella orders and their revisions (no service orders, no run, no failure report, no event); refuse the synchronous decomposition command with 409 | TMF641 `ServiceOrder` (unchanged shape) | `service-ordering` |
| project-management | Rollout groups (sub-projects, own PM); releases as execution batches with atomic release; site release lifecycle state + derived change path; feed from accepted orders per intake path (auto-release transactional, unreleased umbrella sites, child joins referenced project); per-site aggregation and milestones from released execution orders only; 5 new events; backfill migration | TMF630-conformant custom `customerProject`, `projectSite`, new `rolloutGroup`, `release` | `project-management` |
| orchestration | No change — builds plans from service orders only; an umbrella order has none | TMF701 (unchanged) | `orchestration` |
| identity-access | New Cedar actions for `rolloutGroup` and `release` commands, customer-scoped, fail-closed | TMF672-shaped roles (delivered) | `identity-access` |
| event-hub | No change — new event types flow through the existing hub/listener and bus | TMF688 (unchanged) | `event-hub` |
| Project Portal / Studio | Hierarchy views (groups, releases, own group PM), site release state and change path, umbrella roll-up display | — | `project-portal`, `studio` (specs unchanged) |
| CPQ simulator | Umbrella and child order templates (demonstration only) | — | `simulators` |

### Key flows

#### Sync path — child-order intake (main path)

```mermaid
sequenceDiagram
    autonumber
    participant CPQ as CPQ simulator
    participant API as API Gateway (Cognito/M2M JWT)
    participant PO as product-ordering intake
    participant PM as project-management (M2M read)
    participant DSQL as DSQL (product-ordering)
    participant BUS as EventBridge bus

    CPQ->>API: POST /productOrder (parent, agreement, project refs; Idempotency-Key)
    API->>PO: authorized request
    PO->>PO: routing rule + agreement validation (delivered)
    PO->>PO: local checks: parent exists, is umbrella,<br/>not a child/revision, roll-up not final (else 400/409)
    PO->>PM: GET project + sites (one bounded lookup)
    alt project/site lookup unavailable
        PM-->>PO: 5xx / timeout
        PO-->>CPQ: 503 TMF Error (fail closed, nothing stored)
        CPQ->>API: retry, same Idempotency-Key
        API->>PO: re-run validation → exactly one order
    else lookup ok
        PM-->>PO: project (customer, state) + site release states
        PO->>PO: place gate: non-project place → 400;<br/>unreleased site → 409 naming site + state
        PO->>DSQL: tx: insert order (classification, refs),<br/>outbox ProductOrderCreateEvent
        PO-->>CPQ: 201 ProductOrder (state acknowledged)
        PO->>BUS: publish create event (carries refs)
    end
```

#### Async path — child state change rolls up to the umbrella

```mermaid
sequenceDiagram
    autonumber
    participant ORCH as orchestration / status report
    participant PO as product-ordering apply path
    participant DSQL as DSQL (product-ordering)
    participant BUS as EventBridge bus
    participant PM as project-management consumer
    participant UI as Project Portal / Studio

    ORCH->>PO: fulfillment status report (child po-c)
    PO->>DSQL: tx: apply child transition (validate vs command set)
    Note over PO,DSQL: load parent (typed parent_order_id)<br/>evaluate roll-up mapping
    alt mapped state differs from umbrella state
        PO->>DSQL: tx (same or OCC-retried): apply umbrella transition<br/>+ outbox rows: child event + parent event
        PO->>BUS: publish ProductOrderStateChangeEvent (child)<br/>+ ProductOrderStateChangeEvent (parent roll-up)
        BUS->>PM: consume both (idempotent on event id)
        PM->>UI: projections update (umbrella state, site views)
    else no change / redelivery / rejected
        PO->>BUS: nothing published
    end
```

Leaving an own-flow state (`held` → `inProgress` via unhold, `pending` →
`inProgress` via `informationProvided`) follows the same path: the delivered
transition applies first, then the roll-up moves the umbrella if the mapped
state differs, publishing one event per change (spec scenarios).

#### Failure path — release atomicity and reference-lookup outage

```mermaid
sequenceDiagram
    autonumber
    participant PM as project manager (Cognito JWT)
    participant PMS as project-management
    participant VP as Verified Permissions (Cedar)
    participant DSQL as DSQL (project-management)

    PM->>PMS: POST release {id}/release (Idempotency-Key)
    PMS->>VP: Cedar decision (customer-scoped)
    alt policy service unavailable
        VP-->>PMS: error
        PMS-->>PM: 503 TMF Error (fail closed, no change)
    else allowed
        PMS->>DSQL: tx: load release sites
        alt any site already released
            PMS-->>PM: 409 naming site + state; release stays pending;<br/>no events published
        else all sites unreleased
            PMS->>DSQL: tx: release → released, sites → released,<br/>outbox: 1 ReleaseStateChangeEvent + 1 ProjectSiteStateChangeEvent per site
            PMS-->>PM: 200 release released
            Note over PMS: duplicate under same key →<br/>original result, no further events
        end
    end
```

Orchestration flows are unchanged: child and transactional orders walk the
delivered decomposition → plan → plan-item durable executions chain; no plan
coordinator or plan-item execution is added, because an umbrella order produces
no service orders and therefore no plan (ADR-0034).

### Events and interfaces

Produced (all CloudEvents 1.0 on the existing bus, transactional outbox, exactly
one per change, nothing for rejected or duplicate commands):

| Event (CloudEvents `type`) | Producer | Consumers | Purpose |
|---|---|---|---|
| `galaxy.project-management.RolloutGroupCreateEvent` | project-management | Project Portal, Studio, hub listeners | Group created |
| `galaxy.project-management.RolloutGroupStateChangeEvent` | project-management | Project Portal, Studio, hub listeners | Group name/PM/membership change |
| `galaxy.project-management.ReleaseCreateEvent` | project-management | Project Portal, Studio, hub listeners | Release created (`pending`) |
| `galaxy.project-management.ReleaseStateChangeEvent` | project-management | Project Portal, Studio, hub listeners | Release released; pending-release membership change |
| `galaxy.project-management.ProjectSiteStateChangeEvent` | project-management | Project Portal, Studio, hub listeners | Site release state change (`unreleased → released`) |
| `galaxy.product-ordering.ProductOrderStateChangeEvent` (existing type) | product-ordering | Project Portal, Studio, project-management projection, hub listeners | Additionally emitted for an umbrella on each roll-up change, alongside the child's own event |

Consumed (unchanged contracts): `ProductOrderStateChangeEvent` /
`ProductOrderCreateEvent` by project-management (order feed) and service-ordering
(decomposition); the delivered order-feed queue/DLQ pattern. No new event type on
product-ordering; no decomposition or failure event for an umbrella or its
revision.

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| Order classification, parent/agreement/project references, roll-up state | product-ordering | Typed columns on `product_order`; roll-up state is the order's own `state` column |
| Rollout groups, releases, site membership, site `release_state` | project-management | New tables + column (ADR-0036) |
| Project, sites, milestones, RAID, tasks, audit | project-management | Delivered ownership |
| Service orders, orchestration plans, plan items | service-ordering / orchestration | Unchanged; none for umbrellas |

Derived views (read models, never stored): site change path and `live`
(release state + released execution order item states); per-site fulfillment
roll-up and services (released execution orders only — umbrella items never
appear); umbrella milestone jeopardy/achievement (child orders' items);
Project Portal and Studio views (event-fed projections, AppSync Events).

### Integration

- **CPQ simulator**: new umbrella (agreement path) and child order templates —
  demonstration mechanism only (baseline §0); the requirement is platform
  behaviour.
- **product-ordering → project-management**: new synchronous M2M HTTP read
  (transport: sync REST; auth: the component's own M2M client-credentials token
  from Secrets Manager; base URL from the SSM config seam
  `/galaxy/<env>/project-management/api-endpoint`, written by the PM stack from
  its own endpoint output and resolved at invocation — infrastructure-written,
  never request-derived, so no SSRF surface; board m-4084). No simulator
  needed: both are Galaxy components; tests use the delivered in-process/stub
  patterns.
- No new external system, transport or callback; no polling added.

### Agents and MCP

- **project-management MCP tools**: `rolloutGroup` create/rename/assign-PM/
  membership and `release` create/membership/release commands, plus site reads
  with release state and change path — used by the project-status agent and
  galaxy-copilot routing.
- **product-ordering MCP tools**: child-order intake surfaces the new rejection
  reasons (400 missing/invalid reference, 409 unreleased site, 409 final
  roll-up, 409 revision path) through the existing TMF-shaped errors; umbrella
  roll-up state is readable on the order.
- No new agent; model profiles unchanged (BYO-model via `model-registry`);
  agents act only through AgentCore Gateway tools, never direct database access.

### Security

- **Trust boundaries**: CPQ (external, untrusted) → intake; PM users (Cognito
  JWT) → project-management REST; service-to-service M2M (product-ordering →
  project-management read); event consumers on the bus.
- **AuthN**: Cognito JWT authorizer on both APIs (delivered); M2M client
  credentials for the internal read and event publishing (delivered per-component
  identities, ADR-0003).
- **AuthZ**: Verified Permissions (Cedar), customer-scoped, fail-closed — new
  actions for `rolloutGroup` and `release` commands; a PM sees only assigned
  customers; group own-PM assignment validated against active PMs assigned to
  the project's customer (400 otherwise).
- **Secrets**: M2M tokens and any new references stay in Secrets Manager; no
  secrets in code, events, step results or logs.
- **Data classification**: order payloads, site references and hierarchy data are
  customer business data (confidential); references are ids only; no PII added
  to events or audit beyond the delivered trail. Callback/agent/tool inputs
  validated as delivered.

### NFRs

- **Latency (sync APIs):** child-order intake p95 ≤ 3 s including the bounded
  project-management lookup (connect 2 s / read 3 s, one round trip); umbrella
  roll-up adds ≤ 200 ms p95 to the triggering transition (same transaction);
  release command p95 ≤ 2 s for ≤ 200 sites; site reads with derived change path
  p95 ≤ 500 ms.
- **Volumes (showcase):** ≤ 50 sites per project, ≤ 20 child orders per
  umbrella, ≤ 500 orders/day; OCC retry budget ≤ 5 attempts with jittered
  backoff on the umbrella row.
- **Availability:** intake stays available for transactional and umbrella orders
  regardless of project-management; child-order intake fails closed (503) when
  the lookup is unavailable — no order stored, idempotent retry creates exactly
  one. Event delivery keeps the delivered SQS redrive (maxReceiveCount 5) + DLQ.
- **Failure recovery:** OCC-conflict retry on roll-up and release transactions;
  outbox sweeper republishes unpublished rows (delivered); DLQ redrive for
  exhausted events; backfill migration re-runnable.
- **Idle cost:** near zero — every new component is Lambda/on-demand (DSQL,
  EventBridge, SQS, DynamoDB, API Gateway); **no service with an hourly charge
  is added**, so no cost ADR is needed (AGENTS.md §7).
- **Test criteria:** every spec scenario in the three deltas maps to ≥ 1
  automated test (traceability matrix in `factory/test-report.md`); roll-up
  matrix covers all final-child combinations and the two exception transitions;
  Schemathesis contract tests cover the new 400/409/503 responses and the
  state-machine exceptions; integration tests against the CPQ simulator templates
  (umbrella → groups → releases → child orders → roll-up → revision paths);
  migration test asserts the backfill produces no events and no audit entries;
  idempotency tests for duplicate commands on both entries; ≥ 80% line coverage
  on changed packages.

### Platform fit (AWS)

Services used: Lambda (all new logic), API Gateway HTTP API, Aurora DSQL (new
tables/columns), EventBridge custom bus + SQS/DLQ (events), DynamoDB
(idempotency), Cognito + Verified Permissions (auth), Secrets Manager (M2M),
SSM Parameter Store (one free config parameter, board m-4084), AppSync Events
(UI live updates). All in **us-east-2**, no VPC/NAT, Free-plan
services only, no cross-Region features, no always-on compute — satisfies
AGENTS.md §7. Tagging `project=galaxy`, `env=dev`, `component=<component>` per
delivered convention.

## Detailed design

This section makes the accepted HLD buildable. It resolves every "For detailed
design" question the architect listed (mapping below), then specifies contracts,
data model, workflows, handlers, integration, MCP/agents, UI, security,
configuration, the error model and the test hooks. Nothing here contradicts the
three spec deltas; where the proposal left a contract decision open (extension
field names, Cedar action names, the read-model endpoint), this section fixes
it without changing any spec.

### Resolution of the HLD's "For detailed design" questions

| # | HLD question | Resolved in | Decision |
|---|---|---|---|
| 1 | ProductOrder extension field names/shapes | **Contracts › product-ordering** | `orderClassification` (6-value enum), `parentOrderReference`, `projectReference` as declared Galaxy extensions; agreement stays `agreementReference` |
| 2 | DSQL DDL, migration numbers, backfill guard | **Data model** | PM `0123`–`0137` (15 files), PO `0026`–`0034` (9 files) — DSQL-conformant: plain `ADD COLUMN` + `ADD CONSTRAINT … NOT VALID` + `ALTER TABLE ASYNC … VALIDATE CONSTRAINT` (blocker D1); nullable `release_state` + re-runnable `UPDATE … WHERE release_state IS NULL` backfill |
| 3 | Roll-up applier hook points + OCC wrapper | **Workflows › roll-up**, **Handlers** | Hooked into `reports.py`, `cancellation.py`, `accept.py`, `unhold`; one shared `apply_rollup()` inside the existing `galaxy_common.db.transaction()` OCC retry |
| 4 | `ProjectClient` endpoint/payload/error mapping | **Integration**, **Contracts › project-management** | Two bounded reads sharing the transport: `GET /customerProject/{id}/releaseView` (child intake, project reference known) and `GET /order/{orderId}/releaseView` (umbrella-revision intake, the authoritatively linked project); connect 2 s / read 3 s, no retries, fail-closed 503 |
| 5 | Revision scope-change detection + tests | **Workflows › umbrella-revision path check** | Per-site diff: order-level item digest + place-set membership; tests in **Test design hooks** |
| 6 | Cedar policy/action names | **Security and IAM** | `manageRolloutGroup`, `manageRelease`, `readProjectReleaseView` (customer-scoped, fail closed) |
| 7 | AsyncAPI channel additions | **Contracts › asyncapi** | Five new PM channels; PO roll-up documented on the existing `productOrderStateChange` channel (no new type) |
| 8 | UI routes/components | **UI** | Portal `/projects/$projectId` hierarchy panel; Studio `/operations/orders` umbrella cockpit |

### Contracts

**`contracts/openapi/product-ordering.yaml` (v1.3.0 → v1.4.0).** Adds three
declared Galaxy extensions on `ProductOrder` and the create payload:

- `orderClassification` — `OrderClassification` enum
  `umbrella | umbrellaRevision | child | childRevision | transactional |
  transactionalRevision`. **Server-assigned at acceptance**, never accepted on
  a create payload and never patchable (the closed `ProductOrderCreate`
  allowlist rejects it; the closed `ProductOrderUpdate` allowlist rejects it).
  A revision is classified by the order it supplements; `childRevision`
  inherits the original child's references and is excluded from every roll-up.
- `parentOrderReference` — `ParentOrderReference` (`id` required, `href`,
  `@type: ProductOrderRef`). Present on child orders and child-order revisions
  only. Accepted on the create payload.
- `projectReference` — `ProjectReference` (`id` required, `href`,
  `@type: CustomerProjectRef`). The `id` is the project-management
  `customerProject.id`. Present on child orders and child-order revisions
  only; absent on umbrellas, umbrella revisions and transactional
  orders/revisions. Accepted on the create payload; on an **umbrella
  revision** a supplied reference is a consistency check only — it must equal
  the supplemented umbrella order's linked project and belong to the
  umbrella's customer, is rejected `400 InvalidReference` naming
  `projectReference` on any mismatch, is not stored and is not echoed on the
  accepted revision; it never selects the project or decides the release-state
  gate.

The agreement reference stays the delivered `agreementReference`
(`AgreementReference`); a child order carries the **parent's** agreement. The
info description now documents the two internal-only roll-up transitions
(`acknowledged → failed`, `inProgress → cancelled`) on the state machine; the
`POST /productOrder` description carries the classification, child-reference
validation, the revision customer rule (present and intersecting customer
party ids for umbrella and child-order revisions), released-site gate and
umbrella-revision path check (including
the umbrella-revision project linkage and the `projectReference` validation
rules); the `fulfillmentStatusReport` and `unhold` descriptions carry the
roll-up re-evaluation; the `PATCH` description states the roll-up state is not
settable. New error reasons (see **Error model**): `400 InvalidReference`,
`409 ParentRollupFinal | SiteNotReleased | SiteChangePathRequired`,
`503 ProjectManagementUnavailable`. Examples for an umbrella and a child order
are added to the create operation, plus a `400` example for an umbrella
revision naming another project and a `503` example for the umbrella order's
project link not yet projected.

**Versioning note (F-01/F-02 amendment, board m-4305; SEC-6 wording amendment
folded).** This change is unreleased: the F-01/F-02 contract amendment and the
SEC-6 revision-customer wording amendment (present and intersecting customer
party ids for umbrella and child-order revisions) are folded into the same
`1.4.0` bump (no second version bump), and into the same `1.5.0` bump for
project-management. The generated `@galaxy/api-clients` clients are
regenerated from the amended contracts.

**`contracts/openapi/project-management.yaml` (v1.4.0 → v1.5.0; F-01 amendment
folded into the same bump).** Adds two TMF630-conformant custom resources,
extends `projectSite`, and adds the **order-scoped internal release view**:

- `RolloutGroup` (+ `RolloutGroupCreate`, `RolloutGroupPatch`,
  `RolloutGroupManagerCommand`, `RolloutGroupSiteCommand`,
  `RolloutGroupMemberSite`, `RolloutGroupCollection`) and `Release` (+
  `ReleaseCreate`, `ReleaseSiteCommand`, `ReleaseMemberSite`,
  `ReleaseCollection`, `ReleaseState`, `SiteReleaseState`, `SiteChangePath`).
- `ProjectSite` gains `releaseState` (`unreleased | released`), `changePath`
  (`inPlace | inFlightChange | changeOrder`, **derived, read-only**),
  `rolloutGroupId` (nullable, read-only) and `releaseId` (nullable, read-only,
  derived from the membership table). `ProjectSiteFields` and the site list
  filters gain `releaseState`, `rolloutGroupId`, `releaseId`.
- New paths: `rolloutGroup` (GET/POST), `rolloutGroup/{id}` (GET/PATCH),
  `rolloutGroup/{id}/assignManager|assignSite|removeSite` (POST), `release`
  (GET/POST), `release/{id}` (GET), `release/{id}/addSite|removeSite|release`
  (POST), the internal `customerProject/{id}/releaseView` (GET) and the new
  internal order-scoped **`order/{orderId}/releaseView`** (GET,
  `getOrderProjectReleaseView`) — the **umbrella→project linkage** (F-01,
  board m-4230/m-4305). The order-scoped read takes the TMF622 product order id
  (the supplemented umbrella order's id), resolves the linked customer project
  through the unique order-feed link `project_order.order_id` (written by the
  order-feed projection when the umbrella's create event is processed), and
  returns the same `ProjectReleaseView` schema. Same Cedar action
  (`readProjectReleaseView`), same M2M-only binding to the product-ordering
  M2M client, fail closed; an unknown order or an order not yet linked is
  `404` (product-ordering maps an order-scoped `404` to fail-closed `503`).
  The existing `getProjectReleaseView` description is scoped to child-order
  intake and cross-references the order-scoped sibling; the
  `ProjectReleaseView` schema description and the `release` tag note both
  reads. No new path-level authorization, secret, IAM grant or infra route
  (the PM proxy route covers the new path).
- New tags `rolloutGroup` and `release`; the info description carries the
  release-driven-hierarchy bullet (now noting both internal release views).

**`contracts/asyncapi/project-management.yaml` (v1.2.0 → v1.3.0).** Five new
channels, messages, body schemas and publish operations:
`RolloutGroupCreateEvent`, `RolloutGroupStateChangeEvent`,
`ReleaseCreateEvent`, `ReleaseStateChangeEvent`,
`ProjectSiteStateChangeEvent` (see **Contracts › events** below). The produced
count goes fourteen → nineteen; the five are not order-tied, so they carry no
`orderid` extension.

**`contracts/asyncapi/product-ordering.yaml` (v1.0.0 → v1.1.0).** No new event
type. The `productOrderStateChange` channel, the
`ProductOrderStateChangeEvent` message and the `publishProductOrderStateChange`
operation document the **parent roll-up emission**: a child state change that
moves the umbrella publishes one additional event of the existing type with the
umbrella id as `subject`/`orderid`, committed in the same transaction. The
`ProductOrderCreateEventBody` description notes the create event now carries
`orderClassification`, `parentOrderReference` and `projectReference`.

All four lint clean with `npx --yes @redocly/cli lint` (the two pre-existing
`operation-2xx-response` warnings on `projectAcceptance` and the four
pre-existing `security-defined` warnings on the PM consume operations are
unchanged from the baseline; no new warnings).

#### Events produced (transactional outbox, exactly one per change)

| CloudEvents `type` | Subject | Producer trigger | `orderid` |
|---|---|---|---|
| `galaxy.project-management.RolloutGroupCreateEvent` | group id | group create commit | no |
| `galaxy.project-management.RolloutGroupStateChangeEvent` | group id | rename / own-PM assign-clear / membership commit | no |
| `galaxy.project-management.ReleaseCreateEvent` | release id | release create commit | no |
| `galaxy.project-management.ReleaseStateChangeEvent` | release id | release released **or** pending membership change commit | no |
| `galaxy.project-management.ProjectSiteStateChangeEvent` | site id | per site, on release commit (`unreleased → released`) | no |
| `galaxy.product-ordering.ProductOrderStateChangeEvent` (existing) | umbrella id | roll-up change commit (next to the child's event) | yes |

Rejected and duplicate commands publish nothing. The backfill of pre-existing
sites produces no `ProjectSiteStateChangeEvent` (a data migration, not a state
change).

### Data model

DSQL rules apply throughout (AGENTS.md §8.4, `galaxy-dsql`): UUID primary keys,
`text` + `CHECK` enums (no `CREATE TYPE`), every filtered/sorted field a typed
column (`jsonb` is not indexable), `CREATE INDEX ASYNC`, one DDL statement per
transaction, parameterized SQL only. Each component owns its tables; there are
**no cross-component foreign keys** (product-ordering stores the project
reference as a typed text column, never an FK into project-management).

**DSQL `ALTER TABLE` constraint rule (blocker D1).** DSQL rejects **any inline
column constraint on `ADD COLUMN`** with SQLSTATE `0A000` (`ALTER TABLE ADD
COLUMN with constraint not supported`) — the supported `ADD [COLUMN]` syntax
carries no column constraints. A new column that needs a `CHECK` or `FOREIGN
KEY` is therefore added in three separate one-statement migrations: (1) plain
`ALTER TABLE … ADD COLUMN`; (2) `ALTER TABLE … ADD CONSTRAINT … CHECK/FOREIGN
KEY … NOT VALID` (the constraint applies to new writes immediately); (3)
`ALTER TABLE ASYNC … VALIDATE CONSTRAINT …` (validates existing rows as an
async DDL job). Precedent: product-ordering `0018`/`0019`
(`ck_product_order_intake_path`), project-management `0116`/`0117`
(`ck_project_appointment_source`); FK-to-existing-table uses the same
`ADD CONSTRAINT … NOT VALID` + `VALIDATE CONSTRAINT` path (DSQL release notes
2026-08-03 for CHECK, 2026-08-26 for FK). `CREATE TABLE` with inline
constraints (PRIMARY KEY / REFERENCES / CHECK / UNIQUE) is unaffected and is
used for the new tables below.

**project-management** (next migration numbers after `0122`; conformant
constraint pattern — plain `ADD COLUMN`, then `ADD CONSTRAINT … NOT VALID`,
then `ALTER TABLE ASYNC … VALIDATE CONSTRAINT`, one DDL statement per file;
**15 files, 0123–0137**):

```sql
-- 0123_project_rollout_group.sql
CREATE TABLE project_rollout_group (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id  uuid NOT NULL REFERENCES project_customer_project(id),
  customer_external_id text NOT NULL,
  name                 text NOT NULL,
  own_pm_user_id       text,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_rollout_group_name CHECK (length(btrim(name)) > 0)
);

-- 0124_project_release.sql
CREATE TABLE project_release (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  rollout_group_id    uuid NOT NULL REFERENCES project_rollout_group(id),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  state               text NOT NULL DEFAULT 'pending',
  released_at         timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_release_state CHECK (state IN ('pending', 'released'))
);

-- 0125_project_release_site.sql  (a site is in at most one release)
CREATE TABLE project_release_site (
  release_id uuid NOT NULL REFERENCES project_release(id),
  site_id    uuid NOT NULL REFERENCES project_site(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (release_id, site_id),
  CONSTRAINT uq_project_release_site_site UNIQUE (site_id)
);

-- 0126_project_site_release_state.sql  (plain ADD COLUMN; nullable; backfilled in 0132)
ALTER TABLE project_site ADD COLUMN release_state text;

-- 0127_project_site_rollout_group_id.sql  (plain ADD COLUMN; group membership lives here)
ALTER TABLE project_site ADD COLUMN rollout_group_id uuid;

-- 0128_ck_project_site_release_state.sql  (CHECK added NOT VALID — no inline column constraint)
ALTER TABLE project_site
  ADD CONSTRAINT ck_project_site_release_state
  CHECK (release_state IN ('unreleased', 'released')) NOT VALID;

-- 0129_fk_project_site_rollout_group.sql  (FK added NOT VALID)
ALTER TABLE project_site
  ADD CONSTRAINT fk_project_site_rollout_group
  FOREIGN KEY (rollout_group_id) REFERENCES project_rollout_group(id) NOT VALID;

-- 0130_validate_ck_project_site_release_state.sql
ALTER TABLE ASYNC project_site VALIDATE CONSTRAINT ck_project_site_release_state;

-- 0131_validate_fk_project_site_rollout_group.sql
ALTER TABLE ASYNC project_site VALIDATE CONSTRAINT fk_project_site_rollout_group;

-- 0132_backfill_project_site_release_state.sql  (DML, re-runnable guard; after validation — NULL rows pass the CHECK)
UPDATE project_site SET release_state = 'released' WHERE release_state IS NULL;

-- 0133..0137 — CREATE INDEX ASYNC (one statement per file)
CREATE INDEX ASYNC project_rollout_group_project_idx ON project_rollout_group (customer_project_id);
CREATE INDEX ASYNC project_release_group_idx ON project_release (rollout_group_id);
CREATE INDEX ASYNC project_release_project_idx ON project_release (customer_project_id);
CREATE INDEX ASYNC project_site_release_state_idx ON project_site (release_state);
CREATE INDEX ASYNC project_site_rollout_group_idx ON project_site (rollout_group_id);
```

Notes: group membership is `project_site.rollout_group_id` (a site is in at
most one group; the unique constraint is enforced in the transaction, not a DB
constraint, because removal sets it back to `NULL`); release membership is
`project_release_site` with `UNIQUE (site_id)`. The two new `project_site`
columns follow the DSQL `ALTER TABLE` constraint rule above (plain `ADD
COLUMN` → `ADD CONSTRAINT … NOT VALID` → `ALTER TABLE ASYNC … VALIDATE
CONSTRAINT`). `release_state` is added **nullable** so the backfill (`0132`) is
a separate DML migration with a re-runnable `WHERE release_state IS NULL`
guard (ADR-0036); the application always sets it explicitly on insert (umbrella
→ `unreleased`, transactional/auto-release → `released`, child → joins the
existing released site). The async CHECK validation (`0130`) runs **before**
the backfill and always succeeds — existing rows are NULL and NULL passes the
CHECK (`NULL IN (…)` is UNKNOWN), mirroring the delivered `0116`/`0117`/`0122`
ordering. The site's `releaseId` is **derived** by joining `project_release_site`
on `site_id` (never stored); `changePath` is derived at read time (ADR-0036
decision 3). The backfill writes **no** outbox rows and **no** audit entries
(spec requirement).

**Umbrella→project linkage (F-01, board m-4230/m-4305; no new table or
column).** The order-feed consumer creates the `project_order` row for every
accepted order, including an umbrella: `project_order.order_id` holds the
umbrella's TMF622 order id (the `product_order.id` UUID — unique, migration
`0003`) and `customer_project_id` the project created/found for the customer.
That row is the **authoritative umbrella→project link**: product-ordering does
not store a project link on an umbrella (`project_external_id` stays
child-order-only) and resolves the umbrella's project by reading the
order-scoped release view with the supplemented umbrella order id. No
classification column is added to `project_order`: the read-time umbrella
exclusion is structural — the **umbrella write shape** is a `project_order`
row and the sites registered `unreleased`, with **no `project_order_site` link
and no own `project_order_item` rows** (the umbrella's items are planning
scope; child items are mirrored onto the umbrella row as
`<child_order_id>::<item_id>` rows solely for the umbrella milestone, and
per-site services/roll-up derive from `project_order_site` + item rows, so
umbrella items never appear as site services). Board m-4162 confirmed.

**product-ordering** (next migration numbers after `0025`; same conformant
constraint pattern — **9 files, 0026–0034**):

```sql
-- 0026_product_order_classification_column.sql  (plain ADD COLUMN)
ALTER TABLE product_order ADD COLUMN order_classification text;

-- 0027_product_order_parent_order_id.sql  (plain ADD COLUMN; the roll-up key)
ALTER TABLE product_order ADD COLUMN parent_order_id uuid;

-- 0028_product_order_project_external_id.sql  (plain ADD COLUMN; project-management's customerProject.id, as text)
ALTER TABLE product_order ADD COLUMN project_external_id text;

-- 0029_ck_product_order_classification.sql  (CHECK added NOT VALID — no inline column constraint)
ALTER TABLE product_order
  ADD CONSTRAINT ck_product_order_classification
  CHECK (order_classification IN (
    'umbrella', 'umbrellaRevision', 'child', 'childRevision',
    'transactional', 'transactionalRevision')) NOT VALID;

-- 0030_fk_product_order_parent_order.sql  (same-component FK added NOT VALID)
ALTER TABLE product_order
  ADD CONSTRAINT fk_product_order_parent_order
  FOREIGN KEY (parent_order_id) REFERENCES product_order(id) NOT VALID;

-- 0031_validate_ck_product_order_classification.sql
ALTER TABLE ASYNC product_order VALIDATE CONSTRAINT ck_product_order_classification;

-- 0032_validate_fk_product_order_parent_order.sql
ALTER TABLE ASYNC product_order VALIDATE CONSTRAINT fk_product_order_parent_order;

-- 0033, 0034 — CREATE INDEX ASYNC (one statement per file)
CREATE INDEX ASYNC product_order_parent_idx ON product_order (parent_order_id, order_classification);
CREATE INDEX ASYNC product_order_classification_idx ON product_order (order_classification);
```

`parent_order_id` is set only on child orders and child-order revisions (the
roll-up key); `project_external_id` carries the referenced project's id for
retrieval and events (validated at intake, never an FK). The composite
`product_order_parent_idx` serves the roll-up's child load
(`WHERE parent_order_id = ? AND order_classification = 'child'`). The
classification `CHECK` and the same-component parent `FOREIGN KEY` use the
DSQL `ALTER TABLE` constraint rule above (plain `ADD COLUMN` → `ADD CONSTRAINT
… NOT VALID` → `ALTER TABLE ASYNC … VALIDATE CONSTRAINT`); both validations run
against existing rows that are NULL (a new column), so they always succeed.

**Migration file allocation (build planning — blocker D1).** The conformant
constraint pattern expands the migration files beyond the earlier
`0123–0132` / `0026–0030` sketch: **project-management `0123–0137` (15 files)**
and **product-ordering `0026–0034` (9 files)**, one DDL statement per file (the
backfill `0132` is the only DML; the five PM and two PO `CREATE INDEX ASYNC`
statements are separate files). The delivery-planner re-lists the tasks 1.1/1.2
`[files:]` lists and numbering accordingly (they own `tasks.md`), and the
**task 7.3 bundled-migration parity sync**
(`infra/lambda/{project-management,product-ordering}-migrations`) must mirror
the new file sets byte-for-byte — the bundle file lists and counts change with
it, and the delivered parity test must pass for both bundles.

**Outbox rows** use the delivered shared tail (`galaxy_common/outbox.py`,
ADR-0032): PM writes to `project_outbox`, product-ordering to
`product_ordering_outbox`, in the **same DSQL transaction** as the change; the
hub sweeper republishes anything unpublished past 60 s; consumers dedupe on
`data.eventId`. **DynamoDB:** the delivered idempotency table (Powertools,
`Idempotency-Key`, TTL) is reused unchanged for the new commands — no new table,
no callback-correlation table (this change adds no callbacks).

**OCC hot spots and retry strategy.** Two hot rows: (1) the **umbrella order
row** — every child completion/failure/cancellation updates it in the same
transaction as the child's transition; (2) the **release row + its site rows** —
the release command flips them atomically. Both run inside
`galaxy_common.db.transaction()`, which retries serialization conflicts
(`40001` / `OC000`) with jittered exponential backoff, ≤ 5 attempts
(AGENTS.md §8.4). Showcase volumes (≤ 20 children per umbrella, ≤ 50 sites per
project, ≤ 200 sites per release) bound the contention. FK violations are
non-retryable; OCC conflicts are retryable (`galaxy-dsql` rule 8).

### Workflows and jobs

**No new durable functions.** The roll-up is a pure function of child states in
the same database (ADR-0034), the release command is one atomic transaction
(ADR-0036), and the order feed is an event-driven Lambda — so there are **no**
`wait_for_callback`, wait-for-condition polling, jeopardy timers, PONR,
compensation sagas, the 1-year rollover guard or qualified-alias invocations to
specify: none is added. The plan coordinator and plan-item executions are
**unchanged** — an umbrella order produces no service orders, therefore no plan
and no plan items (ADR-0034 decision 4); the plan-item eligibility rule is
untouched. The synchronous flows below are transactional steps, not durable
operations; their only retry layer is the OCC wrapper (layered retry ownership,
AGENTS.md §2.4 — no second retry layer).

**Child-order intake (sync REST and async SQS, one idempotent handler).** Steps
in order, first failure rejects the whole order (nothing stored):

1. Delivered stages: intake routing → catalog validation → lifecycle
   installed-base → agreement path (unchanged).
2. **Classify** (pure, no I/O): a `supplements` relationship ⇒ revision,
   classified by the supplemented order; else a `parentOrderReference` or
   `projectReference` ⇒ child; else agreement-path ⇒ umbrella; else
   transactional. Stamp `orderClassification`.
3. **Child reference validation** (local reads + one bounded PM read): parent
   exists, is an umbrella (not a child/revision), **belongs to the order's
   customer** (the parent's `relatedParty` `role: customer` ids are compared
   with the child's — a local read of the parent order row; a mismatch is a
   `400 InvalidReference` naming the parent and the reason), and its roll-up is
   not final (local read → `409 ParentRollupFinal`); agreement is the parent's
   (`400`); project exists / belongs to the customer / `active` (PM read →
   `400`); a `projectReference` without a `parentOrderReference` is an
   incomplete child (`400`). A child-order revision inherits the original's
   references; a different parent/agreement/project is `400`. **Revision
   customer rule (umbrella and child-order revisions, same rule for both):**
   every revision of an umbrella order or a child order MUST carry its
   customer party ids (`relatedParty` `role: customer`) and they MUST
   intersect the supplemented order's customer party ids (`customer_party_ids`
   over the supplemented order's stored payload — a local read mirroring
   `validate_umbrella_revision_linkage` and the child-order parent check,
   TM-01; the check is never conditional on the revision naming a customer). Absent or empty revision customer ids, or ids
   that do not intersect the supplemented order's, are `400 InvalidReference`
   naming the supplemented order (the umbrella for an umbrella revision, the
   child for a child-order revision). The check runs at revision intake before
   any project-management release-view read or changed-scope site gate, so a
   mis-scoped revision never receives the linked project's site codes or
   release states.

   The parent-customer check is **required, not implied by the agreement
   check** (threat model TM-01): the delivered agreement verification only
   proves the order's customer is **a** party of the agreement
   (`agreement.py` customer-is-party) — a multi-customer agreement naming both
   A and B passes for both customers' orders. Without the parent-customer
   check, a child order for customer B carrying the parent's agreement, B's
   own project and B's released sites would attach to customer A's umbrella,
   mutating A's roll-up state (including the two internal-only exception
   transitions) and A's milestone derivation. The check is a local read (the
   parent order lives in product-ordering's own store), adds no round trip,
   and is the spec's "invalid reference … 400 naming it" case — no spec change.
   Covered by a dedicated cross-customer test (Test design hooks › roll-up
   matrix and contract tests).
4. **Released-site gate** (the one bounded PM read, ADR-0035): every `place` is
   a site of the project (`400` otherwise) in release state `released` (`409
   SiteNotReleased` otherwise); a child order with no place is `400`.
5. **Umbrella-revision path check** (umbrella revisions only — see below).
6. **Accept** in one DSQL transaction: insert the order (classification +
   references), write the `ProductOrderCreateEvent` outbox row, and — for a
   child acceptance — evaluate the roll-up against the umbrella (step 7 below)
   in the **same** transaction.

Idempotency: `Idempotency-Key` (Powertools/DynamoDB) plus the `externalId`
natural key; a duplicate returns the original result (including a rejection).
A PM-read failure maps to `503 ProjectManagementUnavailable`, nothing stored,
the idempotency record is **not** consumed as a success, so a retry under the
same key re-runs validation and creates exactly one order.

**Umbrella roll-up applier** (`apply_rollup(conn, umbrella_id)`, called inside
the triggering transaction). Steps:

1. Load the umbrella row (`order_classification = 'umbrella'`) and its counting
   children (`WHERE parent_order_id = ? AND order_classification = 'child'`) —
   one indexed query.
2. **Map** the children to a roll-up state (the spec's fixed mapping): zero
   children ⇒ never a completion outcome (stay/return to `inProgress`); any
   non-final child ⇒ `inProgress`; all final ⇒ `completed` (all `completed`),
   `cancelled` (all `cancelled`), `failed` (no `completed`/`partial`, ≥ 1
   `failed`/`rejected`), else `partial`.
3. **Guard:** if the umbrella is in an own-flow state (`pending`, `held`, the
   cancellation states, `cancelled`, `rejected`) ⇒ **no change** (the roll-up
   never overwrites them). If the mapped state equals the current state ⇒ no
   change. Never move `inProgress` back to `acknowledged`.
4. **Apply** the transition using the roll-up transition set
   (`ALLOWED_TRANSITIONS + {acknowledged: +failed, inProgress: +cancelled}`) —
   the two exceptions are internal-only; a command-driven transition to either
   target still rejects with `409`. Write the parent
   `ProductOrderStateChangeEvent` outbox row in the **same** transaction.

The applier is called from every trigger point (see **Handlers**): each child
state change, each child acceptance, and immediately after an umbrella leaves
`held`/`pending` for `inProgress`. Because it runs inside the existing
transaction, exactly-one-event semantics and atomicity are free; a rejected or
redelivered transition never reaches the apply step, so nothing publishes.

**Release command** (`POST /release/{id}/release`, one DSQL transaction):

1. Load the release and its sites (`project_release_site`).
2. If the release is already `released` ⇒ `409 ReleaseAlreadyReleased` (new
   key) — or the original result (same key, via idempotency).
3. If any site is already `released` ⇒ `409 SiteAlreadyReleased` naming the
   site and its state; the release stays `pending`, no site changes, no event.
4. Else flip the release to `released` (`released_at = now()`) and every site
   `unreleased → released`; write one `ReleaseStateChangeEvent` and one
   `ProjectSiteStateChangeEvent` per site as outbox rows in the **same**
   transaction; write one audit entry per site (`stateChange`, old/new release
   state, correlation id). OCC retry on the release/site rows.

**Umbrella-revision path check** (question 5 — scope-change detection; F-01,
board m-4230/m-4305). Only umbrella-order revisions read site release state;
child/transactional revisions keep the delivered rules and make no PM call.
The revision customer rule of step 3 applies to every umbrella revision and
every child-order revision alike (a local comparison at revision intake,
before this path check runs); a revision whose customer ids are absent/empty
or do not intersect the supplemented order's is rejected with the `400`
before any PM read, so it never reaches the changed-scope site gate and its
`409 SiteChangePathRequired` message (site codes/release states).
Algorithm:

1. Compute the **order-level item digest** of the original and the revision: a
   canonical (sorted, stable) digest of each item's `id`, `action`, product
   specification ref + version, `quantity` and sorted `productCharacteristic`
   name/value pairs. Dates, description, category and priority are **excluded**
   (a date-only revision is unaffected).
2. Compute the **place set** of each (the `place[].code` set).
3. A site's ordered scope **changed** when: the item digest differs (the order's
   products apply to every site it covers — items are not site-bound in TMF622,
   so a product/quantity/characteristic change reaches every covered site),
   **or** the site's place membership changed (added ⇒ scope introduced;
   removed ⇒ scope removed).
4. **Resolve the umbrella's project (the authoritative linkage).** The
   supplemented umbrella order's project is the project-management project
   linked to that order by the order feed (`project_order.order_id` — the
   umbrella's TMF622 order id, unique; written when the umbrella's create
   event was projected). Product-ordering reads it with the **order-scoped
   release view** `GET /tmf-api/projectManagement/v5/order/{orderId}/releaseView`
   using the supplemented umbrella order id (the same internal TMF622 order id
   carried in the `supplements` relationship) — one bounded read returning the
   same `ProjectReleaseView` schema (project `customerProjectId`,
   `customerExternalId`, `state`, and every site's `releaseState`/`changePath`,
   `rolloutGroupId`, `releaseId`). There is **no fallback**: a stored
   `project_external_id` on the umbrella is not used (an umbrella stores none)
   and a linked counting child's project is not used. A fresh umbrella with no
   child order and no `projectReference` therefore still resolves its project
   from its own order-feed link.
5. **Validate the linkage and a supplied `projectReference` (never trusted).**
   - **Revision customer rule.** The revision MUST carry its customer party
     ids (`relatedParty` `role: customer`) and they MUST intersect the
     supplemented umbrella order's `relatedParty` `role: customer` ids (the
     same local `customer_party_ids` comparison as the child-order parent
     check and `validate_umbrella_revision_linkage`, TM-01; the check is
     unconditional — absent/empty is a rejection, not a bypass). This is checked at revision intake before this path check
     runs, so absent/empty or non-intersecting ids are `400 InvalidReference`
     naming the supplemented umbrella order and never reach the changed-scope
     site gate. The view's `customerExternalId`
     MUST also belong to the supplemented umbrella order's customer ids.
     Otherwise `400 InvalidReference` naming the supplemented umbrella order
     (a linked project of another customer / a revision of another customer's
     umbrella). The identical rule applies to a child-order revision against
     the supplemented child order (step 3).
   - If the revision carries a `projectReference`, its `id` MUST equal the
     view's `customerProjectId` (the umbrella's linked project). Any mismatch —
     another project, a project of another customer, an unknown project — is
     `400 InvalidReference` naming `projectReference` (the supplied id, the
     supplemented umbrella order and the reason). The reference is a
     consistency check only: it is **never** used to select the project or to
     decide the gate, is not stored, and is not echoed on the accepted
     umbrella revision (the `ProductOrder` resource omits `projectReference` on
     umbrella revisions, as on umbrellas).
   - A revision that neither changes a site's scope nor supplies a
     `projectReference` (e.g. the date-only revision) makes **no** PM call and
     is accepted under the delivered rules. A scope-unchanged revision that
     supplies `projectReference` still performs the one order-scoped read to
     validate it.
6. **Changed-scope site path check** over the same view: `unreleased` ⇒
   accepted in place; a changed-scope place code that is not yet a site of the
   project has no release state — treated as unreleased scope, accepted in
   place (the order feed registers it `unreleased`); `released` (not live) ⇒
   `409 SiteChangePathRequired` naming the site, its state and
   `inFlightChange`; live ⇒ `409` naming `changeOrder`. The first offending
   site (sorted by site code) is named. If no site's scope changed (and no
   `projectReference` was supplied), the revision is accepted under the
   delivered rules.
7. **Error mapping:** a `ProjectClient` connection error/timeout/5xx/unexpected
   status, a missing/unreadable SSM base-URL parameter, **or a `404` on the
   order-scoped read** (the umbrella order is not yet linked to a project —
   an order-feed projection lag) ⇒ `503 ProjectManagementUnavailable`, nothing
   stored, the idempotency record is not consumed as a success, and a retry
   under the same `Idempotency-Key` creates exactly one revision once the link
   is present. A `404` on the project-scoped child-intake read stays the
   delivered permanent `400`. Availability, retry and rejection semantics are
   the same on the sync REST and async SQS entries.

### Handlers and modules

**product-ordering** (Python, thin handlers → domain service → result map):

| Handler / module | Trigger | Input → output | Domain call | Idempotency | Events |
|---|---|---|---|---|---|
| `create_product_order` (`accept.py`) | `POST /productOrder` | `ProductOrderCreate` → `201 ProductOrder` | classify + validate + accept + roll-up (child); umbrella-revision path check resolves the project via the PM order-scoped release view | `Idempotency-Key` + `externalId` | `ProductOrderCreateEvent`; parent `ProductOrderStateChangeEvent` on child roll-up |
| `accept_async` (`accept.py`) | async SQS consumer | `ProductOrder` JSON → ack/reject | same accept module | `externalId` attribute (required) | same |
| `report_fulfillment_status` (`reports.py`) | `POST /productOrder/{id}/fulfillmentStatusReport` | `FulfillmentStatusReport` → `200 ProductOrder` | apply transition + `apply_rollup` (child or umbrella leaving own-flow) | `Idempotency-Key` | child + parent state-change events |
| `unhold_product_order` (`reports.py`) | `POST /productOrder/{id}/unhold` | → `200 ProductOrder` | `held → inProgress` + `apply_rollup` | optional key | hold-release + (roll-up) event |
| cancellation apply (`cancellation.py`) | cancellation flow | → cancellation states | apply transition + `apply_rollup` | `Idempotency-Key` | cancellation + (roll-up) events |
| `ProjectClient` (`project_client.py`, **new**) | internal | project id or order id → release view | resolve the PM base URL at invocation from `PROJECT_MANAGEMENT_BASE_URL_PARAM` via the Parameters mechanism (see Configuration / Integration); `get_release_view(project_id)` → `GET …/customerProject/{id}/releaseView` (child intake) and `get_release_view_for_order(order_id)` → `GET …/order/{orderId}/releaseView` (umbrella-revision intake); same transport, timeouts and error mapping | — | — |

`domain.py` gains `ALLOWED_ROLLUP_TRANSITIONS = ALLOWED_TRANSITIONS +
{acknowledged: +failed, inProgress: +cancelled}` and the pure `map_rollup(children)
→ state` function; `validate_transition` keeps rejecting command-driven
transitions to the two exception targets. The roll-up applier lives in a new
`rollup.py` (pure mapping + the transactional apply), called by the apply paths
above.

**project-management:**

| Handler / module | Trigger | Input → output | Domain call | Idempotency | Events |
|---|---|---|---|---|---|
| `create_rollout_group` (**new** `hierarchy.py`) | `POST /rolloutGroup` | `RolloutGroupCreate` → `201 RolloutGroup` | create group | `Idempotency-Key` | `RolloutGroupCreateEvent` |
| `update_rollout_group` | `PATCH /rolloutGroup/{id}` | `RolloutGroupPatch` → `200` | rename | `Idempotency-Key` | `RolloutGroupStateChangeEvent` |
| `assign_rollout_group_manager` | `POST …/assignManager` | `RolloutGroupManagerCommand` → `200` | validate PM + assign/clear | `Idempotency-Key` | `RolloutGroupStateChangeEvent` |
| `assign_rollout_group_site` / `remove_rollout_group_site` | `POST …/assignSite` / `…/removeSite` | `RolloutGroupSiteCommand` → `200` | membership (remove gated on `unreleased`) | `Idempotency-Key` | `RolloutGroupStateChangeEvent` |
| `create_release` | `POST /release` | `ReleaseCreate` → `201 Release` | create + membership | `Idempotency-Key` | `ReleaseCreateEvent` |
| `add_release_site` / `remove_release_site` | `POST /release/{id}/addSite` / `…/removeSite` | `ReleaseSiteCommand` → `200` | pending-only membership | `Idempotency-Key` | `ReleaseStateChangeEvent` |
| `release_release` | `POST /release/{id}/release` | → `200 Release` | atomic release | `Idempotency-Key` | `ReleaseStateChangeEvent` + `ProjectSiteStateChangeEvent`/site |
| order-feed consumer (`consumer.py` / `projection.py`) | `ProductOrderCreateEvent` | event → projection | **modified**: transactional ⇒ auto-release (default group + one release, sites `released`); umbrella ⇒ sites `unreleased`, no release, **`project_order` link only** (no `project_order_site` link and no own `project_order_item` rows — items are planning scope; child items are mirrored `<child_order_id>::<item_id>` for the umbrella milestone only; board m-4162); child ⇒ join referenced project's released site | dedupe on `eventId` | `CustomerProjectCreateEvent` (delivered) |
| `get_project_release_view` (**new** read) | `GET /customerProject/{id}/releaseView` | → `200 ProjectReleaseView` | bounded read model (child-order intake) | — | — |
| `get_order_project_release_view` (**new** read, F-01) | `GET /order/{orderId}/releaseView` | order id → `200 ProjectReleaseView` (or `404`) | resolves the linked customer project through `project_order.order_id` (unique), then the same bounded release view (umbrella-revision intake) | — | — |
| `get_project_site` / `list_project_site` (`reads.py`) | site reads | → `ProjectSite` | **modified**: derive `changePath` + `releaseId`; per-site roll-up from released execution orders only | — | — |

The order-feed consumer's site registration (`projection.py
write_site`/`ensure_project`) gains the intake-path branch: it reads the
order's `orderClassification` (carried on the event) and the project reference,
and applies the auto-release / unreleased-registration / join rules in the same
idempotent transaction. Milestone derivation for an umbrella draws its items
from the umbrella's **child orders** (the consumer re-derives on child
acceptance/state events).

**Audit vocabulary for rollout-group/release commands (board m-4130 —
confirmed, no change).** The delivered `project_audit_record` CHECK and
`PROJECT_MANAGEMENT_ENTITY_TYPES` admit only `projectSite`, `projectTask` and
`raItem` (actions `create`/`update`/`stateChange`); this change adds no new
entity type, no migration CHECK change and no parcel of an audit-trail
extension beyond the delivered site/task/RAID trail (out of scope in the
proposal). Group/release command changes are traced by their TMF events with a
populated `correlationid`, the command `Idempotency-Key` and structured logs;
the per-site membership changes (`assignSite`/`removeSite`) write the delivered
`projectSite` `update` audit entry (old/new `rolloutGroupId`), all in the same
transaction as the change. The confirmed exemption is recorded here so the
audit requirement is not read as requiring `rolloutGroup`/`release` entity
types in this change.

**Async command entry (TM-02 — the table above lists the REST triggers; every
new command is also an async command).** The spec requires group/release
command idempotency "over either the synchronous or the asynchronous command
entry", so each new rolloutGroup/release command **registers with the delivered
generic command envelope** (`command_consumer.py`): the command name is added
to the `CommandName` vocabulary and the `_COMMAND_HANDLERS` registry
(`commands.py`), and the envelope's `payload` is validated by the **same**
closed REST body models the router uses (`RolloutGroupCreate`,
`RolloutGroupPatch`, `RolloutGroupManagerCommand`, `RolloutGroupSiteCommand`,
`ReleaseCreate`, `ReleaseSiteCommand`) — one domain service, one result. The
delivered consumer then supplies, unchanged: the trusted-producer principal
assertion (queue `sqs:SendMessage` restricted in CDK), the **same** Cedar
decision the REST path makes on every message (no internal-command shortcut),
the shared principal-scoped `IdempotencyGateway` (a duplicate under the same
key returns the original result and repeats no side effect), the permanent-
reject vs transient-redelivery error classification, and the outcome log +
metric. No new consumer, queue or DLQ is added. Tests cover both entries per
command (Test design hooks › Dual command entry).

**service-ordering** (`consumer.py`): the decomposition consumer reads the
order's `orderClassification` from the `ProductOrderCreateEvent` (event-as-
trigger, ADR-0015) and **skips** decomposition for `umbrella` and
`umbrellaRevision` — no service order, no run, no failure report, no event. The
synchronous decomposition command refuses an umbrella with `409`. No contract
change.

### Integration

- **product-ordering → project-management** (new edge): two synchronous M2M HTTP
  reads via the new `ProjectClient` (`project_client.py`), following the
  delivered `OrderClient` pattern (ADR-0015/0035). Transport: sync REST; auth:
  the component's own M2M client-credentials token from Secrets Manager; base
  URL resolved **at invocation** from the **component-neutral SSM config seam** —
  the env var `PROJECT_MANAGEMENT_BASE_URL_PARAM` carries the parameter **name**
  (`/galaxy/<env>/project-management/api-endpoint`, written by the PM stack from
  its own endpoint output), resolved via the Parameters mechanism (base URL
  cached per execution environment, response never cached) — never request- or
  event-derived, no SSRF surface, and **no stack-level PO → PM reference** (board
  m-4084, ADR-0035 revision); connect 2 s / read 3 s; **no retries in the request
  path** (the caller's idempotent retry is the retry layer). The two reads share
  that transport and the `/tmf-api/projectManagement/v5` base path:
  - **child-order intake** (one bounded call):
    `GET …/customerProject/{id}/releaseView` with the referenced project id;
  - **umbrella-revision intake** (one bounded call, F-01):
    `GET …/order/{orderId}/releaseView` with the supplemented umbrella order id
    — project-management resolves the linked project through
    `project_order.order_id` (unique), so product-ordering needs no stored
    umbrella project link and the caller can never select the project. There is
    no fallback to a stored `project_external_id` or a child order's project;
    the child-intake path keeps using the project-scoped read unchanged.
  Error mapping: connection error / timeout / 5xx / unexpected status **or a
  missing/unreadable SSM parameter** ⇒ TMF `503 ProjectManagementUnavailable`
  (fail closed, nothing stored). A `404` is mapped by read: on the
  **project-scoped** read a `404` for a named project/site is a **permanent**
  validation failure ⇒ `400`/`409` per the spec (never a retry); on the
  **order-scoped** read a `404` means the umbrella order is not yet linked to a
  project (an order-feed projection lag, or a projection not yet redriven) ⇒
  `503 ProjectManagementUnavailable` (retryable fail-closed, nothing stored,
  same-`Idempotency-Key` retry creates exactly one revision once the link is
  present). No cache — site release state is read fresh.
- **No new external system, transport, callback or polling.** The CPQ
  simulator's umbrella/child order templates are a **build concern** (demonstration
  mechanism, baseline §0), not a contract here.
- **Test doubles:** the `ProjectClient` is injected (a `ProjectTransport`
  protocol like `OrderTransport`); unit tests use an in-memory stub that answers
  both reads — project id → view (child intake) and order id → view
  (umbrella-revision intake, seeded for the umbrella order's linked project) —
  plus a fault-injecting stub for the `503` path (including an order-scoped
  `404`); integration tests run against the delivered project-management stack
  or a recorded fixture. The contract WSGI harness and the PM contract test
  harness must route the new `GET /order/{orderId}/releaseView` operation.

### MCP and agents

No new agent; model profiles unchanged (BYO-model via `model-registry`); agents
act only through AgentCore Gateway tools, never direct database access.

- **project-management MCP tools** (existing `project-status` agent +
  `galaxy-copilot` routing): `rolloutGroup` create/rename/assign-PM/membership
  and `release` create/membership/release commands, plus site reads with release
  state and change path. Tool names mirror the operationIds
  (`createRolloutGroup`, `releaseRelease`, …); descriptions are LLM-readable
  ("Create a rollout group (sub-project) in a customer project…"); inputs are
  the command schemas above.
- **product-ordering MCP tools** (existing `order-intake` agent): child-order
  intake surfaces the new rejection reasons (`400 InvalidReference`,
  `409 SiteNotReleased`, `409 ParentRollupFinal`, `409
  SiteChangePathRequired`, `503 ProjectManagementUnavailable`) through the
  existing TMF-shaped errors; the umbrella roll-up state is readable on the
  order (`orderClassification`, `state`).
- **Guardrails/evals:** the existing agent eval sets gain cases for the new
  rejection reasons and the hierarchy reads (3–5 cases per agent, in
  **Test design hooks**); no new tool is side-effecting without the delivered
  `identity-access` permission model.

### UI

Within the unchanged `project-portal` / `studio` specs (no new capability).

**Project Portal** (customer PMs), on the existing `/projects/$projectId` route
(`ProjectDetailView.tsx`):

- A **hierarchy panel**: rollout groups (name, own PM or "governed by project
  PM", member sites) and releases (state, sites) — components from
  `packages/ui-kit` (Card, Table/AG Grid, Badge, Dialog).
- A **site table** gaining `releaseState` (Badge: unreleased/released) and
  `changePath` (Badge: inPlace/inFlightChange/changeOrder) columns; the
  per-site services/roll-up come only from released execution orders.
- An **umbrella roll-up** display on the project's umbrella order (state +
  child orders).
- States: loading (skeleton), empty ("No rollout groups yet"), error (TMF Error
  banner). **Live updates** via the existing AppSync Events channel (the five
  new PM events + the umbrella roll-up event refresh the projections).
- **Authorization:** the delivered assigned-customer scoping (a PM sees only
  assigned customers' projects); the hierarchy reads inherit `readProjectData`.

**Galaxy Studio** (order operations), a new `/operations/orders` route (the
cockpit currently has only `reference-data`): an **umbrella cockpit view** —
the umbrella order with its child orders and the rolled-up state, the
classification and references, and the roll-up event trail. Components from
`ui-kit`; live updates via AppSync Events; authorization via the delivered
Studio roles.

**Product-ordering client wiring (board m-4126 — confirmed).** Both UIs read
product-ordering directly with the generated `@galaxy/api-clients` client,
the caller's in-memory Cognito JWT and `X-Correlation-Id`; the base URL is
build-time configuration `VITE_PRODUCT_ORDERING_API_BASE_URL` (static, not
request-derived; the Portal renders an explicit "umbrella roll-up unavailable"
state when it is unset). The Portal's umbrella roll-up resolves the project's
order ids from the project-scoped `GET /milestone?customerProjectId=…`
projection and reads each order by id (`GET /productOrder/{id}`), bounded by
the project's orders (`orderClassification` `umbrella`; children
`orderClassification` `child` with `parentOrderReference.id` = the umbrella;
revisions excluded) — never the global auth-only `GET /productOrder` list; no
customer-scoped PM/PO read is added in this change (a follow-up if a scoped
list is later needed). The Studio cockpit (internal `orderOperations`/`admin`
roles) reads the product-ordering list and filters client-side; admin
browsing of all customers' orders is accepted for internal order operations,
with a project-scoped list read recorded as a later enhancement. The portal
invalidates the hierarchy key families on the five new PM events (their event
payloads carry the resource id, not `customerProjectId`) and on the umbrella
roll-up `ProductOrderStateChangeEvent`; no event-payload change is required.

### Security and IAM

- **Cedar actions** (new, customer-scoped, fail closed — an unavailable policy
  service is `503`, never access; the `identity-access` change adds the
  policies): `manageRolloutGroup` (group create/rename/assignManager/
  assignSite/removeSite), `manageRelease` (release create/addSite/removeSite/
  release), and `readProjectReleaseView` (the internal M2M read, bound by an
  additive policy to product-ordering's `sourceComponent == "product-ordering"`).
  The same action and `ProjectReleaseView` resource authorize **both** internal
  release-view reads — the project-scoped `customerProject/{id}/releaseView`
  (child intake) and the order-scoped `order/{orderId}/releaseView`
  (umbrella-revision intake, F-01) — M2M-only, fail closed; no user token and
  no other component's client is admitted, and the read stays off the MCP
  surface. Both handlers authorize **before** any existence lookup (unknown and
  unlinked orders return the same `404` only after an allow decision), so
  neither read is an existence oracle. **Named-Client pin (board m-4161,
  security-reviewer SEC-1):** the
  deployed permit MUST pin the named product-ordering M2M Client
  (`principal == Client::"<product-ordering M2M client id>"`) together with
  `context.sourceComponent == "product-ordering"`; `bin/galaxy.ts` already
  wires `productOrderingM2mClientId`, and the handler's
  `sourceComponent="product-ordering"` context value is **not** the
  authorization boundary. The M2M-only fallback permit (synthesized only when
  the prop is absent) must not be deployable — make `productOrderingM2mClientId`
  required or emit no permit when absent (devops-engineer follow-up; the stack
  test asserting the named-Client pin stays).
  Reads of the new resources reuse the delivered `readProjectData` /
  `manageProjectData` scoping. A PM sees only assigned customers; a group's own
  PM must be an active PM assigned to the project's customer (`400` otherwise).
- **Umbrella-revision linkage cannot be caller-selected (F-01/F-02).** The
  order-scoped read takes only the supplemented umbrella order's own id, which
  product-ordering has already loaded and must classify as an umbrella
  revision of; project-management resolves the project from its own
  `project_order.order_id` link, so product-ordering — and the caller — cannot
  point the read at another project. A supplied `projectReference` is a
  consistency check against that linked project and the umbrella order's
  customer (mismatch `400 InvalidReference` naming `projectReference`), never a
  selector for the project or the gate.
- **Revision customer guard — both revision kinds (TM-01, SEC-5/SEC-6).** Every
  **umbrella revision** and every **child-order revision** MUST carry its
  customer party ids (`relatedParty` `role: customer`) and they MUST intersect
  the supplemented order's customer party ids (a local `customer_party_ids`
  comparison of the revision against the supplemented order's stored payload,
  mirroring the child-order parent check; never conditional on the revision
  naming a customer). Absent/empty or non-intersecting revision customer ids
  are `400 InvalidReference` naming the supplemented order (umbrella for an
  umbrella revision, child for a child-order revision). The check runs at
  revision intake before any project-management read or changed-scope site
  gate, so a mis-scoped revision cannot bypass the guard by omitting
  `relatedParty` or `agreementReference`, cannot disclose the linked project's
  site codes or release states through `409 SiteChangePathRequired`, and
  cannot inherit another customer's child references or join another
  customer's project (the SEC-5/SEC-6 gaps). The umbrella order's customer ids
  are also compared with the linked project's `customerExternalId`, closing
  the cross-project release-state probe and the change-path-gate bypass found
  in review F-02.
- **Secrets** (Secrets Manager names only, never values): the product-ordering
  M2M client token (delivered per-component identity, ADR-0003) is reused for
  the new `ProjectClient`; no new secret is introduced. No secrets in code,
  events, step results or logs.
- **SSM config seam (least privilege, board m-4084):** the project-management
  stack is the **sole writer** of `/galaxy/<env>/project-management/api-endpoint`
  (from its own `ApiEndpoint` output); the two product-ordering functions hold a
  **read-only** `ssm:GetParameter` grant scoped to that parameter ARN,
  **constructed from account/region context** (never imported from the PM
  stack). The parameter is infrastructure-written configuration — never
  request- or event-derived — so the no-SSRF-surface property is unchanged. There
  is no stack-level PO → PM reference (no CDK import, no `cdk.Lazy`, no
  `Fn.importValue`), breaking the CDK `DependencyCycle`; the delivered deploy
  order (ProductOrdering before ProjectManagement) is unchanged.
- **Callback authentication:** N/A — this change adds no callback endpoints.
- **Input validation:** all command payloads are closed (`additionalProperties:
  false`); the release-view reads (project-scoped and order-scoped) are
  M2M-only; a supplied `projectReference` on an umbrella revision is validated
  against the umbrella's linked project and customer and never used to select
  the project; the order-feed consumer validates the event payload at entry;
  agent/tool inputs validated as delivered.
- **Data classification:** hierarchy data (groups, releases, site references) is
  customer business data (confidential); references are ids only; no PII added
  to events or audit beyond the delivered trail.

### Configuration

- **SSM parameter (one new, free):** `/galaxy/<env>/project-management/api-endpoint`
  — the project-management API base URL. The **project-management stack owns and
  writes it** from its own `ApiEndpoint` output (the PM stack is the sole
  writer); the product-ordering functions are **read-only** consumers. This
  amends the earlier "no new SSM parameter" note (board m-4084, ADR-0035
  revision).
- **Environment variable:** product-ordering gains `PROJECT_MANAGEMENT_BASE_URL_PARAM`
  — the **name** of the SSM parameter above (not the URL itself); it is static
  stack configuration. All other configuration is delivered (DSQL endpoints, bus
  name, M2M secret ARNs, Cedar policy store). The new order-scoped
  `order/{orderId}/releaseView` read (F-01) shares the same base URL, base
  path, parameter name, timeouts, M2M token and no-cache semantics as the
  delivered project-scoped read: **no additional parameter, environment
  variable, secret, IAM grant or infra route** (the PM proxy route already
  covers the path; the Cedar action is unchanged).
- **No stack-level PO → PM reference:** the product-ordering stack knows only the
  parameter **name** — there is **no CDK import of the PM stack, no `cdk.Lazy`
  workaround, no `Fn.importValue`/`exportValue`**, which is what breaks the CDK
  `DependencyCycle` the delivered project-management → product-ordering edge
  (`PRODUCT_ORDERING_BASE_URL`) would otherwise close (board m-4084).
- **Runtime resolution:** the `ProjectClient` resolves the base URL **at
  invocation** through the platform's **Parameters mechanism** (Lambda Extension
  or a cached boto3 read, AGENTS.md §5/§8.5). **Bounded cache / fresh-read
  semantics as decided (ADR-0035):** the **base URL is cached per execution
  environment**; the **response is never cached** — site release state is read
  fresh at every intake, so a site released between submissions is never missed
  (and vice versa).
- **Fail closed:** a **missing or unreadable parameter** (or an unavailable PM
  service) maps to TMF `503 ProjectManagementUnavailable` — nothing stored, the
  idempotency record is not consumed as a success, and a retry under the same
  `Idempotency-Key` creates exactly one order once readable (ADR-0035 decision 2;
  until the PM stack has deployed and written the parameter, child-order intake
  fails closed with 503).
- **IAM:** one least-privilege `ssm:GetParameter` grant on the two
  product-ordering functions, scoped to the parameter ARN **constructed from
  account/region context** (never imported from the PM stack).
- **Feature flags:** none — this is a model-level restructure; every addition is
  additive and the delivered behaviour is unchanged, so no flag gates it.
  **Deployment order is unchanged** (delivered order: ProductOrdering before
  ProjectManagement — the PM stack consumes the PO `ApiEndpoint` output as
  `PRODUCT_ORDERING_BASE_URL`); the SSM seam removes the reverse stack-level edge
  **instead of reordering the stacks**. The deploy smoke checks run after both
  stacks (child-order intake succeeds; before the PM deploy it returns 503).

### Error model

TMF `Error` schema throughout (`code`, `reason` required). New/changed mappings:

| HTTP | `reason` | Trigger |
|---|---|---|
| `400` | `InvalidReference` | child order missing/invalid parent, agreement or project reference; **a parent order belonging to another customer** (TM-01 — the parent's customer ids are compared with the child's, a local read); a place that is not a site of the project; a child order with no place; a revision naming a different parent/agreement/project; **a revision (umbrella or child-order) whose customer party ids are absent/empty or do not intersect the supplemented order's customer ids** (names the supplemented order; checked at revision intake before any PM read or site gate — SEC-5/SEC-6); **an umbrella revision supplying a `projectReference` that is not the supplemented umbrella order's linked project or whose project is not the umbrella's customer's project (or a revision of another customer's umbrella)** — F-01/F-02, the reference is named and never selects the project |
| `400` | `InvalidInput` | empty/missing group name; empty release; a non-patchable field; a closed-payload violation (incl. `orderClassification` on create, `state` on patch) |
| `403` | `Forbidden` | caller not assigned to the project's customer (Cedar deny) |
| `404` | `NotFound` | unknown group/release/site/project id |
| `409` | `ParentRollupFinal` | child order naming an umbrella whose roll-up state is `completed`/`failed`/`partial` |
| `409` | `SiteNotReleased` | child order targeting a site in release state `unreleased` |
| `409` | `SiteChangePathRequired` | umbrella revision changing a released/live site's scope (names site, state, required path); the release state is read for the umbrella order's linked project (`order/{orderId}/releaseView`) — no child order or `projectReference` required |
| `409` | `SiteReleased` | removing a `released` site from its group |
| `409` | `ReleaseAlreadyReleased` | releasing an already-released release under a new key |
| `409` | `SiteAlreadyReleased` | a site in the release batch is already `released` |
| `409` | `StateConflict` | a command-driven transition to a roll-up exception target (the two exceptions are internal-only) |
| `503` | `ProjectManagementUnavailable` | the PM reference-lookup/release-view read is unavailable, **the order-scoped release view reports the umbrella order not yet linked to a project (`404`, order-feed projection lag)**, **or the SSM base-URL parameter (`/galaxy/<env>/project-management/api-endpoint`) is missing/unreadable** (fail closed, nothing stored, idempotent retry) |
| `503` | `PolicyServiceUnavailable` | Cedar outage on the new commands (fail closed) |

Downstream errors map into TMF errors at the edge: a PM `5xx`/timeout on the
`ProjectClient` **or a missing/unreadable SSM base-URL parameter** ⇒
`503 ProjectManagementUnavailable` (never a partial accept). A PM `404` maps by
read: on the **project-scoped** child-intake read it is the spec's permanent
`400`/`409` (never a retry); on the **order-scoped** umbrella-revision read it
means the umbrella order has no projected project link yet and maps to
`503 ProjectManagementUnavailable` (retryable fail-closed, nothing stored, a
same-`Idempotency-Key` retry creates exactly one revision once the link is
present). Rejections store nothing and publish nothing; a re-submission with
the same `Idempotency-Key` returns the original rejection.

### Test design hooks

- **CPQ simulator templates** (build concern): an **umbrella** order template
  (agreement path, no parent/project reference, multi-site) and a **child**
  order template (parent + agreement + project references, a released site).
- **Seed data:** a customer with an active project, an umbrella order, two
  rollout groups (one with an own PM), two releases, sites in `unreleased` and
  `released` states, and child orders in each final state for the roll-up
  matrix.
- **Fakes/controls:** the `ProjectClient` transport stub answers both reads
  (project id → recorded release-view fixtures for child intake; **umbrella
  order id → recorded release-view fixtures** for the order-scoped
  umbrella-revision read) plus a fault-injecting stub for the `503` path
  (including an order-scoped `404` for an unlinked umbrella order); the
  policy-service stub (deny / outage); an in-memory DSQL fake for unit tests
  and a local-Postgres + dev-DSQL run for integration (DSQL-supported subset
  only). The PM contract test harness routes the new
  `GET /order/{orderId}/releaseView` operation and the operation-count pin
  moves 86 → 87; the `@galaxy/api-clients` clients are regenerated from the
  amended contracts.
- **SSM config seam (board m-4084):** a unit test that the `ProjectClient`
  resolves the base URL from `PROJECT_MANAGEMENT_BASE_URL_PARAM` via the
  Parameters mechanism at invocation (base URL cached per execution environment,
  response never cached), and that a **missing/unreadable parameter** maps to
  `503 ProjectManagementUnavailable` (fail closed, nothing stored, idempotent
  retry) — the same fail-closed path as an unavailable service. The deploy smoke
  check (after both stacks) asserts child-order intake succeeds once the PM
  stack has written the parameter, and returns 503 before it.
- **Migration test:** asserts the backfill sets pre-existing sites `released`
  and produces **no** outbox rows and **no** audit entries; re-runnable (a second
  run is a no-op).
- **Roll-up matrix:** all final-child combinations (`completed`/`failed`/
  `partial`/`cancelled`/`rejected`) and the two exception transitions
  (`acknowledged → failed`, `inProgress → cancelled`); the own-flow-state
  guards; the zero-child rule; the "redelivered child change publishes nothing"
  rule.
- **Cross-tenant parent reference (TM-01):** a dedicated test where a child
  order for customer B carries customer A's umbrella as parent (with the
  parent's agreement and B's own project/released sites) and is rejected with
  `400 InvalidReference` naming the parent — on **both** entries (sync REST and
  async SQS) — with no order created, no roll-up event for A's umbrella, and a
  re-submission under the same `Idempotency-Key` returning the original
  rejection. A companion test proves the same-customer parent is accepted.
- **Umbrella-revision project linkage (F-01/F-02):** a **fresh umbrella with no
  child order and no `projectReference`** — its `project_order` link seeded on
  the order-scoped stub — a revision changing a freshly released site's scope
  is `409 SiteChangePathRequired` naming the site, state and `inFlightChange`,
  and a revision changing an unreleased site's scope is `201` in place; a
  revision supplying a **matching** `projectReference` is accepted (not
  echoed, not stored); a revision supplying **another project** (or a project
  of another customer) is `400 InvalidReference` naming `projectReference`, no
  revision created, and the released-site gate cannot be bypassed; a revision
  of **another customer's umbrella** is `400 InvalidReference` naming the
  supplemented order; an **order-scoped `404`** (link not yet projected) is
  `503 ProjectManagementUnavailable`, nothing stored, same-key retry creates
  one revision; a **date-only** umbrella revision with no `projectReference`
  makes **no** PM call; a linked child's project is never used as a fallback.
  Tests cover both entries (sync REST and async SQS) and assert no fallback
  read.
- **Revision customer guard (SEC-5/SEC-6, both revision kinds):** a dedicated
  test for an umbrella revision and for a child-order revision that omits
  `relatedParty`, carries an empty customer list, or names a customer other
  than the supplemented order's: each is `400 InvalidReference` naming the
  supplemented order (the umbrella or the child), no revision is created, no
  event is published, and no response body carries the linked project's site
  codes or release states (a mis-scoped scope-changing umbrella revision is
  rejected before the `409 SiteChangePathRequired` gate). The same-customer
  revision of both kinds is accepted (`201`). Covered on both entries (sync
  REST and async SQS) and with contract cases in the `InvalidReference` list;
  a same-`Idempotency-Key` replay returns the original rejection.
- **Contract tests:** Schemathesis against the four contracts covering the new
  `400`/`409`/`503` responses, the closed payloads and the state-machine
  exceptions (command paths still `409`); the PM contract operation count and
  the new order-scoped release-view operation are covered.
- **Integration:** umbrella → groups → releases → child orders → roll-up →
  revision paths against the simulator templates (the revision sequence waits
  until the order-feed consumer has projected the umbrella order's
  `project_order` link before submitting the revision); the release atomicity
  (a released site in the batch refuses the whole release); idempotency on both
  entries.
- **Dual command entry (TM-02):** for each new rolloutGroup/release command, a
  test submitting the command over **both** the synchronous REST entry and the
  delivered async command envelope (`command_consumer.py` — `CommandName`
  vocabulary + `_COMMAND_HANDLERS`), asserting the spec's "over either the
  synchronous or the asynchronous command entry" idempotency: a duplicate under
  the same `Idempotency-Key` returns the original result and creates/transitions
  once, on either entry.
- **Agent evals:** 3–5 cases per touched agent for the new rejection reasons
  and hierarchy reads.
- **Coverage:** ≥ 80% line coverage on changed packages; every spec scenario in
  the three deltas maps to ≥ 1 automated test (traceability matrix in
  `factory/test-report.md`).