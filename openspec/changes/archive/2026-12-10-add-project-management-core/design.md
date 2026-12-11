# Design

## Context

See proposal.md — Why. The platform already delivers the pieces this component
builds on: `product-ordering` (TMF622 order intake, state machine, cancellation,
outbox events), `service-ordering` (TMF641 decomposition), `party-account`
(customer/party/account reference registry **and the authoritative
PM-to-customer assignment table** `identity_customer_assignment`),
`identity-access` (Cognito + Cedar, fail-closed decisions, the
`galaxy_common.policy.authorize` helper that reads assignments into the
`assignedCustomers` context), `event-hub` (TMF688 bus, per-consumer SQS + DLQ,
outbox sweeper), and the product/service catalogs. This change is the first
enabler on the Portal track (roadmap #6 → #7 reporting/appointments → #20–23
the Portal UI).

Constraints that shape the approach (AGENTS.md §2, §5, §8): contract-first
OpenAPI/AsyncAPI in `contracts/`, TMF630 conventions, Aurora DSQL for domain
data (typed columns for anything filtered or sorted, `jsonb` only for opaque
payloads, `CREATE INDEX ASYNC`, no `CREATE TYPE`), EventBridge custom bus with
a transactional outbox, Cognito JWT + Verified Permissions (Cedar) for
authorization, Lambda Durable Functions reserved for plan items (not used here),
`us-east-2`, no VPC. **Orchestration (roadmap skeleton #6, `add-orchestration`)
is not yet delivered** — the order-item jeopardy signal it raises is a forward
seam this design consumes but does not own.

## Goals / Non-Goals

**Goals:**

- A TMF630-conformant `customerProject` REST API (list/get/create/patch) with
  its sub-resources: `projectSite` and `milestone` (read-only, event-fed) and
  `raItem` / `projectTask` (PM-managed create/patch with timestamped status
  transitions).
- Event-fed creation and maintenance of customer projects, sites, order links
  and milestones from the delivered `product-ordering` events — no manual
  curation, idempotent under redelivery, and never blocking or failing order
  acceptance.
- Per-site roll-up of the services (order items) being delivered and their
  fulfillment status; cancelled order items shown as cancelled and excluded
  from the active roll-up.
- Milestone jeopardy roll-up (jeopardy raised / cleared / achieved) fed by the
  orchestration jeopardy signal.
- RAID and task management against a project or site, with owner, due date,
  status and a timestamped transition log.
- Assigned-customer scoping enforced through the platform policy service
  (Cedar), fail closed.
- Five `galaxy.project-management.*` events in the platform CloudEvents
  convention, committed in the same transaction as the change.

**Non-Goals (design-level boundaries):**

- **Appointments (TMF646) and exportable status reports** — roadmap #7
  (`add-project-reporting-and-appointments`). This contract exposes no
  appointment and no report resource; the spec delta removes the combined
  "RAID, tasks and appointments" requirement and re-adds appointments in #7.
- **Project Portal screens** (portfolio, Gantt, site matrix, tasks UI) —
  roadmap #20–23. This change delivers the APIs and live events they build on.
- **The project-status agent and its MCP tools** — roadmap #13. The contract is
  kept strictly TMF-conformant so it doubles as the future AgentCore Gateway
  tool surface without rework.
- **Owning customer, party or site data** — those stay in their sources of
  truth (simulated); this component references them only (via `party-account`).
- **Durable executions** — project-management is plain event-driven Lambdas. No
  plan item, PONR, saga compensation, jeopardy timer or 1-year rollover guard
  lives here; those are orchestration's (plan-item) concerns.

## Decisions

- **D1 — `customerProject` is a Galaxy-custom TMF630 resource under
  `/tmf-api/projectManagement/v5`.** There is no published TMF schema for a
  customer project; TMF701 (process flow) and TMF697 (work order) shapes are
  referenced for the task view, but the resource itself follows the TMF630
  conventions (identity fields, paging + totals headers, `fields=`,
  merge-patch, `Idempotency-Key`, TMF `Error`). *Alternative rejected:* model
  it as a TMF701 `processFlow` — rejected because a customer project is not a
  process flow, and forcing it would distort both.

- **D2 — Project grouping key: one active event-fed project per customer.**
  The event-fed path find-or-creates a single `source='orderFeed'` project per
  `customer_external_id` (enforced by a partial unique index
  `WHERE source='orderFeed' AND state='active'`); every accepted order for that
  customer joins it. PMs can additionally create `source='manual'` projects,
  which orders never auto-join. *Rationale:* the proposal allows refining the
  grouping key; orders carry no program/bundle identifier, and `category` is too
  coarse, so "the customer's active order-fed project" is the only key derivable
  from events. *Alternatives rejected:* per-order-program grouping (no program
  field on TMF622); one project per order (contradicts the spec's "second order
  joins the existing project").

- **D3 — The consumer triggers on the product-ordering event family with an
  idempotent find-or-create; events are triggers, not data sources.** The
  consumer registers a hub listener (`component=product-ordering`) and runs the
  same idempotent "ensure project / register sites / link order / derive
  milestone" logic on `ProductOrderCreateEvent` (acceptance),
  `ProductOrderStateChangeEvent` and `CancelProductOrderStateChangeEvent`. For
  each trigger it reads the **current** order from product-ordering with its own
  M2M identity (the delivered ADR-0015 / service-ordering pattern). *Rationale:*
  acceptance fires `ProductOrderCreateEvent`, so consuming the family (not just
  state-change events) makes project creation immediate at acceptance and robust
  to event ordering; the find-or-create is idempotent, so a redelivered or
  out-of-order event changes nothing. *Alternative rejected:* consume only
  `ProductOrderStateChangeEvent` — rejected because it delays creation until the
  first fulfillment transition and misses the acceptance trigger the spec names.

- **D4 — Order-item state is derived from the parent order's state until
  orchestration delivers item-level signals.** The delivered product-ordering
  tracks state at the order level only (TMF622 `productOrderItem` carries no
  state), so the projection stores one row per order item whose `state` mirrors
  the order's current state (updated in the same transaction as the order state
  change) and whose `jeopardy` flag comes from the jeopardy signal (D5). *Rationale:*
  this satisfies the spec's "rolled up from the underlying order item states" and
  "items of cancelled orders shown as cancelled" with delivered events, and the
  per-item rows are the seam orchestration's item-level signals will refine
  (additive). *Alternative rejected:* wait for orchestration — rejected because
  it blocks this change and the spec requires the roll-up now.

- **D5 — The jeopardy input is a forward-seam event from orchestration; the
  consumer-side payload is pinned here.** Orchestration raises jeopardy on plan
  items / order items on timers and clears it on recovery; it maps plan-item
  jeopardy to the originating order item and publishes a signal
  (`{orderId, orderItemId, jeopardy, reason, at}`) that project-management
  consumes to roll jeopardy up to the milestone. The **authoritative producer
  contract is owned by the orchestration change** (skeleton #6) and is not yet
  published; the minimal consumer-side shape is declared inline in
  `contracts/asyncapi/project-management.yaml` so the contract is self-contained
  and lintable. Until orchestration is delivered no such events exist and the
  consumer is inert; the test suite seeds the signal directly. *Alternative
  rejected:* read orchestration's order-status projection — rejected because it
  is undelivered and would couple this component to orchestration internals.

- **D6 — Sites are registered from the order's `place[]` references, deduplicated
  by `(project, site_code)`; `site_code` is `place[].code` falling back to the
  place name.** Two orders naming the same site join the same project site.
  TMF622 `place[]` is order-level (items are not tied to places), so the per-site
  view shows the items of every order covering that site. *Alternative rejected:*
  resolve sites through a TMF673/674 registry in party-account — rejected because
  party-account exposes no site resource (only customer/partyRole/account).

- **D7 — One milestone per order, due date = the order's `requestedCompletionDate`;
  achieved when all underlying order items reach a final successful state.**
  Given D4, "all items final-successful" coincides with the order reaching
  `completed`. A cancelled / failed order's items do not contribute to
  achievement (the milestone stays `pending`; its items show as cancelled in the
  roll-up). *Rationale:* the spec derives one milestone per order and defines
  only the `achieved` transition; keeping the state set `{pending, achieved}` is
  faithful. *Open refinement (noted, not blocking):* whether a milestone whose
  only order is cancelled should move to a terminal `cancelled` state is a #7 /
  orchestration question — the spec does not define it.

- **D8 — Scoping uses two new Cedar actions, `readProjectData` and
  `manageProjectData`, through the delivered `galaxy_common.policy.authorize`
  helper.** Reads make one collection decision (`resource=ProjectCollection`,
  no target) then **row-filter** to the assigned customers; direct item requests
  make a **per-item** decision (`resource=ProjectRecord`,
  `target_customer=<the item's customer>`). Writes require `manageProjectData`
  (PM and order-operations) with the same scoping. Admins traverse the delivered
  `adminFullAccess` blanket permit. The policy service fails closed (unavailable
  → TMF `503`, never access). *Rationale:* this is the delivered
  party-account / identity-access pattern (ICA-09 / ICA-12), reused unchanged so
  no hand-assembled Cedar requests are introduced.

- **D9 — RAID/task status transitions are an append-only `jsonb` log on the row;
  `status` is a typed column.** Every transition appends
  `{from, to, at, by}` to `transitions` (never filtered on, so `jsonb` is
  correct per DSQL rule 5); the current `status` is a typed `text` + CHECK
  column (filtered on). *Alternative rejected:* a separate transition table —
  rejected as over-engineering for showcase scale; a table is a later additive
  change if transitions ever need to be queried.

- **D10 — Events go through the transactional outbox (`project_outbox`),
  published post-commit with a dedicated M2M client bound to
  `sourceComponent == "project-management"`.** The outbox row is written in the
  same DSQL transaction as the change; publication is at-least-once (the hub
  sweeper republishes anything unpublished past 60 s); consumers dedupe on
  `data.eventId`. The `orderid` extension is carried where an order tie exists
  (project created from / milestone derived from an order); none of the five
  event names contains `Order`, so the hub's deterministic order-scope rule does
  not require it, but carrying it keeps a trace of one order across components.

- **D11 — No durable executions.** Project-management is two plain Lambdas (an
  API router and an SQS event-source consumer) plus the shared outbox sweeper.
  The 1-year rollover guard, PONR, saga compensation and jeopardy timers are
  plan-item (orchestration) concerns and are deliberately absent.

- **D12 — The project's customer is resolved through party-account, never read
  off the order's `relatedParty` directly.** The order's `relatedParty` customer
  id is an **unvalidated external reference** from the order source (CPQ); the
  party-account registry is the authoritative source of truth for customer
  references, and the PM-assignment key (`identity_customer_assignment.customer_key`)
  is the **registered** customer external id. Attributing a project to an
  unregistered id would silently create a project **no PM is assigned to** —
  scoping broken with no error. So the consumer resolves the relatedParty
  external id via `resolveReferenceByExternalId` (`resourceType=customer`, §3
  step 2, §6) and uses the resolved `Customer`'s canonical `externalId` + `name`;
  an unresolvable customer (`404`/`409`/`5xx`/timeout) is transient → redelivery →
  DLQ, never a phantom project. *Alternative rejected:* read the relatedParty id
  directly (the build-1 deviation) — rejected because it trusts an unvalidated
  external reference, cannot exercise the spec's "customer reference service
  unavailable" scenario, and leaves the delivered CPQ seed (`party-acme`, not a
  registered customer) silently mis-scoped.

## Risks / Trade-offs

- **[Jeopardy is a forward seam]** Orchestration (skeleton #6) is undelivered, so
  milestone jeopardy cannot be exercised end-to-end until it lands. → Mitigation:
  the consumer-side payload is pinned in the AsyncAPI contract; the consumer is
  inert until the signal exists; the test suite seeds the signal directly (see
  Test design hooks). The roll-up logic itself is delivered and unit-tested.

- **[Item state is order-derived]** Per D4, order-item state mirrors the order
  state, so per-item granularity is coarse until orchestration delivers
  item-level signals. → Mitigation: the projection stores one row per order item
  (the seam); refining it to real item-level state is additive and does not
  change the API or the events.

- **[One order-fed project per customer]** A customer running two concurrent
  programs shares a single order-fed project. → Mitigation: PMs can create
  additional manual projects; the grouping key (D2) is explicitly refinable and
  the proposal allows it.

- **[Consumer read-back dependency]** The consumer reads the current order from
  product-ordering on every trigger, so a product-ordering outage delays
  projection updates. → Mitigation: transient failures raise → SQS redelivery →
  DLQ after 5 attempts (layered retry, AGENTS.md §2.4); order acceptance is
  unaffected because feeding is asynchronous and never blocks it (spec scenario).

- **[Unbounded `transitions` log]** A long-lived RAID item accumulates
  transitions. → Mitigation: showcase scale; a separate transition table (or
  pruning) is a later additive change if ever needed.

- **[Partial unique index dependency]** D2 relies on a partial unique index
  (`WHERE source='orderFeed' AND state='active'`), supported by DSQL since
  2026-10. → Mitigation: the migration runner waits for the async index job; a
  parity test proves the constraint; the find-or-create also holds under OCC
  retry (a lost race re-reads the committed winner).

## Migration Plan

1. **Foundation** (delivered) — shared DSQL cluster, `galaxy-idempotency`,
   event-dedupe tables. No change.
2. **Identity** (additive) — register the `readProjectData` and
   `manageProjectData` actions in `buildCedarSchema()` and seed the Cedar
   policies (PM read scoping, PM/order-operations write, the
   `project-management` M2M publish binding). Additive only.
3. **ComponentIdentities** (additive) — one new publisher registry entry for
   `project-management`; the client id folds into the hub audience and
   `GALAXY_AUTH_AUDIENCE` automatically.
4. **EventHub** (additive) — `GALAXY_OUTBOX_TABLES` gains `project_outbox`
   (the sweeper republishes its unpublished rows); register the component's
   hub listener (query `component=product-ordering`) idempotently at deploy
   time through the hub registration path with the component's M2M client
   granted the already-registered `registerHub` action.
5. **ProjectManagement** (new stack) — DSQL migrations (`services/project-management/migrations/NNNN_*.sql`,
   one DDL statement per file, plus `outbox/`), the API router Lambda + HTTP
   API, the consumer Lambda + SQS delivery queue + DLQ + event-source mapping,
   the Cedar policies, the DSQL-migration custom resource.
6. **Smoke** — accept a CPQ order for a seeded customer → the customer project
   appears with its sites and a milestone; raise a risk and close it (two
   timestamped transitions); a PM assigned to the customer sees the project and
   a PM assigned to another customer gets a clean TMF `403`.

**Rollback:** the component is purely additive (new tables, a new stack, additive
Cedar/identity entries). Rollback = undeploy the `Galaxy-dev-ProjectManagement`
stack and revert the additive Identity/ComponentIdentities/EventHub entries; no
existing component's data or behavior changes.

## Open Questions

- The exact event name and envelope the orchestration change will use for the
  jeopardy signal. The consumer branches on the pinned payload
  (`orderId` / `orderItemId` / `jeopardy` / `reason` / `at`), not the name, so
  this is safely reconcilable when skeleton #6 lands without changing this
  change's specs, approach or tasks.
- Whether a milestone whose only order is cancelled should move to a terminal
  `cancelled` state (D7). The spec defines only `achieved`; the milestone stays
  `pending` for now. Deferrable to #7 / orchestration without changing this
  change.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. The
orchestration jeopardy source is dashed (not yet delivered).

```mermaid
graph TD
    subgraph Callers ["Callers"]
        PM["👤 Customer PM<br/>(Cognito JWT, scoped)"]
        OPS["🛠️ Order operations / admin<br/>(Cognito JWT)"]
        TH["🧪 Test harness / demo script"]
        LIS["👂 Hub-registered listener<br/>(Project Portal projections, #20–23)"]
    end

    subgraph NewSvc ["☁️ Galaxy-dev-ProjectManagement — [new]"]
        PAPI["🌐 galaxy-dev-project-management<br/>API Gateway HTTP API<br/>(/tmf-api/projectManagement/v5)"]
        PFN["🧩 router Lambda<br/>Python 3.13, galaxy_common"]
        CFN["📥 consumer Lambda<br/>(SQS ESM, idempotent find-or-create)"]
        PQ[["📥 SQS project-management delivery<br/>+ DLQ (maxReceiveCount 5)"]]
        PDB[("🗄️ project_customer_project<br/>project_site · project_order<br/>project_order_site · project_order_item<br/>project_milestone · project_ra_item<br/>project_task · project_outbox — DSQL")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        PO["📦 product-ordering<br/>(GET /productOrder/{id}, M2M)"]
        PA["👥 party-account<br/>(customer references)"]
        COG["🔑 Cognito pool"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster<br/>Foundation")]
        IDEM[("⚡ galaxy-idempotency<br/>+ event-dedupe<br/>DynamoDB")]
        SEC["🔒 Secrets Manager<br/>M2M client secret"]
        HUB["🔌 event-hub<br/>publish boundary + sweeper"]
        BUS[["📨 EventBridge bus<br/>galaxy-events"]]
        CI["🪪 ComponentIdentities"]
        ORCH["🧮 orchestration<br/>jeopardy signal (skeleton #6)"]
    end

    PM -->|HTTPS + Bearer JWT| PAPI
    OPS -->|HTTPS + Bearer JWT| PAPI
    TH -->|HTTPS + Bearer JWT| PAPI
    PAPI -->|proxy| PFN
    PFN -->|JWT verify JWKS RS256| COG
    PFN -->|IsAuthorized fail closed<br/>assignedCustomers context| VP
    PFN -->|SQL via IAM auth token| FDB
    PDB --- FDB
    PFN -->|idempotency Get/Put| IDEM
    PFN -->|POST /publish after commit, M2M token| HUB
    HUB -->|PutEvents validated| BUS
    BUS -->|rule match component=product-ordering| PQ
    PQ -->|ESM| CFN
    CFN -->|dedupe on eventId| IDEM
    CFN -->|read current order (M2M)| PO
    CFN -->|SQL + outbox in one txn| FDB
    CFN -->|POST /publish after commit| HUB
    BUS -.->|rule match, per-listener queue| LIS
    BUS -.->|jeopardy signal (forward seam)| PQ
    ORCH -.->|publishes jeopardy signal| BUS
    HUB -.->|sweeper republishes unpublished rows<br/>GALAXY_OUTBOX_TABLES += project_outbox| PDB
    CI -.->|deploys: project-management publisher client + secret| SEC
    CFN -.->|resolve customer reference<br/>resolveReferenceByExternalId (M2M)| PA
```

**Deployment view.** One new stack plus three additive platform entries, in this
deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → ProjectManagement
```

- **`Galaxy-dev-Identity`** (additive) — the `readProjectData` /
  `manageProjectData` Cedar-schema action registrations and the project
  scoping/publish policies (D8/D10).
- **`Galaxy-dev-ComponentIdentities`** (additive) — one publisher registry entry
  for `project-management`; the client id folds into the hub audience
  automatically.
- **`Galaxy-dev-EventHub`** (additive) — `GALAXY_OUTBOX_TABLES` gains
  `project_outbox`; the `component=product-ordering` delivery registration is
  ensured idempotently at deploy time (D3).
- **`Galaxy-dev-ProjectManagement`** (new) — HTTP API, router Lambda, consumer
  Lambda, SQS delivery queue + DLQ + ESM, DSQL-migration custom resource, the
  Cedar policies. It consumes `hubPublishUrl` from EventHub, its client id from
  ComponentIdentities, and the product-ordering API URL from stack config.

Everything is deployed to `us-east-2` with profile `aws-toolkit`, tagged
`project=galaxy`, `env=dev`, `component=<stack>`, `cdk-nag` clean, via the
shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs. No VPC anywhere —
DSQL is reached with an IAM auth token from the Lambda.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `project-management` **[new]** | Customer-project core: `customerProject` list/get/create/patch + `projectSite` / `milestone` (read-only) + `raItem` / `projectTask` (CRUD), all TMF630-conformant; event-fed project/site/milestone creation and per-site / milestone roll-ups from product-ordering events; jeopardy roll-up from the orchestration signal; assigned-customer scoping; outbox events | Custom `customerProject` (TMF630 conventions; TMF701/TMF697 shapes referenced for tasks; base path `/tmf-api/projectManagement/v5`); consumes TMF622 events | `project-management` |
| `product-ordering` (delivered) | **Source of the trigger events** (`ProductOrderCreateEvent`, `ProductOrderStateChangeEvent`, `CancelProductOrderStateChangeEvent`) and the order-context read (`GET /productOrder/{id}`, auth-only) | TMF622 (its own API) | `product-ordering` |
| `party-account` (delivered) | Customer references the project attributes to; **the authoritative PM-to-customer assignment table** read at decision time by the policy helper | TMF629/632/666 (its own API) | `party-account` |
| `identity-access` (delivered) | JWT authentication; Cedar authorization decisions (new `readProjectData` / `manageProjectData` actions); fail-closed | TMF672-shaped (schema/policy seeding) | `identity-access` |
| `event-hub` (delivered) | Publish boundary (ADR-0001), envelope validation, bus delivery, per-consumer queues, outbox sweeper recovery | TMF688 v4 | `event-hub` |
| `orchestration` (skeleton #6, planned) | **Future producer** of the order-item jeopardy signal (forward seam, D5) | — | `orchestration` |
| Project Portal / studio (changes #20–23, planned) | **Future consumers** of the five events and the REST API | — | `project-portal`, `studio` |

### Key flows

**Flow 1 — Event-fed project creation (idempotent, never blocks acceptance).**

```mermaid
sequenceDiagram
    participant CPQ as CPQ simulator
    participant PO as product-ordering
    participant BUS as EventBridge bus
    participant CFN as consumer Lambda
    participant PODB as DSQL (project_*)

    CPQ->>PO: POST /productOrder (Idempotency-Key)
    PO->>PO: validate + accept (state acknowledged)
    PO->>PO: INSERT product_order + outbox(ProductOrderCreateEvent) — one txn
    PO-->>CPQ: 201 (state acknowledged)
    PO->>BUS: publish ProductOrderCreateEvent (post-commit)
    BUS->>CFN: rule match component=product-ordering → delivery queue
    CFN->>CFN: dedupe on detail.data.eventId
    CFN->>PO: GET /productOrder/{id} (M2M — event is a trigger, not a data source)
    CFN->>PODB: txn: find-or-create orderFeed project for the customer,<br/>register place[] sites, link order, derive milestone,<br/>+ outbox(CustomerProjectCreateEvent / MilestoneStateChangeEvent)
    CFN->>BUS: publish outbox rows (post-commit)
    Note over CFN,PODB: redelivery / out-of-order event → find-or-create<br/>observes the committed state and changes nothing
```

Order acceptance is **never** blocked or failed by feeding: the consumer runs
asynchronously, and a downstream unavailability (e.g. the customer reference
service) raises → SQS redelivery → DLQ after 5 attempts (spec scenario
"Downstream unavailability does not affect order acceptance").

**Flow 2 — Per-site and milestone roll-up from order state changes.**

```mermaid
sequenceDiagram
    participant BUS as EventBridge bus
    participant CFN as consumer Lambda
    participant PODB as DSQL (project_*)

    BUS->>CFN: ProductOrderStateChangeEvent / CancelProductOrderStateChangeEvent
    CFN->>CFN: dedupe on eventId; read current order (M2M)
    CFN->>PODB: txn: update order state + its order_item rows' state,<br/>refresh per-site roll-up (cancelled items excluded),<br/>re-evaluate milestone (achieved / jeopardy),<br/>+ outbox(MilestoneStateChangeEvent) on change
    CFN->>BUS: publish outbox rows (post-commit)
```

**Flow 3 — Jeopardy roll-up (forward seam).** The orchestration jeopardy signal
(`{orderId, orderItemId, jeopardy, reason, at}`) flags or clears the order item's
jeopardy in the projection; the milestone's jeopardy is re-evaluated (any
underlying item in jeopardy → milestone in jeopardy, reason naming the item;
all items recovered / complete → jeopardy clears). Inert until orchestration is
delivered; the test suite seeds the signal directly.

**Flow 4 — PM-scoped read and write.** A PM's request is authenticated (Cognito
JWT), then decided by Cedar (`readProjectData` / `manageProjectData`) with the
`assignedCustomers` context the policy helper reads from
`identity_customer_assignment`. Collections are row-filtered to the assigned
customers; direct item requests are decided per item with the item's customer;
an unassigned customer's resource is a TMF `403` with no item data; an
unavailable policy service is a TMF `503` (fail closed).

### Events

Produced (five, contracted in `contracts/asyncapi/project-management.yaml`):
`CustomerProjectCreateEvent`, `CustomerProjectStateChangeEvent`,
`MilestoneStateChangeEvent`, `RaItemStateChangeEvent`,
`ProjectTaskStateChangeEvent` — each `galaxy.project-management.<EventType>`,
`source=urn:galaxy:project-management`, subject = the resource id,
`correlationid` always, `orderid` where an order tie exists, outbox-backed
(D10). Consumed: the product-ordering event family (D3) and the orchestration
jeopardy signal (D5).

### Data ownership

This component **owns** the `project_*` tables (projects, sites, order links,
order-item projections, milestones, RAID items, tasks, outbox). It **references
but does not own** customer data (party-account), order data
(product-ordering) and the PM-to-customer assignments (identity-access). Status
shown to UIs comes from this event-fed projection, never by querying
executions (AGENTS.md §2.2 rule 7).

### Integration

No new connector type and no new simulator: the component consumes delivered
events and reads product-ordering over REST with its M2M identity; customer
references come from party-account. The party simulator already stands in for
the customer/site sources (proposal: "party-account simulators already stand in
for customer/site sources").

### Security

Handler-side JWT auth (no gateway authorizer); fail-closed Cedar decisions per
operation class (D8); the dedicated M2M publish client bound to
`sourceComponent == "project-management"` (secret only in Secrets Manager);
parameterized SQL only; closed Pydantic models at every boundary;
`X-Correlation-Id` substitution (never echoed, never logged raw); no
caller-supplied URL is ever fetched (the only outbound calls are the fixed
product-ordering base URL and the hub publish URL from stack config — no SSRF
surface); no inbound callbacks (no callback authentication needed in this
change).

### NFRs and AWS fit

Scale-to-zero Lambdas, DSQL (scale-to-zero, no VPC), EventBridge/SQS (no
always-on compute), no ElastiCache/NAT/MSK/Kinesis. Immutable versioned catalog
data is not read here. The component adds no hourly-charged service.

## Detailed design

### 1. Contracts

**Files (new):**

| File | Kind | Contents |
|---|---|---|
| `contracts/openapi/project-management.yaml` | OpenAPI 3.1 | The `customerProject` resource (list/get/create/patch) and its sub-resources `projectSite` / `milestone` (list/get, read-only) and `raItem` / `projectTask` (list/get/create/patch), all under `/tmf-api/projectManagement/v5`, TMF630-conformant |
| `contracts/asyncapi/project-management.yaml` | AsyncAPI 3.0 | The five produced `galaxy.project-management.*` events; the consumed product-ordering channels (referenced from `product-ordering.yaml`, not redefined); the orchestration jeopardy forward-seam channel (inline minimal shape, D5). Envelope referenced from `event-hub.yaml` (not redefined) |

**Operations (16):**

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listCustomerProject` | `GET /customerProject` (`offset`/`limit`, `fields=`, filters `customerExternalId`/`state`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getCustomerProject` | `GET /customerProject/{id}` | n/a (read) | `readProjectData` (per item) |
| `createCustomerProject` | `POST /customerProject` (manual) | **required** | `manageProjectData` |
| `patchCustomerProject` | `PATCH /customerProject/{id}` (merge-patch; patchable `name`/`description`/`state`) | **required** | `manageProjectData` |
| `listProjectSite` | `GET /projectSite` (filter `customerProjectId`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getProjectSite` | `GET /projectSite/{id}` | n/a (read) | `readProjectData` (per item) |
| `listMilestone` | `GET /milestone` (filters `customerProjectId`/`state`/`jeopardy`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getMilestone` | `GET /milestone/{id}` | n/a (read) | `readProjectData` (per item) |
| `listRaItem` | `GET /raItem` (filters `customerProjectId`/`raType`/`status`/`siteId`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getRaItem` | `GET /raItem/{id}` | n/a (read) | `readProjectData` (per item) |
| `createRaItem` | `POST /raItem` | **required** | `manageProjectData` |
| `patchRaItem` | `PATCH /raItem/{id}` (merge-patch; patchable `title`/`description`/`owner`/`dueDate`/`status`) | **required** | `manageProjectData` |
| `listProjectTask` | `GET /projectTask` (filters `customerProjectId`/`status`/`siteId`/`owner`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getProjectTask` | `GET /projectTask/{id}` | n/a (read) | `readProjectData` (per item) |
| `createProjectTask` | `POST /projectTask` | **required** | `manageProjectData` |
| `patchProjectTask` | `PATCH /projectTask/{id}` (merge-patch; patchable `title`/`description`/`owner`/`dueDate`/`status`) | **required** | `manageProjectData` |

**Resource-shape decisions:**

- **`customerProject`** carries the TMF630 identity fields (`id`, `href`,
  `@type` const `CustomerProject`, `@baseType`, `@schemaLocation`), `externalId[]`
  (TMF630 `ExternalIdentifier`), `name`, `description`, `customerExternalId`
  (the PM-scoping key, **read-only / not patchable**), `state`
  (`active | closed`), `source` (`orderFeed | manual`, **read-only / not
  patchable**), `createdDate`, `lastUpdated`. The create payload is closed
  against `{customerExternalId, name, description}`; the patch payload is closed
  against `{name, description, state}` — any other key (notably the non-patchable
  `id` / `customerExternalId` / `externalId` / `source`) is a TMF `400`.
- **`projectSite`** carries `customerProjectId`, `siteCode` (the dedup key, D6),
  `siteName`, `rolledUpStatus` and `services[]` (each `SiteService`:
  `orderItemId`, `orderId`, `name`, `fulfillmentStatus`). Read-only.
- **`milestone`** carries `customerProjectId`, `orderId`, `name`, `dueDate`,
  `state` (`pending | achieved`), `jeopardy` (bool), `jeopardyReason`,
  `achievedDate`, timestamps. Read-only.
- **`raItem`** carries `customerProjectId`, `siteId` (nullable), `raType`
  (`risk | assumption | issue | dependency`), `title`, `description`, `owner`,
  `status` (`open | inProgress | closed`), `dueDate`, `transitions[]`
  (`RaTransition {from, to, at, by}`), timestamps. **`projectTask`** is the same
  minus `raType`, with `status` `open | inProgress | completed`. Create/patch
  payloads are closed; the patch `status` transition is validated against the
  state machine (`closed` / `completed` terminal → TMF `409` otherwise).
- **`fields=` allow-lists:** every attribute of each resource schema; an unknown
  attribute → 400.
- **Header constraints (the m-0139 lesson):** no `maxLength` is declared on
  `X-Correlation-Id` or `Idempotency-Key` — the delivered `resolve_correlation_id`
  **substitutes** (never rejects) a malformed correlation id, and the idempotency
  gateway hashes the key.
- **Versioning note:** `info.version: 1.0.0` (Galaxy contract version); the TMF
  API version is carried by the base path (`/v5`). Breaking changes require a new
  OpenSpec change and a base-path version bump.

**Event contract:** five event types (§ Events, D10). All carry the
`correlationid` extension; `orderid` is carried where an order tie exists
(optional per the hub's deterministic rule since no event name contains `Order`);
`subject` = the resource id; `data.eventId` == envelope `id`.

### 2. Data model

Nine new tables in the shared DSQL cluster (Foundation stack), all owned by
`project-management`, all prefixed `project_`. Migrations live in
`services/project-management/migrations/NNNN_<name>.sql` (one DDL statement per
file, DSQL rule 9) plus the outbox DDL in `services/project-management/outbox/`,
applied by the stack's migration custom resource with `galaxy_common.db.migrate`
semantics (`schema_migrations` ledger, async-index job wait). Foreign keys are
plain `REFERENCES` without `ON DELETE CASCADE` (the delivered
product-ordering pattern). Enums are `text` + CHECK (DSQL has no `CREATE TYPE`).

**`project_customer_project`** — one row per customer project. `customer_external_id`
is the typed PM-scoping key; the partial unique index enforces D2 (one active
order-fed project per customer).

```sql
CREATE TABLE project_customer_project (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_external_id text NOT NULL,
  name                 text NOT NULL,
  description          text,
  state                text NOT NULL DEFAULT 'active',
  source               text NOT NULL DEFAULT 'orderFeed',
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_customer_project_state CHECK (state IN ('active', 'closed')),
  CONSTRAINT ck_project_customer_project_source CHECK (source IN ('orderFeed', 'manual'))
);
-- D2: one active event-fed project per customer (partial unique index, DSQL ≥ 2026-10).
CREATE UNIQUE INDEX ASYNC uq_project_customer_project_orderfeed
  ON project_customer_project (customer_external_id)
  WHERE source = 'orderFeed' AND state = 'active';
CREATE INDEX ASYNC project_customer_project_customer_idx
  ON project_customer_project (customer_external_id);
```

**`project_site`** — one row per (project, site). `site_code` is the dedup key
(D6); `place_ref` is the opaque TMF place snapshot (`jsonb`, never filtered on);
`rolled_up_status` is the typed per-site roll-up status (recomputed from the
states of the site's order items — cancelled items excluded; D4 / Flow 2).

```sql
CREATE TABLE project_site (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_code           text NOT NULL,
  site_name           text NOT NULL,
  place_ref           jsonb NOT NULL DEFAULT '{}'::jsonb,
  rolled_up_status    text NOT NULL DEFAULT 'pending',
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_site_code UNIQUE (customer_project_id, site_code)
);
CREATE INDEX ASYNC project_site_project_idx ON project_site (customer_project_id);
```

**`project_order`** — one row per product order linked to the project.
`order_id` (the TMF622 order id) is unique; `order_state` and
`requested_completion_date` are typed (filtered / sorted on).

```sql
CREATE TABLE project_order (
  id                        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id       uuid NOT NULL REFERENCES project_customer_project(id),
  order_id                  text NOT NULL,
  order_state               text NOT NULL,
  requested_completion_date timestamptz,
  created_at                timestamptz NOT NULL DEFAULT now(),
  updated_at                timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_order_order UNIQUE (order_id)
);
CREATE INDEX ASYNC project_order_project_idx ON project_order (customer_project_id);
```

**`project_order_site`** — the order↔site mapping (an order covers one or more
sites from its `place[]`; D6). Composite primary key; indexed by `site_id` for
the per-site roll-up query.

```sql
CREATE TABLE project_order_site (
  order_project_id uuid NOT NULL REFERENCES project_order(id),
  site_id          uuid NOT NULL REFERENCES project_site(id),
  PRIMARY KEY (order_project_id, site_id)
);
CREATE INDEX ASYNC project_order_site_site_idx ON project_order_site (site_id);
```

**`project_order_item`** — one row per order item (the projection feeding the
per-site "services" view and the milestone roll-up). `state` mirrors the order
state (D4, updated in the same transaction as the order state change);
`jeopardy` / `jeopardy_reason` come from the jeopardy signal (D5).

```sql
CREATE TABLE project_order_item (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_project_id uuid NOT NULL REFERENCES project_order(id),
  order_item_id    text NOT NULL,
  state            text NOT NULL,
  jeopardy         boolean NOT NULL DEFAULT false,
  jeopardy_reason  text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_order_item UNIQUE (order_project_id, order_item_id)
);
CREATE INDEX ASYNC project_order_item_order_idx ON project_order_item (order_project_id);
```

**`project_milestone`** — one row per order (D7). `due_date` is typed (sorted
on); `state` / `jeopardy` are typed; `achieved_at` is set on achievement.

```sql
CREATE TABLE project_milestone (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  order_project_id    uuid NOT NULL REFERENCES project_order(id),
  name                text NOT NULL,
  due_date            timestamptz NOT NULL,
  state               text NOT NULL DEFAULT 'pending',
  jeopardy            boolean NOT NULL DEFAULT false,
  jeopardy_reason     text,
  achieved_at         timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_milestone_state CHECK (state IN ('pending', 'achieved')),
  CONSTRAINT uq_project_milestone_order UNIQUE (order_project_id)
);
CREATE INDEX ASYNC project_milestone_project_idx ON project_milestone (customer_project_id);
CREATE INDEX ASYNC project_milestone_due_idx ON project_milestone (due_date);
```

**`project_ra_item`** / **`project_task`** — PM-managed. `status` is a typed
CHECK column (filtered on); `transitions` is the append-only audit log (`jsonb`,
never filtered on, D9); `site_id` is a nullable FK (RAID/task against a project
or a site).

```sql
CREATE TABLE project_ra_item (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  ra_type             text NOT NULL,
  title               text NOT NULL,
  description         text,
  owner               text NOT NULL,
  status              text NOT NULL DEFAULT 'open',
  due_date            timestamptz,
  transitions         jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_ra_item_type CHECK (ra_type IN ('risk', 'assumption', 'issue', 'dependency')),
  CONSTRAINT ck_project_ra_item_status CHECK (status IN ('open', 'inProgress', 'closed'))
);
CREATE INDEX ASYNC project_ra_item_project_idx ON project_ra_item (customer_project_id);
CREATE INDEX ASYNC project_ra_item_status_idx ON project_ra_item (status);

CREATE TABLE project_task (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  title               text NOT NULL,
  description         text,
  owner               text NOT NULL,
  status              text NOT NULL DEFAULT 'open',
  due_date            timestamptz,
  transitions         jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_task_status CHECK (status IN ('open', 'inProgress', 'completed'))
);
CREATE INDEX ASYNC project_task_project_idx ON project_task (customer_project_id);
CREATE INDEX ASYNC project_task_status_idx ON project_task (status);
```

**`project_outbox`** — py-common `OUTBOX_DDL` with the table renamed (the
m-0027/D9 resolution; a parity unit test proves the statement-for-statement
derivation, exactly as `party_account_outbox` and `product_ordering_outbox` do):

```sql
CREATE TABLE IF NOT EXISTS project_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE INDEX ASYNC project_outbox_published_at_idx
  ON project_outbox (published_at);
```

**DynamoDB:** no new platform tables. Command idempotency uses the shared
`galaxy-idempotency` table (Foundation) via the delivered `IdempotencyGateway`
(principal-scoped keys). Consumer deduplication uses the platform event-dedupe
table keyed by `(consumer, eventId)` with TTL (the delivered event-hub D5
pattern). No callback-correlation table exists — this component has no inbound
callbacks.

**OCC hot spots and retry strategy:**

| Hot spot | Conflict source | Strategy |
|---|---|---|
| `project_customer_project` (order-fed find-or-create) | concurrent events for the same customer | two bounded retry layers. **Serialization conflicts (40001/OC000):** whole-transaction retry inside `galaxy_common.db.transaction` (5 attempts, jittered backoff); exhaustion → `OccExhaustedError` → TMF 503 (API) / batch-item failure → SQS redelivery (consumer). **Lost race (23505 `UniqueViolation`)** on the partial unique index: real DSQL/Postgres **aborts** the transaction, so the violation propagates to the transaction boundary, which rolls back and retries (bounded: 3 attempts); the retry's SELECT-first find-or-create observes the committed winner and joins it (idempotent). The outbox rows are **returned by the work function** and published only after commit, so an aborted attempt's rows roll back with the transaction and are never published twice |
| `project_milestone` / `project_order_item` (roll-up) | concurrent item completions / jeopardy signals on the same milestone | whole-transaction OCC retry (as above); the roll-up recomputes from the item rows, so a retry re-derives the same state (idempotent) |
| `project_ra_item` / `project_task` (status transition) | concurrent patches on the same item | whole-transaction OCC retry; the transition is validated against the state machine inside the transaction, so a retry re-validates (a now-terminal status → 409) |
| `project_outbox` | publisher vs sweeper marking `published_at` | conditional `UPDATE … WHERE id = %s AND published_at IS NULL` — no OCC conflict by construction; double-publish is effect-free (consumers dedupe on `eventId`) |

### 3. Consumer — the event-fed projection

`consumer.py` — the SQS event-source entry over the hub-registered delivery
queue (query `component=product-ordering`, D3). It is **plain event-driven**
(no durable execution, D11); idempotency comes from event deduplication plus the
find-or-create / re-derive logic, not an idempotency gateway.

**Message contract.** The consumer reads the EventBridge event JSON whose
`detail` is the CloudEvents envelope (delivered unchanged). It branches on
`detail.type`:

| `detail.type` | Action |
|---|---|
| `ProductOrderCreateEvent` | acceptance → `ensure_project(order_id)` |
| `ProductOrderStateChangeEvent` | state change → `ensure_project(order_id)` + `refresh_rollup(order_id)` |
| `CancelProductOrderStateChangeEvent` | cancellation → `refresh_rollup(order_id)` (marks the order's items cancelled) |
| the orchestration jeopardy signal (D5) | `apply_jeopardy(order_id, order_item_id, jeopardy, reason)` |
| any other product-ordering event | dedupe + log (no behavior) |

**Deduplication.** Every message is deduplicated on `detail.data.eventId`
against the platform event-dedupe table `(consumer="project-management",
eventId, TTL)` **before** any side effect; a duplicate is acked without
re-applying. This makes redelivery, a sweeper republish and a DLQ redrive
effect-free.

**`ensure_project(order_id)` — the idempotent find-or-create (Flow 1).** Runs in
one DSQL transaction:

1. Read the **current** order from product-ordering (`GET /productOrder/{id}`,
   M2M) — the event is a trigger, not a data source (ADR-0015), so a stale or
   out-of-order event cannot create a project from stale data.
2. **Resolve the customer via party-account — the authoritative registry.** Take
   the order's `relatedParty` entry with role `customer` and its
   `partyOrPartyRole.id` (the external id the order source carries), then
   **resolve it through party-account** `resolveReferenceByExternalId`
   (`GET /galaxy/party-account/v1/reference/customer/{externalId}`, §6) with the
   component's M2M token. The resolved `Customer`'s `externalId` (canonical) and
   `name` become the project's `customer_external_id` / name. **Why resolve, not
   read the relatedParty id directly:** the order's relatedParty id is an
   *unvalidated external reference* from the order source (CPQ); party-account is
   the authoritative registry of customer references and the PM-assignment key
   (`identity_customer_assignment.customer_key`) is the registered customer
   external id. Attributing a project to an unregistered id would silently create
   a project **no PM is assigned to** (scoping broken with no error). Resolving
   makes that a visible, fail-safe failure instead. An unresolvable customer —
   `404` (exists in no registered system), `409` (ambiguous across systems of
   record), or a `5xx`/timeout — is a **transient** failure (raise → redelivery →
   DLQ); it never blocks order acceptance (the consumer is asynchronous) and never
   writes a project.
3. Find-or-create the order-fed project for the customer (D2): `SELECT` the
   active `orderFeed` project; if none, `INSERT` (the partial unique index +
   OCC retry resolve a concurrent create).
4. Register the order's sites: for each `place[]` entry, find-or-create the
   `project_site` row by `(project, site_code)` (D6) and the `project_order_site`
   mapping.
5. Link the order: find-or-create the `project_order` row (unique `order_id`)
   with its current state and `requested_completion_date`; find-or-create the
   `project_order_item` rows (one per `productOrderItem[]`, state = the order
   state, D4).
6. Derive the milestone: find-or-create the `project_milestone` row (unique
   `order_project_id`) with `due_date = requested_completion_date`, state
   `pending`.
7. On a **new** project (step 3 inserted), append `CustomerProjectCreateEvent`
   to the outbox (with `orderid` = the order, D10); on a **new** milestone,
   append `MilestoneStateChangeEvent`. Outbox rows are returned by the work
   function and published only after commit.

The whole step is idempotent: a redelivered or out-of-order event observes the
committed state and changes nothing (spec scenario "Redelivered event does not
duplicate project data").

**`refresh_rollup(order_id)` (Flow 2).** In one transaction: update the
`project_order.order_state` and its `project_order_item.state` rows; recompute
each affected `project_site.rolledUpStatus` from the states of the items of the
orders covering the site (cancelled items are shown as cancelled and excluded
from the active roll-up); re-evaluate each affected `project_milestone`
(`achieved` when all its order's items are in a final successful state, D7).
Append `MilestoneStateChangeEvent` to the outbox only when a milestone's state
or jeopardy actually changed.

**`apply_jeopardy(...)` (Flow 3, forward seam).** In one transaction: set the
`project_order_item.jeopardy` / `jeopardy_reason` for the order item; re-evaluate
the milestone's jeopardy (any underlying item in jeopardy → milestone in
jeopardy, reason naming the item; all recovered / complete → clears). Append
`MilestoneStateChangeEvent` only on a change. Inert until orchestration
publishes the signal (D5).

**Error classification (layered, AGENTS.md §2.4).** **Permanent** failures
(malformed envelope, unknown event type with no behavior, an order that no
longer exists) are logged and acked. **Transient** failures (product-ordering
5xx/timeout; party-account customer resolution failing with `404`/`409`/`5xx`/
timeout — §3 step 2; DSQL/OCC exhaustion) raise → SQS redelivery → DLQ after 5
attempts, where the Studio redrive (change 9) picks them up. Every message emits
a structured outcome log (`outcome=processed|duplicate|rejected-
permanent|failed-transient` + `order_id` / `correlation_id` / attempt).

### 4. Handlers

**Module layout** (`services/project-management`, Python 3.13, `uv` workspace
member on `galaxy_common`):

```text
services/project-management/
  pyproject.toml
  README.md
  src/project_management/
    __init__.py
    config.py          # env-var configuration (typed, fail-fast)
    deps.py            # injectable deps: connection provider, VP client, secrets, publisher, order client
    router.py          # path dispatch → per-route tmf_handlers (the API Lambda entry)
    reads.py           # list/get handlers for the five resources (PM-scoped)
    writes.py          # create/patch handlers for customerProject / raItem / projectTask
    domain.py          # validation rules, the RAID/task state machines, error mapping (pure)
    repository.py      # parameterized SQL work functions for db.transaction
    events.py          # EventSpec construction + post-commit publish ordering
    projection.py      # ensure_project / refresh_rollup / apply_jeopardy (the consumer's logic)
    order_client.py    # the product-ordering read client (fixed base URL, M2M token, timeouts)
    party_client.py    # the party-account resolution client — resolveReferenceByExternalId
                       #   (Customer), fixed PARTY_ACCOUNT_BASE_URL, M2M token, timeouts (§3 step 2)
    m2m.py             # dedicated M2M token provider (product-ordering pattern)
    consumer.py        # the SQS event-source entry (dedupe + branch + projection)
  migrations/          # 0001..0008 (eight tables) + async indexes
  outbox/              # 0001 (project_outbox + async index)
  tests/               # unit / contract / integration (see §10)
```

**Lambda entry points (two):**

| Entry | Trigger | Handler | Notes |
|---|---|---|---|
| **Router** | API Gateway HTTP API (proxy) | `project_management.router.handler` | `tmf_handler`-based; dispatches the 16 REST operations |
| **Consumer** | SQS ESM on the hub delivery queue | `project_management.consumer.handler` | `ReportBatchItemFailures`, batch 10; runs the projection module (§3) |

There is **no scheduled sweep** (unlike party-account) — the component is
event-fed; the only scheduled actor is the shared event-hub outbox sweeper
(`GALAXY_OUTBOX_TABLES += project_outbox`).

**Router dispatch** (`project_management.router.handler`): match the base path
(`projectManagement`), then method + remaining segments, to the per-route
`tmf_handler`. `AuthConfig`: `issuer=GALAXY_AUTH_ISSUER`, `audience` = PKCE web
client + the component's M2M client (`GALAXY_AUTH_AUDIENCE`, comma-separated),
`jwks_url` = `GALAXY_AUTH_JWKS_URL` — the delivered handler-side pattern, so 401s
keep the TMF `Error` body.

**Authorization per operation class** (§5): collection reads → `readProjectData`
(collection decision + row-filter); direct-item reads → `readProjectData`
(per-item decision); writes (project create/patch, RAID/task create/patch) →
`manageProjectData`. Fail-closed mapping is the delivered one: deny → 403 +
`denied` audit entry; VP unavailable → 503 `PolicyServiceUnavailable` + `failed`
audit entry.

**Idempotency:** `createCustomerProject`, `createRaItem`, `createProjectTask`
and the three `patch*` commands use `IdempotencySpec(required=True)`; the reads
use no gateway. Commands require `Idempotency-Key` (missing → 400
`MissingIdempotencyKey`); a failed command does not consume its key.

**Events emitted:** the consumer emits the order-fed events
(`CustomerProjectCreateEvent`, `MilestoneStateChangeEvent`); the write handlers
emit `CustomerProjectStateChangeEvent` (project patch), `RaItemStateChangeEvent`
and `ProjectTaskStateChangeEvent`. No read emits an event. A rejected change
(rejected patch, denied write, invalid transition) publishes nothing (spec
scenario "Rejected change publishes nothing").

### 5. PM scoping and authorization

Reads and writes go through the delivered `galaxy_common.policy.authorize`
helper **unchanged** (no hand-assembled Cedar requests): the helper reads the
caller's `identity_customer_assignment` rows at decision time and passes them as
`assignedCustomers` in the Cedar context (the delivered party-account / ICA-09
pattern). project-management holds no assignments.

**Cedar policy set** (additive `CfnPolicy` resources in the **existing**
`GalaxyIdentity` store; `name/`-prefixed VP names; the two actions registered
additively in the Identity stack's `buildCedarSchema()`):

```cedar
// readProjectData applies to resourceTypes [ProjectCollection, ProjectRecord].
// PM may read the project collections — the handler row-filters to the assigned
// customers (the delivered collection-decision-once + row-filter pattern).
permit(principal, action == GalaxyIdentity::Action::"readProjectData",
        GalaxyIdentity::ProjectCollection)
when { principal is User && principal.roles.contains("customerProjectManager") };

// PM may read a specific project (or sub-resource) record only when its customer
// is assigned (the delivered per-item decision with targetCustomer).
permit(principal, action == GalaxyIdentity::Action::"readProjectData",
        GalaxyIdentity::ProjectRecord)
when { principal is User && principal.roles.contains("customerProjectManager")
       && context.assignedCustomers.contains(context.targetCustomer) };

// manageProjectData: PM and order-operations may write, scoped to assigned
// customers (per-item decision with targetCustomer for direct requests).
permit(principal, action == GalaxyIdentity::Action::"manageProjectData",
        GalaxyIdentity::ProjectRecord)
when { principal is User
       && (principal.roles.contains("customerProjectManager")
           || principal.roles.contains("orderOperations"))
       && context.assignedCustomers.contains(context.targetCustomer) };

// M2M publish binding: the project-management client may publish its events
// (the delivered productOrderingPublishBinding / partyAccountPublishBinding pattern).
permit(principal == Client::<project-management m2m client id>,
       action == GalaxyIdentity::Action::"publishEvent", resource)
when { context.sourceComponent == "project-management" };
```

Admins are covered by the delivered `adminFullAccess` blanket permit (which
requires `principal is User`, so it does **not** cover M2M — the named-Client
publish binding above is the explicit M2M grant). **Build verification with real
Cedar** (the m-0015 lesson): an assigned PM is allowed to read/write the
customer's projects; an unassigned PM is denied 403; a non-order-operations
caller writing is denied; the project-management M2M client is allowed to
publish; any other Client principal is denied.

**Collection row-filtering query.** A collection read makes **one**
`readProjectData` decision (`resource="ProjectCollection"`, no `targetCustomer`),
then the handler **row-filters**: for a non-admin user principal (a PM) the query
is narrowed to the assigned customer keys — `WHERE customer_external_id = ANY(%s)`
(`project_customer_project`), the assigned keys as parameters (the delivered
ICA-09 pattern — typed column + async index, no full-table scan). Sub-resource
collections (`projectSite`, `milestone`, `raItem`, `projectTask`) inherit the
scoping through their project's `customer_external_id` (the join). A PM filtering
by an **unassigned** customer is rejected with a TMF 403 (the delivered
`customer`-filter rule). Admins see all.

**Per-item decision for direct requests.** `getCustomerProject` / `getProjectSite`
/ `getMilestone` / `getRaItem` / `getProjectTask` and the write commands load the
item, resolve its project's `customer_external_id`, then make a **per-item**
decision (`resource="ProjectRecord"`, `resource_id=<id>`,
`target_customer=<the project's customer external id>`). An unassigned PM gets a
403 with **no item data**. Admins pass via `adminFullAccess`.

### 6. Integration

No new connector type and no new simulator. The component's only outbound calls
are:

- **product-ordering** — `GET /tmf-api/productOrderingManagement/v5/productOrder/{id}`
  (auth-only read) with the component's dedicated M2M token, to resolve each
  trigger to the current order (D3, ADR-0015). The base URL is fixed from stack
  config (`PRODUCT_ORDERING_BASE_URL`) — no caller-supplied URL, no SSRF surface.
- **party-account** — customer-reference resolution used to attribute a project
  to its customer (§3 step 2): the consumer calls `resolveReferenceByExternalId`
  (`GET /galaxy/party-account/v1/reference/customer/{externalId}`) with the
  order's relatedParty customer external id and the component's M2M token, and
  uses the resolved `Customer`'s canonical `externalId` + `name`. Read-only.
  (`resolvePartyContext` is **not** used — it resolves party roles and accounts,
  not customers.) The base URL is fixed from stack config
  (`PARTY_ACCOUNT_BASE_URL`, §8) — no caller-supplied URL, no SSRF surface.
- **event-hub** — the hub-boundary publish endpoint (`GALAXY_HUB_PUBLISH_URL`)
  for the outbox, with the dedicated M2M token.

The party simulator (delivered) already stands in for the customer/site sources;
no JSONata mapping templates are needed (no external system payloads are
transformed — the component consumes Galaxy-internal TMF events).

### 7. Security and IAM (summary for the threat model)

Trust boundaries and controls, concrete:

- handler-side JWT auth (no gateway authorizer); audience = PKCE web client +
  the component's M2M client;
- fail-closed Cedar decisions per operation class (§5): `readProjectData`
  (collection + row-filter / per-item), `manageProjectData` (PM +
  order-operations, per-item scoped). Deny → 403 + `denied` audit entry; VP
  unavailable → 503 `PolicyServiceUnavailable` + `failed` audit entry;
- the dedicated M2M publish client bound to `sourceComponent ==
  "project-management"` (ADR-0003/0004); the secret only in Secrets Manager
  (`galaxy/dev/project-management/m2m-client-secret`), written by the
  ComponentIdentities provisioner, read at run time by `m2m.py` — from the API
  **and** consumer functions, each with `GetSecretValue` scoped to the secret
  path; `assert_no_secrets` on every outbox envelope before the row is written;
- **the consumer's party-account resolution grant (§3 step 2, §6):**
  `resolveReferenceByExternalId` makes a per-item `readPartyData` decision, and
  the project-management M2M client is **not** covered by the delivered
  `PartyResolveReferenceClient` permit (that pins the product-ordering client
  only — TM-PA-01, never a blanket `principal is Client`). An **additive
  named-Client permit** pinning the project-management M2M client id
  (`permit(principal == Client::<project-management m2m>, action ==
  "readPartyData", resource)`, the delivered `PartyResolveReferenceClient`
  pattern) is required in the party-account/identity policy set; without it the
  consumer's resolution is a Cedar deny and every order dead-letters. The
  consumer itself makes **no** Cedar call (party-account decides);
- **per-function least-privilege IAM:**
  - **router Lambda** — DSQL `dsql:DbConnect` + `dsql:DbConnectAdmin` (the
    delivered ICA-12 admin-role pattern) on the shared cluster; `ExecuteAPI:GalaxyIdentity`
    (Cedar IsAuthorized); Cognito JWKS fetch; `secretsmanager:GetSecretValue` on
    the M2M secret path; `dynamodb:GetItem/PutItem/UpdateItem` on
    `galaxy-idempotency`; `sqs:SendMessage` on the hub publish path is **not**
    needed (publish is via the hub HTTP boundary); CloudWatch Logs;
  - **consumer Lambda** — DSQL connect (as above); `dynamodb:GetItem/PutItem` on
    the event-dedupe table; `secretsmanager:GetSecretValue` on the M2M secret
    path; `sqs:ReceiveMessage/DeleteMessage/...` on the delivery queue + DLQ;
    CloudWatch Logs. The consumer makes **no** Cedar call (the queue policy is
    the authorization boundary — the delivered AR-1 pattern);
- parameterized SQL only; closed Pydantic models at every boundary;
  `X-Correlation-Id` substitution (never echoed, never logged raw);
- **no caller-supplied URL is ever fetched** (the only outbound calls are the
  fixed product-ordering base URL, the fixed party-account base URL and the hub
  publish URL from stack config — no SSRF surface);
- **no inbound callbacks** (no callback authentication needed in this change);
- data classification: project data is **internal/confidential** — RAID item
  content and task descriptions can be sensitive; never logged in full; outbox
  payloads carry resource ids and states, never secrets.

### 8. Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | this stack (Foundation outputs) | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | this stack (Identity output) | Cedar policy store (API function only) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | this stack (Identity outputs) | JWT verification; audience = PKCE + the M2M client (API function only) |
| `IDEMPOTENCY_TABLE_NAME` | this stack (Foundation output) | shared idempotency table (API function) |
| `EVENT_DEDUPE_TABLE_NAME` | this stack (EventHub output) | consumer event-dedupe table (consumer function) |
| `GALAXY_HUB_PUBLISH_URL` | this stack (EventHub output) | hub-boundary publish endpoint (API + consumer) |
| `PRODUCT_ORDERING_BASE_URL` | this stack (ProductOrdering output) | the order-context read base URL (fixed — no SSRF); consumer + API |
| `PARTY_ACCOUNT_BASE_URL` | this stack (PartyAccount `ApiEndpoint` output) | the customer-reference resolution base URL for `resolveReferenceByExternalId` (§3 step 2, §6) — fixed, no SSRF; **consumer only** |
| `GALAXY_M2M_CLIENT_ID` | this stack (ComponentIdentities output — consumed, not provisioned; ADR-0004) | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | this stack (Identity output) | client-credentials token exchange |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

Secrets: `galaxy/dev/project-management/m2m-client-secret` (Secrets Manager
only; no SSM parameters, no secret values in config, logs or responses). Feature
flags: none.

### 9. Error model

| Failure | Status | `code` / `reason` |
|---|---|---|
| Missing / malformed / bad-signature / expired token; wrong token type or audience | 401 | `401` / `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` (delivered auth reasons) |
| Cedar deny (a read/write of an unassigned customer's project or sub-resource) | 403 | `403` / `Forbidden` + `denied` audit entry; **no item data** |
| VP unavailable / timeout on a gated operation | 503 | `503` / `PolicyServiceUnavailable` + `failed` audit entry (fail closed) |
| Unknown project / site / milestone / RAID / task id | 404 | `404` / `NotFound` — the message names the missing id |
| Invalid payload: missing required field, unknown `fields=` attribute, non-patchable field in a `PATCH`, unknown RAID/task type or status, async message missing the `command`/`Idempotency-Key` attribute | 400 | `400` / `InvalidInput` — `message` names the offending field |
| Command without `Idempotency-Key` | 400 | `400` / `MissingIdempotencyKey` |
| RAID/task status transition not allowed by the state machine (e.g. out of a terminal status) | 409 | `409` / `StateConflict` — the resource is unchanged |
| OCC retries exhausted | 503 | `503` / `ServiceUnavailable` |
| Concurrent duplicate command still in progress | 503 | `503` / `CommandInProgress` |
| Any unexpected failure | 500 | `500` / `InternalServerError` — contained, no internal detail |

**Downstream-error mapping:** product-ordering unavailability on a **read** maps
to the TMF error above (503 `ServiceUnavailable` for the API; the consumer treats
it as transient → redelivery → DLQ). **party-account customer resolution (§3 step
2, consumer only):** a `404` (customer in no registered system), `409` (ambiguous
across systems of record), `5xx` or timeout is a **transient** failure → SQS
redelivery → DLQ after 5 attempts — it never writes a project and never blocks
order acceptance (spec scenario "Downstream unavailability does not affect order
acceptance"). The hub publish failure is **not** an API error (absorbed
post-commit, recovered by the sweeper, D10). On the **consumer**, permanent
failures (malformed envelope, unknown order) are logged + acked; transient
failures raise → SQS redelivery → DLQ after 5 attempts.

### 10. Test design hooks

**Levels (galaxy-testing conventions):**

- **Unit** (pure, no AWS): `domain.py` — the RAID/task state machines (allowed
  and rejected transitions), the validation rules, the error-mapping rules;
  `projection.py` against fake order clients and an in-memory fake executor (the
  find-or-create idempotency, the roll-up re-derivation, the jeopardy
  propagation, the outbox-row return ordering); `repository.py` SQL against the
  in-memory fake executor; router dispatch; the event-spec construction (subject
  / extensions per event type); the outbox DDL parity test; the consumer's
  error-classification predicate and dedupe branch.
- **Contract** (Schemathesis against `contracts/openapi/project-management.yaml`):
  a WSGI harness wrapping the router handler with fakes — fake connection
  provider, fake VP client (allow/deny/unavailable), fake order client, moto for
  the DynamoDB idempotency table — the `tests/contract/identity_wsgi.py` pattern.
  Covers the 400/401/403/404/409/503 response shapes, paging headers and
  `fields=` for every operation. The closed payloads (`additionalProperties:
  false`) are pinned by explicit tests; no header-parameter constraints to
  exclude (m-0139 lesson applied up front).
- **Integration** (real AWS, `GALAXY_RUN_CLOUD_TESTS=1`): the full flows against
  the deployed stack with real Cognito tokens (`galaxy-admin` for the admin
  paths; a PM user with a delivered assignment for the scoping paths; a
  non-assigned PM for the 403 branch). **Seed data:** the party simulator is
  seeded through its control API (external ids aligned with the identity-access
  demo customer keys); the PM→customer assignment is the delivered one.
- **Event leg:** register a hub listener (TMF688 `POST /hub` on the event-hub
  API) with query `component=project-management` (the reliable source-prefix
  filter per the m-0082 caveat), accept a CPQ order, then poll the listener's
  delivery queue: exactly one `CustomerProjectCreateEvent` with `subject` = the
  project id, `correlationid` populated and `orderid` = the order; then a
  milestone jeopardy transition produces exactly one `MilestoneStateChangeEvent`.
- **Jeopardy seeding (forward seam, D5):** because orchestration is undelivered,
  the test seeds the jeopardy signal directly — publish a synthetic
  `galaxy.orchestration.*` envelope (the inline shape in the AsyncAPI contract)
  to the bus (or invoke the consumer with a seeded SQS message), then assert the
  milestone flips to jeopardy with the reason naming the order item, and clears
  on recovery. This exercises the roll-up logic without waiting for skeleton #6.
- **Traceability plan** (every one of the spec-delta scenarios maps to at least
  one automated test; the matrix lands in `factory/test-report.md`):

| Spec scenario | Test |
|---|---|
| Accepted order creates project with sites and milestone | integration (accept order → project + sites + milestone) + unit (find-or-create) |
| Second order joins the existing project and site | integration (two orders → one project, one site) + unit |
| Redelivered event does not duplicate project data | integration (redeliver → unchanged) + unit (dedupe + idempotent find-or-create) |
| Downstream unavailability does not affect order acceptance | integration (customer service down → order accepted, event retried/DLQ) + unit (transient classification) |
| Collection retrieval carries paging headers | contract (headers) + integration |
| Duplicate command submission is idempotent | integration (duplicate `Idempotency-Key`) + contract (gateway replay) |
| Non-patchable field is rejected | contract (400) + unit (patch validation) |
| Missing project returns 404 | contract (404) + integration |
| Unauthenticated request is refused | contract (401 shape) + integration |
| Risk is raised and closed | integration (create + patch → two timestamped transitions) + unit (state machine) |
| Task is assigned and completed | integration + unit |
| Duplicate creation is idempotent | integration + contract |
| Project shows per-site status | integration (project view lists sites + services + status) |
| A new order joins the project | integration (new order → items under site) |
| Cancellation is reflected in the roll-up | integration (cancel → items cancelled, excluded from roll-up) |
| Jeopardy propagates to the milestone | integration (seed jeopardy signal → milestone in jeopardy, reason names item) + unit (roll-up) |
| Jeopardy clears on recovery | integration (seed recovery → jeopardy clears) + unit |
| Milestone is achieved when all items complete | integration (order completed → milestone achieved) + unit |
| Unassigned customer is refused | integration (PM direct request → 403, no item data) |
| Assigned customer is allowed | integration (PM request → 200) |
| Policy decision unavailable fails closed | integration (VP down → 503) + unit |
| Milestone jeopardy event reaches the portal | event leg (`MilestoneStateChangeEvent`, subject + correlationid) |
| Project creation publishes exactly one create event | event leg (`CustomerProjectCreateEvent`, `orderid` = order) |
| Rejected change publishes nothing | integration (rejected patch → no event) + unit |

### Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** none — project-management is plain event-driven Lambdas (an API
  router and an SQS consumer) plus the shared outbox sweeper. No durable
  execution, no callbacks, no PONR/jeopardy-timer/rollover concerns; those are
  orchestration's (plan-item) concerns and are deliberately absent (D11). The
  seam: the projection module and the REST API are what the future
  project-status agent (#13) and the Portal (#20–23) consume.
- **MCP/agents:** none (proposal scope; the project-status agent is roadmap
  #13). The seam: `contracts/openapi/project-management.yaml` is kept strictly
  TMF630-conformant (custom resource clearly marked) so it doubles as the future
  AgentCore Gateway tool surface without rework.
- **UI:** none (the Project Portal screens are changes #20–23). The seam: the
  contract is the generated-client source for `packages/api-clients`, and the
  five events are the live-update feed (AppSync Events) the Portal projections
  will consume.
