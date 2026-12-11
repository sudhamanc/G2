# Design

## Context

See proposal.md — Why. Roadmap #6 (`add-project-management-core`, delivered, not
yet archived) delivered the project-management component: the `customerProject`
resource and its `projectSite` / `milestone` / `raItem` / `projectTask`
sub-resources, the event-fed projection from product-ordering events, the
milestone jeopardy roll-up fed by the orchestration jeopardy forward seam
(#6 design D5), assigned-customer scoping through the delivered Cedar actions
`readProjectData` / `manageProjectData` (#6 D8), and the transactional outbox
`project_outbox` (#6 D10). This change extends that delivered component; it
does not touch orchestration, product-ordering or identity-access behavior.

Constraints that shape the approach (AGENTS.md §2, §5, §8): contract-first
OpenAPI 3.1 / AsyncAPI 3.0 in `contracts/`, TMF630 conventions, TMF646 v4
resource shape for appointments, Aurora DSQL for domain data (typed columns for
anything filtered or sorted, `jsonb` only for opaque payloads, `CREATE INDEX
ASYNC`, no `CREATE TYPE`), EventBridge custom bus with a transactional outbox,
Cognito JWT + Verified Permissions (Cedar) fail-closed authorization, plain
event-driven Lambdas (no durable executions in this component — #6 D11),
`us-east-2`, no VPC, no hourly-charged services. The Project Portal screens
that consume these APIs are roadmap #22–23 and the project-status agent is
#13; this change delivers APIs and events only.

## Goals / Non-Goals

**Goals:**

- A TMF630-conformant `appointment` resource (TMF646 v4 shape) under the
  existing `/tmf-api/projectManagement/v5` base path: book, reschedule,
  confirm, complete, fail, cancel, with the official TMF646 status enum
  (`initialized | confirmed | cancelled | completed | failed`), `validFor` time
  period, `relatedParty` / `relatedPlace` / `relatedEntity` and `category`.
- Two new platform-convention events (`AppointmentCreateEvent`,
  `AppointmentStateChangeEvent`) through the existing `project_outbox`.
- A project jeopardy roll-up aggregated from #6's milestone jeopardy, grouped
  by site, retrievable as the project's jeopardy summary and embedded in
  reports.
- On-demand, recorded, exportable status reports: an immutable report instance
  per generation (project health, per-site progress, milestones, jeopardy
  roll-up, open RAID, upcoming appointments) with a downloadable document
  export.
- Sync **and** async entry on every inbound command API of this change,
  sharing one idempotent handler (AGENTS.md §8.2).

**Non-Goals (design-level boundaries):**

- Portal appointment / report screens — roadmap #22–23.
- The project-status agent and its MCP tools — roadmap #13. The contracts are
  kept strictly TMF-conformant so they double as the future AgentCore Gateway
  tool surface without rework.
- External calendar integration (invites, two-way sync) and appointment
  notifications (email/SMS) — not implied by the roadmap line.
- Owning customer, site or order data — referenced only, as in #6.
- Durable executions — report generation is a plain synchronous Lambda
  operation (D9); no plan item, PONR or saga lives here.

## Decisions

- **D1 — Appointments are a TMF646 v4 `appointment` resource under the
  existing `/tmf-api/projectManagement/v5` base path, as a sub-resource of the
  customer-project domain.** The resource follows the TMF646 v4 shape
  (`validFor` time period, `relatedParty[]`, `relatedPlace`, `relatedEntity[]`,
  `category`, `status` enum `initialized | confirmed | cancelled | completed |
  failed`) with the TMF630 identity fields, and carries the Galaxy scoping
  keys `customerProjectId` (required) and `siteId` (nullable) as typed,
  non-patchable references. *Alternative rejected:* a separate appointments
  API / base path — rejected because the roadmap assigns this change to the
  `project-management` capability and the proposal explicitly keeps
  appointments in the customer-project domain (a separate capability would
  split one component's behavior across two spec folders).

- **D2 — Rescheduling is allowed only while `initialized`; after confirmation
  a time-window change is a 409 and requires cancel-and-rebook.** TMF646 does
  not forbid patching a confirmed appointment, so this is a Galaxy behavior
  decision for a testable state machine (the proposal's Assumptions name it).
  → **ADR-0018**.

- **D3 — Lifecycle transitions are `PATCH` `status` changes validated against
  the TMF646 state machine inside the DSQL transaction; each accepted
  transition appends a timestamped entry to an append-only `transitions`
  jsonb log** (the #6 D9 pattern: `status` is a typed CHECK column, the log is
  never filtered on). Terminal states (`completed`, `failed`, `cancelled`)
  reject any further patch with 409. *Alternative rejected:* dedicated
  transition sub-resources (`/appointment/{id}/confirm` etc.) — rejected as
  over-engineering; TMF646 models state as a resource attribute.

- **D4 — The jeopardy roll-up is a read-time aggregation over #6's milestone
  projection; no new table and no new event.** Every milestone in jeopardy
  (`project_milestone.jeopardy = true`, typed column from #6) is listed with
  its reason, grouped by the site(s) its underlying order covers
  (`project_order_site`); an order spanning several sites lists the milestone
  under each covered site. Entries clear automatically when the milestone's
  jeopardy clears (the aggregation reads current state). *Alternative
  rejected:* a materialized roll-up table maintained by the consumer —
  rejected because it adds an OCC hot spot and a staleness window for no query
  benefit at showcase scale; the milestone rows already carry the typed
  `jeopardy` / `jeopardy_reason` columns the roll-up needs.

- **D5 — A status report generation is an immutable snapshot instance; export
  is an S3-hosted PDF behind a short-lived presigned URL.** Generation reads
  the live projections in one transaction and stores a report instance row
  (`jsonb` snapshot + `generated_at`); regenerating produces a new instance and
  never mutates an old one. The export renders a PDF with a pure-Python
  renderer (no headless browser, no Lambda layer, no native dependencies),
  stores it in the shared documents S3 bucket under a server-generated
  `project-reports/` prefix, and the API returns a presigned GET URL valid for
  15 minutes. → **ADR-0019**.

- **D6 — Sync and async command entry share one idempotent handler.** Every
  inbound command of this change (appointment create/patch, report generation)
  is accepted both synchronously (REST, as in #6) and asynchronously through a
  new SQS command queue (`project-management-commands` + DLQ, event-source
  mapping) whose consumer invokes the **same** command handler the REST router
  uses — one domain service, one result. Idempotency is the shared
  `IdempotencyGateway` (DynamoDB, principal-scoped `Idempotency-Key`); async
  messages carry the key in the message envelope, so a redelivered or
  duplicated command returns the original result and creates nothing twice.
  This is the AGENTS.md §8.2 default applied to this change's commands (the
  delivered product-ordering async-queue pattern, reused). *Alternative
  rejected:* REST-only commands — rejected because §8.2 requires async entry on
  every inbound command API and the handoff scope names it.

- **D7 — Scoping reuses the delivered `readProjectData` / `manageProjectData`
  Cedar actions; no new actions.** Appointments and reports inherit their
  project's customer scoping: a per-item decision resolves the item's
  `customerProjectId` to its customer and decides against `assignedCustomers`
  (the #6 D8 pattern, unchanged); collections are row-filtered. The policy
  service fails closed (unavailable → TMF 503, never access). The spec's
  modified scoping requirement extends the resource *list*, not the mechanism.

- **D8 — The two appointment events go through the existing `project_outbox`
  and hub publish boundary, exactly like #6's five events.** Type
  `galaxy.project-management.<EventType>`, `source=urn:galaxy:project-management`,
  subject = the appointment id, `correlationid` always present, `data.eventId`
  == envelope `id`, committed in the same DSQL transaction as the change.
  Neither event name contains `Order`, so the hub's deterministic order-scope
  rule does not require the `orderid` extension; appointments carry no order
  tie. A rejected change (409) publishes nothing because the outbox row is
  written only inside the successful transaction.

- **D9 — No durable executions.** Report generation is a plain synchronous
  Lambda operation: bounded reads of the project's own projections, one render,
  one S3 put — seconds at showcase scale, well inside the sync invocation
  budget. The async entry (D6) already exists as the escape hatch if a
  generation ever needs to run out-of-band. *Alternative rejected:* a durable
  execution per report — rejected as over-engineering for a seconds-long,
  idempotent, read-mostly operation.

## Risks / Trade-offs

- **[Jeopardy roll-up depends on #6's forward seam]** The roll-up reads
  milestone jeopardy, which until orchestration is delivered is only exercised
  by seeded signals (same risk as #6). → Mitigation: the roll-up logic is
  pure aggregation over delivered typed columns and is unit-tested against
  seeded milestone rows; no new coupling is introduced.

- **[PDF rendering dependency]** A pure-Python PDF renderer must stay
  Lambda-bundle-friendly (no native deps, no system libraries). → Mitigation:
  the technical designer picks the renderer under that constraint (ADR-0019);
  a fallback of serving a print-ready HTML document from the same S3 artifact
  path keeps the spec's "downloadable document" satisfied if the renderer
  proves problematic.

- **[Presigned URL exposure]** A presigned download URL is a bearer credential
  for one object. → Mitigation: 15-minute TTL, single-object scope, generated
  only after the Cedar decision; the URL never appears in logs.

- **[Async command races]** Two queued commands for the same appointment can
  race. → Mitigation: the state machine is validated inside the DSQL
  transaction with whole-transaction OCC retry (the #6 pattern); a stale
  command observes the committed state and its transition is rejected as a
  permanent outcome (acked, logged), never retried into a double effect.

- **[Report snapshot size]** A project's snapshot jsonb grows with its
  milestones/RAID/appointments. → Mitigation: showcase scale (dozens of rows
  per project); the snapshot is never filtered on, so `jsonb` is correct per
  DSQL rules; pruning is a later additive change if ever needed.

## Migration Plan

Purely additive on top of the delivered ProjectManagement stack:

1. **Contracts** — extend `contracts/openapi/project-management.yaml` with the
   `appointment` resource, the jeopardy-summary and `statusReport` operations;
   extend `contracts/asyncapi/project-management.yaml` with the two new event
   types (envelope unchanged, referenced from `event-hub.yaml`).
2. **Data** — new DSQL migrations: `project_appointment`,
   `project_status_report` (one DDL statement per file, `CREATE INDEX ASYNC`,
   `text` + CHECK enums). No existing table changes.
3. **Identity / EventHub** — no new Cedar actions (D7), no new outbox table
   (`project_outbox` already swept), no new hub listener registrations.
4. **Stack** — the ProjectManagement stack gains: the command queue + DLQ +
   ESM (D6), the S3 `project-reports/` prefix and presign permission on the
   router role, and the two new event channels in the contract. No new stack.
5. **Smoke** — book → reschedule (while `initialized`) → confirm → refused
   reschedule (409) → complete; generate a report for a project with a seeded
   milestone in jeopardy, export it; an unassigned PM gets a clean TMF 403 on
   both appointment and report.

**Rollback:** undeploy the additive queue/ESM, drop the two new tables and the
S3 prefix, revert the contract additions. No existing component's data or
behavior changes.

## Open Questions

- Whether a milestone whose only order is cancelled should move to a terminal
  `cancelled` state (#6 open question) — it affects only how the roll-up and
  reports *display* such a milestone, not their structure; safely deferrable.
- The report PDF's visual layout/branding — cosmetic, no spec impact; the
  technical designer and tech-writer settle it.
- Whether the Portal later wants *scheduled* report emails (the galaxy-ui
  skill mentions them) — out of scope per the proposal; a future change.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered by #6 or the
platform. The orchestration jeopardy source stays dashed (forward seam, as in
#6).

```mermaid
flowchart TD
    subgraph Callers ["Callers"]
        PM["👤 Customer PM / order operations<br/>(Cognito JWT, scoped)"]
        PROD["📨 Async command producer<br/>(queue client, Idempotency-Key in envelope)"]
        LIS["👂 Hub-registered listener<br/>(Portal projections, #22–23 — future)"]
    end

    subgraph Stack ["☁️ Galaxy-dev-ProjectManagement — extended"]
        PAPI["🌐 API Gateway HTTP API<br/>/tmf-api/projectManagement/v5"]
        PFN["🧩 router Lambda<br/>[extended: appointment + jeopardy-summary<br/>+ statusReport operations]"]
        CC["📥 command consumer Lambda<br/>[new — same handler as router]"]
        CQ[["📥 SQS project-management-commands<br/>+ DLQ (maxReceiveCount 5) [new]"]]
        CFN["📥 event consumer Lambda<br/>(#6 — unchanged)"]
        PQ[["📥 SQS delivery queue<br/>component=product-ordering (#6)"]]
        PDB[("🗄️ DSQL project_* tables (#6)<br/>+ project_appointment [new]<br/>+ project_status_report [new]<br/>+ project_outbox (#6)")]
        S3[("🪣 S3 documents bucket<br/>prefix project-reports/ [new]")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito pool"]
        VP["🛡️ Verified Permissions<br/>readProjectData / manageProjectData (#6)"]
        FDB[("🗄️ shared DSQL cluster")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB")]
        HUB["🔌 event-hub<br/>publish boundary + sweeper"]
        BUS[["📨 EventBridge bus galaxy-events"]]
        ORCH["🧮 orchestration jeopardy signal<br/>(forward seam, undelivered)"]
    end

    PM -->|HTTPS + Bearer JWT| PAPI
    PAPI -->|proxy| PFN
    PROD -->|SendMessage| CQ
    CQ -->|ESM| CC
    PFN -->|JWT verify| COG
    PFN -->|IsAuthorized fail closed| VP
    CC -->|IsAuthorized fail closed| VP
    PFN -->|SQL via IAM auth token| FDB
    CC -->|SQL via IAM auth token| FDB
    PDB --- FDB
    PFN -->|idempotency Get/Put| IDEM
    CC -->|idempotency Get/Put| IDEM
    PFN -->|render PDF + PutObject| S3
    PFN -->|POST /publish after commit, M2M| HUB
    CC -->|POST /publish after commit, M2M| HUB
    HUB -->|PutEvents validated| BUS
    BUS -->|rule match component=product-ordering| PQ
    PQ -->|ESM| CFN
    CFN -->|SQL + outbox in one txn| FDB
    BUS -.->|rule match, per-listener queue| LIS
    ORCH -.->|publishes jeopardy signal| BUS
    BUS -.->|jeopardy signal| PQ
```

**Deployment view.** No new stack: the delivered `Galaxy-dev-ProjectManagement`
stack gains the command queue + DLQ + ESM, the S3 prefix and presign grant, and
the two new event channels in the contract. Identity, ComponentIdentities and
EventHub are untouched (D7, D8). Everything stays `us-east-2`, profile
`aws-toolkit`, tagged `project=galaxy`, `env=dev`,
`component=project-management`, `cdk-nag` clean, no VPC anywhere.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `project-management` **[extended]** | `appointment` resource (TMF646 v4 shape) book/reschedule/confirm/complete/fail/cancel; project jeopardy summary (read-time roll-up); on-demand recorded status reports with PDF export; sync + async command entry; two new outbox events; scoping extended to appointments and reports | TMF646 v4 (`appointment`), TMF630 conventions, base path `/tmf-api/projectManagement/v5`; TMF688 hub/listener for the two events | `project-management` |
| `event-hub` (delivered) | Publish boundary, envelope validation, bus delivery, outbox sweeper — unchanged; the two new event types flow through the existing `project_outbox` sweep | TMF688 v4 | `event-hub` |
| `identity-access` (delivered) | JWT authentication; Cedar decisions via the existing `readProjectData` / `manageProjectData` actions (D7); fail closed | TMF672-shaped | `identity-access` |
| Project Portal / project-status agent (#22–23, #13 — planned) | **Future consumers** of the appointment/report APIs and the two new events | — | `project-portal`, `ai-agents` |

### Key flows

**Flow 1 — Sync booking path (happy path).**

```mermaid
sequenceDiagram
    participant PM as 👤 CPM (Cognito JWT)
    participant API as API Gateway
    participant R as router Lambda
    participant VP as Verified Permissions
    participant DB as DSQL (project_appointment + project_outbox)
    participant HUB as event-hub → bus

    PM->>API: POST /appointment (Idempotency-Key, X-Correlation-Id)
    API->>R: proxy
    R->>R: idempotency Get (shared gateway)
    R->>VP: manageProjectData (project's customer) — fail closed
    R->>DB: txn: validate (project exists, site belongs to project,<br/>validFor.end > validFor.start), INSERT appointment (status=initialized)<br/>+ outbox(AppointmentCreateEvent)
    R-->>PM: 201 appointment (state initialized)
    R->>HUB: POST /publish (post-commit, M2M)
    Note over R,DB: duplicate Idempotency-Key → original result,<br/>no second appointment (spec scenario)
```

**Flow 2 — Lifecycle and the main failure path (reschedule after confirmation).**

```mermaid
sequenceDiagram
    participant PM as 👤 CPM
    participant R as router Lambda
    participant DB as DSQL
    participant HUB as event-hub → bus

    PM->>R: PATCH /appointment/{id} (new validFor) — state initialized
    R->>DB: txn: state==initialized → apply patch, append transitions log
    R->>HUB: (no event — reschedule is not a state change)
    R-->>PM: 200 appointment, new window, still initialized

    PM->>R: PATCH /appointment/{id} status=confirmed
    R->>DB: txn: initialized→confirmed allowed, set confirmed_at,<br/>+ outbox(AppointmentStateChangeEvent)
    R-->>PM: 200 (state confirmed)
    R->>HUB: publish (post-commit)

    PM->>R: PATCH /appointment/{id} (new validFor) — state confirmed
    R->>DB: txn: state==confirmed → reschedule refused, ROLLBACK
    R-->>PM: 409 TMF Error (code + reason), window unchanged
    Note over R,HUB: no outbox row was committed → no event published<br/>(spec scenario "Rejected change publishes nothing")
```

Disallowed transitions (e.g. `initialized → completed` directly, or any patch
on a terminal state) take the same 409 path: the state machine is validated
inside the transaction, so a rejected transition commits nothing and publishes
nothing.

**Flow 3 — Async command entry (AGENTS.md §8.2, D6).**

```mermaid
sequenceDiagram
    participant P as Producer
    participant CQ as SQS project-management-commands + DLQ
    participant CC as command consumer Lambda
    participant H as shared command handler<br/>(same code the REST router calls)
    participant DB as DSQL

    P->>CQ: SendMessage {command, payload, idempotencyKey, correlationId}
    CQ->>CC: ESM delivery
    CC->>CC: Cedar decision (manageProjectData) — fail closed
    CC->>H: invoke handler (appointment create/patch, report generate)
    H->>DB: txn (same idempotent logic as the sync path)
    H-->>CC: result (original result on duplicate key)
    Note over CQ,DB: redelivery / duplicate → idempotency gateway returns<br/>the original result; DLQ after 5 attempts for transient failures
```

**Flow 4 — Status-report generation and export.**

```mermaid
sequenceDiagram
    participant PM as 👤 CPM
    participant R as router Lambda
    participant DB as DSQL
    participant S3 as S3 documents bucket

    PM->>R: POST /statusReport {customerProjectId} (Idempotency-Key)
    R->>R: Cedar readProjectData — fail closed
    R->>DB: txn: read live projections (sites + rolled-up status,<br/>milestones, jeopardy roll-up, open RAID, upcoming appointments)<br/>INSERT project_status_report (snapshot jsonb, generated_at)
    R-->>PM: 201 report instance (id, generatedAt, download offered)
    PM->>R: POST /statusReport/{id}/export
    R->>DB: read instance snapshot
    R->>R: render PDF (pure Python)
    R->>S3: PutObject project-reports/{projectId}/{reportId}.pdf
    R-->>PM: 200 {downloadUrl: presigned GET, expiresAt: +15 min}
    Note over R,DB: regenerating → a NEW instance row;<br/>the instance from t1 is never mutated (spec scenario)
```

**Flow 5 — Jeopardy roll-up (read-time aggregation, D4).**

```mermaid
sequenceDiagram
    participant PM as 👤 CPM
    participant R as router Lambda
    participant DB as DSQL

    PM->>R: GET /customerProject/{id}/jeopardySummary
    R->>R: Cedar readProjectData — fail closed
    R->>DB: SELECT milestones WHERE jeopardy=true (typed column, #6),<br/>join project_order_site for site grouping
    R-->>PM: 200 {bySite: [{siteCode, milestones: [{id, name, reason, dueDate}]}]}
    Note over R,DB: milestone jeopardy clears → it simply drops out of the<br/>aggregation; no stored roll-up to keep in sync
```

### Events

Produced (two new, contracted in `contracts/asyncapi/project-management.yaml`
alongside #6's five; envelope referenced from `event-hub.yaml`, not redefined):

| CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| `galaxy.project-management.AppointmentCreateEvent` | `project-management` (router + command consumer, via `project_outbox`) | future: Portal projections (#22–23), project-status agent (#13) | live "upcoming appointments" views without read-back |
| `galaxy.project-management.AppointmentStateChangeEvent` | same | same | live state updates (confirmed / completed / failed / cancelled) |

Both: `source=urn:galaxy:project-management`, subject = the appointment id,
`correlationid` always, `data.eventId` == envelope `id`, committed in the same
DSQL transaction as the change (D8). AsyncAPI shape: the `data` body follows
the platform `TmfEventPayload` (`eventId`, `eventTime`, `eventType`,
`correlationId`, `event: {appointment: {...}}`) — `AppointmentCreateEvent`
carries the full created resource; `AppointmentStateChangeEvent` carries the
appointment id, the new `status` and the changed fields, mirroring #6's
`MilestoneStateChangeEvent` shape.

Consumed: **no new upstream events.** The jeopardy roll-up aggregates #6's
milestone projection (which already consumes the product-ordering family and
the orchestration jeopardy forward seam); report generation reads this
component's own tables.

### Data ownership

This component **owns** the new tables `project_appointment` and
`project_status_report` (plus their `project_outbox` rows) and everything #6
owns. It **references but does not own** customer, site and order data (as in
#6). The report snapshot `jsonb` and the jeopardy-summary response are
**read-model projections** of owned data — never the other way round; UI status
comes from these projections, never by querying executions (AGENTS.md §2.2
rule 7).

Data-model additions (HLD level; full DDL is the technical designer's):

- **`project_appointment`** — UUID PK; typed FK columns
  `customer_project_id` (NOT NULL) and `site_id` (nullable); typed `status`
  (CHECK over the TMF646 enum) and `category`; typed `valid_for_start` /
  `valid_for_end` `timestamptz` (the upcoming-appointment query sorts on
  `valid_for_start`, so it is a typed column, not jsonb); `place_ref`,
  `participants`, `related_entity` as opaque `jsonb` (never filtered on);
  transition timestamps (`confirmed_at`, `completed_at`, `failed_at`,
  `cancelled_at`) and an append-only `transitions` jsonb log (#6 D9 pattern).
  Async indexes on `(customer_project_id)`, `(site_id)`, `(status)` and
  `(valid_for_start)`.
- **`project_status_report`** — UUID PK; typed `customer_project_id` FK;
  `generated_at timestamptz` (indexed desc for "latest report"); `snapshot`
  `jsonb` (the immutable report body — never filtered on); `export_key` text
  (the S3 object key, set on first export); `created_by`. No jsonb is indexed
  anywhere; every filter/sort field is a typed column (AGENTS.md §8.4).

### Integration

No new connector type, no new simulator, no new external system. Outbound:
the hub publish boundary (existing M2M identity) and one S3 `PutObject` +
presign (router role grant). Inbound: REST (sync) and the new SQS command
queue (async, D6). Auth: Cognito JWT for users; the component's existing M2M
client for publishing. No caller-supplied URL is ever fetched (no SSRF
surface); S3 keys are server-generated from validated ids.

### Agents and MCP

None in this change (the project-status agent is roadmap #13). The appointment
and report contracts are kept strictly TMF-conformant so they double as the
future AgentCore Gateway tool surface without rework (#6's stated intent).

### Security

- **Trust boundaries:** CPM/ops callers (Cognito JWT) → API Gateway → router;
  queue producers → command queue → consumer. Both entry paths run the same
  Cedar decision and the same handler (D6), so async entry cannot bypass
  authorization.
- **Authn/authz:** handler-side JWT verification; `manageProjectData` for
  appointment commands and report generation, `readProjectData` for reads and
  the jeopardy summary, per-item decisions resolving the appointment/report's
  project customer (D7); fail closed (unavailable policy service → TMF 503).
- **Secrets:** unchanged — the M2M publisher secret stays in Secrets Manager;
  no new secret. Presigned URLs are short-lived (15 min), single-object, and
  never logged.
- **Data classification:** appointments carry participant references (id,
  role, name) and places — internal business data, no credentials; participant
  names are display strings, never secrets. Report snapshots inherit the same
  classification. No PII beyond participant names enters step results or event
  payloads.
- **Input validation:** closed Pydantic models at every boundary; the time
  window, state machine and site-belongs-to-project checks are validated
  inside the transaction; parameterized SQL only.

### NFRs

- **Latency (sync APIs):** book / patch / transition p95 < 500 ms (one
  DSQL transaction + optional publish); jeopardy summary p95 < 300 ms; report
  generation p95 < 5 s (bounded reads + render + S3 put); export returns a
  presigned URL without streaming the document through Lambda.
- **Showcase volumes:** dozens of appointments and reports per project,
  hundreds of projects — trivial for DSQL/S3; no pagination surprises
  (offset/limit + totals headers per TMF630).
- **Availability:** same as the platform (multi-AZ Lambda, DSQL, SQS, S3);
  the component has no single point of failure beyond the shared stack.
- **Idempotency:** every command (sync and async) is idempotent under
  `Idempotency-Key` via the shared gateway; events are deduplicated by
  consumers on `data.eventId`.
- **Correlation:** `X-Correlation-Id` / `traceparent` propagated through REST,
  the command queue and the events (the event's `correlationid` is the acting
  request's).
- **Idle cost:** near zero — every service used (Lambda, API Gateway HTTP,
  DSQL, SQS, EventBridge, S3, DynamoDB) scales to zero or bills per request;
  the only new storage is report PDFs (kilobytes each) in the existing
  documents bucket. **No hourly-charged service is added.**

### AWS fit

Services used: API Gateway HTTP API, Lambda (Python 3.13), Aurora DSQL, SQS
(+ DLQ, ESM), EventBridge custom bus, S3, DynamoDB (idempotency), Cognito,
Verified Permissions. All are Free-plan friendly, all in `us-east-2`, none
requires a VPC or NAT gateway, nothing is cross-Region, and no banned service
(MSK/Kinesis/MQ/ElastiCache/Lambda@Edge/StackSets) is used. This satisfies
AGENTS.md §7 without deviation — no ADR is needed for the infrastructure
choice itself.

## Detailed design

### 1. Contracts

**Files (extended — both already exist from #6; this change is additive):**

| File | Kind | Change |
|---|---|---|
| `contracts/openapi/project-management.yaml` | OpenAPI 3.1 | Adds the `appointment` resource (list/get/create/patch), the `jeopardySummary` read and the `statusReport` resource (list/generate/get/export) under the same base path `/tmf-api/projectManagement/v5`. `info.version` bumped `1.0.0 → 1.1.0` (additive; the TMF API version stays `/v5`). |
| `contracts/asyncapi/project-management.yaml` | AsyncAPI 3.0 | Adds the two produced event types `AppointmentCreateEvent` and `AppointmentStateChangeEvent` (channels, send operations, messages, `event` body schemas). The CloudEvents envelope is **not redefined** — it stays referenced from `event-hub.yaml`. `info.version` bumped `1.0.0 → 1.1.0`. |

**Operations added (9):**

| Operation | Method + path | Idempotency-Key | AuthZ (Cedar) |
|---|---|---|---|
| `listAppointment` | `GET /appointment` (`offset`/`limit`, `fields=`, filters `customerProjectId`/`siteId`/`status`; `X-Total-Count`/`X-Result-Count`) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `getAppointment` | `GET /appointment/{id}` | n/a (read) | `readProjectData` (per item) |
| `createAppointment` | `POST /appointment` | **required** | `manageProjectData` |
| `patchAppointment` | `PATCH /appointment/{id}` (merge-patch; patchable `category`/`description`/`validFor`/`relatedParty`/`relatedPlace`/`relatedEntity`/`status`) | **required** | `manageProjectData` |
| `getJeopardySummary` | `GET /customerProject/{id}/jeopardySummary` | n/a (read) | `readProjectData` (per item) |
| `listStatusReport` | `GET /statusReport` (filter `customerProjectId`, newest first) | n/a (read) | `readProjectData` (collection) + PM row-filter |
| `generateStatusReport` | `POST /statusReport` | **required** | `readProjectData` (per item) |
| `getStatusReport` | `GET /statusReport/{id}` | n/a (read) | `readProjectData` (per item) |
| `exportStatusReport` | `POST /statusReport/{id}/export` | n/a — re-export is effect-free (re-renders the same stored snapshot; the only write is the idempotent `export_key` set) | `readProjectData` (per item) |

Every operation carries `X-Correlation-Id` (request and response), the TMF
`Error` schema on every failure response, and examples (the #6 contract
checklist). Header constraints follow the m-0139 lesson: **no `maxLength`** on
`X-Correlation-Id` or `Idempotency-Key` (the handler substitutes a malformed
correlation id; the gateway hashes the key).

**Resource-shape decisions:**

- **`appointment` (TMF646 v4 shape, D1).** TMF630 identity fields
  (`id`, `href`, `@type` const `Appointment`, `@baseType`, `@schemaLocation`);
  `customerProjectId` (required, **readOnly / not patchable** — the scoping
  key) and `siteId` (nullable, **readOnly / not patchable**, must belong to
  the project); `category`; `description`; `status` (TMF646 enum
  `initialized | confirmed | cancelled | completed | failed`); `validFor`
  (TMF630 `TimePeriod`, `end` after `start`); `relatedParty[]`
  (`AppointmentParticipant {id, role, name?}` — `name` is a display string,
  never a secret); `relatedPlace` (`AppointmentPlace {id?, name?}`);
  `relatedEntity[]` (opaque references, stored as-is); `transitions[]`
  (the #6 `RaTransition` shape — `{from, to, at, by}`, reused unchanged);
  `createdDate`, `lastUpdated`. Create payload is closed against
  `{customerProjectId, siteId, category, description, validFor, relatedParty,
  relatedPlace, relatedEntity}` — **`status` is not settable** (an appointment
  is always created `initialized`). Patch payload is closed against
  `{category, description, validFor, relatedParty, relatedPlace,
  relatedEntity, status}`.
- **The state machine (D2/D3, ADR-0018).** Reschedule fields are `validFor`,
  `relatedPlace`, `relatedParty`: a patch touching any of them is accepted
  **only while `initialized`**; on `confirmed` it is a 409 `StateConflict`
  (cancel-and-rebook is the intended path). Status transitions:
  `initialized → confirmed`; `confirmed → completed | failed`;
  `initialized | confirmed → cancelled`. Terminal states (`completed`,
  `failed`, `cancelled`) reject **any** further patch with 409. Every
  accepted transition appends `{from, to, at, by}` to `transitions` and sets
  the matching timestamp column (`confirmed_at` / `completed_at` /
  `failed_at` / `cancelled_at`). A reschedule (no state change) records no
  transition and publishes no event.
- **`jeopardySummary` (D4).** A read response, not a resource:
  `{customerProjectId, bySite: [{siteId, siteCode, siteName, milestones:
  [{id, name, jeopardyReason, dueDate}]}]}`. An order spanning several sites
  lists its milestone under each covered site.
- **`statusReport` (D5, ADR-0019).** An immutable instance:
  `{id, href, @type const StatusReport, customerProjectId, generatedAt,
  snapshot}`. `snapshot` is the typed `StatusReportSnapshot` read model
  (`project`, `sites[]`, `milestones[]`, `jeopardySummary`, `openRaItems[]`,
  `upcomingAppointments[]`) — the contract types it because the Portal
  (#22–23) and the future project-status agent (#13) consume it. Export
  returns `StatusReportExportResult {reportId, format: "application/pdf",
  downloadUrl, expiresAt}` — the presigned GET URL, valid 15 minutes.
- **`fields=` allow-lists:** every attribute of `Appointment` and
  `StatusReport`; an unknown attribute → 400.
- **Versioning note:** additive change — `info.version` 1.1.0, base path
  `/v5` unchanged. Breaking changes require a new OpenSpec change and a
  base-path bump.

**Event contract:** two event types (§ Events in the HLD; D8). Both:
`type = galaxy.project-management.<EventType>`,
`source = urn:galaxy:project-management`, `subject` = the appointment id,
`correlationid` always present, `data.eventId` == envelope `id`, committed in
the same DSQL transaction as the change. Neither event name contains `Order`
and appointments carry no order tie, so **neither carries `orderid`**.
`AppointmentCreateEvent` carries the full created `Appointment` resource
(referenced from the OpenAPI schema — one definition, no drift);
`AppointmentStateChangeEvent` carries `{appointment: {id, status}}`,
mirroring #6's `MilestoneStateChangeEvent` shape.

### 2. Data model

Two new tables in the shared DSQL cluster, owned by `project-management`,
prefixed `project_`. Migrations continue #6's numbering in
`services/project-management/migrations/` (one DDL statement per file, DSQL
rule 9): `0009` create `project_appointment`, `0010`–`0013` its four async
indexes, `0014` create `project_status_report`, `0015`–`0016` its two async
indexes. Foreign keys are plain `REFERENCES` without `ON DELETE CASCADE` (the
#6 pattern); enums are `text` + CHECK (DSQL has no `CREATE TYPE`).

**`project_appointment`** — one row per booked appointment. Every filter or
sort field is a typed column (AGENTS.md §8.4): `customer_project_id`,
`site_id`, `status`, `valid_for_start` / `valid_for_end` (the
upcoming-appointment query sorts on `valid_for_start`). The TMF646 opaque
parts — participants, place, related entities — and the append-only
transition log (#6 D9 pattern) are `jsonb`, never filtered on. The
transition timestamps are typed columns (the spec requires "both transitions
recorded with timestamps").

```sql
CREATE TABLE project_appointment (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  category            text,
  description         text,
  status              text NOT NULL DEFAULT 'initialized',
  valid_for_start     timestamptz NOT NULL,
  valid_for_end       timestamptz NOT NULL,
  related_party       jsonb NOT NULL DEFAULT '[]'::jsonb,
  related_place       jsonb NOT NULL DEFAULT '{}'::jsonb,
  related_entity      jsonb NOT NULL DEFAULT '[]'::jsonb,
  transitions         jsonb NOT NULL DEFAULT '[]'::jsonb,
  confirmed_at        timestamptz,
  completed_at        timestamptz,
  failed_at           timestamptz,
  cancelled_at        timestamptz,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_appointment_status
    CHECK (status IN ('initialized', 'confirmed', 'cancelled', 'completed', 'failed')),
  CONSTRAINT ck_project_appointment_window CHECK (valid_for_end > valid_for_start)
);
CREATE INDEX ASYNC project_appointment_project_idx ON project_appointment (customer_project_id);
CREATE INDEX ASYNC project_appointment_site_idx    ON project_appointment (site_id);
CREATE INDEX ASYNC project_appointment_status_idx  ON project_appointment (status);
CREATE INDEX ASYNC project_appointment_start_idx   ON project_appointment (valid_for_start);
```

**`project_status_report`** — one row per generation; **insert-only** (the
instance is immutable; the only write path is the idempotent `export_key`
set on first export). `snapshot` is the opaque report body (`jsonb`, never
filtered on); `generated_at` is typed and indexed for "latest report" and
the newest-first list.

```sql
CREATE TABLE project_status_report (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  generated_at        timestamptz NOT NULL DEFAULT now(),
  snapshot            jsonb NOT NULL,
  export_key          text,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ASYNC project_status_report_project_idx
  ON project_status_report (customer_project_id);
CREATE INDEX ASYNC project_status_report_generated_idx
  ON project_status_report (customer_project_id, generated_at DESC);
```

**Outbox:** unchanged — the two new events go through the existing
`project_outbox` (D8); no new outbox table, no sweeper change
(`GALAXY_OUTBOX_TABLES` already includes `project_outbox`).

**DynamoDB:** no new tables. Command idempotency (sync and async) uses the
shared `galaxy-idempotency` table via the delivered `IdempotencyGateway`
(principal-scoped keys, D6). No callback-correlation table — this component
has no inbound callbacks. Event deduplication is unchanged (this change adds
no new consumer).

**OCC hot spots and retry strategy:**

| Hot spot | Conflict source | Strategy |
|---|---|---|
| `project_appointment` (patch / transition) | concurrent patches on the same appointment (sync vs async entry, D6) | whole-transaction OCC retry inside `galaxy_common.db.transaction` (5 attempts, jittered backoff — the #6 pattern). The state machine is validated **inside** the transaction, so a retry re-validates against the committed state: a stale command observes the new state and its transition is rejected as a permanent 409 outcome (acked, logged), never retried into a double effect. Exhaustion → `OccExhaustedError` → TMF 503 (sync) / transient batch-item failure → SQS redelivery (async) |
| `project_status_report` (export key set) | concurrent exports of the same instance | conditional `UPDATE … SET export_key = %s WHERE id = %s AND (export_key IS NULL OR export_key = %s)` — effect-free by construction, no OCC conflict; both renders produce the same key and the same snapshot bytes |
| `project_outbox` | publisher vs sweeper | unchanged #6 pattern (conditional `UPDATE … WHERE published_at IS NULL`; double-publish is effect-free — consumers dedupe on `eventId`) |

### 3. Workflows — none (D9)

No durable executions in this change. Report generation is a plain
synchronous Lambda operation (bounded reads of the project's own projections,
one snapshot insert — seconds at showcase scale); appointment commands are
single DSQL transactions. There are no callbacks, wait-for-condition polls,
compensation steps, PONR, jeopardy timers or 1-year rollover guards here —
those are plan-item (orchestration) concerns and are deliberately absent
(#6 D11, unchanged). The async command entry (D6, §4) is the escape hatch if
a generation ever needs to run out-of-band.

### 4. Handlers

**Module additions** (`services/project-management`, Python 3.13, `uv`
workspace member on `galaxy_common`; #6's layout extended):

```text
services/project-management/src/project_management/
  router.py           # [extended] +9 routes (appointment, jeopardySummary, statusReport)
  reads.py            # [extended] appointment list/get, jeopardy summary, report list/get
  appointments.py     # [new] appointment command handlers (create/patch) + the TMF646
                      #       state machine (pure) — shared by the router and the
                      #       command consumer
  reports.py          # [new] snapshot assembly, generate, export (render + presign)
  pdf.py              # [new] pure-Python PDF renderer (fpdf2 — see §7 renderer choice)
  commands.py         # [new] the async command envelope: parse, authorize, dispatch to
                      #       the SAME handlers the REST router calls (D6)
  command_consumer.py # [new] the SQS event-source entry over project-management-commands
  events.py           # [extended] +AppointmentCreateEvent / +AppointmentStateChangeEvent specs
  repository.py       # [extended] parameterized SQL work functions for the two new tables
```

**Lambda entry points (three):**

| Entry | Trigger | Handler | Notes |
|---|---|---|---|
| **Router** | API Gateway HTTP API (proxy) | `project_management.router.handler` | [extended] dispatches the 9 new REST operations; same `AuthConfig` as #6 |
| **Event consumer** | SQS ESM on the hub delivery queue | `project_management.consumer.handler` | **unchanged** (#6) |
| **Command consumer** | SQS ESM on `project-management-commands` | `project_management.command_consumer.handler` | [new] D6 — runs `commands.py` over the same handlers |

**Sync command path (router).** `createAppointment` / `patchAppointment` /
`generateStatusReport` use `IdempotencySpec(required=True)` (missing key →
400 `MissingIdempotencyKey`; a failed command does not consume its key). The
handler: idempotency Get → Cedar decision (§5) → one DSQL transaction
(validate + write + outbox row) → post-commit hub publish. A duplicate key
returns the original result (same status and body) and repeats no side
effect.

**Async command path (D6).** The new SQS queue `project-management-commands`
(+ DLQ, `maxReceiveCount` 5) is consumed by `command_consumer.py` via an
event-source mapping. Message envelope (closed Pydantic model):

```json
{
  "command": "createAppointment | patchAppointment | generateStatusReport",
  "payload": { "...": "the same body the REST operation takes" },
  "idempotencyKey": "caller-supplied key",
  "correlationId": "propagated end to end",
  "principal": { "sub": "<cognito sub>", "roles": ["customerProjectManager"] }
}
```

The consumer rebuilds the acting context from `principal`, makes the **same**
Cedar decision the REST path makes (fail closed — a denied command is a
permanent outcome, logged + acked), and invokes the **same** command handler
the router uses — one domain service, one result. Idempotency is the shared
`IdempotencyGateway` with the envelope's key, so a redelivered or duplicated
command returns the original result and creates nothing twice. There is no
response queue: the result is observable through the API (the resource), and
the consumer logs the structured outcome
(`outcome=processed|duplicate|rejected-permanent|failed-transient`).

**Error classification (layered, AGENTS.md §2.4).** **Permanent** failures —
invalid payload (400-class), state conflict (409-class), unknown id
(404-class), policy deny (403-class) — are logged and **acked** (a stale
command's rejected transition is a permanent outcome, never retried into a
double effect). **Transient** failures — DSQL/OCC exhaustion, policy service
unavailable, S3 failure — raise → SQS redelivery → DLQ after 5 attempts,
where the Studio redrive picks them up.

**Events emitted:** `AppointmentCreateEvent` on create;
`AppointmentStateChangeEvent` on each accepted status transition. A
reschedule (no state change) and every rejected change (409, 403, 400)
publish nothing — the outbox row is written only inside the successful
transaction (D8). No read emits an event.

### 5. Scoping and authorization (Cedar — no new actions, D7)

Appointments and reports inherit their project's customer scoping through
the delivered `galaxy_common.policy.authorize` helper **unchanged**:

- **Collections** (`listAppointment`, `listStatusReport`): one
  `readProjectData` collection decision (`resource="ProjectCollection"`, no
  target), then row-filter — the query joins through
  `project_customer_project.customer_external_id` and is narrowed to the
  caller's assigned customer keys (`WHERE customer_external_id = ANY(%s)`,
  the #6 ICA-09 pattern). A PM filtering by an unassigned customer is a TMF
  403; admins see all.
- **Direct items** (`getAppointment`, `getJeopardySummary`,
  `getStatusReport`, `generateStatusReport`, `exportStatusReport` and the
  appointment commands): load the item, resolve its project's
  `customer_external_id`, then a **per-item** decision (`resource=
  "ProjectRecord"`, `target_customer=<the project's customer>`). Commands
  use `manageProjectData`; reads and report generation use
  `readProjectData`. An unassigned PM gets a 403 with **no item data**; the
  policy service fails closed (unavailable → 503 `PolicyServiceUnavailable`).
- **Build verification with real Cedar** (the m-0015 lesson): an assigned PM
  is allowed to book/patch appointments and generate/export reports for the
  customer's projects; an unassigned PM is denied 403 on both the appointment
  and the report (the spec's two scoping scenarios); any other Client
  principal is denied.

No new Cedar actions, no new policies beyond the existing
`readProjectData` / `manageProjectData` permits (the resource types are the
same `ProjectCollection` / `ProjectRecord` — appointments and reports are
sub-resources of the project domain).

### 6. Integration

No new connector type, no new simulator, no new external system. Outbound:
the hub publish boundary (existing M2M identity) and **one S3 integration** —
`PutObject` of the rendered PDF under the server-generated key
`project-reports/{projectId}/{reportId}.pdf` in the shared documents bucket,
plus a presigned `GetObject` URL (15-minute TTL, single object). Inbound:
REST (sync) and the new SQS command queue (async, D6). Auth: Cognito JWT for
users; the component's existing M2M client for publishing. **No
caller-supplied URL is ever fetched** (no SSRF surface); S3 keys are
server-generated from validated UUIDs — a caller cannot influence the key.
No JSONata mapping templates (no external system payloads are transformed).

### 7. Security and IAM

- **Renderer choice (resolves the HLD's open item):** **fpdf2** — pure
  Python, no native dependencies, no system libraries, small bundle; it
  satisfies ADR-0019's "pure-Python renderer" constraint. The HLD's fallback
  (a print-ready HTML document served from the same S3 artifact path) stays
  the mitigation if fpdf2 proves problematic in the bundle.
- **Router role additions (least privilege):** `s3:PutObject` **and**
  `s3:GetObject` on the documents bucket's `project-reports/*` prefix (the
  presigned GET URL is signed with the router role's credentials, so the role
  needs `GetObject` on the object or the URL 403s; the prefix scope keeps it
  least-privilege). Everything else on the router role is #6's, unchanged.
- **Command consumer role (new):** DSQL `dsql:DbConnect` +
  `dsql:DbConnectAdmin` on the shared cluster (the delivered ICA-12
  pattern); `ExecuteAPI:GalaxyIdentity` (Cedar IsAuthorized — the consumer
  makes the same decision as the router, HLD Flow 3);
  `dynamodb:GetItem/PutItem/UpdateItem` on `galaxy-idempotency`;
  `secretsmanager:GetSecretValue` on the M2M secret path
  (`galaxy/dev/project-management/m2m-client-secret` — for post-commit
  publish); `sqs:ReceiveMessage/DeleteMessage/GetQueueAttributes/
  ChangeMessageVisibility` on the command queue + DLQ; CloudWatch Logs.
- **Presigned URLs:** 15-minute TTL, single-object scope, generated only
  after the Cedar decision, **never logged** (the URL appears only in the API
  response body; structured logs carry the report id, never the URL).
- **Secrets:** unchanged — no new secret, no SSM parameter; the M2M secret
  stays in Secrets Manager only. `assert_no_secrets` on every outbox envelope
  before the row is written (participant names are display strings, never
  secrets).
- **Input validation:** closed Pydantic models at every boundary (REST bodies
  and the command envelope); the time window (`end > start`, enforced by the
  CHECK constraint **and** the app), the state machine and the
  site-belongs-to-project check are validated inside the transaction;
  parameterized SQL only; `X-Correlation-Id` substitution (never echoed,
  never logged raw).
- **No inbound callbacks** (no callback authentication needed in this
  change).

### 8. Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `COMMAND_QUEUE_URL` | this stack | the command consumer's ESM source (new) |
| `DOCUMENTS_BUCKET_NAME` | this stack (documents bucket output) | report PDF storage + presign (router) |
| `REPORT_DOWNLOAD_TTL_SECONDS` | this stack, default `900` | the presigned URL TTL (router) |

All other variables are #6's, unchanged. No new SSM parameters, no feature
flags, no new secrets.

### 9. Error model

#6's error table applies unchanged (401 auth reasons, 403 `Forbidden`,
503 `PolicyServiceUnavailable` / `ServiceUnavailable`, 500
`InternalServerError`), extended with this change's failures:

| Failure | Status | `code` / `reason` |
|---|---|---|
| Invalid time window (missing, or `end` at/before `start`), `siteId` not belonging to the project, unknown `fields=` attribute, non-patchable field in a `PATCH`, unknown status value | 400 | `400` / `InvalidInput` — `message` names the offending field |
| Command without `Idempotency-Key` (sync REST or async envelope) | 400 | `400` / `MissingIdempotencyKey` |
| Reschedule (`validFor` / `relatedPlace` / `relatedParty`) on a `confirmed` appointment (ADR-0018); lifecycle transition not allowed by TMF646 (e.g. `initialized → completed` directly); any patch on a terminal state | 409 | `409` / `StateConflict` — the appointment is unchanged, nothing published |
| Unknown appointment / report / project id | 404 | `404` / `NotFound` — the message names the missing id |
| PDF render failure on export | 500 | `500` / `InternalServerError` — contained, no internal detail |

**Downstream-error mapping:** S3 `PutObject` / presign failure on export →
500 (sync) or transient → redelivery → DLQ (async path, if ever used for
export). Hub publish failure is **not** an API error (absorbed post-commit,
recovered by the sweeper, D8). On the command consumer, permanent failures
(400/403/404/409-class outcomes) are logged + acked; transient failures
raise → SQS redelivery → DLQ after 5 attempts.

### 10. Test design hooks

**Levels (galaxy-testing conventions):**

- **Unit** (pure, no AWS): `appointments.py` — the TMF646 state machine
  (every allowed and rejected transition, the reschedule-only-while-
  `initialized` rule, terminal-state rejection), the window validation
  (`end > start`), the site-belongs-to-project rule; `reports.py` — the
  snapshot assembly over fake projections (jeopardy roll-up grouping incl.
  the multi-site order case, upcoming-appointment selection, open-RAID
  filter); `pdf.py` — render smoke (fpdf2 produces non-empty bytes starting
  with `%PDF`); `events.py` — the two event specs (subject = appointment id,
  no `orderid`, `correlationid` present); `commands.py` — envelope parsing
  and the permanent/transient classification predicate.
- **Contract** (Schemathesis against the extended
  `contracts/openapi/project-management.yaml`): the #6 WSGI-harness pattern
  (fake connection provider, fake VP client allow/deny/unavailable, moto for
  the idempotency table) — the 9 new operations' response shapes
  (400/401/403/404/409/500/503), paging headers, `fields=`, the closed
  payloads (`additionalProperties: false`) pinned by explicit tests.
- **Integration** (real AWS, `GALAXY_RUN_CLOUD_TESTS=1`): the full flows
  against the deployed stack with real Cognito tokens. **Seed data:** the
  #6 seeds carry over — a CPQ order accepted for the seeded customer creates
  the project + sites + milestone; a milestone is put in jeopardy by seeding
  the orchestration jeopardy signal directly (#6's forward-seam hook); the
  PM→customer assignment is the delivered one; a non-assigned PM exercises
  the 403 branches.
- **Async leg (D6):** `SendMessage` a `createAppointment` command to
  `project-management-commands` → the appointment appears via the API with
  the same result shape; a duplicate `idempotencyKey` → the original result,
  no second appointment; a command with a transient-failure injection (e.g.
  VP unavailable) → redelivery → DLQ after 5 attempts; a stale command
  (reschedule after the appointment was confirmed by another path) → acked
  permanent 409 outcome, no retry storm.
- **Event leg:** register a hub listener (TMF688 `POST /hub` on the
  event-hub API) with query `component=project-management`, book an
  appointment, then poll the listener's delivery queue: exactly one
  `AppointmentCreateEvent` with `subject` = the appointment id and
  `correlationid` populated; confirm → exactly one
  `AppointmentStateChangeEvent` reporting `confirmed`; a refused reschedule
  (409) publishes nothing.
- **Export leg:** generate a report, export it, fetch the presigned URL →
  `application/pdf` bytes; the URL is absent from the function's structured
  logs.
- **Traceability plan** (every spec-delta scenario maps to at least one
  automated test; the matrix lands in `factory/test-report.md`):

| Spec scenario | Test |
|---|---|
| Appointment is booked against a project site | integration (book → 201 `initialized` with participants/place/category/window) + unit (validation) |
| Invalid time window is rejected | contract (400) + unit (window rule) |
| Duplicate booking is idempotent | integration (duplicate `Idempotency-Key` → same result, one appointment) + contract (gateway replay) |
| Appointments are listed per project and site with paging | contract (headers + filters) + integration |
| Appointment is rescheduled before confirmation | integration (patch window while `initialized` → 200, state unchanged) + unit (state machine) |
| Rescheduling after confirmation is refused | integration (409, window unchanged, no event) + unit |
| Appointment is confirmed and completed | integration (two transitions, timestamps recorded) + unit |
| Appointment is cancelled before completion | integration (→ `cancelled` with timestamp, not upcoming) + unit |
| Disallowed lifecycle transition is rejected | integration (`initialized → completed` → 409) + unit |
| Booking publishes exactly one create event | event leg (`AppointmentCreateEvent`, subject + correlationid) |
| Confirmation publishes a state-change event | event leg (`AppointmentStateChangeEvent`, new state) |
| Rejected change publishes nothing | integration (409 → no event) + unit |
| Roll-up lists milestones in jeopardy with reasons | integration (seeded jeopardy milestone → summary names it under its site with the reason) + unit (aggregation) |
| Roll-up clears on recovery | integration (seeded recovery → summary empty) + unit |
| Roll-up is empty when nothing is at risk | integration + unit |
| Report reflects current state | integration (seeded sites/milestone → snapshot sections) + unit (assembly) |
| Report includes jeopardy roll-up and upcoming appointments | integration (snapshot lists ms-2 with reason, open RAID, future appointment) + unit |
| Report generation is recorded and retrievable | integration (two generations → two instances, t1 unchanged) + contract (GET) |
| Report export is a document download | integration (export → presigned URL → PDF bytes) + unit (renderer smoke) |
| Report for an unassigned customer is refused | integration (non-assigned PM → 403, no report data) |
| Appointment of an unassigned customer is refused | integration (non-assigned PM → 403, no appointment data) |

### Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** none — no durable executions (D9, §3).
- **MCP/agents:** none (the project-status agent is roadmap #13). The seam:
  the appointment and report contracts are strictly TMF-conformant, so they
  double as the future AgentCore Gateway tool surface without rework.
- **UI:** none (the Portal screens are roadmap #22–23). The seam: the
  contract is the generated-client source for `packages/api-clients`, and the
  two new events join #6's five as the live-update feed (AppSync Events) the
  Portal projections will consume.

