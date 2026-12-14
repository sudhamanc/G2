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
  be a fail-open gate); at showcase scale the read is one batched call and may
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
    Note over PM,DB: PUT then lies about size → S3 content-length-range rejects;<br/>confirm HEAD mismatch → 400; no rows, no outbox row, no event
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
  batched product-ordering read + two indexed DSQL reads). Downloads never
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
   (`content-length-range`, `Content-Type`), copy-then-delete ordering vs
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

*(owned by the technical designer)*