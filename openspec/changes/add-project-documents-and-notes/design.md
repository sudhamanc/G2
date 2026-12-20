# Design

## Context

See proposal.md — Why. The platform has already delivered the pieces this
change builds on: `project-management` core (customer projects, sites, order
links, order-item projections, milestones, RAID, tasks — #6), reporting and
appointments (#7: the shared **documents S3 bucket** with the
`project-reports/` prefix and the presigned-GET download precedent, the SQS
command queue, `project_outbox`, the `readProjectData` / `manageProjectData`
Cedar actions via `galaxy_common.policy.authorize`), `event-hub` (TMF688 hub
over the EventBridge custom bus, outbox sweeper, per-consumer SQS + DLQ) and
`party-account` / `identity-access` (authoritative customer registry and the
PM-to-customer assignment table).

Constraints that shape the approach (AGENTS.md §2, §5, §7, §8): contract-first
OpenAPI/AsyncAPI in `contracts/`; TMF630 conventions (paging + totals headers,
`fields=`, merge-patch, `Idempotency-Key`, TMF `Error`); Aurora DSQL for domain
data (typed columns for anything filtered or sorted, `jsonb` never indexed,
`CREATE INDEX ASYNC`, no `CREATE TYPE`); EventBridge bus + transactional
outbox; Cognito JWT + Verified Permissions, fail closed; Lambda Durable
Functions are **not** used in project-management (plain event-driven Lambdas);
`us-east-2`, no VPC, no hourly-charged service without an ADR; configuration
in env/SSM, secrets only in Secrets Manager.

Two facts drive the storage design: the API is an API Gateway **HTTP API** in
front of Lambda whose payload ceiling (~10 MB at the gateway, 6 MB for the
Lambda event) is **below the spec's 25 MB default maximum file size**, and the
shared documents bucket + presigned-download precedent already exist (ADR-0019).
The document-type vocabulary and file restrictions must be changeable without a
deployment, while the required-document configuration must take effect
immediately at query time.

## Goals / Non-Goals

**Goals:**

- A TMF630-conformant `document` resource under `/tmf-api/projectManagement/v5`,
  shaped on TMF667 (name, description, MIME type, version, authoring party,
  content reference), scoped to a customer project and optionally one of its
  sites or one of its product orders, with per-name+type+scope versioning and
  retrievable content.
- Browser→S3 **presigned direct upload** with server-enforced MIME/size policy
  (deploy-free configuration) and presigned-GET download — decided in
  **ADR-0023**; no file byte transits Lambda.
- A **required-document checklist status** surface (computed, read-only) per
  project and per site, fed by per-product-specification required-type
  configuration, that `add-pm-assignment-and-checklists` (#15) and the portal
  can consume without this change touching handoff-checklist behavior.
- A generic immutable `note` resource (TMF630-style custom entity) on project,
  site or order, author-or-admin delete.
- Four `galaxy.project-management.*` events through the existing
  `project_outbox`, committed in the same transaction as the change.
- Assigned-customer scoping via the delivered Cedar actions, fail closed.
- Portal behavior constraints: upload with type/scope selection and rejection
  reasons, version history with per-version download, per-project/site gap
  indicators, notes panels with live updates.

**Non-Goals (design-level boundaries):**

- **Handoff/closure checklist behavior** (#15's) — this change only exposes the
  queryable required-document status; it never mutates checklist state.
- **Studio screens** for document policy or required-type configuration — the
  configuration is exposed via the project-management API; a Studio screen can
  follow separately (proposal).
- **Archetype-keyed required types**, enterprise document/notes service
  integration, full-text search, virus scanning/DLP/OCR, order-lifecycle
  cascades for documents/notes (proposal, out of scope).
- **Async intake** for documents/notes — deliberate, recorded in
  **ADR-0029**.
- **Owning customer, site or order data** — referenced only (party-account,
  product-ordering projections), as in #6/#7.
- **Durable executions** — no plan-item machinery lives here (AGENTS.md §2.2
  rule: project-management is plain Lambdas).

## Decisions

- **D1 — `document` is a Galaxy-custom TMF630 resource under
  `/tmf-api/projectManagement/v5`, shaped on TMF667 v4.** Core fields follow
  the TMF667 `Document` concept (name, description, `mimeType`, `version`,
  authoring `relatedParty`, content retrievable through the API); Galaxy adds
  the typed `documentType` and the scope references `customerProjectId`
  (required), `siteId` and `orderId` (each nullable, **at most one of the two**
  — enforced by a CHECK). The site/order reference must belong to the named
  project, else 400 TMF `Error` and nothing stored. *Alternative rejected:*
  a TMF667 attachment-server split (content managed as a separate resource) —
  rejected because the spec attaches content to the document in one operation,
  and one resource keeps the version semantics coherent.

- **D2 — Versioning is a document header plus immutable version rows, keyed by
  name + type + scope.** A `project_document` header row carries the identity
  (normalized name, `documentType`, the scope triple) and the `current_version`
  counter, with a unique constraint on (name, type, scope) — so a re-upload of
  the same name+type at the same scope **can never** create a second document
  even under concurrency (OCC retry serializes the race; the loser becomes
  version N+1). Each upload inserts one immutable `project_document_version`
  row (version number, S3 key, MIME type, size, author, timestamp). Listings
  show the header (current version) unless a specific version is requested;
  previous versions stay retrievable by construction. Different scope =
  different scope triple = different header = separate document, per spec.
  *Alternative rejected:* one row per version with `MAX(version)` reads — a
  listing would need a per-scope aggregate on every page; the header keeps the
  collection query a plain indexed scan.

- **D3 — File content is stored via presigned direct-to-S3 upload (staging →
  confirm); downloads are 15-minute presigned GETs. → ADR-0023.** Upload flow:
  (1) **intent** — JSON POST with metadata + declared size/MIME +
  `Idempotency-Key`; the server enforces the policy and the Cedar decision,
  then returns a presigned PUT for a server-generated staging key
  (`project-documents-staging/{projectId}/{uploadId}`) with S3 conditions
  pinning `Content-Type` and bounding `Content-Length`; (2) the browser PUTs
  the bytes straight to S3; (3) **confirm** (`POST /document`,
  `Idempotency-Key`) — the server S3-`HEAD`s the object (exists, actual size ≤
  max, stored MIME on the allow-list), then in **one DSQL transaction** copies
  it to the immutable final key
  (`project-documents/{projectId}/{documentId}/v{n}`), writes the header/
  version rows and the outbox row. A 1-day lifecycle expiry on the staging
  prefix garbage-collects confirms that never arrive. Rejections happen at
  intent (before S3) or confirm (before the transaction): nothing is stored,
  no event is published, per spec.

- **D4 — The upload policy (MIME allow-list, max size, custom document types)
  is one SSM JSON parameter, read with a ≤30 s in-memory TTL.**
  `/galaxy/<env>/project-management/document-policy` = `{allowedMimeTypes,
  maxFileSizeBytes, customDocumentTypes}`; defaults: the known type set
  (`sow`, `bom`, `msa`, `handoffForm`, `permit`) plus office/image/PDF MIME
  types, 25 MB. Changing it takes effect within the TTL with no deployment —
  satisfying "operations can change them without a deploy" (§8.5 puts
  configuration in env/SSM). *Alternative rejected:* a DSQL config table —
  operational configuration is not domain data, and a table adds a read path
  and invalidation question for no benefit (ADR-0023).

- **D5 — Required-document configuration is DSQL data keyed to product
  specifications; the checklist status is computed at read time.**
  `project_document_requirement` rows (`product_specification_ref`,
  `document_type`, enabled) are managed through a small admin-scoped API
  (`documentRequirement` list/create/delete) and read **on every status
  query**, so configuration changes are reflected immediately (spec scenario).
  The delivered product specifications of a project are resolved by a
  **read-forward** to product-ordering (the project's linked orders → each
  order's item `productSpecification` refs, the delivered ADR-0015/#6-D3
  component-read pattern; no backfill of the order projections). Satisfied =
  a **current-version** document of that type exists at project scope, or —
  for a site's status — at that site's scope as well (union, per the
  requirement text "at project scope or, for a site's status, at that site's
  scope"). The status resource is **read-only and computed**: no status table,
  no status event, no write path — #15's checklist consumes it as-is and this
  change cannot alter handoff behavior. *Alternatives rejected:* materializing
  a per-project status (staleness window + write amplification on every upload
  for no query benefit at showcase scale — same reasoning as #7 D4);
  keying requirements to archetypes (registry not delivered; re-keying later
  is config data, board m-1463).

- **D6 — `note` is a custom immutable TMF630 entity with exactly one target
  level.** Fields: non-empty `text`, `author` (from the authenticated caller's
  JWT, never caller-supplied), `created_at`, and the target
  (`customerProjectId` + optional `siteId`/`orderId`, at most one — same
  ownership CHECK and belong-to-project validation as D1). No update path
  exists (immutability by construction); `DELETE` succeeds only for the
  author or an unrestricted admin — enforced in the domain **after** the Cedar
  decision, others get 403. Listing is per target, newest first
  (`created_at DESC` typed indexed column).

- **D7 — Scoping reuses the delivered `readProjectData` / `manageProjectData`
  Cedar actions; no new actions.** Documents and notes inherit their project's
  customer scoping: collections are row-filtered to assigned customers, direct
  item requests make a per-item decision (the item's `customerProjectId` →
  its customer vs `assignedCustomers`), writes require `manageProjectData`,
  admins traverse the `adminFullAccess` permit; the policy service **fails
  closed** (unavailable → forbidden/503, never access, nothing stored) — the
  exact #6-D8 / #7-D7 pattern, unchanged. The presigned intent is itself a
  managed operation: no upload URL is ever issued before the Cedar decision.

- **D8 — The four events go through the existing `project_outbox` and hub
  publish boundary**, exactly like #6/#7's events: type
  `galaxy.project-management.<EventType>`, `source=urn:galaxy:project-management`,
  subject = the resource id, `correlationid` always, `orderid` where the
  document/note is order-tied, outbox row written in the same DSQL transaction
  as the change; rejected operations publish nothing (no row exists).

- **D9 — Document and note commands are sync-only. → ADR-0029.** A deliberate,
  recorded exception to the §8.2 async-entry default: the proposal specifies
  interactive operations only (board m-1463), the upload's async leg is the
  browser→S3 transfer that no queue can model, and §8.2's invariants that
  matter (Idempotency-Key, one idempotent handler, duplicate-returns-original)
  are kept in full.

- **D10 — No new Lambdas.** Upload intent/confirm, notes and the status query
  are routes on the **existing** project-management API router; the only new
  infrastructure is S3 prefixes (+ role grants and one lifecycle rule) and the
  SSM parameter. Idle cost stays exactly where #7 left it (see NFRs).

## Risks / Trade-offs

- **[Presigned PUT is a short-lived bearer credential]** A leaked upload URL
  allows writing one object. → Mitigated: minutes-long expiry, scoped to one
  exact staging key, `Content-Type` pinned and `Content-Length` bounded by S3
  conditions; the object is unpublished garbage until a confirm references it
  (ADR-0023). Same credential class as ADR-0019's presigned GETs.
- **[Presigned GET download URLs are bearer credentials for one version]**
  → Mitigated: 15-minute expiry, single object, generated only after the Cedar
  decision, never logged (ADR-0019 precedent).
- **[Orphaned staging objects]** A client that PUTs but never confirms leaves
  an object in S3. → Bounded by the 1-day lifecycle expiry on the staging
  prefix; invisible to every API; storage cost is negligible at showcase
  scale.
- **[Two-step upload protocol vs one-call simplicity]** The portal must chain
  intent → PUT → confirm and surface failures at each leg. → Accepted: the UX
  presents one "upload" action; each leg maps to a spec scenario (400 reasons
  at intent, nothing listed on failure).
- **[Name-equality versioning is literal]** "SOW-2027" and "sow-2027" are two
  documents. → Accepted for the showcase (the spec says "same name"); the
  normalization rule (case/whitespace) is an LLD decision pinned in the
  contract's examples so behavior is testable, not accidental.
- **[Required-status read-forward to product-ordering]** Status queries add a
  component read; if product-ordering is unavailable the status cannot be
  computed. → It fails as a 503 TMF `Error` (never as "no gaps" — that would
  be a fail-open gate); at showcase scale the read is one `get_order` per
  active order (bounded by the project's order count) and may
  be cached in-memory briefly.
- **[Sync-only deviation from §8.2]** Documents/notes lack the command queue
  the reporting change added. → Recorded as ADR-0029 with rationale and the
  additive path if an async producer ever exists; flagged on the board so
  reviewers don't "fix" it.
- **[Parallel-wave collision on the documents bucket]** #15 and other changes
  run concurrently on the same stack; the bucket currently grants the router
  role only `project-reports/*`. → This design's CDK deltas (two new prefixes,
  grants, lifecycle rule) are additive and stated explicitly in the Migration
  Plan; the checklist-status contract shape is coordinated on the board.
- **[Note text is user-controlled content]** Rendered in the portal. → Stored
  verbatim, always escaped on render (no HTML), length-capped by the contract;
  never interpreted by any agent in this change.

## Migration Plan

Purely additive; no existing behavior changes:

1. **Contracts first:** extend `contracts/openapi/project-management.yaml`
   (document, note, documentRequirement, documentRequirementStatus, the
   listable document-type surface) and `contracts/asyncapi/project-management.yaml`
   (four channels); lint with Redocly; regenerate clients.
2. **Infra (additive CDK deltas on `project-management-stack`):** extend the
   router role's documents-bucket grant to `project-documents/*` (read/write)
   and `project-documents-staging/*` (read/write/delete); add the 1-day
   lifecycle expiration on the staging prefix; add the SSM document-policy
   parameter (seeded with defaults). No new function, queue or bucket.
3. **Migrations:** new DSQL tables
   (`project_document`, `project_document_version`,
   `project_document_requirement`, `project_note`) via the component's
   migration mechanism; no backfill (no existing data, no changed tables —
   required-type configuration starts empty, so every project's status is
   trivially "no required types" until operations configure some).
4. **Service:** implement the domain handlers, events and routes on the
   existing router; register no new hub listeners (nothing new is consumed).
5. **Deploy & smoke:** deploy to dev, smoke-test one full upload (reject
   30 MB → accept PDF → version 2), a note create/delete, and the status query.
6. **Rollback:** disable nothing existing — rollback is a stack revert of the
   additive grants/parameter plus removing the new tables' migration; documents
   data is disposable demo data. No consumer depends on the new events until
   the portal/notification-service changes land.

## Open Questions

- **Cancelled/closed orders in the required-type union:** the spec does not
  say whether documents required by a *cancelled* order still gate a project's
  status. Default design: only orders linked to the project in a non-cancelled
  state contribute required types (cancelled orders stop contributing to the
  active roll-up, per the delivered project requirement). Deferrable: no
  scenario covers it; does not change tasks or contracts.
- **Exact endpoint naming for the presigned intent and the listable type
  surface** (e.g. `POST /document/uploadIntent` vs a sub-resource) and the
  `uploadId` format — LLD/contract decisions; behavior is fully specified.
- **Name-normalization rule for version matching** (case/diacritics/
  whitespace) — pin in the contract examples; see Risks.
- **Whether the notification service (#17) subscribes to the four events at
  its build time** — the events are published regardless; no design impact.

## High-level design

### Component view

```mermaid
flowchart LR
    subgraph UIs
        PP["Project Portal<br/>documents area · gap indicators · notes panels<br/>(existing app, new screens)"]
    end

    subgraph Gateway
        APIGW["API Gateway HTTP API<br/>/tmf-api/projectManagement/v5<br/>(existing)"]
    end

    subgraph AuthNAuthZ
        COG["Cognito user pool<br/>JWT (existing)"]
        CEDAR["Verified Permissions<br/>readProjectData / manageProjectData<br/>(existing actions, fail closed)"]
    end

    subgraph PM["project-management (existing component)"]
        ROUTER["API router Lambda<br/>(existing) + new routes:<br/>document · note · documentRequirement ·<br/>documentRequirementStatus · documentTypes"]
        OUTBOX[("project_outbox<br/>(existing)")]
        DB[("Aurora DSQL<br/>NEW: project_document,<br/>project_document_version,<br/>project_document_requirement,<br/>project_note")]
    end

    subgraph Storage
        S3STAGE["S3 documents bucket<br/>project-documents-staging/<br/>NEW prefix · 1-day lifecycle"]
        S3FINAL["S3 documents bucket<br/>project-documents/{projectId}/{documentId}/v{n}<br/>NEW prefix · immutable"]
        SSM["SSM parameter<br/>document-policy (allow-list, max size,<br/>custom types)<br/>NEW"]
    end

    subgraph Bus["event-hub (existing)"]
        EB["EventBridge custom bus"]
        SQSC["per-consumer SQS + DLQ"]
    end

    LIVE["AppSync Events<br/>/projects/{projectId}<br/>(existing mechanism)"]

    PO["product-ordering<br/>(read-forward: orders of a project<br/>→ product spec refs)"]
    CPQ["CPQ / Cosmos / OSO / NRM simulators<br/>(untouched)"]
    CK15["add-pm-assignment-and-checklists #15<br/>(future consumer of the status surface —<br/>no behavior change here)"]

    PP -->|"1 intent / 3 confirm / list / notes / status (JSON)"| APIGW
    PP -.->|"2 PUT bytes, presigned"| S3STAGE
    PP -.->|"4 download, presigned GET"| S3FINAL
    PP --> COG
    APIGW --> ROUTER
    ROUTER --> CEDAR
    ROUTER -->|"policy read, ≤30s TTL"| SSM
    ROUTER -->|"HEAD / copy / presign"| S3STAGE
    ROUTER --> DB
    ROUTER --> OUTBOX
    OUTBOX --> EB
    EB --> SQSC
    SQSC --> LIVE
    LIVE --> PP
    ROUTER -->|"orders → productSpecification refs"| PO
    CK15 -.->|"GET status (future)"| ROUTER
```

New: the four DSQL tables, the two S3 prefixes (+ grants, lifecycle rule), the
SSM policy parameter, the portal screens and routes. Everything else is reused
unchanged.

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `project-management` | Own the `document` resource: attach, version (name+type+scope), list/filter/page, retrieve metadata, presigned content download | **TMF667** (Document) v4 shape, extended with `documentType` + Galaxy scope refs; TMF630 REST rules | `project-management` |
| `project-management` | Enforce upload policy (MIME allow-list, max size) at intent and confirm; deploy-free configuration | TMF630 error model (400 `Error` naming the violated restriction) | `project-management` |
| `project-management` | Own required-document configuration per product specification and compute the read-only checklist status per project/site | TMF630-style custom `documentRequirement` (admin config) + `documentRequirementStatus` (computed, read-only) | `project-management` |
| `project-management` | Own the `note` entity: create (author from JWT), list per target newest-first, delete by author/admin | TMF630-style custom `note` | `project-management` |
| `project-management` | Publish the four events transactionally via the outbox | TMF688 event shapes on the platform CloudEvents envelope | `project-management` |
| `event-hub` | Deliver the four events to consumer queues (no change — new event types on the existing bus/hub) | TMF688 | `event-hub` |
| `identity-access` / Cedar | Authorize every operation against assigned customers; fail closed (no change — existing actions reused) | TMF672-shaped policy service | `identity-access` |
| `product-ordering` | Answer the read-forward: the project's linked orders and their items' product-specification refs (no change) | TMF622 | `product-ordering` |
| Project Portal | Upload UX (type + scope selection, rejection reasons), version history + per-version download, per-project/site gap indicators, notes panels, live updates | consumes the generated clients + AppSync channels | `project-portal` |

### Key flows

**1. Sync path — document upload (two-step presigned) and versioning:**

```mermaid
sequenceDiagram
    autonumber
    participant PM as Project manager (Portal)
    participant API as PM API router
    participant POL as Cedar (Verified Permissions)
    participant SSM as SSM document-policy
    participant S3 as S3 documents bucket
    participant DB as DSQL (header + versions + outbox)
    participant HUB as event-hub

    PM->>API: POST document upload intent<br/>{name, documentType, projectId, siteId?, orderId?, mimeType, sizeBytes}<br/>Idempotency-Key: k
    API->>POL: manageProjectData on the project's customer
    POL-->>API: allow (fail closed if unavailable → 403/503)
    API->>SSM: policy (cached ≤30s)
    alt size > max or MIME not allowed or unknown type
        API-->>PM: 400 TMF Error naming the violated restriction<br/>(nothing stored, no event)
    else allowed
        API-->>PM: 200 {uploadUrl (presigned PUT, staging key,<br/>Content-Type pinned, size bounded), uploadId}
    end
    PM->>S3: PUT bytes (presigned; S3 rejects deviation itself)
    PM->>API: POST /document {uploadId, name, documentType, scope}<br/>Idempotency-Key: k2
    API->>API: S3 HEAD: exists, actual size ≤ max, MIME on allow-list<br/>(mismatch → 400, nothing stored)
    API->>DB: txn: find-or-create header by (name, type, scope)<br/>(OCC), insert version = current+1,<br/>copy object to final key, outbox row
    API-->>PM: 201 document (version N)
    API->>HUB: publish DocumentCreateEvent (v1)<br/>or DocumentVersionCreateEvent (v≥2)
```

**2. Async path — events feed the portal live; duplicate submissions are idempotent; the status is computed at read time:**

```mermaid
sequenceDiagram
    autonumber
    participant PM1 as PM (author view)
    participant API as PM API router
    participant DB as DSQL
    participant OUT as outbox sweeper (existing)
    participant HUB as EventBridge bus + SQS/DLQ
    participant APP as AppSync Events /projects/{projectId}
    participant PM2 as Second authorized viewer
    participant CK as #15 checklist / auditor (future)

    PM1->>API: POST /note {text, target}<br/>Idempotency-Key: k4
    API->>DB: txn: insert note (author from JWT), outbox row
    API-->>PM1: 201 note
    Note over API,DB: duplicate k4 → original 201, no second note
    OUT->>HUB: NoteCreateEvent (same-transaction row)
    HUB->>APP: hub delivery → live channel
    APP-->>PM2: note appears without reload (seconds)
    Note over HUB: redelivery → consumer dedupes on eventId;<br/>retries exhausted → DLQ for operator redrive

    CK->>API: GET documentRequirementStatus?customerProjectId=proj-1[&siteId=site-a]
    API->>API: read-forward to product-ordering:<br/>project's orders → product spec refs
    API->>DB: requirements (typed rows, read now → immediate)<br/>+ current-version documents by scope
    API-->>CK: 200 {per type: satisfied | missing,<br/>satisfiedBy, requiredBy} — computed, never stored
```

**3. Failure paths — fail-closed policy, rejection before storage, staging garbage:**

```mermaid
sequenceDiagram
    autonumber
    participant PM as PM (Portal)
    participant API as PM API router
    participant POL as Cedar
    participant S3 as S3 staging prefix
    participant DB as DSQL

    rect rgb(238,242,247)
    Note over PM,DB: (a) policy service unavailable → fail closed
    PM->>API: upload intent / confirm / note create
    API->>POL: decision
    POL--xAPI: unavailable
    API-->>PM: 403/503 TMF Error; nothing stored, no S3 URL issued, no event
    end

    rect rgb(238,242,247)
    Note over PM,DB: (b) oversized / disallowed file → rejected, nothing stored
    PM->>API: intent, 30 MB declared
    API-->>PM: 400 Error naming the 25 MB limit (no presign issued)
    Note over PM,DB: PUT then lies about size → confirm HEAD actual size > max → 400 FileTooLarge;<br/>no rows, no outbox row, no event
    end

    rect rgb(238,242,247)
    Note over PM,DB: (c) confirmed-upload races and orphaned staging objects
    Note over API,DB: two confirms of the same name+type+scope:<br/>unique (name,type,scope) header + OCC → exactly one v{n+1}
    PM--xS3: PUT but never confirms
    Note over S3: staging lifecycle expiry (1 day) deletes the orphan
    end
```

### Events

Produced (four; contracted in `contracts/asyncapi/project-management.yaml`,
CloudEvents 1.0, outbox-backed per D8; rejected operations publish nothing):

| CloudEvents `type` | Subject | Producer | Consumers | Purpose |
|---|---|---|---|---|
| `galaxy.project-management.DocumentCreateEvent` | document id | project-management (confirm of version 1) | Portal live channel (documents list); later #15 gate refresh, notification service (#17) | a new document was attached |
| `galaxy.project-management.DocumentVersionCreateEvent` | document id (payload names the new version) | project-management (confirm of version ≥2) | same | a new version exists; portal bumps the version badge |
| `galaxy.project-management.NoteCreateEvent` | note id | project-management | Portal live channel (notes panels) | a note appeared on a project/site/order |
| `galaxy.project-management.NoteDeleteEvent` | note id | project-management | same | a note was removed by its author/admin |

All carry `source=urn:galaxy:project-management`, a populated `correlationid`
and the `orderid` extension where the resource is order-tied; consumers dedupe
on `data.eventId` (idempotent per AGENTS.md §2.4). No `DocumentDeleteEvent` or
`NoteUpdateEvent` exists — deletions of documents are out of scope and notes
are immutable.

Consumed: **none new.** The component consumes no events in this change (the
checklist status is computed at read time, D5; nothing about documents feeds
order or plan state). The existing outbox sweeper and hub delivery are reused
unchanged; per-consumer SQS + DLQ provisioning for new consumers (the portal
live bridge) follows the delivered `refactor-shared-outbox-sweeper` / hub
registration patterns.

### Data ownership

This component **owns** four new tables and everything #6/#7 owns; it
**references but does not own** customer data (party-account), orders and
their product-specification refs (product-ordering, read-forward) and PM
assignments (identity-access). HLD-level data model (full DDL is the technical
designer's, respecting DSQL limits — typed columns for anything filtered or
sorted, no indexed jsonb, `CREATE INDEX ASYNC`, no `CREATE TYPE`):

- **`project_document`** (header) — UUID PK; `name`; `document_type` (typed
  text); `customer_project_id` (NOT NULL), `site_id`, `order_id` (nullable,
  CHECK: at most one of site/order); `current_version` int; authoring party
  ref; **UNIQUE (name, document_type, scope triple)** — the versioning
  invariant; async indexes on `(customer_project_id)`, `(site_id)`,
  `(document_type)`.
- **`project_document_version`** — UUID PK; `document_id` FK; `version` int;
  **UNIQUE (document_id, version)**; `s3_key` (final, immutable); `mime_type`;
  `size_bytes`; `created_by`; `created_at`. Never updated.
- **`project_document_requirement`** — UUID PK; `product_specification_ref`
  (typed text); `document_type`; `enabled` bool; async index on
  `(product_specification_ref)`. Configuration data, read at query time.
- **`project_note`** — UUID PK; `text` (non-empty, length-capped);
  `customer_project_id` (NOT NULL), `site_id`, `order_id` (same CHECK);
  `author` (from JWT); `created_at` (typed, indexed DESC for newest-first);
  async indexes on `(customer_project_id)`, `(site_id)`, `(order_id)`.

**Read-model projections:** the `documentRequirementStatus` response and the
portal's documents/notes/gap views are projections of these tables plus the
product-ordering read-forward — computed per request, never stored as status,
never the source of truth for anything else (AGENTS.md §2.2 rule 7). S3 keys
are server-generated from validated ids; the filename lives on the version row
and is applied at presign time via `response-content-disposition`.

### Integration

- **No new connector, transport, simulator or external system.** Outbound from
  the router: S3 (`PutObject`/`GetObject`/`HeadObject`/`DeleteObject`/copy +
  presign — role grants extended to the two new prefixes), SSM
  (`GetParameter` on one parameter path), DSQL (existing), the hub publish
  boundary (existing M2M identity) and one read-forward REST call to
  product-ordering (existing component-read pattern, ADR-0015/#6-D3).
- **Transport:** sync REST for every command and query (ADR-0029); async only
  on the event leg (outbox → bus → consumer queues → AppSync live channel).
- **Auth:** Cognito user JWT for all document/note/status calls (handler-side
  validation, per the delivered pattern); the component's M2M client for hub
  publishing and the product-ordering read; **no callback endpoints exist** in
  this change (no HMAC/callback auth needed); presigned S3 URLs are
  short-lived, single-object, condition-pinned credentials (ADR-0023).
- **Simulator behavior needed:** none.

### Agents and MCP

No new agents and no new MCP tools in this change (proposal: the project-status
agent may surface document gaps later; out of scope). The document, note and
status routes are kept strictly TMF-conformant so they double as future
AgentCore Gateway tool surfaces without rework — when the project-status agent
grows a "what documents am I missing?" capability, it will call the existing
`documentRequirementStatus` operation as a read-only tool.

### Security

Threat-model inputs for the security reviewer:

- **Trust boundaries:** browser ↔ API (authenticated, authorized); browser ↔ S3
  (presigned, condition-pinned — the only direct client→storage edge);
  service ↔ DSQL/S3/SSM/hub (IAM, least privilege); service ↔ product-ordering
  (M2M read).
- **AuthN/AuthZ:** Cognito JWT on every route; `readProjectData` for reads and
  downloads (collections row-filtered, items per-item decided),
  `manageProjectData` for uploads/notes/requirement configuration, admin
  traversing `adminFullAccess`; note delete additionally requires author-or-
  admin **in the domain** after the Cedar decision; policy service **fails
  closed** — unavailable means forbidden, and no presigned URL is ever issued
  before the decision (spec: "policy decision unavailable fails closed").
- **Input validation:** closed Pydantic models at every boundary; MIME type and
  size checked at intent **and** re-checked against the actual object at
  confirm (the declared values are never trusted); documentType validated
  against the configured vocabulary; site/order ownership validated against the
  project (belong-to checks, 400 otherwise); note text non-empty and
  length-capped; S3 keys are server-generated from validated UUIDs — no
  caller-supplied path component ever reaches S3.
- **Secrets and data classification:** no new secrets. Document **content** is
  the classification driver: signed SOWs/MSAs/permits are confidential
  enterprise artifacts — SSE (AWS-managed key) bucket, public access blocked,
  TLS-only bucket policy, presigned URLs short-lived and never logged.
  Metadata carries user identifiers (author) — pseudonymous, handled like the
  rest of project data. Note text is user content: rendered escaped, never
  interpreted, never passed to any agent in this change.
- **SSRF:** no caller-supplied URL is fetched anywhere in this change.
- **SQL:** parameterized only; **idempotency:** Powertools `Idempotency-Key`
  (DynamoDB, principal-scoped) on intent, confirm and every note command.

### NFRs

- **Latency (sync APIs, p95):** list/get ≤ 300 ms; upload intent ≤ 500 ms
  (Cedar + SSM-cached policy + presign); confirm ≤ 1.5 s (S3 HEAD + copy + one
  small transaction); note create/delete ≤ 300 ms; status query ≤ 1 s (one
  product-ordering `get_order` per active order — sequential, bounded by the
  project's order count — + two indexed DSQL reads). Downloads never
  transits Lambda (presigned S3), so a 25 MB file costs no API latency at all.
- **Showcase volumes:** hundreds of projects; thousands of documents/versions;
  modest note traffic — trivial for DSQL/S3; paging headers keep listings
  bounded; no hot spots (the versioning OCC retry fires only on concurrent
  same-name uploads).
- **Availability:** platform-standard multi-AZ (Lambda, DSQL, S3, EventBridge,
  SQS); Cedar failure degrades to fail-closed refusal, never to data disclosure
  or silent pass.
- **Idle-cost note:** **no service with an hourly charge is added and no new
  Lambda, queue or function is created** (D10). Marginal idle cost is S3
  storage of demo documents and at most a day of orphaned staging objects, plus
  one SSM standard parameter — all per-use or negligible. Lifecycle expiry
  bounds the garbage.

### AWS fit

Services used: API Gateway HTTP API, Lambda (existing router), Aurora DSQL, S3
(existing bucket, new prefixes), SSM Parameter Store, EventBridge custom bus +
SQS (existing), Cognito, Verified Permissions, DynamoDB (idempotency,
existing), AppSync Events (existing live mechanism). Confirmation against
AGENTS.md §7: all regional resources in **us-east-2**; **no VPC, no NAT, no
cross-Region feature, no Lambda@Edge/StackSets**; every service is
Free-plan-available and works without a VPC; no always-on or hourly-charged
compute; new IAM surface is prefix-scoped grants on the existing execution
role (cdk-nag clean at build).

### For detailed design

Questions the technical designer must answer (none may change the specs):

1. **Contracts:** exact paths and operation ids for the intent endpoint, the
   listable document-type surface (and whether it carries the restriction
   metadata the portal uses for client-side pre-checks), `documentRequirement`
   config CRUD, and `documentRequirementStatus` (query params, response shape,
   `id`/`href` conventions for a computed resource); AsyncAPI channels for the
   four events; the name-normalization rule pinned in examples (Open Questions).
2. **DDL:** the four tables per the Data-ownership sketch — exact typed
   columns, unique constraints, async indexes, migration ordering; the CHECK
   expressing "at most one of site/order"; how the header find-or-create + OCC
   retry interacts with DSQL serialization errors.
3. **Idempotency scoping:** principal-scoped key semantics for intent vs
   confirm vs note commands; what the stored original result is for each.
4. **S3 details:** staging/final key formats, presign condition set
   (`Content-Type`; note `content-length-range` is a POST-object-policy
   feature and cannot ride a presigned PUT — the size bound is enforced at
   intent + confirm HEAD), copy-then-delete ordering vs
   lifecycle backstop, `response-content-disposition` encoding of arbitrary
   file names, MIME re-validation at confirm (stored `Content-Type` vs sniffed
   type — which wins when they disagree).
5. **Policy cache:** SSM parameter schema, TTL implementation and what happens
   on `GetParameter` failure (fail closed on uploads, or serve last-known?
   — must not violate the spec's rejection scenarios).
6. **Read-forward:** batching and error mapping for the product-ordering call
   in the status query (503 mapping; cancelled-order filter per Open
   Questions); optional short-lived cache.
7. **IAM/CDK:** the extended bucket grants, lifecycle rule, SSM parameter
   seeding, cdk-nag acknowledgements — additive deltas to
   `project-management-stack` only (parallel-wave safe).
8. **Error model:** TMF `Error` codes/reasons for each rejection (size, type,
   scope ownership, unknown type, non-author delete, fail-closed).
9. **Portal:** upload-dialog state machine (intent/PUT/confirm legs and their
   failure surfacing), version-history drawer, gap-indicator components
   (icon + label, never color alone), notes panels, AppSync channel wiring and
   cache patching; `data-testid` hooks for Playwright.
10. **Tests:** durable-free unit/contract/integration mapping for the 24 spec
    scenarios, including the concurrency test for same-name version races and
    the fail-closed policy test.

## Detailed design

*(owned by the technical designer — filled incrementally; see git/board m-1541)*

### Contracts

All changes are **additive** to the two existing project-management contracts
(`contracts/openapi/project-management.yaml`, `contracts/asyncapi/project-management.yaml`);
no existing path, schema or channel is touched. Parallel-wave coordination:
`add-entity-audit-trail` (#18), `add-pm-assignment-and-checklists` (#15) and
`add-appointment-flowback` (#20) also append to the OpenAPI file — board
thread m-1541 records the append-only protocol (my additions are the
Document/Note/documentRequirement paths and `Document*`/`Note*` schemas only;
`info.version` is deliberately **not** bumped here — the wave's version bump
happens at merge, so concurrent editors never race that line).

**OpenAPI — paths added** (all under `/tmf-api/projectManagement/v5`, tags
`document`, `note`, `documentRequirement`):

| Path | Operations (operationId) | Notes |
|---|---|---|
| `/document` | `GET listDocument`, `POST createDocument` | list = headers at current version, filters `customerProjectId`/`siteId`/`orderId`/`documentType`, paging + `fields=`; POST = the **confirm** leg of the presigned upload (ADR-0023), `Idempotency-Key` required |
| `/document/{id}` | `GET getDocument` | current-version metadata; TMF630 `fields=` |
| `/document/{id}/versions` | `GET listDocumentVersion` | immutable version history, version ascending, `current: true` flag |
| `/document/{id}/versions/{version}` | `GET getDocumentVersion` | one version's metadata, unchanged by later versions |
| `/document/{id}/content` | `POST getDocumentContent` | 15-minute presigned GET offer; optional `?version=` (current when absent); body never transits the API (ADR-0019/0023 precedent) |
| `/document/uploadIntent` | `POST createDocumentUploadIntent` | the **intent** leg: policy + Cedar checked first, presigned PUT for the staging key returned; `Idempotency-Key` required; 200 (offers nothing persistent) |
| `/documentType` | `GET listDocumentType` | the listable controlled vocabulary (known set + configured custom types); platform-wide, any authenticated caller, unpaged |
| `/documentUploadPolicy` | `GET getDocumentUploadPolicy` | the current `{maxFileSizeBytes, allowedMimeTypes}` for portal client-side pre-checks (canonical enforcement stays server-side); any authenticated caller |
| `/documentRequirement` | `GET listDocumentRequirement`, `POST createDocumentRequirement` | admin-scoped required-type configuration per product specification; `Idempotency-Key` on create; duplicate (spec, type) pair → 409 |
| `/documentRequirement/{id}` | `DELETE deleteDocumentRequirement` | admin-scoped; no PATCH (disable = delete; re-create with `enabled`) |
| `/documentRequirementStatus` | `GET getDocumentRequirementStatus` | the **computed, read-only** checklist gate for #15 and the portal: `?customerProjectId=<id>[&siteId=<id>]`; response shape exactly as coordinated on board m-1499/m-1526 (see Data model and Handlers) |
| `/note` | `GET listNote`, `POST createNote` | immutable notes per target (project/site/order), newest first, paging + `fields=`; create requires `Idempotency-Key`, author from the JWT |
| `/note/{id}` | `GET getNote`, `DELETE deleteNote` | DELETE 204; author-or-unrestricted-admin only, else 403 |

Naming decisions (HLD Open Questions resolved): the intent endpoint is
`POST /document/uploadIntent` (a literal segment, so it can never shadow
`/document/{id}` — the router matches literal paths before parameterised
ones); the `uploadId` is a server-generated UUIDv4 returned in the intent
result and is the only client handle to the staging object; the listable type
surface is `/documentType` (a resource list) with the restriction metadata
exposed separately at `/documentUploadPolicy` (the MIME allow-list is
platform-wide, not per type, so folding it into each type entry would
duplicate it); the computed status surface carries **no `id`/`href`** — it is
a query result, not a stored resource (same convention as
`/customerProject/{id}/jeopardySummary`), and its `href`-less shape is what
#15 consumes as-is.

**Name-normalization rule (pinned):** version matching compares names after
normalization = Unicode **NFKC**, **casefold**, strip leading/trailing
whitespace, collapse internal whitespace runs to a single space
(`"SOW-2027"` ≡ `"sow-2027"` ≡ `" SOW  -  2027 "`; `"SOW-2027"` ≠
`"SOW 2027"` — hyphen and space are distinct characters). The rule is
documented on the `Document.name` schema description and pinned by contract
examples so behavior is testable, not accidental.

**AsyncAPI — channels added** (`contracts/asyncapi/project-management.yaml`,
produced side only; no new consumed channels):

| Channel | Event `type` | Subject | `data.event` body |
|---|---|---|---|
| `documentCreate` | `galaxy.project-management.DocumentCreateEvent` | document id | full `Document` resource (referenced from the OpenAPI contract) |
| `documentVersionCreate` | `galaxy.project-management.DocumentVersionCreateEvent` | document id | `{id, version, documentType, customerProjectId}` (the scenario requires id + version; the extra fields let the portal bridge patch without a read-back) |
| `noteCreate` | `galaxy.project-management.NoteCreateEvent` | note id | full `Note` resource |
| `noteDelete` | `galaxy.project-management.NoteDeleteEvent` | note id | `{id}` |

Envelope invariants unchanged (platform CloudEvents 1.0 contract in
`event-hub.yaml`): `source=urn:galaxy:project-management`, `correlationid`
always present, `orderid` present exactly when the document/note is order-tied,
`data.eventId` = envelope `id` = the `project_outbox` row id, outbox row
committed in the same DSQL transaction as the change, consumers dedupe on
`data.eventId`. Four `send` operations (`publishDocumentCreate`,
`publishDocumentVersionCreate`, `publishNoteCreate`, `publishNoteDelete`) are
added with the component M2M security scheme. The contract's
"emits exactly seven event types" line is amended to eleven (the only
non-append edit; #18 publishes no events — board m-1496 — so this file has a
single editor).

**Versioning:** both contracts stay at `info.version: 1.1.0` in this change's
edits; the wave merge bumps once. Generated clients (`packages/api-clients`)
regenerate from the merged file — the additions are purely new operations and
schemas, so no existing client call site can break.

### Data model

Four new tables in the component's own DSQL database, all DSQL-rule-conformant
(§8.4 + `galaxy-dsql`): UUID primary keys with `gen_random_uuid()` defaults,
typed columns for everything filtered, joined or sorted (no indexed `jsonb` —
in fact no `jsonb` at all in this change), `text` + `CHECK` for enums
(no `CREATE TYPE`), `CREATE INDEX ASYNC` for every secondary index, one DDL
statement per migration file. Migration files continue the component's
numbering in `services/project-management/migrations/` — **numbers are
allocated by the factory, not chosen here**: board m-1530 records that four
parallel-wave changes write to this shared directory and asks the factory to
allocate disjoint ranges (#16 suggested 0029–0049); the build task must use
the factory's allocation and the `schema_migrations` ledger enforces order.
Migration order within this change: `project_document` → its indexes →
`project_document_version` → its index → `project_document_requirement` → its
index → `project_note` → its indexes (parents before children; no `TRUNCATE`,
no temp tables, no extensions).

```sql
-- project_document — the versioning header (HLD D2, refined below).
CREATE TABLE project_document (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name                text NOT NULL,              -- display name as supplied
  name_key            text NOT NULL,              -- normalized matching key (see Contracts)
  document_type       text NOT NULL,              -- vocabulary enforced in the domain, not a CHECK
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  order_id            uuid,
  scope_key           text NOT NULL,              -- 'project' | 'site:<uuid>' | 'order:<uuid>'
  current_version     integer NOT NULL DEFAULT 0 CHECK (current_version >= 0),
  created_by          text NOT NULL,              -- verified JWT sub, never client input
  created_at          timestamptz NOT NULL DEFAULT now(),
  last_updated        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_document_scope
    CHECK (site_id IS NULL OR order_id IS NULL),  -- at most one of site/order
  CONSTRAINT ck_project_document_scope_key
    CHECK (scope_key = 'project'
        OR (site_id IS NOT NULL AND scope_key = 'site:' || site_id::text)
        OR (order_id IS NOT NULL AND scope_key = 'order:' || order_id::text))
);
CREATE UNIQUE INDEX ASYNC project_document_identity_idx
  ON project_document (name_key, document_type, customer_project_id, scope_key);
CREATE INDEX ASYNC project_document_project_idx ON project_document (customer_project_id);
CREATE INDEX ASYNC project_document_site_idx    ON project_document (site_id);
CREATE INDEX ASYNC project_document_order_idx   ON project_document (order_id);
CREATE INDEX ASYNC project_document_type_idx    ON project_document (document_type);
```

**Why `scope_key`:** unique indexes treat NULLs as distinct in PostgreSQL (and
DSQL follows), so `UNIQUE (name_key, document_type, customer_project_id,
site_id, order_id)` would **never** collide for project-scope documents (both
scope columns NULL) — the exact case the versioning invariant must catch. An
application-computed `scope_key` (deterministically derived from the scope
triple, CHECK-constrained above so it cannot drift) puts the full identity in
one non-null unique key; the loser of a concurrent same-identity insert takes
the unique violation and becomes version N+1 on retry. The HLD's
Data-ownership sketch is refined this way (no behavior change — the spec's
"can never create a second document" holds by construction).

```sql
-- project_document_version — immutable version rows (never UPDATEd).
CREATE TABLE project_document_version (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  document_id uuid NOT NULL REFERENCES project_document(id),
  version     integer NOT NULL CHECK (version >= 1),
  file_name   text NOT NULL,          -- stored file name, applied at presign
  s3_key      text NOT NULL,          -- immutable final key
  mime_type   text NOT NULL,          -- the STORED (HEAD-verified) type
  size_bytes  bigint NOT NULL CHECK (size_bytes >= 0),
  author      text NOT NULL,          -- verified JWT sub of the confirming request
  created_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_document_version UNIQUE (document_id, version)
);
CREATE INDEX ASYNC project_document_version_document_idx
  ON project_document_version (document_id, version);
```

The `UNIQUE (document_id, version)` constraint is the second layer of the
versioning invariant: even if a buggy retry computed the same `current_version`
twice, the duplicate version insert fails instead of silently overwriting.

```sql
-- project_document_requirement — configuration, keyed to product specs (D5).
CREATE TABLE project_document_requirement (
  id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  product_specification_ref text NOT NULL,
  document_type            text NOT NULL,
  enabled                  boolean NOT NULL DEFAULT TRUE,
  created_at               timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_project_document_requirement UNIQUE (product_specification_ref, document_type)
);
CREATE INDEX ASYNC project_document_requirement_spec_idx
  ON project_document_requirement (product_specification_ref);
```

No FK on `product_specification_ref` — product specifications live in
`service-catalog`/`product-catalog` (another component); the ref is validated
loosely at create (non-empty, pattern) and resolved read-forward at status
time (unknown refs simply never match a delivered spec). `enabled` allows
disabling a requirement without deleting the row; the API exposes
list/create/delete (disable = delete, or `enabled: false` at create).

```sql
-- project_note — immutable notes (D6).
CREATE TABLE project_note (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  text                text NOT NULL CHECK (char_length(text) BETWEEN 1 AND 4000),
  customer_project_id uuid NOT NULL REFERENCES project_customer_project(id),
  site_id             uuid REFERENCES project_site(id),
  order_id            uuid,
  author              text NOT NULL,              -- verified JWT sub, never client input
  created_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_project_note_scope CHECK (site_id IS NULL OR order_id IS NULL)
);
CREATE INDEX ASYNC project_note_project_created_idx
  ON project_note (customer_project_id, created_at DESC);
CREATE INDEX ASYNC project_note_site_idx    ON project_note (site_id);
CREATE INDEX ASYNC project_note_order_idx   ON project_note (order_id);
```

`created_at DESC` in the composite index serves the newest-first list without
a sort; the note-text length cap (4000 characters) is enforced by the CHECK
and mirrored in the contract (`NoteCreate.text` maxLength).

**Outbox rows.** The confirm transaction and each note command write one
`project_outbox` row (existing table, existing sweeper) in the **same DSQL
transaction** as the change (D8): `aggregate_id` = document/note id,
`event_type` = `DocumentCreateEvent` | `DocumentVersionCreateEvent` |
`NoteCreateEvent` | `NoteDeleteEvent`, `payload` = the full TMF event body
(the `data.event` resource — no file bytes, no S3 URLs, no secrets ever enter
the payload). Because the payload carries user-controlled content, it passes
the platform guard `galaxy_common.secrets.assert_no_secrets` (fail-closed)
before the row is written; a secret-pattern match rolls the transaction back
and the document/note create handlers map the guard's `SecretLeakError` to a
clean 400 `SecretPatternContent` (Error model; board m-2245) — the guard
itself is unchanged. Rejected operations write no row (the transaction never
commits). `orderid` travels as an outbox-row-level extension field where the
resource is order-tied, per the delivered event shape.

**DynamoDB.** No new DynamoDB tables. Idempotency for intent/confirm/note
commands uses the existing shared `galaxy-idempotency` table through
`galaxy_common.idempotency.IdempotencyGateway` (principal-scoped keys,
five-verb grant already on the router role — board lesson m-0015/m-0928).
Callback correlation: **none** — this change has no callback endpoints
(ADR-0029 sync-only; the hub is not involved on the upload path).

**OCC hot spots and retry strategy.** The only OCC hot spot is the document
header find-or-create under concurrent same-name+type+scope uploads:
transaction = `SELECT` header (or attempt `INSERT` with the unique identity
key) → `UPDATE ... SET current_version = current_version + 1, last_updated =
now() WHERE id = %s AND current_version = %s` (conditional, OCC-checked) →
`INSERT` version row → outbox row. All inside `galaxy_common.db.transaction()`
which retries the **whole transaction** on `SQLSTATE 40001` / DSQL `OC000`
with jittered exponential backoff, ≤ 5 attempts; a unique-violation on the
header insert is caught as "header exists" and the retry path re-selects it
(the loser becomes version N+1 — the spec's concurrency guarantee). Note
creates have no contention (insert-only, natural ids). Status queries are
read-only single-statement reads — no OCC. Transactions stay small and short
(no S3 call inside a transaction boundary except the copy-then-write ordering
below).

### Workflows

**Not applicable — this component runs no durable executions.** project-management
is plain event-driven Lambdas behind the existing API router (AGENTS.md §2.2:
the one-durable-execution-per-plan-item rule belongs to `orchestration`; the
HLD Non-Goals record that no plan-item machinery lives here, and D10 adds no
new Lambdas). Consequently: no named steps, no `wait_for_callback` /
wait-for-condition polling, no per-step retry policies, no saga compensation
steps, no PONR, no jeopardy timers, no 1-year rollover guard and no
invocation-type/qualified-alias decisions apply — the HLD's Workflows-shaped
questions resolve to "no durable functions in this change", and the
`galaxy-durable-functions` SDK is not touched. The four flows that look
workflow-shaped are ordinary request-scoped code:

1. **Upload intent/confirm** — synchronous request handlers (Handlers below);
   the only long-running leg is the browser→S3 PUT, which is client-mediated
   and needs no server-side wait (ADR-0023). A confirm that arrives after the
   staging object lapsed is a plain 400 (re-intent), not a timeout.
2. **Note create/delete** — single-transaction handlers.
3. **documentRequirementStatus** — synchronous read-time computation.
4. **Event publication** — after-commit publish via the existing outbox
   sweeper (the only asynchronous machinery, and it is delivered/reused).

The nearest analogue to a "state machine" in this change is the **document
version lifecycle** (header `current_version` monotonic; version rows
immutable) and the **requirement-status evaluation rule**, both specified
under Handlers and Data model.

All handlers are routes on the **existing** project-management API router
Lambda (D10) — new path handlers in the same module layout as the delivered
`reads.py` / `writes.py` / `appointments.py` / `reports.py` split (documents
and notes get their own `documents.py` / `notes.py` domain modules; the
router stays thin: parse → authorize → domain service → map). AuthN is the
Cognito JWT (handler-side validation, delivered pattern); AuthZ is
`galaxy_common.policy.authorize` with the delivered `readProjectData` /
`manageProjectData` actions, **fail closed** (policy service unavailable →
TMF-shaped 503 `PolicyServiceUnavailable`, never access, nothing stored, no
presigned URL issued — D7).

**`createDocumentUploadIntent` — `POST /document/uploadIntent`**
(managed command; `Idempotency-Key` required, gateway `galaxy_common.idempotency.IdempotencyGateway`,
principal-scoped; the stored original result is the intent body — re-playing
returns the same `uploadId`/`uploadUrl`; a failed intent does not consume its
key). Order of operations, each gating the next:
1. Parse (closed Pydantic model `DocumentUploadIntentCreate`); validate
   `documentType` against the policy vocabulary (unknown → 400
   `UnknownDocumentType`), scope shape (site/order at most one), name
   non-empty.
2. Load the project + the named site/order from the component's own
   projections (`project_customer_project`, `project_site`, order links) and
   verify belong-to (404 unknown project; 400 `ScopeTargetNotInProject`).
3. `manageProjectData` decision on the project's customer (fail closed).
4. Read the policy (SSM, ≤30 s in-memory TTL — Configuration): declared
   `sizeBytes` > `maxFileSizeBytes` → 400 `FileTooLarge` (message names the
   limit); declared `mimeType` not on the allow-list → 400
   `UnsupportedMimeType`. Nothing touched in S3 before this point.
5. Generate `uploadId` (UUIDv4) and the staging key
   `project-documents-staging/{projectId}/{uploadId}` (server-generated from
   validated UUIDs only — no caller-supplied path component ever reaches S3);
   presign a PUT (15-minute expiry) with `Content-Type` pinned to the declared
   MIME (a presigned PUT cannot carry a `content-length-range` condition —
   that is a POST-object-policy feature; the size bound is enforced at intent
   via the declared `sizeBytes` and at confirm via the stored object's HEAD);
   return
   `DocumentUploadIntentResult {uploadId, uploadUrl, uploadMethod: PUT,
   expiresAt}`. **Events emitted: none** (an intent stores nothing).

**`createDocument` (confirm) — `POST /document`** (managed command;
`Idempotency-Key` required; the stored original result is the 201 `Document`
body — a duplicate confirm returns it and creates no second version).
1. Parse `DocumentCreate {uploadId, name, documentType, description?,
   customerProjectId, siteId?, orderId?, mimeType, sizeBytes, fileName}`
   (closed). Re-run scope/vocabulary validation (cheap, local).
2. Cedar `manageProjectData` (fail closed) — before any S3 call.
3. S3 `HEAD` the staging object: missing → 400 `UploadNotFound` (message:
   re-request an intent); actual size > max → 400 `FileTooLarge`; stored
   `Content-Type` not on the allow-list → 400 `UnsupportedMimeType`; declared
   vs stored MIME mismatch → 400 `InvalidInput` (the pinned `Content-Type`
   makes this near-impossible; the check is defense in depth — the **stored**
   type always wins over the declared one, per HLD question 4).
4. **One DSQL transaction** (`galaxy_common.db.transaction()`, OCC retry):
   find-or-create the header by `(name_key, document_type,
   customer_project_id, scope_key)` — `name_key` = the pinned normalization
   (NFKC → casefold → trim → collapse whitespace); on unique violation or
   existing header, `UPDATE ... SET current_version = current_version + 1,
   last_updated = now() WHERE id = %s AND current_version = %s` (conditional;
   the OCC retry re-runs the whole transaction — the concurrency loser becomes
   version N+1); `INSERT` the immutable `project_document_version` row
   (`version = current_version`, `s3_key` = final key
   `project-documents/{projectId}/{documentId}/v{n}`, stored mime/size,
   file_name, author = JWT sub); write the `project_outbox` row
   (`DocumentCreateEvent` when n = 1, else `DocumentVersionCreateEvent`;
   payload = the event body, `orderid` extension when order-tied).
5. The staging → final **copy** runs *inside* step 4's transaction `work()`,
   after `(document_id, version)` are resolved and **before** the
   header/version/outbox row writes (board m-2241 — this is the delivered
   order; the literal "copy first, then the transaction" reading is not
   followable): the version bump is the OCC-conditional
   `UPDATE ... WHERE current_version = %s`, and a concurrent same-identity
   confirm makes the loser raise `40001`, so `galaxy_common.db.transaction`
   re-runs the whole `work()` — the copy must be re-executed with the
   recomputed version N+1, or a committed version row could reference an
   object that was never copied. The design's invariants hold unchanged: the
   object exists before any row references it, and a re-copy is an idempotent
   overwrite of the same bytes (final keys are immutable per version). A
   transaction failure still leaves an unreferenced final object (the
   accepted orphan — the next confirm of the same version overwrites it; in
   practice a fresh intent+PUT, since an `uploadId` is single-use).
   Best-effort `DELETE` of the staging object after commit (failures are
   inert — the 1-day lifecycle expiry on the staging prefix is the backstop).
6. Return 201 `Document` + `Location`. **Events: exactly one** outbox row per
   committed confirm (D8); rejected confirms publish nothing (no row exists).

**`listDocument` / `getDocument` / `listDocumentVersion` /
`getDocumentVersion` / `getDocumentContent`** (reads; `readProjectData`).
Collections: one `readProjectData` decision then row-filter by assigned
customers (delivered pattern); items: per-item decision via the document's
`customer_project_id`. `getDocumentContent`: authorize first, then presign a
15-minute GET for the version's final key with
`response-content-disposition: attachment; filename*=UTF-8''<RFC 5987
percent-encoded file name>` and `response-content-type` = stored MIME (the
delivered `reports.py` presign pattern; arbitrary file names are safe because
the encoding is server-side and the key is server-generated). Unknown
document/version → 404. **Events: none.**

**`listDocumentType` / `getDocumentUploadPolicy`** (reads; any authenticated
caller — the vocabulary and the platform restriction are not customer data).
Both read the SSM policy (cached ≤30 s); no DSQL, no S3.

**`listDocumentRequirement` / `createDocumentRequirement` /
`deleteDocumentRequirement`** (admin configuration; create/delete are managed
commands with `Idempotency-Key`). Authorization: **unrestricted admin only**
(the delivered `adminFullAccess` permit; a scoped PM gets 403 — configuration
is platform-wide, not project-scoped, so `manageProjectData`'s customer
context does not apply). Create validates `documentType` against the
vocabulary (400 `UnknownDocumentType`), rejects a duplicate
(spec-ref, type) pair with 409 `StateConflict`; delete of an unknown id → 404.
List filters: `productSpecificationRef`, `documentType`; ordered by
`product_specification_ref`, `document_type`. **Events: none** (configuration
takes effect at the next status query — the spec's immediacy scenario).

**`getDocumentRequirementStatus` — `GET /documentRequirementStatus`** (read;
`readProjectData` per item via the project's customer). Computation, in order:
1. Validate `customerProjectId` (404 unknown; 403 unassigned) and optional
   `siteId` (must belong to the project → else 400 `ScopeTargetNotInProject`).
2. **Read-forward** to product-ordering (M2M, delivered component-read
   pattern ADR-0015/#6-D3): the project's linked orders → each order's items'
   `productSpecification` refs — **one `get_order` per active order** (the
   delivered `OrderClient` has no batch endpoint; the call count is bounded by
   the project's order count — acceptable for the showcase; a batch/`fields=`
   endpoint is a recorded future optimization if the cost ever matters, board
   m-2376). Non-cancelled orders only (the pinned default for
   the HLD's open question — cancelled orders stop contributing, mirroring the
   delivered roll-up rule). Failure/timeout → **503 `UpstreamUnavailable`**
   (never an empty or false-satisfied status — fail-closed gate; #15's
   readiness gate must fail on 503, confirmed in m-1526). Optional in-memory
   cache of the read for ≤10 s keyed by project id (bounded staleness; the
   requirement config itself is **never** cached — D5 immediacy).
3. Read `project_document_requirement` rows (enabled) for those spec refs —
   read at query time, so configuration changes are immediate (spec scenario).
4. Read current-version document headers of the project (and the site, for a
   site query) by `document_type` — two indexed selects.
5. Evaluate per required type: **satisfied** = a current-version document of
   that type exists at project scope **or** (site query only) at that site's
   scope — the union reading of the spec ("at project scope or, for a site's
   status, at that site's scope"), as coordinated in m-1499. `satisfiedBy`
   names one satisfying document `{documentId, version}` (deterministic pick:
   highest `last_updated`, then id) or null. `requiredByProductSpecifications`
   lists every configured spec ref requiring the type. Aggregate `satisfied` =
   all items satisfied — **vacuously true when no required types are
   configured** (empty configuration is not a gap). `checkedAt` = computation
   timestamp. Response shape exactly as #15 consumes (m-1499/m-1526):
   `{customerProjectId, siteId?, satisfied, checkedAt, items: [...]}`.
   **Events: none** (computed, never stored — no status table, no status
   event; this change cannot alter handoff-checklist behavior).

**`createNote` — `POST /note`** (managed command; `Idempotency-Key` required;
original result = the 201 `Note`). Parse closed `NoteCreate {text,
customerProjectId, siteId?, orderId?}`; `text` non-empty, ≤ 4000 chars
(400 `InvalidInput` otherwise — spec scenario "note text is required"); scope
validation + belong-to checks exactly as documents (400
`ScopeTargetNotInProject`; 404 unknown project); Cedar `manageProjectData`
(fail closed); **one transaction**: `INSERT` the note (`author` = JWT sub,
`created_at = now()`) + outbox row (`NoteCreateEvent`, payload = the full
`Note` resource, `orderid` when order-tied). Return 201 + `Location`.
Rejected creates publish nothing.

**`listNote` / `getNote`** (reads; `readProjectData`, collection row-filter /
item per-item). List is per target (filters `customerProjectId`, `siteId`,
`orderId`), newest first (`created_at DESC, id DESC`), paged, `fields=`.
**`deleteNote` — `DELETE /note/{id}`** (managed; no `Idempotency-Key` —
delete is naturally idempotent under the gateway's duplicate rule only for
commands; a repeated DELETE of a gone note returns 404 after the first 204,
which is the honest state). Order of checks: authorize `manageProjectData`
(fail closed) → load the note (404) → **domain** check author-or-unrestricted-
admin (JWT sub equals `note.author`, or the caller holds `adminFullAccess`) →
else **403** (`Forbidden`, message: only the author or an unrestricted
administrator may delete) — spec scenario "non-author cannot delete" →
transaction: `DELETE` + outbox row (`NoteDeleteEvent`, payload `{id}`).
**Events: exactly one** per successful delete.


**No new connector, transport, mapping, simulator or external system** (HLD
Integration; the proposal confirms none is needed). The integration surface
this change adds is outbound from the existing router:

- **S3 (documents bucket, existing):** `HeadObject`, `CopyObject` (staging →
  final), `DeleteObject` (best-effort staging cleanup), `generate_presigned_url`
  for PUT (intent) and GET (content download). Role grants extended to the two
  new prefixes only (Security and IAM below). No SSRF surface: no
  caller-supplied URL is fetched anywhere; all keys are server-generated from
  validated UUIDs.
- **SSM Parameter Store:** one `GetParameter` on
  `/galaxy/<env>/project-management/document-policy` (read-only grant), cached
  ≤30 s in memory.
- **DSQL:** the four new tables via the existing connection/transaction
  helpers — no new access path.
- **Event hub (existing M2M identity):** the four new events publish through
  `galaxy_common.events.HubPublisher` exactly like the delivered seven (outbox
  row in-transaction, sweeper republishes, hub-boundary publish with the
  component's dedicated M2M token bound to `sourceComponent ==
  "project-management"`).
- **product-ordering read-forward (existing component-read pattern,
  ADR-0015/#6-D3):** one M2M `get_order` per active order per status query
  (the project's orders → item `productSpecification` refs, non-cancelled
  orders only; the delivered `OrderClient` has no batch endpoint — the call
  count is bounded by the project's order count, acceptable for the showcase;
  a batch/`fields=` endpoint is a recorded future optimization if the cost
  ever matters, board m-2376). Error mapping: 5xx/timeout → 503 `UpstreamUnavailable`; the
  M2M token's audience already includes the project-management client
  (delivered wiring — the m-1252 audience lesson: a new cross-component caller
  must be added to the callee's `GALAXY_AUTH_AUDIENCE`; **no new caller is
  introduced here**, the existing project-management M2M client is already
  wired, verified at build smoke).
- **Transport:** sync REST for every command and query (ADR-0029 — the
  deliberate §8.2 exception: interactive operations, the async leg is the
  browser→S3 transfer no queue can model; `Idempotency-Key`, one idempotent
  handler and duplicate-returns-original are kept in full). Asynchronous only
  on the event leg (outbox → bus → consumer queues → AppSync live channel).
- **Callback endpoints: none.** No HMAC/callback authentication is introduced;
  presigned S3 URLs are short-lived, single-object, condition-pinned bearer
  credentials (ADR-0023), never logged.
- **Simulator scenarios needed for tests/demos: none** — every external leg
  (S3, SSM, DSQL, hub, product-ordering) is either a first-party AWS service
  or an existing internal component; the product-ordering leg is exercised
  against the delivered product-ordering service/its test double, not a new
  simulator.


**No new agents, no new MCP tools, no AgentCore Gateway changes in this
change** (proposal: out of scope; HLD Agents and MCP). Consequences pinned
for the build:

- The `document`, `note`, `documentRequirementStatus` operations stay strictly
  TMF-conformant (closed models, TMF `Error`, paging conventions) so they
  double as future AgentCore Gateway tool surfaces **without rework** — when
  the project-status agent grows a "what documents am I missing?" capability
  (a later change), it exposes `getDocumentRequirementStatus` as a read-only
  tool: input `{customerProjectId, siteId?}`, output the status resource; the
  LLM-facing description should lead with "check which required project
  documents are missing for a customer project or one of its sites".
- No model profiles are added or referenced (no agent runs here); no BYO-model
  or LiteLLM surface is touched.
- Note text and document metadata are **never** passed to any agent in this
  change (HLD Security): user-generated content stays out of the agent loop
  entirely until a future change designs that deliberately.
- Guardrails/evals: none to design (no agent); the eval obligation of
  `ai-agents` is untouched by this change.


All Project Portal (`apps/project-portal`); **no Studio changes** (the
proposal defers any configuration screen). Strictly additive routes and
components; data access only through generated clients from
`packages/api-clients` + TanStack Query; tokens in memory only (never
`localStorage`); WCAG 2.2 AA.

**Routes and screens (additive):**

| Route | Screen | Spec scenarios served |
|---|---|---|
| `/projects/:projectId/documents` | Documents area: list (name, type, scope, current version, author, upload date) with type + scope filters (`documentType`, `siteId`/`orderId` via the list filters), an **Upload** action, and a required-document **gap indicator** banner fed by `getDocumentRequirementStatus` | attach project document; rejected upload shows the reason; filter by type; missing required type flagged |
| `/projects/:projectId/documents/:documentId` | Document detail: metadata, **version-history drawer** (listDocumentVersion, oldest first, current marked), per-version **Download** (getDocumentContent → open the presigned URL) | version history + previous-version download |
| `/projects/:projectId/sites/:siteId` (site detail page — **not yet delivered** in the portal shell; mount point reserved) + site list rows | Site notes panel + per-site gap indicator badge (satisfied / missing count, icon + label) | per-site gap indicator; note added on a site |
| Order detail (order detail page — **not yet delivered**; mount point reserved) | Order notes panel | notes on an order |
| Project Overview (existing page) | Project-level notes panel + project gap indicator | notes on a project |

> **Shell reconciliation (board m-2249):** the delivered portal shell (the
> pm-assignment scaffold) has no site or order detail pages — its routes are
> queue, follow-ups, oversight, overdue and project detail. The design's
> "(existing page)" references for site/order were inaccurate. Resolution:
> `NotesPanel` and `GapIndicator` are built **target-generic** (project |
> site | order) and component-tested for all three targets; the project-level
> panels mount on the project Overview and the documents area as delivered.
> Mounting the site/order panels is a one-line addition per page when those
> pages land in a later change — no component or contract work is re-opened
> here.

**Upload dialog state machine** (one "Upload" action, three legs — HLD risk
"The two-step upload protocol"): selecting type + scope (project | site |
order) and picking the file opens the dialog; legs map to UI states:
1. *client pre-check* (optional, from `getDocumentUploadPolicy`: size and MIME
   checked before any network call — friendly, **not** the enforcement);
2. **intent** (`createDocumentUploadIntent`) — spinner; on 400 the dialog
   shows the TMF `Error` `message` verbatim (e.g. the 25 MB limit, the
   disallowed type) with the reason code as `data-testid`, and **the document
   is not listed**; on Cedar 403/503 the access-refused message;
3. **PUT** the bytes to `uploadUrl` (`Content-Type` must match the pinned
   type; a 4xx/5xx from S3 surfaces as "upload failed — please retry");
4. **confirm** (`createDocument`, same `Idempotency-Key` retry semantics) —
   on success the dialog closes and the documents list invalidates/refetches
   (the list shows the new row; a version bump updates the version badge);
   on 400 the reason shows and nothing is listed.
Every leg is retryable; a failed leg never leaves a half-listed document
(the server stored nothing — spec: "SHALL NOT list the document").

**Components (from `packages/ui-kit`):** `DataTable` (documents list, AG Grid
wrapper), `StatusBadge` for the gap indicator and version badges,
`EmptyState` ("No documents attached yet"), `ErrorState` (with retry +
correlation id), `ConfirmAction` for note delete (author-or-admin),
`SchemaForm`-free custom form for the upload dialog (file input + two
selects), `AgentChatPanel` untouched. **Status is never conveyed by color
alone** (galaxy-ui rule): the gap indicator pairs icon + label
("SOW ✓ satisfied" / "signedHandoffForm ✗ missing") with tone color
(green/red) — spec: "missing types clearly distinguished".

**Live updates (AppSync Events, existing mechanism):** the portal's existing
`/projects/{projectId}` channel bridge consumes the four new events (via its
per-consumer SQS delivery, delivered pattern) and patches cache on arrival:
`DocumentCreateEvent` → prepend to the documents list;
`DocumentVersionCreateEvent` → bump the version badge + invalidate that
document's versions query; `NoteCreateEvent` / `NoteDeleteEvent` → patch the
matching notes panel (by `customerProjectId`/`siteId`/`orderId` target in the
payload). "Note appears live to another viewer within a few seconds without a
page reload" is this path; the ≥30 s refetch fallback stays. Disconnect →
stale banner (delivered behavior).

**Authorization in the UI:** mirrors the API (never the only enforcement):
unassigned-customer documents/notes are unreachable — a direct navigation to
another customer's document id renders the access-refused state from the API's
403 (spec: "portal shows an access-refused message and no document metadata
or content is displayed"); the Upload action and the note composer are shown
only when the API's 403/decision surface allows (the UI hides affordances;
the server decides).

**States per view:** loading skeleton, empty, error (retry + correlation id)
and permission-denied for every new surface (galaxy-ui quality bar).

**Test hooks (`data-testid`, stable):** `documents-table`,
`document-row-<id>`, `documents-filter-type`, `documents-upload-button`,
`upload-dialog`, `upload-intent-error`, `upload-put-error`,
`upload-confirm-error`, `document-versions-drawer`,
`document-download-v<n>`, `gap-indicator-project`, `gap-indicator-<siteId>`,
`gap-item-<documentType>` (with `data-state="satisfied|missing"`),
`notes-panel-<target>`, `note-composer`, `note-add-button`,
`note-delete-<id>`, `note-row-<id>`, `live-stale-banner`.


**Threat-model inputs** (the security reviewer's starting map; trust
boundaries and mitigations per HLD Security, made concrete):

- **Trust boundaries:** browser ↔ API (Cognito JWT + Cedar); browser ↔ S3
  (presigned, condition-pinned — the only direct client→storage edge);
  service ↔ S3/SSM/DSQL/hub/product-ordering (IAM + M2M).
- **AuthN/AuthZ:** `readProjectData` for every read and download (collections
  decided once + row-filtered; items per-item), `manageProjectData` for
  intent/confirm/note create/delete and requirement create/delete
  (**unrestricted admin only** for requirement config — platform-wide data,
  no customer context); `adminFullAccess` traverses; the policy service
  **fails closed** — unavailable → TMF-shaped 503 `PolicyServiceUnavailable`
  (or 403 per the delivered deny mapping), and **no presigned URL is ever
  issued before the decision** (spec: "policy decision unavailable fails
  closed"). Note delete adds the in-domain author-or-admin check *after* the
  Cedar decision (403 otherwise).
- **Input validation:** closed Pydantic models at every boundary; MIME/size
  checked at intent **and** re-checked against the stored object at confirm
  (declared values never trusted; stored type wins); `documentType` validated
  against the configured vocabulary; site/order belong-to validated against
  the project's own projections (400 otherwise); note text non-empty and
  ≤ 4000 chars; S3 keys server-generated from validated UUIDs — no
  caller-supplied path component ever reaches S3; `uploadId` is an opaque
  server-issued UUIDv4. **No server-side `uploadId`→principal binding
  exists** (threat model TM-1, board m-1762): the confirm leg derives the
  staging key from the request's `(customerProjectId, uploadId)` and HEADs
  it. Containment is exactly these three mechanisms — (1) the `uploadId` is
  an unguessable UUIDv4 issued only through an authorized intent; (2) the
  confirmer must hold `manageProjectData` on the same project (a different
  customer's PM is refused before any S3 call); (3) the presigned PUT's
  pinned `Content-Type` cannot be altered by whoever holds
  the URL — and a lying size is caught by the confirm HEAD check — so exploitation requires already leaking a live PUT URL to a
  co-authorized colleague of the same project (threat T-E3/T-S4 class; the
  object is unpublished staging garbage either way, 1-day lifecycle GC).
  Option (a) from the threat model (record `{uploadId → principal,
  projectId, issuedAt}` at intent and verify at confirm) was considered and
  rejected as disproportionate for a showcase — this wording is the pinned
  resolution (board m-1762).
- **Presigned credentials:** PUT — 15-minute expiry, one exact staging key,
  `Content-Type` pinned via the signature (a presigned PUT cannot carry
  `content-length-range` — that is a POST-object-policy feature; the size bound
  is enforced at intent via the declared `sizeBytes` and at confirm via the
  stored object's HEAD, so a lying client is still rejected); GET — 15-minute
  expiry, one version object,
  `response-content-disposition`/`response-content-type` overrides (filename
  RFC 5987-encoded server-side). URLs are bearer credentials for one object:
  never logged, never in event payloads, never in step results (no steps
  exist here).
- **Secrets:** **none new.** No secret is read, stored or referenced by this
  change; the SSM parameter is non-secret configuration (the policy contains
  no credentials). Document **content** is the classification driver: signed
  SOWs/MSAs/permits are confidential enterprise artifacts — the bucket keeps
  SSE (AWS-managed key), public access blocked, TLS-only bucket policy
  (delivered), and the new prefixes inherit it. Metadata carries pseudonymous
  user identifiers (author, JWT sub) — handled like the rest of project data.
  Note text is user content: rendered escaped (no HTML), never interpreted,
  never sent to any agent in this change.
- **SSRF:** no caller-supplied URL is fetched anywhere; the only outbound
  URLs are server-generated presigned S3 URLs and the fixed product-ordering
  endpoint.
- **SQL:** parameterized only (no f-strings/concatenation — §8.4).
- **Idempotency:** Powertools/`IdempotencyGateway` (existing shared
  `galaxy-idempotency` DynamoDB table, principal-scoped) on intent, confirm,
  requirement create and note create; the router role's five-verb grant is
  already in place (m-0928 lesson) — no new verbs, no new table.

**IAM/CDK deltas (additive to `project-management-stack` only; parallel-wave
safe, per HLD Migration Plan step 2 and board m-1541):**

1. **Documents-bucket grants on the existing router execution role** (no new
   role, no new function): extend to `project-documents/*` (`s3:GetObject`,
   `s3:PutObject`, `s3:DeleteObject` — staging cleanup) and
   `project-documents-staging/*` (`s3:GetObject`, `s3:PutObject`,
   `s3:DeleteObject`, `s3:ListBucket` with
   the prefix condition). There is **no `s3:CopyObject` IAM action** — a
   CopyObject operation is authorized by `s3:GetObject` on the source +
   `s3:PutObject` on the destination, which the Get/Put grants on both
   prefixes cover exactly (staging→final = Get on staging + Put on finals);
   a literal `s3:CopyObject` entry would be a dead policy entry (board
   m-2333). The delivered `project-reports/*` grant is untouched.
2. **One S3 lifecycle rule** on the bucket: expire objects under
   `project-documents-staging/` after 1 day (the orphan backstop; the
   `project-documents/` and `project-reports/` prefixes are excluded).
3. **SSM parameter** `/galaxy/<env>/project-management/document-policy`
   (String, seeded with defaults — Configuration below) + a read-only
   `ssm:GetParameter` grant scoped to that exact ARN.
4. **No new Lambda, queue, topic, bucket, table or hourly-charged service**
   (D10); idle cost unchanged (HLD NFRs). cdk-nag: the bucket's existing
   acknowledgements (S1 access logs off, prefix-wildcard grant) are extended
   verbatim to the two new prefixes with the same rationale text — the
   reviewer sees additive `Validations.of(...).acknowledge(...)` entries only.
5. **Callback authentication: none exists** (no callback endpoints in this
   change — ADR-0029); nothing to authenticate inbound beyond the Cognito JWT.


**One SSM parameter — the deploy-free upload policy (D4/ADR-0023):**

- **Name:** `/galaxy/<env>/project-management/document-policy` (String,
  seeded by CDK with the defaults below; operations edit it in place or via
  CLI — no deployment, per the spec's "changeable without a deployment"
  scenario).
- **Schema (JSON, closed):**

```json
{
  "maxFileSizeBytes": 26214400,
  "allowedMimeTypes": [
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "image/png",
    "image/jpeg",
    "text/plain",
    "text/csv"
  ],
  "customDocumentTypes": []
}
```

  Defaults per the proposal: the known type set (`sow`, `bom`, `msa`,
  `handoffForm`, `permit`) is **code-level** (shipped constants, not
  configuration — the spec names them as the minimum known set);
  `customDocumentTypes` extends the vocabulary (each entry validated
  non-empty, kebab/camel-case pattern, unique); `maxFileSizeBytes` = 25 MB;
  `allowedMimeTypes` covers common office, image and PDF types. The effective
  vocabulary = known set ∪ `customDocumentTypes`.
- **Read path and TTL:** one in-process cache per Lambda execution environment
  with a **30-second TTL** (monotonic clock inside the handler module — no
  durable-step concerns, plain Lambdas). `GET /documentUploadPolicy` and the
  intent/confirm handlers read through the same cached reader.
- **`GetParameter` failure behavior (HLD question 5 — pinned):** serve the
  **last-known-good** policy if the cache holds one (any age — a stale
  restriction is still a restriction; this never widens what operations
  configured within the last change, and the staleness window is bounded by
  traffic). **Tightening caveat (threat model TM-3, board m-1764):** the
  last-known-good rule holds for *loosening* but not for *tightening* — if
  operations remove a MIME type after an incident while SSM is unavailable,
  warm environments keep serving the stale allow-list beyond the advertised
  ≤30 s TTL, so an SSM outage can delay a restriction rollout; operators must
  know this boundary (the same caveat is to be recorded in ADR-0023 ›
  Consequences — routed to solution-architect, whose enforced write scope
  owns `docs/adr/*`). On a **cold environment with no cache and a failed
  read**, reject upload operations with TMF `503` (`PolicyUnavailable`) —
  **fail closed, never fail open**: an unvalidated upload is never accepted,
  and the spec's rejection scenarios (size/type violations → 400, nothing
  stored) are untouched because validation always runs against *some* policy.
  The policy read endpoint returns 503 in the same condition. Cedar
  availability is a separate, always-fail-closed path (Security and IAM) — a
  policy failure never substitutes for it.
- **Validation of the parameter itself:** the reader parses with a closed
  Pydantic model; a malformed parameter is treated as a read failure (same
  path as above) and logged — a typo in JSON cannot widen restrictions.

**Environment variables:** none new. The router already carries the documents
bucket name and the SSM parameter prefix derives from the existing
`GALAXY_ENV`-style env (delivered pattern); the two new S3 prefixes are
module constants (server-generated key layouts are code, not configuration —
changing them would orphan stored objects).

**Feature flags:** none. The change is purely additive; there is no behavior
to toggle (rollback = revert the additive CDK deltas + migration, per the
HLD Migration Plan step 6).


Every failure is a TMF `Error` body (`code` = the HTTP status as a string,
`reason` non-empty machine-readable, `message` human-readable naming the
offending field/limit, `status`, optional `referenceError`/`@type`) — the
delivered `components/responses` vocabulary extended with the reasons below
(`code` stays the status string, consistent with the existing file):

| HTTP | `reason` | Raised when | Spec anchor |
|---|---|---|---|
| 400 | `InvalidInput` | missing/empty required field (note text, name, documentType, mimeType, sizeBytes, fileName), unknown `fields=` attribute, malformed payload, declared-vs-stored MIME mismatch at confirm, bad `version` query | note-text-required, missing-type |
| 400 | `FileTooLarge` | declared size > `maxFileSizeBytes` at intent, or **actual** size > max at confirm (message names the limit, e.g. "file exceeds the configured maximum of 26214400 bytes") | oversized file rejected |
| 400 | `UnsupportedMimeType` | declared MIME at intent or stored MIME at confirm not on the allow-list (message names the type) | disallowed type rejected |
| 400 | `UnknownDocumentType` | `documentType` missing from the effective vocabulary (message names the invalid type) | unknown/missing type rejected |
| 400 | `ScopeTargetNotInProject` | `siteId`/`orderId` does not belong to the named project (documents and notes; intent, confirm and status query) | site of another project; order of another customer |
| 400 | `UploadNotFound` | confirm references an unknown/expired `uploadId` (staging object gone — message: re-request an intent) | (protocol hygiene) |
| 400 | `SecretPatternContent` | user-controlled content (note `text`; document `name`/`description`/`fileName`) matches the platform outbox secret-guard pattern (`galaxy_common.secrets.assert_no_secrets`, fail-closed) — the transaction rolls back, nothing is stored and no event is published; the document/note create handlers map the guard's `SecretLeakError` to this clean 400 instead of letting it surface as a 500 (board m-2245 — the guard is unchanged; only the status mapping is local to the handlers) | (protocol hygiene; guard behaviour pinned) |
| 401 | `Unauthorized` | missing/expired/malformed token (delivered) | unauthenticated refused |
| 403 | `Forbidden` | Cedar denial (unassigned customer), policy service unavailable (delivered deny mapping), non-author note delete (message: only the author or an unrestricted administrator may delete), non-admin requirement config | unassigned-customer document/note refused; non-author delete; fails closed |
| 404 | `NotFound` | unknown document/version/note/requirement id, unknown project, unknown site in a status query's path… (site-in-status is 400 `ScopeTargetNotInProject` — belong-to, not existence) | missing document 404 |
| 409 | `StateConflict` | duplicate `(productSpecificationRef, documentType)` requirement create | (config hygiene) |
| 500 | `InternalServerError` | unexpected faults (delivered mapping; message never contains secrets/PII) | — |
| 503 | `PolicyServiceUnavailable` | Cedar unavailable — **fail closed** (delivered reason, reused verbatim) | policy decision unavailable fails closed |
| 503 | `UpstreamUnavailable` | product-ordering read-forward failed/timed out in `getDocumentRequirementStatus` — **never** an empty/false-satisfied status | (fail-closed gate; #15 m-1526) |
| 503 | `PolicyUnavailable` | SSM policy unreadable on a cold environment (no last-known-good) — upload operations refuse; **never** accept an unvalidated upload | configuration-change scenario's complement |

**Downstream error mapping.** S3 `HeadObject` 404 at confirm → `UploadNotFound`
(400 — the uploadId is client input, not a resource URL); S3 presign/copy
faults → 500 `InternalServerError` (no partial state: the transaction has not
committed, or rolls back); product-ordering 4xx on the read-forward (e.g.
unknown project) → mapped to the local semantics first (404 `NotFound` for an
unknown project; anything else unexpected → 503 `UpstreamUnavailable` — a
gate that cannot be computed is never reported as satisfied); hub publish is
post-commit and never alters the response (the outbox sweeper republishes —
delivery is at-least-once, consumers dedupe). DSQL OCC exhaustion (5 retries)
→ 500 `InternalServerError` with the correlation id for support; the unique
constraint path (concurrent same-identity upload) is **not** an error — it is
the retry-into-version-N+1 path.

**No error leaks:** messages never contain S3 keys beyond the caller's own
uploadId context, presigned URLs, Cedar internals or stack traces; the
correlation id is always in the response header and logs for support. The
`SecretPatternContent` message names the offending **field only** — it never
echoes the offending value (the guard's pattern match is not disclosed
either, so the error cannot be used to probe the secret-pattern list).


Every scenario of both spec deltas (project-management and project-portal)
maps to at least one automated test in the factory's traceability matrix
(`factory/test-report.md`); the design pins the hooks the tests need:

**Levels and tools (galaxy-testing):** unit (pytest, in-memory fakes for
S3/SSM/hub/policy/upstream — `galaxy_common.testing` already provides fake
publishers), contract (Schemathesis against the OpenAPI file — the new
operations must pass generated-input fuzzing on the closed models),
integration (local PostgreSQL container for the DSQL subset + moto for S3/SSM
+ the dev DSQL cluster for cloud runs), Playwright e2e for the portal flows,
**no durable-workflow tests** (no durable executions — Workflows).

**Seed data the tests need:**

- One customer project `proj-1` (customer `c-1`) with sites `site-a`/`site-b`
  and two linked orders (one cancelled, for the required-type union filter);
  a second project `proj-2` (customer `c-2`) with `site-x` and an order —
  the belong-to rejection scenarios; PMs `pm-1` (assigned `c-1` only) and
  `pm-2` (assigned `c-2` only) + an unrestricted admin — the scoping and
  non-author-delete scenarios.
- Product specification refs `ps-1` (requires `sow` + `signedHandoffForm` in
  the required-type scenarios; `permit` for the site-scope scenario; `msa`
  for the config-immediacy scenario) resolvable through the product-ordering
  test double's order items.
- **Policy parameter variants** (SSM test fixture): default (25 MB, PDF +
  office + image types); a PDF-only allow-list (the "configuration change
  takes effect" scenario flips it to include `image/png` and asserts 201
  within the TTL — the test either waits ≤30 s or injects a cache-bypass
  hook the module exposes for tests); an oversized-max variant.
- A **30 MB file fixture** (generated in-test, not committed) and an
  executable-type fixture (`application/x-msdownload`) for the rejection
  scenarios; a valid PDF fixture for the happy paths.

**The two special tests the HLD calls out (For detailed design #10):**

1. **Concurrency — same-name version race:** two confirms of the same
   name+type+scope issued concurrently (thread pool against the local DSQL /
   dev cluster) must yield **exactly one** header and versions 1+2 (or the
   idempotency/dedupe path collapsing them) — asserted via the unique
   identity index + the conditional `current_version` UPDATE; the moto-only
   run covers the handler logic with a fake store that enforces the unique
   key.
2. **Fail-closed policy:** the policy-service fake raises unavailable →
   intent/confirm/note-create all refuse (403/503 per the delivered mapping),
   **no presigned URL is issued** (assert the fake S3 received no presign
   call), nothing stored, no outbox row; and the status query's
   product-ordering double raises → 503 `UpstreamUnavailable` with `satisfied`
   never computed (the #15 gate-failure contract from m-1526).

**Simulator controls:** none — no simulator is involved (Integration). The
product-ordering leg uses the delivered service test double / its contract
stub, not a new simulator.

**Portal (Playwright):** the upload-dialog legs (intent 400 shows the reason
and lists nothing; PUT failure; confirm success bumps the version badge),
version-history drawer + previous-version download (intercept the presigned
GET), gap indicator icon+label (assert `data-state`, never color alone),
notes panel live update (seed the AppSync event into the bridge test double —
the delivered pattern) and the access-refused state on a direct navigation to
another customer's document id. All driven through the `data-testid` hooks
listed under UI.

**Event tests:** exactly-one-event assertions read the fake outbox/publisher
(`galaxy_common.testing` fake publisher): create vs version event selection,
note create/delete payloads, **zero events on every rejection path** (the
"rejected upload publishes nothing" scenario), `correlationid` populated,
`orderid` present iff order-tied.


All ten HLD questions are answered in the subsections above; none changes a
spec. Index:

1. **Contracts** (→ Contracts): intent = `POST /document/uploadIntent`
   (literal segment, never shadows `/document/{id}`); `uploadId` = server
   UUIDv4; listable types = `GET /documentType`; restriction metadata for
   portal pre-checks = separate `GET /documentUploadPolicy` (the allow-list
   is platform-wide, not per type); requirement config = `documentRequirement`
   list/create/delete (admin-scoped); status = `GET
   /documentRequirementStatus?customerProjectId&siteId` with the m-1499
   shape and **no `id`/`href`** (computed query result, jeopardySummary
   precedent); AsyncAPI = 4 produced channels + 4 send operations;
   name-normalization pinned (NFKC → casefold → trim → collapse whitespace)
   in the `Document.name` description + examples.
2. **DDL** (→ Data model): the four tables above; the "at most one of
   site/order" CHECK plus the `scope_key` refinement (unique indexes treat
   NULLs as distinct — without it the project-scope versioning invariant
   could not hold); async indexes everywhere; migration ordering parent →
   child; **numbers come from the factory's disjoint allocation** (board
   m-1530), not chosen in this document; the header find-or-create + OCC
   interaction: unique-violation → re-select → conditional
   `current_version` UPDATE inside `galaxy_common.db.transaction()`'s
   40001/OC000 retry (≤5 attempts, jittered backoff); the version-row UNIQUE
   is the second invariant layer.
3. **Idempotency scoping** (→ Handlers): principal-scoped keys (shared
   gateway, existing table/verbs); intent's stored original = the intent
   offer (same `uploadId`/URL — the PUT is single-use-safe because the key is
   pinned and the object immutable); confirm's stored original = the 201
   `Document` body; note-create's = the 201 `Note`; requirement-create's =
   the 201 `DocumentRequirement`; failed commands don't consume keys;
   delete is keyless (404-after-204 is honest state).
4. **S3 details** (→ Handlers, Security and IAM): staging
   `project-documents-staging/{projectId}/{uploadId}`, final
   `project-documents/{projectId}/{documentId}/v{n}` (immutable, bucket
   versioning OFF is fine); presign conditions = pinned `Content-Type` only —
   a presigned PUT cannot carry `content-length-range` (a POST-object-policy
   feature); the size bound is enforced at intent (declared `sizeBytes`) and
   at confirm (stored-object HEAD, confirm step 3), equivalent-or-stronger;
   **copy-then-transaction ordering**: copy
   first (idempotent overwrite of identical bytes), transaction commits the
   rows referencing the key; staging delete is best-effort post-commit with
   the 1-day lifecycle as backstop; `response-content-disposition` uses
   RFC 5987 `filename*=UTF-8''` encoding (arbitrary names safe, server-side);
   MIME disagreement at confirm: **the stored (HEAD) type wins** — declared
   values are never trusted.
5. **Policy cache** (→ Configuration): SSM JSON schema pinned; 30 s
   monotonic in-process TTL; `GetParameter` failure serves last-known-good,
   cold-start failure → 503 `PolicyUnavailable` (fail closed, never accept an
   unvalidated upload); malformed JSON = read failure.
6. **Read-forward** (→ Handlers): one M2M `get_order` per active order per
   status query (the delivered `OrderClient` has no batch endpoint; the call
   count is bounded by the project's order count — a batch/`fields=` endpoint
   is a recorded future optimization if the cost ever matters, board m-2376),
   non-cancelled orders only (pinned default for the
   HLD's open question, mirroring the delivered roll-up rule); 5xx/timeout →
   503 `UpstreamUnavailable` (never empty/false-satisfied — #15 confirmed in
   m-1526); optional ≤10 s in-memory cache of the order→spec read (requirement
   config itself is never cached).
7. **IAM/CDK** (→ Security and IAM): the two prefix-scoped router-role grants,
   the staging-prefix lifecycle rule, the seeded SSM parameter + its
   read-only grant, cdk-nag acknowledgements extended verbatim; additive to
   `project-management-stack` only; no new functions/queues/tables.
8. **Error model** (→ Error model): the reason table above — every rejection
   scenario has a named, testable `reason`.
9. **Portal** (→ UI): the upload-dialog state machine (pre-check → intent →
   PUT → confirm, each leg's failure surfaced, nothing listed on failure),
   version-history drawer, gap indicators (icon + label, never color alone),
   notes panels, AppSync `/projects/{projectId}` wiring with cache patching,
   and the full `data-testid` set for Playwright.
10. **Tests** (→ Test design hooks): durable-free mapping of every scenario;
    the same-name version-race concurrency test and the fail-closed policy
    test pinned; seed data and policy variants listed; no simulator controls
    needed.

**Spec-ambiguity dispositions (no product-analyst issue needed):** the
cancelled-order contribution to the required-type union is resolved by the
pinned default (non-cancelled only — consistent with the delivered roll-up
rule and deferrable per the HLD, no scenario covers it); the site-status
union reading ("project scope OR site scope") is the m-1499 shape #15 already
consumed; `satisfied` is vacuously true with zero configured requirements
(empty configuration is not a gap).
