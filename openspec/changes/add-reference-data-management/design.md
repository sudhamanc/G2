# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is intentionally a
> placeholder listing the questions it must answer.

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

*(placeholder — owned by the technical-designer, LLD stage)*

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