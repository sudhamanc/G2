# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is complete — it answers
> every question listed under "For detailed design" (resolution index at the
> top of the section).

## Context

See `proposal.md` for motivation. What shapes the approach:

- **Delivered foundation (consume as-is, no rework):** both catalog services
  already exist — `services/product-catalog` (API `galaxy-dev-product-catalog`,
  base path `/tmf-api/productCatalogManagement/v5`, router Lambda
  `product_catalog.router.handler`) and `services/service-catalog` (API
  `galaxy-dev-service-catalog`, base path `/tmf-api/serviceCatalogManagement/v5`,
  router Lambda `service_catalog.router.handler`). `packages/py-common`
  (`galaxy_common`) delivers `tmf_handler` (handler-side auth so 401s keep the
  TMF `Error` body), the TMF resource/error models, the DSQL `transaction`
  helper with bounded OCC retry, `OutboxWriter` + `HubPublisher` (ADR-0001
  hub-boundary publish), Powertools idempotency and fail-closed `authorize`.
  The outbox tables `product_catalog_outbox` / `service_catalog_outbox` are
  **already registered** with the event-hub sweeper (`GALAXY_OUTBOX_TABLES`),
  so events need no hub change.
- **AuthZ precedent:** `services/inventory-sync` established the exact pattern
  this change reuses — a named Cedar action under `GalaxyIdentity::Action`,
  permitted for the already-seeded `order-operations` role plus admin (via the
  delivered `adminFullAccess` blanket), `principal is User` only, deny → 403 +
  audit, VP error → 503 fail closed; reads auth-only (product-catalog D8 —
  there is no customer-scoping dimension on catalog data).
- **Decided architecture:** AGENTS.md §2.1 (component boundaries), §5 (Python
  3.13, API Gateway HTTP API + Lambda, Aurora DSQL, EventBridge bus, Cognito +
  Verified Permissions, Powertools), §7 (us-east-2 only, no VPC/NAT,
  Free-plan services, idle cost ≈ $0), §8.1 (TMF630 conventions), §8.2
  (sync/async entry, idempotency), §8.4 (DSQL rules), §8.6 (role gating).
- **Board resolutions:** m-1469 (analyst scope decisions — adopted in full by
  this design, see Decisions D1–D10) and the factory arbitration m-1476/m-1478
  (this change is ADD-only against both catalog specs; the catalog-cluster
  archive order is **#28 → #22 (this change) → #21**, so no rebase is needed
  here).
- **Studio status:** `apps/studio` does not exist in the tree yet (the studio
  capability carries a planned baseline spec). The spec delta requires the
  Studio reference-data screens, so this change must land them; see Risks and
  the Migration Plan for how.

## Goals / Non-Goals

**Goals (design-level):**

- One `referenceData` TMF630-style resource family **per existing catalog
  component** — no new service, stack, HTTP API, event type source or hub
  machinery — served by the existing router Lambdas.
- A storage model under §8.4 that makes `(type, code)` uniqueness race-safe
  (`UNIQUE` constraint + OCC retry), enforces retire-never-delete with no
  reactivation path, and keeps `attributes` as non-indexed `jsonb`.
- Catch-all rejection (OM-CAT-19) as one shared validator in `py-common`,
  enforced at create and patch, with the reserved-token list as config.
- Role-gated mutations via the delivered Cedar pattern (`order-operations` /
  admin), reads auth-only, creation idempotent via `Idempotency-Key`.
- "Takes effect immediately, no deploy" **by construction**: no read cache
  exists, so there is nothing to invalidate.
- Stable seams for future consumers (roadmap #6 capability registry, #14 KPI
  codes) — the `(type, code, status)` contract and the per-component events —
  without building any consumer.

**Non-Goals (design-level):**

- No point-of-use enforcement ("reference an active code only") anywhere —
  consumers are separate future changes (proposal scope).
- No reference-data *type* registration API or dynamic type data; the type set
  per component is fixed in code (m-1469 decision 1).
- No bulk import/export (roadmap #25–26), no multi-language labels, no
  Project Portal change, no agent/MCP exposure in this change.
- No cache, projection or read model for the registry (D6).
- No async (queue) command entry in this change (D9, ADR-0021 decision 6);
  the handler seam keeps it open without rework.
- No modification of any existing catalog requirement, table, policy or
  stack behavior — everything is additive (parallel-wave rule, m-1476).

## Decisions

Full rationale, alternatives rejected and consequences for D1–D6 are recorded
in **ADR-0021** (`docs/adr/0021-reference-data-registry-per-component-tmf630.md`).
Summary:

- **D1 — The registry lives in the two existing catalog services; one
  `referenceData` resource family per component.** Routes
  `/tmf-api/productCatalogManagement/v5/referenceData` and
  `/tmf-api/serviceCatalogManagement/v5/referenceData` (plus `/{id}`), served
  by the existing router Lambdas as new route modules. `product-catalog` owns
  types `vendor`, `accessProvider`, `reasonCode`; `service-catalog` owns
  `milestoneCode`, `jeopardyCode`. The per-component type set is a fixed
  code-defined enum — unknown or missing `type` → TMF 400; adding a type is a
  code change (by design: "no code release" is about values, not schema).
  *Alternatives rejected:* a single shared resource across components and a
  standalone reference-data service (ownership split, new stack/API/roles for
  little gain — m-1469 decision 1).
- **D2 — One DSQL table per component: `product_catalog_reference_data` /
  `service_catalog_reference_data`.** `UNIQUE(type, code)` makes duplicate
  creates race-safe (unique violation → TMF 409; OCC retry absorbs the rest).
  `type` and `status` are `text` + `CHECK` (DSQL has no `CREATE TYPE`);
  `attributes` is `jsonb` and is **never filtered or sorted on** (§8.4 —
  nothing in the spec filters attributes); `type` and `status` are promoted to
  typed columns with `CREATE INDEX ASYNC` for the collection filters.
  Retirement is the only deactivation: a guarded conditional update
  (`WHERE status = 'active'`) → 200; a reactivation attempt is detected and →
  409, state unchanged; **no DELETE route exists at all**, so retire-never-
  delete is structural, not a convention.
- **D3 — Catch-all rejection is one shared `py-common` validator.** The
  reserved token list (`Generic`, `Unknown`, `N/A`, `None`, `Other`, `Misc`,
  `TBD`, `Various`, `Multiple`, `All`, `Default`) is a module constant with an
  environment-variable override, matched case-insensitively against `code` and
  `name` at **create and patch** (patch can only change `name` — `code` and
  `type` are immutable). Rejection → TMF 400 naming the offending value,
  nothing stored, no event. The list is deliberately **not** API-maintainable:
  operations editing the rule through the registry the rule governs would be
  circular; tuning the list is a config change, not ops vocabulary.
- **D4 — Retirement rides merge-patch; the state machine is tiny.**
  `PATCH {"status": "retired"}` on an active entry → 200 + one event;
  `PATCH {"status": "active"}` on a retired entry → 409; `PATCH` touching
  `type` or `code` → 400; `name`/`description`/`attributes` patches → 200 with
  **no event** (the spec ties events to create and retirement only). Exact
  merge-patch field handling and the 409 detection order are contract-stage
  questions listed under "For detailed design" — the observable behavior is
  fixed by the deltas.
- **D5 — AuthZ: one new fail-closed Cedar action `manageReferenceData` in both
  catalog stacks; reads are auth-only.** Permitted for the already-seeded
  `order-operations` role and admin (delivered `adminFullAccess` blanket — no
  new role); `principal is User` only, so no M2M system client can mutate;
  deny → 403 + audit, VP unavailable → 503 fail closed. Reads (entry,
  collection) require a valid access token and **no Cedar decision** — there
  is no scoping dimension (product-catalog D8 rationale), and the spec's read
  requirement is "any authenticated caller".
- **D6 — No read cache, no projection: reads hit DSQL directly.** §5's
  in-memory caching rule covers *immutable versioned catalog data*; reference
  data is mutable and the spec demands entries be visible to **every reader
  immediately with no deploy** — with no cache, that is true by construction.
  The Studio screen invalidates its TanStack Query cache after each mutation.
  *Alternatives rejected:* TTL cache and event-driven cache invalidation (a
  staleness window against the requirement, for a few-hundred-row table).
- **D7 — Events via the existing per-component outbox tables (no hub change).**
  Every successful create and retirement writes its outbox row in the **same
  DSQL transaction** (`OutboxWriter`) and publishes right after commit via
  `HubPublisher` (ADR-0001 hop; failure absorbed by the already-registered
  sweeper). Envelope: `type = galaxy.<component>.ReferenceDataStateChangeEvent`,
  `source = urn:galaxy:<component>`, `subject` = entry id, `correlationid`
  extension, **no `orderid`** (the event name contains no `Order`, so the
  hub's order-scoped rule accepts its absence). Exactly one event per accepted
  create/retirement, zero for anything rejected.
- **D8 — Idempotent creation via Powertools idempotency** on the shared
  `galaxy-idempotency` DynamoDB table, principal-scoped `Idempotency-Key`:
  re-submission returns the original status and resource id; a different key
  with the same `(type, code)` hits the D2 unique guard → 409. Failed commands
  do not consume their key.
- **D9 — Sync-only command entry (deviation from §8.2, recorded in ADR-0021).**
  Reference-data maintenance is low-volume, human-driven admin work; the sync
  REST entry ships now and the `tmf_handler`-over-domain-service seam keeps a
  later queue entry possible without rework — the same posture the delivered
  catalogs took.
- **D10 — Studio screens live in `apps/studio`, one per component area**, on
  the same role-gated operations the API exposes (no client-side-only
  enforcement). Since `apps/studio` does not exist yet, the change lands the
  screens in a minimal studio app shell if the shell is still absent at build
  time (see Risks). *Decision recorded on the board; the LLD fixes exact
  routes.*

## Risks / Trade-offs

- **[Reserved-token list is static]** A catch-all synonym outside the eleven
  tokens (e.g. "TBA") can still be stored → Accepted: the list is the
  observable, testable form of OM-CAT-19's intent (proposal assumption); the
  env-var override (D3) allows tuning it as config without a code release.
- **[`apps/studio` does not exist yet]** The spec delta requires the Studio
  reference-data screens → Mitigation: the frontend deliverable includes a
  minimal studio app shell (Vite + TanStack Router + the design system) if the
  shell is still absent at build time; the shell contains **only** the
  reference-data routes, so nothing is pre-built for other Studio areas. If a
  parallel change lands the full shell first, the screens are simply added
  routes.
- **[Code case-sensitivity is unspecified]** Whether `ACME` and `acme` are the
  same `code` for uniqueness is not pinned by the deltas → Default: exact,
  case-sensitive matching (no normalization), which satisfies every spec
  scenario either way; listed as a contract-stage question. It does not change
  the specs, the approach or the tasks.
- **[Direct DSQL reads on every collection fetch]** At showcase volumes
  (hundreds of entries, light read traffic) this is free; a future consumer
  that hot-loops reads gets its own projection/cache in its own change (the
  events in D7 are the seam) → Accepted.
- **[Parallel-wave collisions]** #21 and #28 touch the same capability specs →
  Mitigation: this change is strictly ADD-only (verified against the deltas);
  the factory fixed the archive order **#28 → #22 → #21** (m-1476/m-1478), so
  this change archives with no rebase.
- **[No reactivation + retire-never-delete accumulates rows]** → Negligible at
  registry scale; history is a feature (audit, fallout traceability), and DSQL
  has no `TRUNCATE` concern here because nothing is ever truncated.
- **[VP outage blocks mutations]** → Inherent to fail-closed Cedar (§8.6):
  503 + audit, never a silent allow; reads stay available. Accepted, matches
  every delivered component.

## Migration Plan

All changes are **additive**; no existing table, policy, route, stack behavior
or requirement changes.

1. **`py-common`:** add the shared reference-data validation module (reserved
   token constant + env override, D3) and the entry domain helpers. Purely
   additive; no existing behavior touched.
2. **Catalog services:** new `reference_data` route module in each router
   Lambda (create / read / collection / merge-patch incl. retirement), two DSQL
   migration steps (`product_catalog_reference_data`,
   `service_catalog_reference_data`) via the existing migration custom
   resources, additive Cedar policy `manageReferenceData` in each catalog
   stack. **No role seed** (`order-operations` already exists), **no sweeper
   registry change** (both outbox tables are already registered), **no
   ComponentIdentities or EventHub change** (publishing reuses each component's
   existing M2M client and publish binding).
3. **Contracts:** one new OpenAPI fragment per component
   (`contracts/openapi/`), one AsyncAPI channel per component
   (`contracts/asyncapi/`), generated into `packages/api-clients`.
4. **Studio:** reference-data screens per component area; minimal app shell if
   `apps/studio` is still absent (Risks).
5. **Smoke (dev, us-east-2, `aws-toolkit`):** unauthenticated call → TMF 401;
   CPM-role caller create → 403; `order-operations` create `SITE_ACCESS_DENIED`
   → 201 + `Location`; name `Generic` → 400 naming `Generic`, nothing stored;
   duplicate `(type, code)` → 409; retire → 200 then
   `status=retired` readable, excluded from `status=active` filter;
   reactivation → 409; duplicate `Idempotency-Key` → original result; exactly
   one `ReferenceDataStateChangeEvent` per create/retirement on the bus,
   delivered to a registered listener; nothing published for rejections.
6. **Rollback:** `cdk destroy` is not even required — the additions are new
   routes, tables, policies and UI routes; reverting the two stack deploys and
   deleting the two new tables suffices. No data migration exists to reverse;
   nothing else reads these tables yet.

## Open Questions

*(Genuinely deferrable; none changes the specs, the approach or the tasks.)*

- Exact Studio routes and whether the two component screens share one list
  component — LLD/UI choice; the required behavior is fixed by the deltas.
- Whether `attributes` value shapes get a stricter per-type schema now or only
  preservation + typed-storage validation — the spec requires preservation and
  value shapes, not per-type schemas.
- Env-var name/shape for the reserved-token override (D3) — config detail; the
  default constant is what the specs test against.

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. No external
system is involved — the registry has no external integration and no simulator
dependency.

```mermaid
flowchart TD
    subgraph Callers ["Callers"]
        OO["🛠️ Order operations user<br/>(Cognito JWT, order-operations role)<br/>via Galaxy Studio"]
        RD["🔐 Any authenticated caller<br/>(reads only: CPM, service designer, …)"]
        FUT["🔮 Future consumers<br/>#6 capability registry (vendor routing)<br/>#14 KPI / jeopardy codes — planned, not built"]
        LIS["👂 Hub-registered listener<br/>(any consumer)"]
    end

    subgraph PC["☁️ Galaxy-dev-ProductCatalog — existing stack, [new] routes"]
        PAPI["🌐 galaxy-dev-product-catalog<br/>API Gateway HTTP API<br/>/tmf-api/productCatalogManagement/v5"]
        PFN["🧩 product_catalog.router Lambda<br/>+ [new] reference_data module"]
        PDB[("🗄️ [new] product_catalog_reference_data<br/>+ existing product_catalog_outbox — DSQL")]
    end

    subgraph SC["☁️ Galaxy-dev-ServiceCatalog — existing stack, [new] routes"]
        SAPI["🌐 galaxy-dev-service-catalog<br/>API Gateway HTTP API<br/>/tmf-api/serviceCatalogManagement/v5"]
        SFN["🧩 service_catalog.router Lambda<br/>+ [new] reference_data module"]
        SDB[("🗄️ [new] service_catalog_reference_data<br/>+ existing service_catalog_outbox — DSQL")]
    end

    subgraph Existing ["Delivered platform — consumed as-is, no change"]
        COG["🔑 Cognito pool"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store<br/>[new additive policy: manageReferenceData]"]
        FDB[("🗄️ shared DSQL cluster")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB")]
        HUB["🔌 event-hub publish boundary + sweeper<br/>(both outbox tables already registered)"]
        BUS[["📨 EventBridge bus galaxy-events"]]
        PYC["📦 py-common<br/>[new] shared catch-all validator"]
    end

    OO -->|HTTPS + Bearer JWT| PAPI
    OO -->|HTTPS + Bearer JWT| SAPI
    RD -->|reads| PAPI
    RD -->|reads| SAPI
    FUT -.->|planned: validate active codes<br/>at point of use| PAPI
    FUT -.->|planned| SAPI
    PAPI -->|proxy| PFN
    SAPI -->|proxy| SFN
    PFN --> PYC
    SFN --> PYC
    PFN -->|JWT verify| COG
    PFN -->|mutations: IsAuthorized fail closed| VP
    SFN -->|JWT verify| COG
    SFN -->|mutations: IsAuthorized fail closed| VP
    PFN -->|SQL via IAM auth token| FDB
    SFN -->|SQL via IAM auth token| FDB
    PDB --- FDB
    SDB --- FDB
    PFN -->|idempotency| IDEM
    SFN -->|idempotency| IDEM
    PFN -->|POST /publish after commit| HUB
    SFN -->|POST /publish after commit| HUB
    HUB -->|PutEvents| BUS
    BUS -.->|rule match, per-listener queue| LIS
    HUB -.->|sweeper republishes unpublished rows| PDB
    HUB -.->|sweeper republishes unpublished rows| SDB
    OO -.->|Studio reference-data screens [new]| PAPI
    OO -.->|Studio reference-data screens [new]| SAPI

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class PDB,SDB,PYC new
    class PAPI,PFN,SAPI,SFN,COG,VP,FDB,IDEM,HUB,BUS existing
    class FUT,LIS planned
```

Both catalogs deploy inside their **existing** stacks (`Galaxy-dev-ProductCatalog`,
`Galaxy-dev-ServiceCatalog`) — no new stack, no deploy-order change. The only
shared touchpoint is the additive `py-common` validator and the additive Cedar
policy in each catalog stack. Everything stays in `us-east-2`, no VPC (DSQL is
reached with an IAM auth token from the Lambdas).

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `product-catalog` **[new routes]** | `referenceData` family for types `vendor`, `accessProvider`, `reasonCode`: create/read/collection/merge-patch (incl. retirement), fixed-type validation, catch-all rejection, `(type, code)` uniqueness, retire-never-delete, idempotent create, outbox events | Galaxy extension in TMF630 style under TMF620's API base `/tmf-api/productCatalogManagement/v5/referenceData` (no published TMF API changes) | `product-catalog` |
| `service-catalog` **[new routes]** | Same family for types `milestoneCode`, `jeopardyCode` under `/tmf-api/serviceCatalogManagement/v5/referenceData` | Same (Galaxy extension, TMF630 conventions) | `service-catalog` |
| `py-common` (delivered package) | **[new]** shared catch-all validator (reserved tokens + env override) and entry domain helpers used by both catalogs | — | `py-common` |
| `identity-access` (delivered) | Cedar decision service + role directory; this change adds the additive `manageReferenceData` policy in the catalog stacks (no new role, no policy-store change) | TMF672-shaped | `identity-access` |
| `event-hub` (delivered) | Publish boundary (ADR-0001), envelope validation, bus delivery, outbox sweeper recovery — **zero change** (both outbox tables already registered) | TMF688 | `event-hub` |
| `apps/studio` **[new screens]** | Reference-data screen per component area: create with validation feedback, filter by type/status, edit name/description/attributes, retire — same role-gated operations as the API; UI never the only enforcement | — | `studio` |
| Future consumers (#6, #14 — planned) | **Enforce active-only references at point of use**; consume the events for cache/projection invalidation. Not built here; the `(type, code, status)` contract and events are their seam | — | — |

### Key flows

There are **no durable executions and no plan coordination** in this change —
both catalogs are plain event-driven Lambdas (AGENTS.md §2.2 applies to order
fulfillment only). The async path is event propagation via the outbox.

**Flow 1 — Sync path: create an entry (role-gated, idempotent, validated).**
Identical in both components; `product-catalog` shown.

```mermaid
sequenceDiagram
    participant OO as 🛠️ Order operations (Studio)
    participant API as 🌐 productCatalogManagement API
    participant FN as 🧩 product-catalog Lambda (reference_data)
    participant VP as 🛡️ Verified Permissions
    participant IDEM as ⚡ galaxy-idempotency
    participant DB as 🗄️ DSQL (shared cluster)

    OO->>API: POST /referenceData + Bearer JWT + Idempotency-Key<br/>{type: "reasonCode", code: "SITE_ACCESS_DENIED", name: "…"}
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: verify JWT (RS256, cached JWKS)
    alt token missing/invalid
        FN-->>OO: 401 TMF Error
    end
    FN->>VP: IsAuthorized manageReferenceData (fail closed)
    alt Cedar denies
        FN-->>OO: 403 TMF Error + denied audit entry
    else VP unavailable
        FN-->>OO: 503 TMF Error + failed audit entry (never allow)
    end
    FN->>IDEM: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>OO: original 201 + same entry id (no second entry)
    end
    FN->>FN: validate: type ∈ {vendor, accessProvider, reasonCode};<br/>code/name non-empty; catch-all check (shared validator, D3)
    alt unknown/missing type or reserved token
        FN-->>OO: 400 TMF Error naming the offending value; nothing stored, NO event
    end
    FN->>DB: transaction: INSERT product_catalog_reference_data (status 'active')<br/>+ OutboxWriter row — same transaction
    alt UNIQUE(type, code) violation
        DB-->>FN: unique violation
        FN-->>OO: 409 TMF Error naming the existing entry; nothing stored, NO event
    end
    DB-->>FN: committed (entry + outbox row atomic)
    FN-->>OO: 201 + Location + body (id, href, @type, type, code, status 'active')
```

The entry is immediately readable (D6 — no cache): the 201 response and any
concurrent read see the same row from DSQL.

**Flow 2 — Async path: retirement and event propagation (sync API + async
recovery).**

```mermaid
sequenceDiagram
    participant OO as 🛠️ Order operations (Studio)
    participant FN as 🧩 catalog Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub publish boundary
    participant BUS as 📨 galaxy-events bus
    participant LIS as 👂 registered listener
    participant SWP as 🧹 hub outbox sweeper

    OO->>FN: PATCH /referenceData/{id} {status: "retired"}<br/>(application/merge-patch+json)
    FN->>FN: auth + Cedar manageReferenceData (as flow 1)
    FN->>DB: guarded UPDATE … SET status='retired' WHERE status='active'<br/>+ OutboxWriter row — same transaction (OCC retry)
    alt entry already retired
        FN-->>OO: 409 TMF Error; state unchanged; NO event
    end
    DB-->>FN: committed
    FN->>HUB: HubPublisher.publish(envelope) — M2M token, after commit (ADR-0001)
    alt publish succeeds
        HUB->>BUS: PutEvents (validated envelope)
        BUS->>LIS: rule match → per-listener queue
        FN->>DB: mark row published
    else hub unreachable / rejects
        FN->>FN: log + metric, move on (the 200 is unaffected)
    end
    FN-->>OO: 200 updated entry (status 'retired', still readable)

    Note over SWP: async recovery (only if the publish failed) — row unpublished > 60 s
    SWP->>DB: select eligible rows (both outbox tables already registered)
    SWP->>HUB: republish through the same boundary
    HUB->>BUS: PutEvents
    BUS->>LIS: delivered (consumers dedupe on eventId)
```

Envelope: `type = galaxy.<component>.ReferenceDataStateChangeEvent`,
`source = urn:galaxy:<component>`, `subject` = entry id, `correlationid` = the
acting request's correlation id, **no `orderid`**; payload identifies the
entry's `type`, `code` and new `status`. Studio reflects the change by
invalidating its query cache — no AppSync channel is required (D6/D10).

**Flow 3 — Main failure paths (guard rails).**

```mermaid
sequenceDiagram
    participant C as 🔐 Caller
    participant FN as 🧩 catalog Lambda
    participant VP as 🛡️ Verified Permissions
    participant DB as 🗄️ DSQL

    Note over C,DB: A — catch-all rejection (OM-CAT-19)
    C->>FN: POST /referenceData {code: "GENERIC"} or patch name → "Misc"
    FN->>FN: shared validator: case-insensitive token match on code/name
    FN-->>C: 400 TMF Error naming the offending value; nothing stored/changed; NO event

    Note over C,DB: B — duplicate code within a type
    C->>FN: POST /referenceData (type, code) already present
    FN->>DB: INSERT → UNIQUE(type, code) violation
    FN-->>C: 409 TMF Error naming the existing entry; no second entry
    Note over C: same code under a DIFFERENT type → accepted (unique pair, not code alone)

    Note over C,DB: C — reactivation refused
    C->>FN: PATCH {status: "active"} on a retired entry
    FN->>DB: guarded update finds status='retired'
    FN-->>C: 409 TMF Error; state remains 'retired'

    Note over C,DB: D — authorization (fail closed)
    C->>FN: mutation without order-operations/admin role
    FN->>VP: IsAuthorized manageReferenceData
    VP-->>FN: deny
    FN-->>C: 403 TMF Error + denied audit entry; nothing changed
    C->>FN: any mutation, VP error/timeout
    VP--xFN: error
    FN-->>C: 503 TMF Error + failed audit entry (never a silent allow)

    Note over C,DB: E — concurrency on create
    C->>FN: two concurrent creates, same (type, code), different keys
    FN->>DB: INSERT × 2
    DB-->>FN: one committed; UNIQUE violation on the other
    FN-->>C: one entry created; the loser gets 409 (OCC retry absorbs the rest)
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.product-catalog.ReferenceDataStateChangeEvent` | `product-catalog` (outbox → hub boundary, D7) | Any hub-registered listener (none required by this change; future: #6 vendor routing, #14 KPI codes, Studio ops views) | Announce each successful **create** (status `active`) and **retirement** (status `retired`) of a `vendor` / `accessProvider` / `reasonCode` entry |
| Produced | `galaxy.service-catalog.ReferenceDataStateChangeEvent` | `service-catalog` (same mechanism) | Same | Same, for `milestoneCode` / `jeopardyCode` entries |
| Consumed | — | — | — | This change consumes no events (no coordinator, no projections to feed) |

Envelope invariants (enforced at the hub boundary, ADR-0001): `subject` =
entry id; `correlationid` extension required and preserved end to end;
`orderid` omitted (non-order event — the hub's order-scoped rule accepts the
absence for names not containing `Order`); `data.eventId` == envelope `id`
(consumers dedupe on it); exactly one event per accepted create/retirement,
**zero** for every rejection path (400/403/409/503). Content-only patches
(name/description/attributes) publish nothing — the spec ties events to create
and retirement only. Contracts: one new `contracts/asyncapi/` channel per
component referencing the platform envelope (LLD).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `product_catalog_reference_data` **[new]** | `product-catalog` | `id` UUID PK; `type` text + CHECK (`vendor|accessProvider|reasonCode`); `code`, `name`, `description` text; `status` text + CHECK (`active|retired`); `attributes` jsonb — never filtered or sorted on (§8.4); `UNIQUE(type, code)`; `CREATE INDEX ASYNC` on `type` and `status` for the collection filters; timestamps + created-by for audit |
| `service_catalog_reference_data` **[new]** | `service-catalog` | Same shape; CHECK set `milestoneCode|jeopardyCode` |
| `product_catalog_outbox` / `service_catalog_outbox` (delivered) | each catalog component | py-common `OUTBOX_DDL` shape; **already registered** with the hub sweeper — this change adds rows and event types only, no schema or registry change |
| Reserved catch-all token list **[new]** | `py-common` (shared constant + env override) | Governance config, deliberately not a table (D3) — not ops-maintainable data |
| `galaxy-idempotency` (DynamoDB) | platform (Foundation) | Shared; principal-scoped keys |
| Cedar policy `manageReferenceData`, Cognito, policy store | `identity-access` store / catalog stacks | Additive policies deployed with each catalog stack; no new role, no edit to existing policies |

**Read models / projections:** none, by decision (D6). The registry serves its
own rows directly from DSQL; future consumers build their own projections fed
by the events above.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| Event hub publish boundary | outbound | sync HTTP `POST /tmf-api/event/v4/publish` after commit | Each component's existing dedicated M2M client (ADR-0003/0004 — no new identity) | Publishes the state-change envelope; failure is absorbed by the sweeper (retry ownership is layered, AGENTS.md §2.4) |
| Hub outbox sweeper | inbound (recovery) | scheduled Lambda reading both outbox tables | n/a (IAM) | Already registered; republishes rows unpublished past 60 s — zero change |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | Delivered authN/authZ patterns, fail closed |
| Galaxy Studio (frontend) | inbound | sync REST via generated api-client + TanStack Query | User JWT (PKCE, in-memory tokens) | The only write client; invalidates its cache after mutations; never the enforcement point (server Cedar decides) |
| Future consumers (#6, #14) | inbound (planned) | sync REST reads (`type`/`status` filters); event subscriptions | User JWT or M2M (their choice) | Seam only — `(type, code, status)` + events; no consumer built here |
| External systems (CPQ, Cosmos, OSO, NRM, inventories) | — | — | — | **None.** No simulator dependency, no connector, no callback surface |

### Agents and MCP

None in this change (proposal scope). The seam: each component's OpenAPI
fragment (the `referenceData` operations, kept strictly TMF630-conformant) is
the future MCP tool surface via AgentCore Gateway — the `catalog-design` agent
(product-catalog types) and any orchestration/fallout agent (#14 jeopardy
codes) would consume those tools later, with no rework. No agent calls any
tool in this change, so no eval cases ship here.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API (no gateway
  authorizer — handler-side auth so 401s keep the TMF `Error` body, the
  delivered pattern); (2) Lambda → DSQL (IAM auth token, no VPC); (3) Lambda →
  hub publish boundary (existing M2M token per component); (4) Lambda →
  Cognito JWKS / Verified Permissions (AWS-internal).
- **AuthN:** Cognito JWT, RS256 against cached JWKS, `token_use=access`,
  delivered `galaxy_common.auth`. Missing/invalid token → 401 on every route,
  read and write alike.
- **AuthZ:** one fail-closed Cedar decision per **mutation**
  (`manageReferenceData`; roles `order-operations` + admin via
  `adminFullAccess`; `principal is User` only — no M2M client can mutate);
  deny → 403 + audit, VP error → 503 + audit. Reads are auth-only (D5 — no
  scoping dimension exists; the spec grants reads to any authenticated
  caller). The Cedar policy text is additive in each catalog stack and pinned
  to the component's own action instance.
- **Input validation:** every payload validated at the boundary (Pydantic v2):
  fixed-type check, non-empty `code`/`name`, catch-all validator (D3), merge-
  patch field allow-list (`name`, `description`, `attributes`, `status` —
  never `type`/`code`; violations → 400/409 per D4). `attributes` values are
  validated for JSON type purity but not schema-checked per type (Open
  Question). SQL is parameterized only (§8.4). No caller-supplied URL is ever
  fetched — no SSRF surface (the only outbound call is the fixed hub publish
  URL from stack config).
- **Secrets:** no new secret of any kind — publishing reuses each component's
  existing Secrets Manager M2M secret; `OutboxWriter` runs
  `assert_no_secrets` before writing; reference-data payloads are structurally
  incapable of carrying credentials (typed fields + `attributes`).
- **Data classification:** internal operational vocabulary — no PII, no
  customer data, no secrets. Retired entries remain readable (audit trail),
  which is intentional and low-sensitivity.
- **Idempotency:** creation requires/accepts `Idempotency-Key` (principal-
  scoped, shared `galaxy-idempotency` table); failed commands do not consume
  their key; the `UNIQUE(type, code)` guard is the backstop against double
  writes across keys.
- **UI:** role-aware affordances in Studio mirror the Cedar decisions (create/
  edit/retire hidden or disabled without the role) but the server never
  trusts the client ( galaxy-ui rule: UI is never the only enforcement).

### NFRs

### AWS fit

### NFRs

- **Latency (sync APIs):** p95 ≤ 500 ms for create/patch/retire and reads
  (one DSQL transaction per command, one SELECT per read, one VP call per
  mutation — same envelope as the delivered catalogs). No batching or
  warming needed at this scale.
- **Showcase volumes:** tens to low hundreds of entries per type; writes are
  human-driven (≪ 100/day total across both components); reads ≪ 1k/day. No
  pagination pressure (offset/limit + `X-Total-Count` per TMF630 handles any
  growth). Durable/plan machinery: **none** — no execution-lifetime, jeopardy
  or 1-year concerns apply to this change.
- **Availability:** matches the delivered platform (Lambda + API Gateway +
  DSQL multi-AZ); a VP outage degrades mutations to 503 while reads stay
  available; a hub outage delays events only (outbox + sweeper, never lost).
- **Immediate-effect guarantee:** satisfied by construction (D6) — no cache,
  no projection, no deploy anywhere in the write-to-visible path.
- **Idle-cost note:** **≈ $0 — no service with an hourly charge is
  introduced.** The change adds zero new stacks, HTTP APIs, Lambdas, queues,
  schedules or secrets; it adds two tables and rows in the **existing** shared
  DSQL cluster (serverless, scales to zero), rows in existing outbox tables,
  and additive Cedar policies. All reused services are already deployed for
  the showcase.

### AWS fit

- **Region:** `us-east-2` only; no cross-Region feature, no CloudFront
  exception needed.
- **No VPC/NAT:** DSQL via IAM auth token from the Lambdas; everything else
  is AWS-internal HTTPS.
- **Free-plan services only:** API Gateway HTTP API, Lambda, Aurora DSQL,
  DynamoDB, EventBridge, Secrets Manager (existing), Verified Permissions,
  Cognito — all already in use by delivered components; nothing new to
  validate against the Free-plan list.
- **Banned-service check:** no MQ/MSK/Kinesis/ElastiCache, no always-on
  compute, no Lambda@Edge/StackSets — none touched.
- **Tagging/IaC:** additions deploy through the existing
  `Galaxy-dev-ProductCatalog` / `Galaxy-dev-ServiceCatalog` CDK stacks with
  the shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs, tagged
  `project=galaxy`, `env=dev`, `component=<component>`, `cdk-nag` clean
  (AGENTS.md §7, galaxy-aws-deploy skill).

## Detailed design

> **LLD (technical-designer).** Adopts HLD decisions D1–D10, ADR-0021 and the
> board m-1500 decisions **in full** — nothing below contradicts the specs or
> the HLD. Every "For detailed design" question is answered; the resolution
> index maps Q1–Q9 to the answering subsection.

### Resolution index ("For detailed design" Q1–Q9)

| Q | Question | Answered in |
|---|---|---|
| 1 | Retirement mechanics: merge-patch `status` handling, 409 detection order, no-op `status: "active"` | §Data model › State machine; §Contracts (`ReferenceDataUpdate`) |
| 2 | Code case sensitivity | §Data model › Uniqueness and case sensitivity |
| 3 | DSQL DDL for both tables | §Data model › Tables |
| 4 | Cedar policy text + 403/503 audit mapping | §Security and IAM |
| 5 | OpenAPI fragments + AsyncAPI channels, `fields=` allow-list, header behavior, generation | §Contracts |
| 6 | Env-var wiring for the reserved-token override + validator unit tests | §Configuration; §Test design hooks |
| 7 | Studio routes, shared components, invalidation, error states, testids, app-shell decision tree | §UI |
| 8 | Idempotency wiring for create | §Handlers; §Data model › DynamoDB |
| 9 | Test plan hooks | §Test design hooks |

### Contracts (Q5)

**Placement — additive edits to the existing per-component contract files,
not new files.** The proposal's "one new fragment per component" is
implemented as an additive *fragment of* each component's contract
(`contracts/openapi/product-catalog.yaml`, `contracts/openapi/service-catalog.yaml`),
following the delivered precedent (every resource family of a component lives
in that component's one contract file — e.g. service-catalog already carries
three families). One deployed HTTP API = one contract file = one generated
client namespace; a separate fragment file would split the client for no gain.
Recorded as a board decision for the planner/reviewer to challenge.

**`contracts/openapi/product-catalog.yaml` — added (strictly additive; no
existing operation, parameter, response or schema is modified):**

- Tag `referenceData`.
- Paths (server base `/tmf-api/productCatalogManagement/v5`):
  - `GET /referenceData` — `listReferenceData`: paging (`offset`/`limit` with
    `X-Total-Count` = **filtered** total, `X-Result-Count`), `fields=`
    selection, filters `type` (enum `vendor|accessProvider|reasonCode`) and
    `status` (enum `active|retired`), both exact match and combinable.
  - `POST /referenceData` — `createReferenceData`: required
    `Idempotency-Key`; 201 + `Location`; 400 (unknown/missing type naming the
    value, catch-all naming the offending value, empty/oversized `code`/`name`,
    create payload carrying `status`, unknown keys, missing key →
    `MissingIdempotencyKey`), 401, 403, 409 (duplicate `(type, code)` naming
    the existing entry), 500, 503.
  - `GET /referenceData/{id}` — `getReferenceData`: 200 / 401 / 404 (unknown
    **and malformed** ids) / 500. Retired entries readable.
  - `PATCH /referenceData/{id}` — `patchReferenceData`:
    `application/merge-patch+json`, optional `Idempotency-Key`; the complete
    state machine and the 400/404/409 detection order are pinned in the
    operation description (see §Data model › State machine); 200 / 400 / 401 /
    403 / 404 / 409 / 500 / 503.
- Components added: parameters `ReferenceDataId`, `ReferenceDataFields`
  (top-level allow-list: `id`, `href`, `@type`, `type`, `code`, `name`,
  `description`, `status`, `attributes`, `createdAt`, `updatedAt`; unknown
  attribute → 400; nested member names such as `attributes.country` → 400,
  the delivered service-catalog top-level-only rule), `ReferenceDataTypeFilter`,
  `ReferenceDataStatusFilter`; responses `ReferenceDataBadRequest`,
  `ReferenceDataForbidden`, `ReferenceDataNotFound`, `ReferenceDataConflict`
  (reason `StateConflict` for both 409 cases; examples for every operation);
  schemas `ReferenceData`, `ReferenceDataCollection`, `ReferenceDataCreate`
  (closed: `{type, code, name, description, attributes}` — `status` rejected),
  `ReferenceDataUpdate` (closed: `{name, description, attributes, status}`;
  `null` values rejected; immutable `type`/`code` rejected). Generic delivered
  responses (`Unauthorized`, `InternalServerError`, `ServiceUnavailable`) and
  parameters (`CorrelationId`, `Offset`, `Limit`, `IdempotencyKey`,
  `IdempotencyKeyOptional`) and headers are reused by `$ref`.
- Truthfulness edits (descriptions only, no behavior): the `info.description`
  gains a reference-data bullet and the event sentence now names both events.

**`contracts/openapi/service-catalog.yaml` — the identical family** for types
`milestoneCode` / `jeopardyCode` under `/tmf-api/serviceCatalogManagement/v5`
(same operations, components and schemas; type enums and examples use the
service-catalog types; `ReferenceDataBadRequest` additionally names the
cross-component case — another component's type such as `reasonCode` — as a
400). Info edits: "four resource families" + reference-data bullet + the
events paragraph now covers the fourth event.

**`contracts/asyncapi/product-catalog.yaml` and
`contracts/asyncapi/service-catalog.yaml` — one new channel each:**

- Channel `referenceDataStateChange` + message
  `ReferenceDataStateChangeEvent` + operation `publishReferenceDataStateChange`
  + schema `ReferenceDataStateChange` (`data.event.referenceData` =
  `{id, type, code, status}` required, `name` optional convenience).
- Envelope invariants as delivered: CloudEvents 1.0,
  `type = galaxy.<component>.ReferenceDataStateChangeEvent`,
  `source = urn:galaxy:<component>`, `subject` = entry id, `datacontenttype =
  application/json`, `correlationid` extension required, **`orderid` omitted**
  (the event name contains no `Order` — the hub's order-scoped rule accepts
  the absence), `data.eventId` == envelope `id`, at-least-once (sweeper),
  consumers dedupe on `eventId`. Payload references the platform
  `TmfEventPayload` (`event-hub.yaml`), never redefined.
- One example per direction (create → `status: active`, retirement →
  `status: retired`). Info descriptions updated to name both/four events.

**Versioning.** Purely additive operations and schemas — no existing operation,
field or status code changes, so `info.version` stays `1.0.0` (the API's
versioning axis is the base-path major `v5`, unchanged). The reference-data
resources join the existing bases; no new server, host or path prefix.

**Generation.** `packages/api-clients` regenerates from the updated specs
(`openapi-typescript` + `openapi-fetch`) — the Studio screens and any future
consumer use **only** generated clients (no hand-written models; AGENTS.md
§8.1). **Lint:** all four files verified Redocly-clean at LLD time
(`npx --yes @redocly/cli lint <file>`); the build re-runs lint as a gate.

### Data model (Q1, Q2, Q3)

#### Tables

One table per component, created by the existing migration custom resources
(one DDL statement per file, `schema_migrations` ledger, DSQL rules §8.4 /
galaxy-dsql). **Migration-number claim (board decision):** product-catalog
`0008`–`0010` (current max `0007`), service-catalog `0022`–`0024` (current max
`0021`). `add-catalog-effective-dates-and-promotion` (#21) plans its catalog
migrations with `NNNN` placeholders and archives **last** (#28 → #22 → #21),
so it continues from these numbers when it builds.

`services/product-catalog/migrations/0008_product_reference_data.sql`:

```sql
-- 0008 — Operational reference-data registry (add-reference-data-management,
-- design › Data model; ADR-0021 decision 2). One DDL statement per file (DSQL
-- rule 9). UUID PK via gen_random_uuid(); the type and status enums are
-- text + CHECK (DSQL has no CREATE TYPE); UNIQUE(type, code) is the
-- concurrency guard for creation (OM-CAT traceability, requirement
-- "unique within a type"); every filtered/sorted field (type, status) is a
-- typed column; attributes is jsonb and is NEVER indexed, filtered or sorted
-- on (DSQL rule 5 — nothing in the spec filters attributes).
CREATE TABLE product_catalog_reference_data (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  type         text NOT NULL,
  code         text NOT NULL CHECK (char_length(code) BETWEEN 1 AND 128),
  name         text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 256),
  description  text,
  status       text NOT NULL DEFAULT 'active',
  attributes   jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_by   text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_reference_data_type_code
    UNIQUE (type, code),
  CONSTRAINT ck_product_reference_data_type
    CHECK (type IN ('vendor', 'accessProvider', 'reasonCode')),
  CONSTRAINT ck_product_reference_data_status
    CHECK (status IN ('active', 'retired'))
);
```

`0009_idx_product_reference_data_type.sql`:
`CREATE INDEX ASYNC idx_product_reference_data_type ON product_catalog_reference_data (type);`
`0010_idx_product_reference_data_status.sql`:
`CREATE INDEX ASYNC idx_product_reference_data_status ON product_catalog_reference_data (status);`

`services/service-catalog/migrations/0022_service_reference_data.sql` — the
identical shape with `type IN ('milestoneCode', 'jeopardyCode')` and constraint
names `uq_sc_reference_data_type_code`, `ck_sc_reference_data_type`,
`ck_sc_reference_data_status` (the delivered service-catalog `sc_` naming
convention); `0023`/`0024` — `CREATE INDEX ASYNC idx_sc_reference_data_type /
idx_sc_reference_data_status ON service_catalog_reference_data (type/status)`.

Notes: `created_by` is the caller's `sub` (audit; the HLD data-ownership row
"timestamps + created-by"). No `row_version` column — entries are
low-contention single-row updates and OCC retry plus the guarded retirement
update make it unnecessary (the delivered `row_version` exists for hot pattern
content, a different profile). No `TRUNCATE`, no temp tables, no `CREATE TYPE`,
no sequences. Parameterized SQL only; identifiers are module constants.

#### Uniqueness and case sensitivity (Q2)

`UNIQUE (type, code)` on `text` columns is **exact and case-sensitive** by
construction — no normalization (no lowercasing, no trimming of stored values)
is applied anywhere: `ACME` and `acme` are distinct codes and both are
accepted under one type. This satisfies every spec scenario (the deltas never
require case folding) and is pinned in the OpenAPI descriptions and contract
tests (a create pair differing only in case must both return 201). The
**catch-all check is deliberately the opposite rule** — case-*insensitive*
token matching per the spec (OM-CAT-19); the two rules are independent and
neither substitutes for the other. Uniqueness holds **irrespective of status**
(the constraint does not mention `status`), so a retired code can never be
reused; the same `code` under a different type is accepted (the unique pair,
not the code alone, is guarded).

#### State machine (Q1)

```
            create (always)
               ───────────▶ active ──────────▶ retired
                              │   PATCH {status: retired}    (no path back)
                              │     200 + one event
               active ◀───────┘  PATCH {status: active} on active: 200 no-op, no event
                                 PATCH {status: retired} on retired: 200 no-op, no event
                                 PATCH {status: active} on retired: 409 StateConflict
```

- **Retirement mechanics.** `PATCH {status: "retired"}` on an active entry:
  one guarded conditional update
  `UPDATE … SET status = 'retired', updated_at = now() WHERE id = %s AND status = 'active'`
  **plus the outbox row in the same DSQL transaction**; rowcount 1 → 200 +
  exactly one `ReferenceDataStateChangeEvent`. Rowcount 0 → reload: the row is
  `retired` (a concurrent retirement or a re-application) → **200 no-op, no
  second event** (the first request already published it). The guard makes the
  race effect-free by construction.
- **Reactivation.** `PATCH {status: "active"}` on a retired entry is detected
  from the loaded row **before any update** → 409 `StateConflict`, state
  unchanged, no event. There is **no DELETE route in the contract or the
  router at all** — retire-never-delete is structural (ADR-0021 decision 2).
- **No-op `status: "active"` on an active entry → 200, no event** (pinned
  choice). Rationale: the command is idempotent by domain design — the same
  posture the delivered contracts take for state-idempotent commands
  ("re-applying the same lifecycle state … has no further effect"); a 409
  would break harmless client retries. Every delta scenario stays green: the
  deltas pin only `active → retired` = 200 and `retired → active` = 409.
  `retired → retired` follows the same no-op rule (200, no event).
- **Detection order for PATCH (pinned).** (1) closed key allow-list / `null`
  values → 400 `InvalidInput` naming the key; (2) immutable `type`/`code`
  present → 400 (a payload-validity fault in **every** state); (3) new `name`
  a reserved catch-all token (case-insensitive) → 400 naming the value;
  (4) entry lookup → 404; (5) `status` transition rules → 409. Payload
  validity therefore precedes state evaluation: a patch carrying both `code`
  and `status: "active"` on a retired entry is a **400** (step 2 wins over
  step 5). Content patches (`name`/`description`/`attributes` only) publish
  **no event** — the spec ties events to create and retirement only.
- **Create never accepts `status`** (closed payload; carrying it → 400 naming
  the key) — entries always start `active`, mirroring the delivered
  "create never accepts `lifecycleStatus`" convention.

#### Outbox rows (delivered tables — zero schema/registry change)

Each successful create and retirement writes its outbox row **in the same DSQL
transaction** as the change, into the already-sweeper-registered tables
`product_catalog_outbox` / `service_catalog_outbox` (py-common `OUTBOX_DDL`
shape: `id` uuid == envelope `eventId`, `aggregate_id` = entry id,
`event_type = 'ReferenceDataStateChangeEvent'`, `payload` jsonb = the full
CloudEvents envelope, `created_at`, `published_at` NULL until published).
`OutboxWriter.write` runs `assert_no_secrets` on the full envelope before the
row is written (fail closed); `HubPublisher.publish` runs right after commit
with the component's existing M2M token and marks the row published with a
conditional `UPDATE … WHERE published_at IS NULL` (publisher/sweeper races are
effect-free). Publish failure never affects the API response; the registered
sweeper republishes rows unpublished past 60 s — at-least-once, consumers
dedupe on `eventId`. **No hub change, no `GALAXY_OUTBOX_TABLES` change, no
new event type source.**

#### DynamoDB (Q8)

**No new DynamoDB table.** Creation rides the delivered shared
`galaxy-idempotency` table through `tmf_handler`'s `IdempotencySpec`:

- Effective key `{handler}#{principal}#{sha256(Idempotency-Key)}` (delivered
  `build_effective_key`) — handler-scoped to the component, **principal-scoped**
  (two callers with the same key value get independent records), bounded value.
- Retention/TTL: the delivered 24 h expiry (`_EXPIRES_AFTER_SECONDS`, TTL
  attribute on the shared table) — no TTL design work.
- **Failure does not consume the key**: the delivered handler records the
  result only for a committed command; a 400/403/409/5xx leaves no record, so
  a corrected re-submission with the same key executes. A duplicate key whose
  original **succeeded** returns the original status and body (same resource
  id) and creates exactly one entry.
- The `UNIQUE (type, code)` guard is the backstop against double writes across
  *different* keys (a second create with a different key and the same pair →
  409).
- PATCH/GET carry no idempotency requirement (PATCH: optional key — the
  command is state-idempotent by design; GET: read-only methods are never
  idempotency-wrapped, delivered rule).

**Callback correlation:** N/A — this change has no callback surface (no
external system ever calls the platform; the only inbound edge is the REST API).

#### OCC hot spots

None specific to this resource. There is no shared aggregate row (unlike the
plan coordinator's plan row): entries are independent rows. Concurrency
profiles:

- **Concurrent creates, same `(type, code)`, different keys:** the `UNIQUE`
  constraint is the arbiter — one INSERT commits, the other fails with a
  unique violation (SQLSTATE `23505`), mapped deterministically to **409
  naming the existing entry** (reload by `(type, code)` for the message). This
  is not an OCC retry — the constraint makes exactly one winner.
- **Concurrent patches to one entry:** whole-transaction OCC retry via
  `galaxy_common.db.transaction` (SQLSTATE `40001` / DSQL `OC000`, jittered
  exponential backoff, ≤ 5 attempts — §8.4), re-evaluating the loaded row
  after retry (a reactivation that raced into `retired` still ends in 409).
- **Concurrent retire vs retire:** the guarded conditional update (above) —
  effect-free by construction, no retry needed.
- Transactions stay small and short: one INSERT (+ outbox row) or one guarded
  UPDATE (+ outbox row) per command; no multi-row spans.

### Workflows

**There are no durable functions in this change — zero executions.** The
registry is plain request/response data maintenance inside the existing
event-driven router Lambdas; AGENTS.md §2.2 (plan items as durable executions)
applies to order fulfillment only, and the HLD NFR section already rules out
execution-lifetime concerns. The pinned non-applicability, explicitly:

- **Callbacks (`wait_for_callback`):** none — no external system ever completes
  a platform wait; the API is request/response.
- **Wait-for-condition polling:** none (nothing to poll; no external system).
- **Per-step retry policy:** N/A for durable steps. The handler-side retry
  surface is exactly: DSQL OCC retry (delivered `transaction`, §8.4) and
  idempotency replay. Retry ownership stays layered (AGENTS.md §2.4): the
  outbox sweeper owns event-redelivery retries; nothing retries in two layers.
- **Compensation (saga):** N/A — every mutation is a single small transaction
  (row + outbox row commit atomically); there is no multi-system work to
  compensate. A failed publish is *not* compensated — the sweeper republishes
  (the committed change is the source of truth).
- **PONR:** N/A (no plan items). The closest analogue — the retirement point
  after which an entry cannot be reactivated — is the state machine in §Data
  model, enforced structurally (no UPDATE path back to `active` exists).
- **Jeopardy timers:** N/A. **1-year rollover guard:** N/A (no executions —
  nothing approaches the durable limit). **Invocation type / qualified alias:**
  N/A — the existing router Lambdas keep their existing invocations (API
  Gateway proxy); no alias, version or execution-lifetime change.
- **Coordinator logic / plan-item eligibility:** N/A.

The "workflow" this change does have is the **handler transaction flow**
(§Handlers) plus the **async outbox → hub → bus → listener** propagation
(HLD Flow 2), with the sweeper as the recovery path.

### Handlers

**Router dispatch (both components, additive).** The deployed HTTP APIs carry
one catch-all proxy route (`{API_BASE}/{proxy+}`, ANY) wired to the single
router Lambda — **zero CDK route/integration changes**. Each router's
first-segment dispatch gains `referenceData` alongside its existing families
(product-catalog: `productSpecification`; service-catalog:
`serviceSpecification`/`decompositionRule`/`fulfillmentPattern`/
`decompositionEvaluation`); an unmatched segment still answers the delivered
TMF-shaped 404. The `X-Correlation-Id` bound (TM-03) is enforced by the
existing dispatch pre-check unchanged.

**New route module per component** — `services/product-catalog/src/product_catalog/reference_data.py`
and `services/service-catalog/src/service_catalog/reference_data.py` (thin
handlers over a domain service, AGENTS.md §8.5):

| Route | `tmf_handler` name | Auth | Idempotency | Domain call → output | Events |
|---|---|---|---|---|---|
| `GET /referenceData` | `referenceData.list` | token only | — (GET never wrapped) | `list_entries(offset, limit, type?, status?)` → page + `X-Total-Count` (filtered total) / `X-Result-Count` | none |
| `POST /referenceData` | `referenceData.create` | token + Cedar `manageReferenceData` | `IdempotencySpec(required=True)` | `create_entry(body)` → 201 resource + `Location` | exactly one per success |
| `GET /referenceData/{id}` | `referenceData.item` (GET branch) | token only | — | `get_entry(id)` → resource or 404 | none |
| `PATCH /referenceData/{id}` | `referenceData.item` (PATCH branch) | token + Cedar | `IdempotencySpec(required=False)` | `patch_entry(id, merge_patch)` → updated resource or 400/404/409 | exactly one per retirement |

The `/{id}` handler follows the delivered `item_handler` pattern (one handler,
method-branched business function): the GET branch performs **no** Cedar call
(reads are auth-only, D5); the PATCH branch authorizes **before** any load
(the path id needs no DB read — the delivered sr-1 ordering). Each `tmf_handler`
gets `auth=auth_config()` (required-by-default, handler-side auth so 401s keep
the TMF `Error` body — the delivered pattern).

**Create flow (pinned order).** (1) boundary parse — Pydantic v2 closed model
(`{type, code, name, description, attributes}`; unknown key → 400 naming the
key, including `status`/`id`/`href`/timestamps; required `type`/`code`/`name`;
lengths per contract); (2) `type` ∈ the component's fixed tuple
(`REFERENCE_DATA_TYPES = ("vendor", "accessProvider", "reasonCode")` /
`("milestoneCode", "jeopardyCode")`) — unknown **or missing** → 400 naming the
offending value; (3) `code`/`name` non-empty and within bounds → 400;
(4) shared catch-all validator on `code` then `name` (case-insensitive) → 400
naming the offending value; (5) one DSQL transaction: `INSERT` (status
`active`, `created_by` = caller `sub`) **+ `OutboxWriter.write`** (event spec
`EventSpec(component, "ReferenceDataStateChangeEvent", subject=entry id,
event={"referenceData": {id, type, code, name, status}}, order_id=None)`);
unique violation → reload the existing pair → 409 `StateConflict` naming it;
(6) after commit: `HubPublisher.publish` (never raises — log + metric on
failure, response unaffected), conditional mark-published. Nothing is stored
and no event exists on any rejection path.

**Patch flow (pinned order).** auth + Cedar → closed allow-list / `null` check
(400) → immutable `type`/`code` check (400) → catch-all check on the new `name`
(400) → load (404) → status rules or content update (§Data model › State
machine; the retirement UPDATE is guarded and carries the outbox row in the
same transaction) → commit → publish on retirement only. Whole transaction
wrapped in the delivered OCC retry.

**Shared py-common module (Q6).** New `packages/py-common/src/galaxy_common/reference_data.py`:

- `RESERVED_CATCHALL_TOKENS` — the frozen default list (casefolded):
  `generic, unknown, n/a, none, other, misc, tbd, various, multiple, all, default`.
- `reserved_tokens()` — reads the env override
  `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` (comma-separated; each token
  casefolded and whitespace-trimmed) on **every call** (low-volume admin
  path; makes the override testable without module reload), falling back to
  the constant when unset/empty.
- `assert_entry_values_ok(code, name)` — case-insensitive membership check on
  both fields; raises `TmfApiError(VALIDATION, reason="InvalidInput",
  message naming the offending value)` — the same error primitive the delivered
  domain validators raise, so the handler stays a thin mapper.
- `REFERENCE_STATUS_TRANSITIONS` + `next_status(current, requested)` — the
  state machine of §Data model as a pure function (unit-testable without DB).

Both components import the same module, so OM-CAT-19 enforcement is literally
one rule in two places. The type tuples stay **per component** (each service
owns its fixed set; the table `CHECK` constraints are the database-level
backstop). The list is deliberately not API-maintainable (ADR-0021 decision 3
— circularity).

**Query shaping (both lists).** Delivered `parse_paging` / `parse_fields` /
`apply_fields_one` reuse: schema-violating or empty `offset=`/`limit=` → 400
(no silent clamping); `fields=` top-level allow-list, unknown attribute → 400;
filters exact-match, combined with AND; `X-Total-Count` = the filtered total
(`SELECT count(*)` with the same predicate), `X-Result-Count` = page size.
Malformed (non-UUID) path id → 404 (the delivered `uuid_or_404` — no resource
at that id; no information leak).

### Integration

**None — there is no external integration in this change.** No connector type,
no transport, no mapping template, no simulator scenario, no callback receiver,
no registry row: the registry has no external system behind it (proposal
scope; HLD Integration table row "External systems — None"). The only
outbound edges are the delivered platform ones, reused as-is:

- **Hub publish boundary** — `POST /tmf-api/event/v4/publish` after commit with
  each component's existing dedicated M2M client (ADR-0001/0003/0004 — no new
  identity, no new secret); failure absorbed by the sweeper.
- **Hub outbox sweeper** — already registered for both outbox tables; zero
  change.
- **Cognito JWKS / Verified Permissions** — delivered authN/authZ paths.

No caller-supplied URL is ever fetched — there is no SSRF surface (the only
outbound URL is the fixed hub publish endpoint from stack config).

### MCP and agents

**None in this change** (proposal scope; no agent calls any tool, so no tool
names, guardrails or eval cases ship). The seam for future consumers: each
component's `referenceData` operations in the OpenAPI contracts are kept
strictly TMF630-conformant and are the future AgentCore Gateway tool surface —
the `catalog-design` agent would expose product-catalog types, an
orchestration/fallout agent would read `jeopardyCode` (roadmap #14), with no
rework. Consumers that *validate* references at point of use are separate
future changes (roadmap #6, #14) — this change delivers and governs the
registry only.

### UI (Q7)

**Apps:** Galaxy Studio only — no Project Portal change.

**Route (pinned):** `/operations/reference-data` — one screen, a component
segmented control (`product-catalog` | `service-catalog`) switching the type
enum, the generated client and the API base. One **shared** screen component
parameterized by component (the HLD's open question "share one list component"
— answer: yes, one implementation, two component scopes; the two type sets are
the only difference). Rationale: the maintenance workflow is identical, the
role gate is identical, and the showcase gains nothing from duplicated screens.

**App-shell decision tree (Risks mitigation, pinned):** at build time, if
`apps/studio` is still absent → land a **minimal studio shell** (Vite + React
19 + TanStack Router/Query + the `packages/ui-kit` design tokens + Cognito
PKCE with in-memory tokens + a minimal authenticated app frame) containing
**only**: the auth guard + login redirect, `/operations/reference-data`, and a
404 route — nothing pre-built for other Studio areas. If a parallel change
landed the full shell first → add the route to the existing router and skip
the scaffold (the screens are simply routes). The planner resolves which
branch applies at build time; both branches keep this change's footprint at
the reference-data routes.

**Components (`packages/ui-kit` + studio-local):**

- `DataTable` — the list (columns: type, code, name, status, updated; row
  actions edit / retire). Virtualization not needed at registry scale.
- `StatusBadge` — `active` → success tone (green) **with icon + label**;
  `retired` → neutral/gray with icon + label (status never by color alone).
- `ConfirmAction` — retirement confirmation dialog stating the irreversibility
  ("retired entries cannot be reactivated").
- Create/edit dialog: typed fields (type select restricted to the component's
  fixed types, code, name, description) + `JsonEditor` for `attributes`
  (typed key-value JSON; value shapes preserved, never schema-checked per type
  — the HLD Open Question's pinned answer: preservation + typed-storage
  validation only).
- `EmptyState` (with the create CTA), `ErrorState` (retry + correlation id).

**States (galaxy-ui quality bar):** loading skeleton on the list; empty state;
error state with retry and the request's correlation id; **permission-denied
state** — create/edit/retire affordances are hidden/disabled from
`cognito:groups` (order-operations/admin), and a server 403 still renders the
TMF error message (the UI mirrors Cedar but is never the enforcement point).
**Validation feedback:** the server's TMF 400 message (e.g. the catch-all
rejection naming the reserved value) renders in the form's error banner and
the list's error state — the spec's "UI surfaces the catch-all rejection"
scenario is the server message, not a client-side rule.

**Data + live updates:** generated api-client + TanStack Query only. Mutations
(`useMutation`) invalidate the list query on success — **no AppSync Events
channel is required** (D6/D10: there is no server-side cache to invalidate;
the events exist for external consumers). No polling. Demo/test data comes
from the API (entries created through the screens), never hard-coded.

**`data-testid` conventions (Playwright):** `reference-data-screen`,
`reference-data-component-toggle`, `reference-data-component-product`,
`reference-data-component-service`, `reference-data-list`,
`reference-data-row-{id}`, `reference-data-status-{id}`,
`reference-data-create-button`, `reference-data-form-dialog`,
`reference-data-field-type|code|name|description|attributes`,
`reference-data-submit`, `reference-data-error-banner`,
`reference-data-edit-{id}`, `reference-data-retire-{id}`,
`reference-data-confirm-retire`, `reference-data-empty-state`,
`reference-data-permission-note`.

### Security and IAM (Q4)

**Cedar — one additive fail-closed action per catalog stack.** Two new
`verifiedpermissions.CfnPolicy` resources in the **existing** policy store
(`GalaxyIdentity::Action` namespace; `name/`-prefixed VP names per the
delivered ICA fix), one per catalog stack, following the delivered
`name/catalogManagerManageProductSpecification` naming precedent and the
inventory-sync `manageInventoryAssignment` statement shape:

- `name/productCatalogManageReferenceData` (Galaxy-dev-ProductCatalog stack)
- `name/serviceCatalogManageReferenceData` (Galaxy-dev-ServiceCatalog stack)

Identical statement text (the action entity type is shared; VP is
allow-only, so two permits compose safely and each stack owns its own policy
resource):

```cedar
permit(principal, action == GalaxyIdentity::Action::"manageReferenceData", resource)
when { principal is User && (principal.roles.contains("admin")
     || principal.roles.contains("order-operations")) };
```

- `principal is User` **only** — a machine (Client) principal has no `roles`
  attribute, so the type guard short-circuits the roles lookup and fails
  closed instead of erroring (the delivered ICA-08 pattern): **no M2M system
  client can ever mutate the registry**. Publishing keeps using each
  component's existing publish-binding policy (unchanged).
- `order-operations` is the already-seeded role (no role seed, no Cognito
  group change); `admin` is also covered by the delivered `adminFullAccess`
  blanket — naming it documents the intent (the inventory-sync precedent).
- **Decision path:** every mutation handler calls the delivered
  `galaxy_common.policy.authorize` before any work (components never
  hand-assemble Cedar requests). deny → **403 `Forbidden` + `denied` audit
  entry**; VP timeout/throttling/error → **503 `PolicyServiceUnavailable` +
  `failed` audit entry, fail closed — never a silent allow** (TM-05: an audit
  write failure propagates as a contained 500 and the request *stays denied*).
- **Reads: no Cedar call at all** (D5 — auth-only; there is no
  customer-scoping dimension, product-catalog D8 rationale; the spec's read
  requirement is "any authenticated caller"). No read audit.
- **Build-stage verification (the m-0015 lesson — moto cannot prove Cedar):**
  deploy smoke must show order-operations ACCEPTED on a mutation, a
  customer-project-manager user denied 403, and a **system client** denied on
  a mutation; the test-only `GALAXY_POLICY_FORCE_FAIL=true` toggle pins the
  503 fail-closed path.

**IAM — zero new grants, zero new roles.** The new routes ride the existing
router Lambdas and their existing execution roles:

- DSQL: the delivered cluster-level connect grants cover the new tables in the
  **same database** (grants are not per-table); the migration custom resource
  applies the DDL with the existing DSQL admin-role grant.
- Idempotency: the existing `galaxy-idempotency` grants (all five verbs —
  `GetItem`/`PutItem`/`UpdateItem`/`ConditionCheckItem`/`DeleteItem`, the
  m-0928/m-0015 shared-gateway lesson; delivered, unchanged).
- Verified Permissions `IsAuthorized`, hub publish binding (M2M token +
  Secrets Manager read), CloudWatch/X-Ray: all delivered.
- No new stack, no new HTTP API, no new Lambda, no new queue, no new schedule,
  no new secret, no new wildcard ARN; `cdk-nag` clean with no new
  acknowledgments; Cognito, policy store, outbox sweeper registry,
  ComponentIdentities and EventHub all unchanged.

**Secrets:** none new — publishing reuses each component's existing Secrets
Manager M2M secret (resolved at runtime, in memory only). `OutboxWriter`
runs `assert_no_secrets` on the full envelope before any row is written
(fail closed); reference-data payloads are structurally incapable of carrying
credentials (typed fields + `attributes` JSON, both guarded).

**Callback authentication:** N/A — no callback surface exists.

**Input validation:** Pydantic v2 closed models at every boundary (create and
merge-patch; unknown keys → 400 naming the key; **explicit `null` values →
400**, consistent with the m-1366 ruling's strict closed-payload posture);
fixed-type check; catch-all validator; `X-Correlation-Id` bounded per each
component's delivered rule (product-catalog ≤ 128 chars; service-catalog
`^[A-Za-z0-9._-]{1,64}$`); `Idempotency-Key` required on create (absent → 400
`MissingIdempotencyKey`); parameterized SQL only; no caller-supplied URL
fetches. Trust boundaries and the rest of the security posture are as pinned
in the HLD Security section (handler-side auth so 401s keep the TMF `Error`
body; no gateway authorizer).

### Configuration

- **New environment variable (additive, both router Lambdas, via each
  catalog stack's existing function env):**
  `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` — optional comma-separated override
  of the reserved catch-all list; each token casefolded and whitespace-trimmed
  on read; unset/empty → the `py-common` default constant
  (`RESERVED_CATCHALL_TOKENS`, §Handlers). Read per validation call, so tuning
  the list is an env change (no code release) — the D3 config seam. Malformed
  entries (empty after trim) are ignored, never fatal.
- **No new SSM parameters, no feature flags, no new stack outputs.** All
  existing env of both stacks is unchanged.
- The reserved-token list is deliberately **not** API-maintainable and **not**
  a table (ADR-0021 decision 3): operations editing the rule through the
  registry the rule governs would be circular; tuning it is governance config.

### Error model

Every failure is a TMF-shaped `Error` (`code`, `reason` non-empty; `message`,
`status`, `referenceError`, `@type` optional). There are **no downstream
systems to map** — the only external dependencies are Cognito (authN),
Verified Permissions (authZ) and DSQL, and their failures map as follows:

| Situation | Status | `reason` | Notes |
|---|---|---|---|
| Missing / invalid / expired / wrong-type token, bad audience | 401 | `Unauthorized` (delivered sub-reasons `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience`) | every route, read and write alike |
| Cedar explicit deny on a mutation | 403 | `Forbidden` | + `denied` audit; nothing changed, no event |
| Verified Permissions error/timeout on a mutation | 503 | `PolicyServiceUnavailable` | **fail closed** + `failed` audit; never a silent allow |
| Unknown or missing `type` on create | 400 | `InvalidInput` | message names the offending value |
| `code`/`name` a reserved catch-all token (case-insensitive), create or patch | 400 | `InvalidInput` | message names the offending value (OM-CAT-19) |
| Empty/oversized `code`/`name`; create carrying `status`; unknown payload key (create or patch, incl. immutable `type`/`code`); explicit `null` patch value | 400 | `InvalidInput` | message names the offending key/value |
| Create without `Idempotency-Key` | 400 | `MissingIdempotencyKey` | §8.2 |
| `X-Correlation-Id` over the component's bound; empty/invalid `offset`/`limit`/`fields`/filter values | 400 | `InvalidInput` | boundary validation before any mutation |
| Unknown entry id (also malformed/non-UUID) | 404 | `NotFound` | no information leak |
| Duplicate `(type, code)` on create (irrespective of status) | 409 | `StateConflict` | message names the existing entry (id); the same code under another type is **not** a conflict |
| Reactivation of a retired entry | 409 | `StateConflict` | state unchanged, no event |
| DSQL OCC retries exhausted / connection failure | 503 | `ServiceUnavailable` | delivered mapping |
| Concurrent duplicate command still in progress (idempotency record) | 503 | `CommandInProgress` | delivered mapping |
| Unexpected failure | 500 | `InternalServerError` | contained generic message; logged with the correlation id |

**Downstream mapping notes:** hub publish failure is **never** surfaced to the
caller (the change already committed; the sweeper recovers — log + metric
only). No event is published on **any** error row above. The 409 pair shares
one reason (`StateConflict`) — both are conflicts with the current state of
the entry; the messages disambiguate (the delivered product-catalog already
uses `StateConflict` for its non-uniqueness 409s).

### Test design hooks (Q9)

**No simulators, no seed data required** — there is no external system; smoke
and integration tests create entries through the API itself (the demo story
doubles as the seed: `SITE_ACCESS_DENIED` reason code, `UNDERLAY_SLIP`
jeopardy code, vendor `ACME-FIBER`).

- **Unit (py-common + both services):** the catch-all validator (case-
  insensitivity — `GENERIC`/`Generic`/`n/a`; whitespace trim; env override
  adds and removes tokens; fallback to the default constant; the **patch**
  path through `next_status`/`assert_entry_values_ok`); the state machine as a
  pure function (all four status cases incl. no-ops and the reactivation
  409); create validation **order** (unknown type before catch-all; immutable
  key before status rules); repository SQL parameterization (no f-strings).
- **Contract (`tests/contract/`):** extend `test_product_catalog_contract.py`
  / `test_service_catalog_contract.py` — Schemathesis against the updated
  specs through the delivered `product_catalog_wsgi.py` /
  `service_catalog_wsgi.py` harnesses (the build registers the new routes in
  the harnesses, as delivered). Pinned cases: negative-data rejection
  (explicit `"@type": null`, unknown type, catch-all code/name, duplicate
  pair, reactivation), the **case-sensitivity pair** (`ACME` + `acme` both
  201), no-op `status` 200 with no second event, paging headers under filters
  (`X-Total-Count` = filtered total), `fields=` allow-list (unknown attribute
  400), `Idempotency-Key` replay (same status + same id, exactly one entry),
  missing-key 400, negative auth (401 on every new route).
- **Integration:** DSQL local container (async-index statements adapted per
  galaxy-dsql; dev cluster for the cloud run); the delivered policy fake
  (`GALAXY_POLICY_FORCE_FAIL=true` → 503 fail-closed; allow/deny fakes → 201/
  403); idempotency against moto DynamoDB (replay, failure-does-not-consume);
  outbox assertions (row written in the same transaction; exactly one per
  create/retirement; zero per rejection; content edits publish nothing).
- **Durable-workflow tests:** N/A — no executions exist.
- **UI:** Vitest components (loading/empty/error/permission-denied states;
  validation banner shows the server's 400 message); Playwright e2e of the
  demo story on the `data-testid`s in §UI (create from the UI with no deploy,
  catch-all rejection surfaced, retire → excluded from `status=active` filter,
  still in the unfiltered list).
- **E2E smoke (dev, us-east-2, `aws-toolkit`):** the Migration Plan step 5
  list verbatim (401 unauthenticated; 403 CPM-role; 201 + `Location` for
  order-operations; 400 naming `Generic` with nothing stored; 409 duplicate;
  retire → 200 → readable `retired` + excluded from the active filter; 409
  reactivation; idempotency replay; exactly one event per
  create/retirement on the bus delivered to a registered listener; nothing
  published for rejections) — plus the build-stage Cedar verification rows
  (system client denied on mutation; `GALAXY_POLICY_FORCE_FAIL` → 503).
- **Agent evals:** none (no agents in this change).

*End of Detailed design — LLD complete (technical-designer).*

## For detailed design

Questions the technical-designer must answer (none may change the specs —
if one would, raise it to the product-analyst instead):

1. **Retirement mechanics in the contract:** exact merge-patch handling for
   `status` (D4), the 409 detection order for reactivation vs immutable-field
   patches, and whether a no-op `status: "active"` patch on an active entry
   is 200 or 409 (pick one, keep the deltas' scenarios green).
2. **Code case sensitivity:** confirm exact, case-sensitive matching for
   `UNIQUE(type, code)` (design default) and pin it in the OpenAPI description
   + contract tests.
3. **DSQL DDL** for both tables (CHECK constraints, `CREATE INDEX ASYNC`
   statements, migration custom-resource steps) respecting every §8.4 limit
   (no `CREATE TYPE`, jsonb not indexed, parameterized SQL only).
4. **Cedar policy text** for `manageReferenceData` in both stacks (inventory-
   sync `inventoryManageAssignment` pattern; `principal is User`; role list),
   and the 403/503 audit-entry mapping.
5. **OpenAPI fragments + AsyncAPI channels:** file names under
   `contracts/`, resource schema (`referenceData`), `fields=` allow-list,
   filtered-collection header behavior, Redocly-clean; generation into
   `packages/api-clients`.
6. **Env-var wiring** for the reserved-token override (name, format, default
   constant location in `py-common`) and unit tests for the validator
   (case-insensitivity, patch path, env override).
7. **Studio screens:** exact routes under `apps/studio`, shared list/form
   components in `packages/ui-kit` or local, TanStack Query invalidation after
   mutations, permission-denied and validation-error states, `data-testid`
   conventions for Playwright — plus the minimal app-shell decision tree if
   `apps/studio` is still absent at build time (Risks).
8. **Idempotency wiring** for create (Powertools config, principal-scoped
   key, failure-does-not-consume semantics) consistent with the delivered
   catalogs.
9. **Test plan hooks:** durable-free test levels per galaxy-testing — unit
   (validator, state machine), contract (Schemathesis on the fragments),
   integration (simulator-free: DSQL local + policy fake), e2e smoke list
   from the Migration Plan.