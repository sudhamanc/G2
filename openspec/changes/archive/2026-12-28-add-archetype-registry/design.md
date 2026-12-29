# Design

## Context

Motivation is in `proposal.md` ("Why"); normative behavior is in the three spec
deltas (32 requirements / 119 scenarios). Only the current state and constraints
that shape the approach are restated here.

- **Delivered catalogs.** `service-catalog` owns TMF633 service specifications,
  decomposition rules and `fulfillmentPattern` versions (DSL steps carry `name`,
  `ponr`, retry policy and timeout; lifecycle `draft → test → published → retired`
  with a dry-run gate), a DSQL schema with migrations, a same-transaction outbox
  (`service_catalog_outbox`, registered with the event-hub sweeper), an immutable
  configuration audit trail, the Cedar action `manageServiceCatalog` (role
  `serviceDesigner`), and a bounded `ProductCatalogClient` that forwards the
  caller's bearer token (ADR-0005). `product-catalog` owns TMF620 product
  specification versions with environments, approval-gated promotion and
  single-step rollback, audit, the Cedar actions `manageProductSpecification` /
  `approveCatalogPromotion` / `rollbackCatalogPromotion`, and exposes its API
  endpoint to the ServiceCatalog stack as `GALAXY_PRODUCT_CATALOG_URL`.
- **Precedents followed.** ADR-0021 (per-component TMF630-style reference-data
  registry, retire-never-delete, no read cache, sync-only command entry),
  ADR-0026 (environments and promotion, `has`-guarded dev-only authoring forbid),
  ADR-0032 (shared transactional outbox tail), ADR-0005 (catalog-to-catalog
  read forwarding the caller's token), ADR-0023 (runtime SSM configuration).
- **Constraints.** AGENTS.md §2.1 (component ownership; no new component for
  catalog vocabulary), §8.4 (DSQL subset: no `CREATE TYPE`, `jsonb` not indexable,
  `CREATE INDEX ASYNC`, OCC retries, snapshot isolation allows write skew), §8.6
  (fail-closed Cedar, secrets only in Secrets Manager), §7 (us-east-2, no
  VPC/NAT, Free-plan friendly, idle cost near zero), §8.2 (idempotent commands).
  Catalog configuration commands are sync-REST only today; the new registry
  commands follow that (proposal assumption).
- **Deploy topology.** `Galaxy-dev-ProductCatalog` is created before
  `Galaxy-dev-ServiceCatalog`, and the ServiceCatalog stack consumes
  `productCatalog.apiEndpoint`. A reverse cross-stack prop (product-catalog
  consuming the service-catalog endpoint) would close a CloudFormation stack
  cycle. The ServiceCatalog ContentSeed custom resource runs after the
  ProductCatalog ContentSeed.
- **Pattern immutability.** A `published` pattern version cannot be modified
  (delivered `fulfillment-patterns` requirement), so its step names and `ponr`
  flags are stable for the lifetime of the version.

## Goals / Non-Goals

**Goals:**

- Deliver the archetype registry, modifier definitions, resolution query and the
  product-specification declaration entirely inside the existing two catalog
  components, reusing their HTTP APIs, router Lambdas, DSQL clusters, outbox
  sweeper, audit trail and Cedar policy store — no new component, stack, API,
  function, queue, secret or always-on resource.
- Keep the published fulfillment pattern the single source of truth for the
  PONR boundary: the registry stores milestone **names**; the step id is derived
  from the resolved pattern version at resolution time.
- Make both cross-component reads synchronous, bounded and fail-closed (TMF 503)
  with no local projections, so "take effect immediately" and "refuse on
  unavailability" hold by construction.

**Non-Goals:**

- No change to `orchestration`, `service-ordering`, `product-ordering`,
  `billing-bridge`, `inventory-sync` or any simulator; no durable executions and
  no plan-coordinator involvement in this change.
- No UI, agent, MCP tool or simulator work (proposal Out of scope); the new
  read operations are shaped so later MCP exposure needs no redesign.
- No versioning, environment promotion, bulk import or async queue entry for
  archetype/modifier definitions.
- No general migration of arbitrary pre-existing product specification rows;
  only documented seed/backfill of the seed rows (proposal assumption;
  validation advisories VS-ADV-1 and VS-ADV-2 remain accepted residuals).

## Decisions

- **D1 — Registry lives in `service-catalog` as two TMF630-style Galaxy extension
  resource families plus one read-only query.** `/archetype` and `/modifier` are
  served by the existing router Lambda and HTTP API; resolution is a read-only
  `archetypeResolution` operation on the same API. No new service, stack, API,
  function or queue. See
  [ADR-0034](../../../docs/adr/0034-archetype-and-modifier-registry-service-catalog.md).
  *Alternatives rejected:* a new `archetype-registry` component (new stack, API,
  role model for catalog governance data, breaks §2.1 ownership); storing
  archetype configuration on patterns (patterns are versioned for execution and
  free-form, D3); versioned/environment-promoted definitions (deferred; the
  proposal's reference-data governance fits this roadmap row).

- **D2 — The referenced published pattern owns the PONR boundary.** An archetype
  references a `published` pattern version for its base and each variant; the
  pattern must carry exactly one PONR-flagged step, and that step must be named.
  The archetype's default `ponrMilestone` and each variant's override must equal
  that step's name; the registry stores names only and resolution derives the
  step id from the resolved pattern version. Save-time validation rejects any
  mismatch (400 naming milestone, pattern, variant). See
  [ADR-0034](../../../docs/adr/0034-archetype-and-modifier-registry-service-catalog.md).
  *Alternatives rejected:* duplicating PONR step ids in the registry (two
  sources of truth that can drift); flagging a step other than a named milestone
  step (breaks the milestone convention).

- **D3 — Cross-component validation edges are synchronous, forwarded-token,
  bounded and fail-closed, with no cache or projection.**
  `product-catalog` reads the registry to validate declarations at create, patch
  (while `draft`/`test`), transitions to `test`/`active` and promotion rollback;
  `service-catalog` reads active product specifications across all environments
  for its edit/retirement guards and for resolution. Either direction returns a
  TMF-shaped 503 naming the unavailable catalog, stores nothing and publishes
  nothing. See
  [ADR-0035](../../../docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md).
  *Alternatives rejected:* an event-fed local projection in either catalog
  (eventual consistency and a fail-open window, contradicts the fail-closed
  scenarios); a TTL read cache (stale validation against the "immediate effect"
  requirement); a new M2M identity for the reverse edge (reads are
  authentication-only, no Cedar call, and mutations are human-initiated).

- **D4 — The reverse edge avoids a CloudFormation stack cycle via a runtime SSM
  endpoint parameter.** The ServiceCatalog stack writes the non-secret fixed
  parameter `/galaxy/<env>/service-catalog/api-endpoint`; `product-catalog`
  resolves it in-Lambda at first use and caches it per execution environment
  (the URL is deployment-fixed). IAM is a single `ssm:GetParameter` scoped to the
  deterministic parameter ARN (ADR-0023 style). No audience or cross-stack
  dependency is added; the deploy order `ProductCatalog → ServiceCatalog` is
  unchanged. See
  [ADR-0035](../../../docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md).
  *Alternatives rejected:* a CDK cross-stack prop (stack cycle); a CloudFormation
  dynamic reference in the product-catalog Lambda environment (the parameter
  does not exist on first deploy of the earlier stack).

- **D5 — Registry storage is normalized where it is queried and `jsonb` where
  it is evaluated in app.** `service_catalog_archetype` (typed `code` unique,
  `name`, `status` text+CHECK `active|retired`, typed `pattern_id` for the base
  reference, `ponr_milestone`, `applicable_modifiers` jsonb) with child
  `service_catalog_archetype_variant` (typed `archetype_id`, `pattern_id`,
  optional `ponr_milestone_override`, `condition` jsonb) and
  `service_catalog_modifier` (typed `code` unique, `value_type` text+CHECK
  `enumerated|integer`, `minimum`/`maximum`, `allowed_values` jsonb, `status`
  text+CHECK). Typed columns and async indexes cover every field used to filter,
  deduplicate, reserve a pattern or guard retirement; `jsonb` columns
  (`applicable_modifiers`, `condition`, `allowed_values`) are evaluated in
  memory and never filtered or sorted (DSQL rule §8.4). See
  [ADR-0034](../../../docs/adr/0034-archetype-and-modifier-registry-service-catalog.md).
  *Alternatives rejected:* one jsonb document per archetype (pattern-reference
  guards and reservation would scan and could not be indexed); storing variants
  inline (same reason).

- **D6 — Governance follows the reference-data pattern.** Active → retired only,
  never deleted (no DELETE route or statement), no reactivation (409), content
  editable in place while active and audited with prior/new values, no
  versioning and no environments, events on create and retirement only (same
  transaction outbox), sync-REST-only commands (deviation from §8.2,
  identical to ADR-0021 decision 6), sync-only resolver. See
  [ADR-0034](../../../docs/adr/0034-archetype-and-modifier-registry-service-catalog.md).
  *Alternatives rejected:* DELETE with soft-delete flag (contradicts
  retire-never-delete); async queue entry now (no consumer, seam preserved);
  environment-promoted definitions (out of scope).

- **D7 — One new fail-closed Cedar action for registry mutations; reads stay
  authentication-only.** `manageArchetypeRegistry` is added to the existing
  policy store, permitted for `serviceDesigner` (admin through the existing
  blanket), `principal is User` only; a VP outage denies. The dev-only authoring
  forbid of ADR-0026 does not apply because archetype/modifier definitions carry
  no environment. Product-specification mutations keep their existing
  `catalogManager` gating. Registry reads (and resolution) require a valid token
  and no Cedar decision, consistent with delivered catalog reads. See
  [ADR-0034](../../../docs/adr/0034-archetype-and-modifier-registry-service-catalog.md).
  *Alternatives rejected:* reusing `manageServiceCatalog` (would attach the
  environment-scoped dev-only forbid to environment-less resources and mix
  action semantics).

- **D8 — The pattern-retirement and reservation guards are local to
  `service-catalog`.** The delivered pattern retirement guard (which checks
  service-specification references) is extended to refuse retiring a published
  pattern referenced as base or variant by **any** archetype, active or
  retired (409 naming the archetype, no event). The reservation rule checks
  that a pattern version referenced by an active archetype is not referenced by
  another active archetype (400 naming both). Both queries run against local
  DSQL tables. See
  [ADR-0034](../../../docs/adr/0034-archetype-and-modifier-registry-service-catalog.md).
  *Alternatives rejected:* guarding only at archetype activation (allows both
  invariants to break later); a cross-component check (patterns are owned by
  the same component).

- **D9 — Seed content is inserted directly in final state without cross-component
  calls.** `service-catalog`'s ContentSeed seeds the six published base/variant
  patterns (with matching dry-run rows and their named PONR-flagged steps), the
  eight modifier definitions, the six archetypes and the construction variant,
  idempotently, emitting no events. `product-catalog`'s ContentSeed seeds the
  declarations of its seed product specification versions from the same seed
  catalogue constants and does not call the registry API (the registry stack does
  not exist yet at that deploy point). Already-deployed seed rows are backfilled
  by the idempotent seed/migration. See
  [ADR-0035](../../../docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md).
  *Alternatives rejected:* seeding product-catalog declarations through the
  registry API (deploy-order dependency); a reverse deploy order (would move the
  endpoint-resolution problem to the other side and churn delivered config).

## Risks / Trade-offs

- **Availability coupling between the catalogs** → product-specification
  declaration mutations return 503 while service-catalog is unavailable, and
  service-catalog edit/retire/resolution return 503 while product-catalog is
  unavailable. Mitigated by bounded clients (small tables, at most two short
  GETs), no retry storms, and explicit fail-closed specs; read-only operations
  not needing the peer stay available.
- **Cross-component write skew** (a registry edit guard and a product-spec
  activation can race under DSQL snapshot isolation across two databases) →
  both handlers re-read the peer and re-validate immediately before their
  OCC-retried write transaction; the residual sub-second race at showcase
  (human-driven, low-concurrency) configuration volume is accepted and flagged
  for the threat model.
- **CloudFormation cycle** if product-catalog consumed the service-catalog
  endpoint through a stack prop → resolved by the runtime SSM parameter (D4);
  a missing/misconfigured parameter fails closed as 503 and is caught by the
  deploy smoke test.
- **BREAKING declaration requirement** → existing product-catalog seeds, tests
  and generated clients must supply the declaration in the same change; the
  deployed seed rows are backfilled; acceptance tests updated.
- **Guard scans can page** → guard reads the active product-specification
  collection (all environments) through the bounded client; at showcase volume
  it is one or two pages; the client's total timeout caps the worst case and
  turns it into a fail-closed 503.
- **Patterns accumulate** because a pattern referenced by any archetype (even
  retired) can never be retired → accepted by the spec; designers create a new
  pattern version when an archetype needs a different pattern.
- **Residual validation advisories** → pre-change active rows without a
  declaration are only covered by seed backfill and promotion approval copies
  declarations verbatim (VS-ADV-1); a new active archetype may reuse a pattern
  held by a retired archetype (VS-ADV-2). Both are accepted spec-level
  residuals, recorded here for the threat model and docs.

## Migration Plan

1. **Contracts first:** add `archetype`, `modifier`, `archetypeResolution`
   operations and schemas to `contracts/openapi/service-catalog.yaml`; add
   `archetype`/`modifiers` fields and the `archetype` collection filter to
   `contracts/openapi/product-catalog.yaml`; add `ArchetypeStateChangeEvent`
   and `ModifierStateChangeEvent` messages to
   `contracts/asyncapi/service-catalog.yaml`; regenerate clients.
2. **`service-catalog` (additive):** new migrations create the three tables and
   async indexes; router routes, domain validation, guards, resolution, SSM
   endpoint parameter, `manageArchetypeRegistry` Cedar policy, seed content for
   patterns/modifiers/archetypes (published, with dry-run rows, no events).
3. **`product-catalog` (additive plus backfill):** new migration adds
   `archetype_code` and `modifiers` to `product_specification` with the
   `archetype_code` async index and backfills the seed rows; handlers enforce
   the declaration at create/patch/transition/rollback, add the `archetype`
   filter and `fields=` exposure; seed content supplies declarations; IAM
   `ssm:GetParameter` grant for the service-catalog endpoint parameter.
4. **Deploy order unchanged** (`ProductCatalog → ServiceCatalog`); the
   product-catalog seed runs without calling the registry, the service-catalog
   seed populates the registry, then the deploy smoke tests exercise a
   declaration create, an archetype create and a resolution.
5. **Rollback:** all DDL is additive (new tables and nullable columns with
   backfill); redeploying the previous versions leaves the new tables/columns
   inert. Registry rows are never deleted, so rollback loses no audit or
   reference history. A rollback that restores the old product-catalog version
   removes the declaration requirement (pre-existing behavior) — no data loss.

## Open Questions

- Exact `applicableModifiers` subsets for the five archetypes other than
  `managed-hardware-service` and the step composition of the seeded base and
  construction patterns (seed data; editable through the API; the specs pin only
  "non-empty", the eight-modifier set for `managed-hardware-service`, and the
  named PONR steps). Deferrable to the tasks without changing specs.
- The exact TMF630 query-parameter shape of the `archetypeResolution` read
  operation (version-id parameter, `fields=`, response wrapper) — contract/LLD
  detail; the semantics are fixed by the specs.

## High-level design

### Component view

```mermaid
flowchart LR
  classDef isNew fill:#e8f4fd,stroke:#1f6feb,stroke-width:2px
  classDef isExisting fill:#f6f8fa,stroke:#57606a

  subgraph Callers ["Callers (existing)"]
    SD["Service designer (Cognito JWT)"]
    CM["Catalog manager (Cognito JWT)"]
    RD["Any authenticated reader"]
    LIS["TMF688 registered listener"]
  end

  subgraph SVC ["service-catalog (existing stack, existing router Lambda)"]
    SCAPI["HTTP API: TMF633 base + NEW /archetype, /modifier, /archetypeResolution routes"]
    SCGUARD["NEW archetype/modifier validation, guards, reservation<br/>existing pattern retirement guard extended"]
    SCRES["NEW resolution logic"]
    SCDB[("DSQL: NEW service_catalog_archetype, _archetype_variant, _modifier<br/>existing pattern, outbox, audit tables")]
    SCSEED["NEW seed content in existing ContentSeed"]
  end

  subgraph PRD ["product-catalog (existing stack, existing router Lambda)"]
    PCAPI["HTTP API: TMF620 productSpecification + NEW archetype, modifiers, archetype filter"]
    PCDECL["NEW declaration validation, lifecycle/rollback revalidation"]
    PCDB[("DSQL: existing product_specification + NEW archetype_code, modifiers columns<br/>existing outbox, audit tables")]
    PCSEED["NEW declaration seed content in existing ContentSeed"]
  end

  subgraph PLAT ["Platform (existing)"]
    COG["Cognito user pool"]
    VP["Verified Permissions policy store + NEW Cedar action manageArchetypeRegistry"]
    SSM["NEW SSM standard parameter: service-catalog API endpoint"]
    HUB["event-hub publish boundary (TMF688 hub)"]
    BUS["EventBridge custom bus"]
    SWEEP["event-hub outbox sweeper, 1-min schedule"]
  end

  SD --> SCAPI
  CM --> PCAPI
  RD --> SCAPI
  RD --> PCAPI
  COG -.-> SCAPI
  COG -.-> PCAPI
  SCAPI --> SCGUARD
  SCAPI --> SCRES
  SCGUARD --> SCDB
  SCRES --> SCDB
  SCRES --> PCAPI
  PCAPI --> VP
  SCAPI --> VP
  PCAPI --> PCDECL
  PCDECL --> PCDB
  PCDECL --> SSM
  PCDECL -->|"sync registry read, forwarded caller JWT (NEW edge)"| SCAPI
  SCGUARD -->|"sync active-spec read, forwarded caller JWT (NEW reads)"| PCAPI
  SCAPI --> HUB
  PCAPI --> HUB
  HUB --> BUS
  BUS --> LIS
  SWEEP --> SCDB
  SWEEP --> HUB
  SCSEED --> SCDB
  PCSEED --> PCDB

  class SCAPI,SCGUARD,SCRES,SCDB,SCSEED,PCAPI,PCDECL,PCDB,PCSEED,SSM isNew
  class SD,CM,RD,LIS,COG,VP,HUB,BUS,SWEEP isExisting
```

### Responsibilities and TMF mapping

| Component | Responsibility in this change | Interface / resource (TMF API) | Capability |
|---|---|---|---|
| `service-catalog` | Owns archetype definitions (base pattern, applicable modifiers, default soft-PONR milestone, variant rules) and modifier definitions; enforces active-only references, reservation, disjointness, PONR-step consistency, active-specification guards; exposes resolution; extends the pattern-retirement guard | TMF633 Service Catalog Management base + Galaxy extensions `archetype`, `modifier` (TMF630-style, `/tmf-api/serviceCatalogManagement/v5/archetype`, `/modifier`) and read-only `archetypeResolution`; existing `fulfillmentPattern` unchanged except its retirement guard | `service-catalog`, `fulfillment-patterns` |
| `product-catalog` | Stores and exposes the product-specification `archetype` + `modifiers` declaration; validates it against the registry at creation, patch, lifecycle transitions and promotion rollback; filters collections by archetype | TMF620 v5 Product Catalog Management `productSpecification` with added `archetype`, `modifiers` attributes and `archetype` collection filter; existing transition/promotion operations revalidate | `product-catalog` |
| `identity-access` | Exists (roles already seeded): authorizes registry mutations and product-catalog mutations | TMF672 roles; existing `serviceDesigner`, `catalogManager`; new Cedar action `manageArchetypeRegistry` in the existing policy store | `identity-access` |
| `event-hub` | Publishes and delivers the two new registry events; existing TMF688 subscriptions and sweeper | TMF688 hub/listener, `POST /hub` subscriptions on the new event types (no change to hub behavior) | `event-hub` |
| `orchestration`, `service-ordering`, `product-ordering`, `billing-bridge` | Unchanged consumers of the delivered DSL and catalog APIs; no new coupling to the registry in this change | TMF701, TMF641, TMF622, TMF678 shapes unchanged | unchanged |

### Key flows

**1. Sync main path — product specification declaration validated against the registry**

```mermaid
sequenceDiagram
    autonumber
    actor CM as Catalog manager
    participant PCA as product-catalog API (router Lambda)
    participant VP as Verified Permissions
    participant SCA as service-catalog API (router Lambda)
    participant SCDB as service-catalog DSQL
    participant PCDB as product-catalog DSQL
    CM->>PCA: POST /productSpecification with archetype, modifiers, Idempotency-Key, Bearer JWT
    PCA->>VP: IsAuthorized manageProductSpecification (fail-closed)
    VP-->>PCA: ALLOW
    PCA->>PCA: closed parse: archetype and one declaration per applicable modifier present
    PCA->>SCA: GET /archetype filtered by code (forwarded Bearer, X-Correlation-Id, traceparent)
    SCA->>SCDB: read archetype by code
    SCDB-->>SCA: archetype definition
    SCA-->>PCA: 200 archetype with applicableModifiers and status
    PCA->>SCA: GET /modifier status=active (forwarded Bearer)
    SCA->>SCDB: read active modifier definitions
    SCDB-->>SCA: modifier definitions
    SCA-->>PCA: 200 active modifier definitions
    PCA->>PCA: validate active archetype, applicable modifier set, values and bounds in domain
    PCA->>PCDB: transaction: insert product_specification plus audit record
    PCDB-->>PCA: committed
    PCA-->>CM: 201 Created with Location
```

**2. Sync main path — service designer creates an archetype (local validation, reservation, outbox)**

```mermaid
sequenceDiagram
    autonumber
    actor SD as Service designer
    participant SCA as service-catalog API (router Lambda)
    participant VP as Verified Permissions
    participant SCDB as service-catalog DSQL
    participant HUB as event-hub publish boundary
    SD->>SCA: POST /archetype with code, name, pattern, ponrMilestone, applicableModifiers, patternVariants, Idempotency-Key
    SCA->>VP: IsAuthorized manageArchetypeRegistry (fail-closed)
    VP-->>SCA: ALLOW
    SCA->>SCDB: load base and variant pattern versions with their steps
    SCDB-->>SCA: published pattern versions
    SCA->>SCDB: load modifier definitions for applicableModifiers
    SCDB-->>SCA: active modifier definitions
    SCA->>SCA: validate: patterns published, exactly one named PONR step, milestone names match, modifiers active, variant conditions applicable and enumerated and allowed, pairwise disjoint, pattern not reserved by another active archetype
    SCA->>SCDB: transaction: insert archetype, variant rows, audit record, outbox row
    SCDB-->>SCA: committed
    SCA->>HUB: publish ArchetypeStateChangeEvent (M2M token, CloudEvents envelope)
    HUB-->>SCA: accepted
    SCA-->>SD: 201 Created with Location
```

**3. Sync read — archetype resolution for a product specification version (read-only)**

```mermaid
sequenceDiagram
    autonumber
    actor C as Any authenticated caller
    participant SCA as service-catalog API (router Lambda)
    participant PCA as product-catalog API (router Lambda)
    participant PCDB as product-catalog DSQL
    participant SCDB as service-catalog DSQL
    C->>SCA: resolve archetype for productSpecificationVersionId, Bearer JWT
    SCA->>PCA: GET /productSpecification by id (forwarded Bearer, X-Correlation-Id, traceparent)
    PCA->>PCDB: load version with archetype, modifiers, lifecycleStatus
    PCDB-->>PCA: version
    PCA-->>SCA: 200 product specification version
    SCA->>SCDB: load archetype by code, modifier definitions, pattern steps
    SCDB-->>SCA: registry state
    SCA->>SCA: reject retired archetype or stale declaration (409 naming item), match variant conditions (pairwise disjoint means at most one), else base, resolve pattern version, matched variant or none, effective milestone name and step id
    SCA-->>C: 200 resolved pattern version, matched variant or none, ponrMilestone name and stepId
```

**4. Async path — registry event delivery and sweeper recovery**

```mermaid
sequenceDiagram
    autonumber
    participant SCA as service-catalog router Lambda
    participant SCDB as service-catalog DSQL outbox
    participant HUB as event-hub publish boundary
    participant BUS as EventBridge custom bus
    participant LIS as registered TMF688 listener
    participant SWP as event-hub outbox sweeper (1-min schedule)
    Note over SCA,SCDB: state change and outbox row commit in one DSQL transaction
    SCA->>HUB: publish ArchetypeStateChangeEvent or ModifierStateChangeEvent (CloudEvents, source urn:galaxy:service-catalog)
    alt publish accepted
        HUB->>BUS: PutEvents
        BUS->>LIS: deliver to subscription queue or callback
        LIS-->>LIS: dedupe on eventId (at-least-once)
    else publish fails: timeout, 5xx or hub unavailable
        SCA-->>SCA: absorb failure, request still succeeds, outbox row stays unpublished
        SWP->>SCDB: sweep unpublished outbox rows every minute
        SWP->>HUB: republish
        HUB->>BUS: PutEvents
        BUS->>LIS: deliver
    end
```

**5. Failure path — fail-closed cross-component guards**

```mermaid
sequenceDiagram
    autonumber
    actor SD as Service designer
    participant SCA as service-catalog API
    participant PCA as product-catalog API
    actor CM as Catalog manager
    SD->>SCA: PATCH /modifier value domain or retire archetype
    SCA->>PCA: GET /productSpecification lifecycleStatus=active (all environments, forwarded Bearer)
    PCA-->>SCA: timeout or 5xx: product-catalog unreachable
    SCA-->>SD: 503 TMF Error naming product-catalog, nothing stored, no audit, no event
    Note over SCA,PCA: mirror direction when the registry is unreachable
    CM->>PCA: POST /productSpecification or transition to test or active
    PCA->>SCA: registry read (forwarded Bearer)
    SCA-->>PCA: timeout or 5xx: registry unreachable
    PCA-->>CM: 503 TMF Error naming the archetype and modifier registry, nothing stored, no event
```

**6. Governance refusal — retiring a pattern referenced by an archetype**

```mermaid
sequenceDiagram
    autonumber
    actor SD as Service designer
    participant SCA as service-catalog API
    participant SCDB as service-catalog DSQL
    SD->>SCA: request fulfillmentPattern transition published to retired
    SCA->>SCDB: check existing service-specification references and NEW archetype base and variant references
    SCDB-->>SCA: archetype managed-hardware-service references the pattern
    SCA-->>SD: 409 TMF Error naming the archetype, pattern stays published, no FulfillmentPatternStateChangeEvent
```

**Failure recovery summary**

| Failure | Outcome | Recovery |
|---|---|---|
| Peer catalog unreachable, timeout, 5xx, malformed or oversize response | 503 naming the unavailable catalog; nothing stored; no audit; no event | Caller retries the operation later (Idempotency-Key makes create retries safe) |
| Validation mismatch: unknown/retired/draft/test pattern, milestone mismatch, missing/unknown/retired modifier, non-applicable modifier, disallowed value, bad bounds, empty/overlapping/integer/non-applicable variant condition, reused pattern | 400 naming the offending item; nothing stored | Correct the payload |
| Stale declaration at transition, promotion rollback or resolution; retired archetype at resolution | 409 naming the item; state unchanged; no event/audit | Fix the declaration or registry entry |
| Guard conflict: retirement or edit would invalidate an active declaration | 409 naming the active specification version or archetype; unchanged | Adjust active declarations first |
| Post-commit event publish failure | Request succeeds; outbox row unpublished | Event-hub sweeper republishes within about a minute; listeners are at-least-once and dedupe on `eventId` |
| OCC serialization conflict in DSQL | Retried with jittered backoff (existing pattern) | Transparent to the caller |
| Concurrent guard vs activation across the two catalogs | Residual sub-second race, accepted at showcase scale | Both handlers re-read and re-validate before writing; flagged for the threat model |

### Events and interfaces

**Produced (CloudEvents 1.0, `source = urn:galaxy:service-catalog`, `correlationid` extension, no `orderid`, same-transaction outbox):**

| CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|
| `galaxy.service-catalog.ArchetypeStateChangeEvent` | `service-catalog` | Registered TMF688 hub listeners (external and future in-platform consumers); none added in this change | Announces archetype creation (`active`) and retirement (`retired`); payload names `code` and `status`, subject is the archetype id |
| `galaxy.service-catalog.ModifierStateChangeEvent` | `service-catalog` | Registered TMF688 hub listeners; none added in this change | Announces modifier creation and retirement; payload names `code` and `status`, subject is the modifier id |

Content edits, rejected changes, resolution and seeding publish nothing. Existing
events (`ProductSpecificationStateChangeEvent`,
`ServiceSpecificationStateChangeEvent`, `DecompositionRuleStateChangeEvent`,
`FulfillmentPatternStateChangeEvent`, `PromotionStateChangeEvent`) are unchanged
and continue to be published by the delivered transitions where they apply.

**Consumed:** none new. `product-catalog` deliberately does not consume registry
events (synchronous validation, D3). No new queues or DLQs; any external listener
subscription to the new event types uses the existing TMF688 hub and its existing
subscription provisioning.

**Interfaces:**

- `service-catalog` exposes `/archetype` (collection GET with `offset`/`limit`,
  `fields=`, `status` filter; POST with `Idempotency-Key`), `/archetype/{id}`
  (GET, merge-patch PATCH, no DELETE), `/modifier` and `/modifier/{id}` (same
  shapes), and the read-only `archetypeResolution` query.
- `product-catalog` exposes the delivered `productSpecification` operations with
  the added `archetype` and `modifiers` attributes, `fields=` selection and the
  `archetype` collection filter.
- Catalog-to-catalog reads: `product-catalog` → registry (archetype by code and
  active modifier definitions; at most two bounded GETs); `service-catalog` →
  active product specifications (filtered by `lifecycleStatus=active`,
  optionally by `archetype`; all environments). All calls carry the forwarded
  bearer token, `X-Correlation-Id` and `traceparent`.

### Data ownership

| Owner | Owns | Notes |
|---|---|---|
| `service-catalog` | Archetype definitions including variant rules; modifier definitions; fulfillment pattern versions; configuration audit records; outbox rows | The registry is the sole source of archetype/modifier data; nothing is copied to `product-catalog` |
| `product-catalog` | Product specification versions including their `archetype` and `modifiers` declaration, characteristics, service links, environment, promotions; audit records; outbox rows | Declaration is content owned by `product-catalog`; the registry is never projected locally |
| Derived (not stored) | `archetypeResolution` result: matched variant, resolved pattern version, effective milestone name and step id | Computed per query from the product specification version, the registry and the resolved pattern's steps (`stepId` derived, never stored) |
| Read models | Existing order/plan/project projections | Unaffected; no new projection is added by this change |

### Integration

- **Internal systems touched:** `product-catalog` and `service-catalog` (new
  synchronous cross-catalog reads in both directions), `event-hub` (publish
  boundary and existing sweeper), `identity-access` (existing Cognito/Verified
  Permissions store, one new Cedar action), SSM Parameter Store (one fixed
  non-secret endpoint parameter). No external simulator, CPQ, Cosmos, OSO or NRM
  integration.
- **Transport:** synchronous REST over the existing API Gateway HTTP APIs for
  catalog-to-catalog reads; HTTPS to the event-hub publish boundary; EventBridge
  for event distribution. No queue entry for registry commands (sync-only).
- **Authentication:** Cognito JWT on every HTTP route; cross-component calls
  forward the caller's own bearer token (ADR-0005), with `X-Correlation-Id` and
  `traceparent`; event publication uses the existing dedicated service-catalog
  M2M publisher identity. No new identity, audience entry or secret.
- **Simulator behavior:** not applicable (no simulator touched).
- **Test doubles needed:** injectable transport/connection factory on the new
  bounded `ServiceCatalogClient` (product-catalog) and on the extended
  `ProductCatalogClient` (service-catalog) to simulate timeout, 5xx, malformed
  response and oversize response for fail-closed tests; faked DSQL repositories
  per component (existing pattern) for handler and migration tests; SSM endpoint
  resolution stubbed in unit tests; integration tests against both components' local
  runners with one real peer and one stubbed peer.
- **Deploy/integration constraint:** deploy order unchanged; seed content
  inserted directly without cross-component calls (D9); smoke sequence includes
  declaration create, archetype create and resolution.

### Agents and MCP

| Operation | MCP tool | Agent |
|---|---|---|
| `/archetype` reads, `/modifier` reads, `archetypeResolution` | None in this change | None; the read shapes are TMF630-conformant so a later change can expose them through AgentCore Gateway without redesign |
| Registry mutations and product-specification declaration | None in this change | None |

No agent, MCP tool, model profile or eval set changes. Future agent consumers
must treat registry and tool output as untrusted input (AGENTS.md §2.5).

### Security

- **Trust boundaries.**
  1. Public clients → catalog HTTP APIs (existing; Cognito JWT, handler-side
     authentication).
  2. `product-catalog` → `service-catalog` (new internal edge; fixed base URL
     from SSM; forwarded user token; response parsed into a closed model,
     size-capped).
  3. `service-catalog` → `product-catalog` (existing edge, extended with a
     paged collection read).
  4. Catalog → event-hub publish boundary (existing M2M binding;
     `sourceComponent = service-catalog`).
  5. Event bus → listeners (existing; no change).
- **Authentication:** every new and changed route requires a valid Cognito JWT;
  missing or invalid token is 401 before any work. Cross-component calls forward
  the caller's token; no service-to-service credential is stored or logged.
- **Authorization:** registry mutations require Cedar `manageArchetypeRegistry`
  (new, fail-closed, `principal is User`, `serviceDesigner` role; admin via
  existing blanket); product-specification mutations keep
  `manageProductSpecification` (`catalogManager`); promotion approval/rollback
  keep their existing actions. Reads and resolution require a valid token and no
  Cedar decision (no customer-scoping dimension). Fail-closed on VP
  unavailability.
- **Secrets:** none new. The existing service-catalog M2M publisher secret stays
  in Secrets Manager and the product-catalog M2M client is untouched. The SSM
  parameter is a non-secret endpoint URL. No credential in code, repo, database,
  logs or events.
- **Data classification:** catalog configuration data (product and service
  definitions with their governance values) and configuration audit records
  including acting principal; no PII, no customer data, no payment data, no
  secrets. Cross-component payloads are catalog definitions only; events carry
  resource id, code and status.
- **Input validation and SSRF:** cross-component base URLs are fixed
  configuration, never derived from request data; path ids canonicalised as
  UUIDs; headers sanitised; bounded timeouts, no redirects, response caps; all
  payloads parsed with closed models rejecting unknown fields; SQL parameterized
  only; code patterns and payload sizes bounded; variant and modifier counts
  bounded at validation. The event listener treats events as untrusted data.
- **Governance integrity:** no DELETE route or statement for archetypes and
  modifiers; retire-never-delete; no reactivation; guards fail closed and write
  no audit record or event on rejection; the pattern-retirement guard spans all
  archetypes (active and retired).
- **Threat model inputs for the security reviewer:** the new reverse edge
  (2), the SSM parameter grant and its failure mode (D4), the two Cedar action
  sets and role matrix, the fail-closed paths, guard write skew, the accepted
  residuals VS-ADV-1/VS-ADV-2 and the absence of DELETE.

### NFRs

- **Latency targets (sync, p95):** registry reads and resolution ≤ 400 ms (p99
  ≤ 900 ms); registry mutations ≤ 500 ms; product-catalog create/patch/transition
  /rollback with registry validation ≤ 700 ms. Each cross-component GET budgeted
  at ≤ 250 ms p95, hard-capped at 1 s connect / 3 s total per request (mirrors
  the delivered client). Guard collection read ≤ 1 s p95 (one or two pages at
  showcase volume). Cold starts unchanged (existing router Lambdas).
- **Expected volumes (showcase):** 6 archetypes, 8 modifiers, up to a few dozen
  pattern variants; product specification versions up to a few hundred across
  three environments; registry mutations human-driven (< 5 ops/s peak); one
  event per create or retirement.
- **Availability:** no new components or capacity; cross-catalog mutation paths
  are coupled to the peer's availability and fail closed with 503; read paths
  that need only local data stay available; OCC retries absorb serialization
  conflicts; events at-least-once with dedupe on `eventId` and sweeper recovery
  within about a minute.
- **Resource budget:** no new Lambda functions, HTTP APIs, SQS queues, EventBridge
  rules, secrets or data stores; two index builds and a handful of DSQL rows per
  definition; at most two additional outbound HTTPS calls on a product-catalog
  mutation and at most two on a guard or resolution.
- **Idle-cost note:** idle cost stays near zero — no new always-on or
  hourly-charged resource, no new DSQL cluster, no ElastiCache, no VPC/NAT.
  Added cost is the existing Lambdas' request time, negligible DSQL storage,
  standard SSM parameters (no charge), EventBridge events billed per event at
  pennies, and any listener cost the listener owns.
- **Test criteria:** unit tests for every validation and guard rule (archetype
  shape, modifier domain, pattern state, single named PONR step, milestone
  match, variant applicability and disjointness, reservation, retirement and
  edit guards, stale declaration, resolution determinism and no-side-effect);
  handler tests with injected peer transports covering 400/401/403/404/409/503
  and "nothing stored, no audit, no event"; migration and seed tests including
  the backfill and idempotency; contract tests (Schemathesis) over both OpenAPI
  files and the new AsyncAPI messages; outbox/event tests including publish
  failure and sweeper republish; updated existing product-catalog seed and
  activation tests for the BREAKING declaration; traceability matrix mapping
  every one of the 119 scenarios to a passing test; lint, type checks, contract
  lint and `npx openspec validate add-archetype-registry --strict`.

### AWS fit

Services used (all already deployed except one SSM standard parameter): Amazon
API Gateway HTTP API + Lambda (existing router Lambdas), Aurora DSQL (existing
cluster, new tables), Amazon EventBridge custom bus + SQS/DLQ delivery (existing
event hub), Amazon Verified Permissions (existing policy store, one new Cedar
action), Amazon Cognito (existing user pool), AWS Systems Manager Parameter
Store (one new standard String parameter), Secrets Manager (no new secret),
CloudWatch/Powertools logs and metrics (existing). This change is us-east-2
only, uses no VPC, NAT, VPN, Direct Connect or Transit Gateway, no cross-Region
feature, no Lambda@Edge, no StackSets, no MSK/Kinesis/MQ/ElastiCache, and no
hourly-charged service; it is Free-plan compatible. Every resource inherits the
existing `project=galaxy`, `env=dev`, `component=<component>` tags; IAM stays
least-privilege (one scoped `ssm:GetParameter` grant on product-catalog, one
Cedar policy statement on service-catalog) and `cdk-nag` stays clean.

### For detailed design

1. **Contracts:** exact paths, parameter names, schemas and error codes for
   `/archetype`, `/modifier`, `archetypeResolution`; `code` and `status` filters;
   `fields=` allow-lists; `ProductSpecification` `archetype`/`modifiers` shapes,
   the `archetype` filter and `fields=` exposure; the AsyncAPI message payloads
   (`ArchetypeStateChangeEvent`, `ModifierStateChangeEvent`) and their examples;
   the `503`/`409` reason strings naming the peer catalog or offending item.
2. **DSQL DDL and migrations:** column types, CHECK sets, `UNIQUE(code)`,
   foreign-key-like references (or app-level integrity), `CREATE INDEX ASYNC`
   for `code`, `status`, `pattern_id`, `archetype_id`; `jsonb` columns never
   indexed; `product_specification` `archetype_code`/`modifiers` add, index and
   seed backfill; migration numbering and ordering for both services; OCC retry
   wrapper placement; write-skew mitigation inside the OCC-retried transaction.
3. **Handler validation order and transaction boundaries:** authn → authz →
   closed parse → immutability/state rules → local existence and reference
   checks → cross-component peer read → candidate-state guard evaluation →
   single DSQL transaction (write + outbox + audit) → post-commit publish;
   Idempotency-Key handling for creates; the error matrix for every scenario;
   what triggers a peer read (content-only edits do not).
4. **Cross-component clients:** the bounded `ServiceCatalogClient` in
   product-catalog (endpoint resolution from SSM with per-environment caching,
   `ssm:GetParameter` grant, timeouts, size cap, no redirects, header
   sanitisation, token never logged); the `ProductCatalogClient` extension for
   the active-specification collection read with filters and paging; parsing
   the new declaration fields into the typed view; failure mapping to 503.
5. **Guard and resolution algorithms:** which operations call the active-spec
   collection read (archetype `applicableModifiers`/`ponrMilestone`/`pattern`/
   `patternVariants` edits and retirement; modifier domain edits and retirement;
   resolution); how a candidate edit is applied in memory and every active
   declaration re-evaluated; the all-environment read; resolution variant
   matching, PONR step lookup from pattern steps, and the 404/409/503 outcomes;
   the pattern-retirement guard query and its interaction with the existing
   service-specification reference guard and delete route.
6. **Seed catalogue details:** exact six archetype definitions (name, base
   pattern, default PONR milestone, applicable modifiers, construction variant),
   eight modifier definitions with domains and effects; six-plus-one seed
   patterns published with matching dry-run rows and named PONR steps; deterministic
   ids and idempotent inserts; product-catalog seed declarations and the backfill
   of already-deployed active seed rows; updated existing seed tests.
7. **IAM and Cedar statements:** the `manageArchetypeRegistry` permit, the
   scoped `ssm:GetParameter` grant, the service-catalog stack's SSM parameter
   resource and where the parameter is written; confirmation that no audience
   change is needed; cdk-nag results.
8. **Security and threat-model follow-through:** write-skew residual,
   fail-closed matrix per operation, VS-ADV-1/VS-ADV-2 residuals, no-DELETE
   verification, log/PII checks, dependency audits.
9. **Test plan:** traceability of all 119 scenarios, fail-closed transport
   injection, contract tests, migration/seed/backfill tests, existing test
   updates for the BREAKING declaration, deploy smoke sequence.

## Detailed design

This section resolves every item of *For detailed design* above. Nothing here changes
the HLD's decisions (D1–D9) or the ADRs; it fixes the contract shapes, DDL, algorithms,
seed data, IAM statements and test hooks so the build tasks are unambiguous.

The two open questions in *Open Questions* are resolved here: the seed definitions are
given in **Seed catalogue** below, and `archetypeResolution` is contracted as
`GET /archetypeResolution?productSpecificationVersionId=<uuid>` returning a fixed
computed body (no `fields=`, no TMF collection wrapper).

### Contracts

All three contract files were updated first and lint clean. No other contract file
changes; no async contract is added (`product-catalog` still emits only its existing
`ProductSpecificationStateChangeEvent` and `ReferenceDataStateChangeEvent`).

#### `contracts/openapi/service-catalog.yaml` (1.1.0 → 1.2.0, additive minor)

New operations (all under the existing `/tmf-api/serviceCatalogManagement/v5` base,
served by the existing router Lambda):

| Operation | Method and path | Authn / authz | Idempotency | Success | Event |
|---|---|---|---|---|---|
| `listArchetype` | `GET /archetype` | token / none | none | 200 `ArchetypeCollection` | none |
| `createArchetype` | `POST /archetype` | token / `serviceDesigner` (`manageArchetypeRegistry`) | `Idempotency-Key` required | 201 + `Location` | one `ArchetypeStateChangeEvent` |
| `getArchetype` | `GET /archetype/{id}` | token / none | none | 200 `Archetype` | none |
| `patchArchetype` | `PATCH /archetype/{id}` (`application/merge-patch+json`) | token / `serviceDesigner` (`manageArchetypeRegistry`) | optional | 200 `Archetype` | one only when the patch retires (`active → retired`) |
| `listModifier` | `GET /modifier` | token / none | none | 200 `ModifierCollection` | none |
| `createModifier` | `POST /modifier` | token / `serviceDesigner` (`manageArchetypeRegistry`) | `Idempotency-Key` required | 201 + `Location` | one `ModifierStateChangeEvent` |
| `getModifier` | `GET /modifier/{id}` | token / none | none | 200 `Modifier` | none |
| `patchModifier` | `PATCH /modifier/{id}` (`application/merge-patch+json`) | token / `serviceDesigner` (`manageArchetypeRegistry`) | optional | 200 `Modifier` | one only when the patch retires |
| `resolveArchetype` | `GET /archetypeResolution?productSpecificationVersionId=<uuid>` | token / none | none | 200 `ArchetypeResolution` | none |

No `DELETE` operation exists on `/archetype[/{id}]` or `/modifier[/{id}]` (retire-never-delete
is structural: those paths appear only with GET/POST/PATCH in the contract, and the router
answers any other method with the delivered TMF `404`). `POST/PUT/PATCH/DELETE
/archetypeResolution` matches no route and answers the TMF `404`.

New/changed parameters:

| Parameter | In | Notes |
|---|---|---|
| `ArchetypeId`, `ModifierId` | path `id` | non-UUID ids are TMF `404` (delivered pattern) |
| `ArchetypeFields` | query `fields` | top-level allow-list `id, href, @type, code, name, description, status, pattern, ponrMilestone, applicableModifiers, patternVariants, createdAt, updatedAt`; identity + contract-required fields always returned |
| `ModifierFields` | query `fields` | top-level allow-list `id, href, @type, code, name, description, effect, valueType, allowedValues, minimum, maximum, status, createdAt, updatedAt`; identity + required fields always returned |
| `RegistryStatusFilter` | query `status` | `active` \| `retired`, exact match, both collections |
| `RegistryCodeFilter` | query `code` | exact match, combinable with `status`; added so `product-catalog` reads one archetype/modifier by code in one bounded GET |
| `ResolutionProductSpecificationVersionId` | query `productSpecificationVersionId` | required, non-empty; missing/empty → `400`, malformed/unknown → `404` |

New schemas:

- `PatternRef` `{id (uuid, required), href (readOnly), @type: FulfillmentPatternRef}` — closed.
- `ModifierCondition` `{modifier, value}` — closed, both required.
- `ArchetypeVariant` `{condition[] (minItems 1, maxItems 20), pattern (PatternRef), ponrMilestone?}` — closed.
- `Archetype` (required `id, href, @type, code, name, status, pattern, ponrMilestone, applicableModifiers`; optional `description, patternVariants, createdAt, updatedAt`; `archetype.code` pattern `^[a-z][a-z0-9-]{0,63}$`; `applicableModifiers` unique items, maxItems 20; `patternVariants` maxItems 20).
- `ArchetypeCollection`, `ArchetypeCreate` (closed, required `code, name, pattern, ponrMilestone, applicableModifiers`, rejects `status`), `ArchetypeUpdate` (closed allow-list `name, description, pattern, ponrMilestone, applicableModifiers, patternVariants, status`; rejects `code`).
- `ModifierBase` + `EnumeratedModifier` (required `allowedValues`, unique, minItems 1) + `IntegerModifier` (required `minimum, maximum`) composed with `oneOf` + discriminator `valueType` → `Modifier`; `ModifierCollection`; `EnumeratedModifierCreate` / `IntegerModifierCreate` composed `oneOf` → `ModifierCreate` (closed, rejects `status`); `ModifierUpdate` (closed allow-list `name, description, effect, allowedValues, minimum, maximum, status`; rejects `code`, `valueType`).
- `EnumeratedModifierDeclaration` `{modifier, value}` / `IntegerModifierDeclaration` `{modifier, minimum, maximum}` composed `oneOf` → `ModifierDeclaration` (used in `ArchetypeResolution.modifiers`).
- `ResolvedPattern` `{id, href, version, lifecycleStatus: published}`, `PonrMilestone` `{name, stepId}`.
- `ArchetypeResolution` (required `productSpecificationVersionId, archetype, modifiers, matchedVariant, resolvedPattern, ponrMilestone`; `matchedVariant` is `ArchetypeVariant | null`).

New response components: `RegistryBadRequest` (400 `InvalidInput` / `MissingIdempotencyKey`,
with examples for missing code, unpublished pattern, milestone mismatch, unknown modifier,
overlapping variants, reserved pattern, invalid domain, missing resolution target),
`RegistryConflict` (409 `StateConflict` for duplicate code, reactivation, invalidating edit,
retire-referenced modifier, retire-referenced pattern, retired-archetype resolution; and
409 `StaleDeclaration` for a stale resolution declaration), `ResolutionNotFound` (404
naming the unknown product specification version). Existing `Unauthorized`, `Forbidden`
(extended to name `manageArchetypeRegistry`), `NotFound`, `InternalServerError` and
`ServiceUnavailable` (extended with the product-catalog guard/resolution fail-closed
`UpstreamUnavailable` case and example) are reused. Existing `Conflict` gains the
archetype-referenced pattern retirement case and an example; `/fulfillmentPattern/{id}`
PATCH description now names the archetype guard. Audit contract: `AuditRecord.entityType`
and `AuditEntityTypeFilter` gain `archetype`, `modifier`; `AuditEntityIdFilter` description
names definition ids; `AuditActionFilter`/`AuditRecord.action` unchanged (`created`,
`updated`, `lifecycleTransition` reused).

#### `contracts/openapi/product-catalog.yaml` (1.1.0 → 1.2.0, additive minor, one BREAKING input requirement)

- `ProductSpecification` gains **required** `archetype` (string, `^[a-z][a-z0-9-]{0,63}$`) and
  `modifiers` (array, minItems 1, maxItems 20, `ModifierDeclaration` `oneOf`
  `EnumeratedModifierDeclaration {modifier, value}` / `IntegerModifierDeclaration
  {modifier, minimum, maximum}`, both closed).
- `ProductSpecificationCreate` requires `archetype` and `modifiers` in addition to `name`
  (closed payload; BREAKING for clients/seeds/tests).
- `ProductSpecificationUpdate` adds `archetype` and `modifiers` to the closed allow-list
  (content fields, draft/test only).
- `ArchetypeFilter` (`archetype`, query, exact match) added to `GET /productSpecification`;
  `Fields` description updated (allow-list and required attributes include `archetype`,
  `modifiers`).
- Error descriptions updated: `BadRequest` (declaration validation cases + 5 examples),
  `Conflict` (declaration immutability under `StateConflict`; new `StaleDeclaration`
  reason for stale declarations on transition/promotion rollback + example),
  `ServiceUnavailable` (adds `UpstreamUnavailable` naming the archetype and modifier
  registry + example). `approvePromotionRequest` documents verbatim declaration copy
  with no registry read (VS-ADV-1); `rollbackPromotionRequest` documents rollback-point
  revalidation (409 `StaleDeclaration`, 503 `UpstreamUnavailable`).
- Every `ProductSpecification` example (list items, created, read, activated, service-link
  response) and the create request example now carry a valid declaration.

#### `contracts/asyncapi/service-catalog.yaml` (1.0.0 → 1.1.0, additive minor)

- Channels `archetypeStateChange` and `modifierStateChange` on `galaxy-events`; operations
  `publishArchetypeStateChange`, `publishModifierStateChange` (send, `cognitoBearer`).
- Messages `ArchetypeStateChangeEvent`, `ModifierStateChangeEvent`: CloudEvents 1.0 envelope
  identical to the delivered events (`specversion` 1.0, `source` `urn:galaxy:service-catalog`,
  `datacontenttype` `application/json`, `correlationid` required, **no `orderid`**,
  `id = data.eventId`), `type` `galaxy.service-catalog.<Event>`, `subject` = definition id,
  `data` = `TmfEventPayload` + `event`.
- Payload schemas `ArchetypeStateChange` `{archetype: {id, code, name?, status:
  active|retired}}` and `ModifierStateChange` `{modifier: {id, code, name?, status}}`;
  creation and retirement examples for each.
- Info table updated to six events; notes that content edits, rejections, resolution and
  seeding publish nothing.

#### Contract conventions and versioning notes

- `X-Correlation-Id`: service-catalog keeps its substitution rule (`^[A-Za-z0-9._-]{1,64}$`,
  invalid values replaced, never rejected); product-catalog keeps its 128-char rejection
  rule. Cross-calls forward the caller's effective correlation id and `traceparent`.
- Every new/changed operation declares security (`cognitoBearer`), `Idempotency-Key` where
  it is a command, the TMF `Error` model and examples; `X-Correlation-Id` is on every
  operation. Pagination headers `X-Total-Count`/`X-Result-Count` are on both new collections
  (filtered total, as for `referenceData`).
- Versioning: additive minor bumps; `packages/api-clients` regenerated from both OpenAPI
  files in the same change. The declaration requirement is a breaking request change on
  `product-catalog` (already stated in the proposal); existing generated clients and tests
  are updated in the same change.

### Data model

All tables live in the existing Aurora DSQL clusters; no new cluster, schema or DynamoDB
table. DDL obey DSQL rules: one statement per migration file, `CREATE INDEX ASYNC`, no
`CREATE TYPE`, no `TRUNCATE`/temp tables, `text` + `CHECK` for enums, `jsonb` never indexed,
UUID primary keys, no FK constraints (app-level integrity as in the delivered tables),
parameterized SQL only.

#### `service-catalog` migrations (numbered 0055–0066, after delivered 0054)

`0055_service_catalog_archetype.sql`:

```sql
CREATE TABLE service_catalog_archetype (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code                 text NOT NULL CHECK (char_length(code) BETWEEN 1 AND 64),
  name                 text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 256),
  description          text CHECK (char_length(description) <= 2000),
  status               text NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'retired')),
  pattern_id           uuid NOT NULL,
  ponr_milestone       text NOT NULL CHECK (char_length(ponr_milestone) BETWEEN 1 AND 200),
  applicable_modifiers jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_by           text NOT NULL,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_archetype_code UNIQUE (code)
);
```

`0056_service_catalog_archetype_variant.sql`:

```sql
CREATE TABLE service_catalog_archetype_variant (
  id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  archetype_id            uuid NOT NULL,
  position                integer NOT NULL,
  pattern_id              uuid NOT NULL,
  ponr_milestone_override text CHECK (char_length(ponr_milestone_override) BETWEEN 1 AND 200),
  condition               jsonb NOT NULL DEFAULT '[]'::jsonb,
  CONSTRAINT uq_sc_archetype_variant_position UNIQUE (archetype_id, position),
  CONSTRAINT ck_sc_archetype_variant_position CHECK (position >= 0)
);
```

`0057_service_catalog_modifier.sql`:

```sql
CREATE TABLE service_catalog_modifier (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code           text NOT NULL CHECK (char_length(code) BETWEEN 1 AND 64),
  name           text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 256),
  description    text CHECK (char_length(description) <= 2000),
  effect         text NOT NULL CHECK (char_length(effect) BETWEEN 1 AND 2000),
  value_type     text NOT NULL CHECK (value_type IN ('enumerated', 'integer')),
  minimum        integer,
  maximum        integer,
  allowed_values jsonb NOT NULL DEFAULT '[]'::jsonb,
  status         text NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'retired')),
  created_by     text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_sc_modifier_code UNIQUE (code),
  CONSTRAINT ck_sc_modifier_domain CHECK (
    (value_type = 'enumerated' AND minimum IS NULL AND maximum IS NULL)
    OR (value_type = 'integer' AND minimum IS NOT NULL AND maximum IS NOT NULL
        AND minimum <= maximum)
  )
);
```

Async indexes (one file each):

```sql
-- 0058_idx_sc_archetype_status.sql
CREATE INDEX ASYNC idx_sc_archetype_status ON service_catalog_archetype (status);
-- 0059_idx_sc_archetype_pattern.sql (pattern-retirement + reservation guards by base reference)
CREATE INDEX ASYNC idx_sc_archetype_pattern ON service_catalog_archetype (pattern_id);
-- 0060_idx_sc_variant_archetype.sql (variant load/delete per archetype)
CREATE INDEX ASYNC idx_sc_variant_archetype ON service_catalog_archetype_variant (archetype_id);
-- 0061_idx_sc_variant_pattern.sql (pattern-retirement + reservation guards by variant reference)
CREATE INDEX ASYNC idx_sc_variant_pattern ON service_catalog_archetype_variant (pattern_id);
-- 0062_idx_sc_modifier_status.sql (active modifier listing / status filter)
CREATE INDEX ASYNC idx_sc_modifier_status ON service_catalog_modifier (status);
```

The `code` lookups use the unique constraints' underlying indexes; `allowed_values`,
`condition` and `applicable_modifiers` are `jsonb` and are never filtered or sorted on
(evaluated in memory only).

Audit vocabulary extension (`service_catalog_audit_record`): drop the inline
`entity_type` check (auto-named `service_catalog_audit_record_entity_type_check`) and
re-add it with `archetype` and `modifier` (delivered NOT VALID + async VALIDATE pattern,
mirroring integration-hub 0013–0015):

```sql
-- 0063_sc_audit_entity_type_check_drop.sql
ALTER TABLE service_catalog_audit_record DROP CONSTRAINT service_catalog_audit_record_entity_type_check;
-- 0064_sc_audit_entity_type_check_add.sql
ALTER TABLE service_catalog_audit_record
  ADD CONSTRAINT ck_sc_audit_entity_type
  CHECK (entity_type IN ('serviceSpecification', 'decompositionRule', 'promotionRequest',
                         'archetype', 'modifier')) NOT VALID;
-- 0065_sc_audit_entity_type_check_validate.sql
ALTER TABLE ASYNC service_catalog_audit_record VALIDATE CONSTRAINT ck_sc_audit_entity_type;
```

Write-skew serializer for the registry's local cross-row invariants (migration `0066`,
delivered `service_catalog_promotion_family_guard` shape from 0049):

```sql
-- 0066_service_catalog_registry_guard.sql
CREATE TABLE service_catalog_registry_guard (
  guard_key   text PRIMARY KEY,
  row_version integer NOT NULL DEFAULT 0,
  updated_at  timestamptz NOT NULL DEFAULT now()
);
```

One shared guard row, constant `guard_key = 'archetype-registry'`. No seed row is needed:
the first write upserts `(guard_key, 1)`; the fixed SQL literal (parameterized key) is
`INSERT INTO service_catalog_registry_guard (guard_key, row_version) VALUES (%s, 1) ON
CONFLICT (guard_key) DO UPDATE SET row_version = service_catalog_registry_guard.row_version
+ 1, updated_at = now()`. Every transaction that creates, edits or retires an archetype or
modifier definition and the `published → retired` transaction of a fulfillment pattern
upsert it first; OCC write-write collision on this row is the serializer (see
Concurrency). It is the one intentional hot row in the component; the tables stay tiny and
the refresh is one indexed UPDATE.

`galaxy_common.audit.SERVICE_CATALOG_ENTITY_TYPES` and
`service_catalog.audit._AUDIT_ENTITY_TYPES` gain `archetype`, `modifier` (contract tests
cross-check the three vocabularies). Registry audit rows are written with
`environment = 'dev'`: archetype/modifier definitions are environment-less reference data
authored in the platform's authoring environment, and the audit `environment` column stays
`NOT NULL` (documented on the records; no DDL change).

No new `service_catalog_outbox` DDL: the delivered table is reused with `event_type`
`ArchetypeStateChangeEvent` / `ModifierStateChangeEvent` and the full CloudEvents envelope
in `payload` (same shape as the delivered `ReferenceDataStateChangeEvent` rows). The
existing event-hub sweeper republishes unpublished rows after 60 s.

#### `product-catalog` migrations (numbered 0030–0033, after delivered 0029)

```sql
-- 0030_product_spec_archetype_column.sql (DSQL: no DEFAULT on ADD COLUMN; nullable add)
ALTER TABLE product_specification ADD COLUMN archetype_code text;
-- 0031_product_spec_modifiers_column.sql
ALTER TABLE product_specification ADD COLUMN modifiers jsonb;
-- 0032_product_spec_declaration_backfill.sql (DML-only, idempotent, seed rows only)
UPDATE product_specification
SET archetype_code = CASE id
      WHEN '<agreement-demo-bundle id>'  THEN 'managed-hardware-service'
      WHEN '<lifecycle-demo id>'         THEN 'dedicated-connectivity'
      WHEN '<effective-dates dev v1 id>' THEN 'pure-service'
      WHEN '<effective-dates dev v2 id>' THEN 'pure-service'
      WHEN '<effective-dates test v1 id>' THEN 'pure-service'
    END,
    modifiers = CASE id
      WHEN '<agreement-demo-bundle id>'  THEN '<8 declarations jsonb>'::jsonb
      WHEN '<lifecycle-demo id>'         THEN '<6 declarations jsonb>'::jsonb
      WHEN '<effective-dates dev v1 id>' THEN '<3 declarations jsonb>'::jsonb
      WHEN '<effective-dates dev v2 id>' THEN '<3 declarations jsonb>'::jsonb
      WHEN '<effective-dates test v1 id>' THEN '<3 declarations jsonb>'::jsonb
    END
WHERE id IN (...) AND archetype_code IS NULL;
-- 0033_idx_product_spec_archetype.sql
CREATE INDEX ASYNC idx_product_spec_archetype ON product_specification (archetype_code);
```

The migration file embeds the deterministic UUIDv5 literals derived from the
product-catalog `SEED_NAMESPACE`; a parity test asserts the literals equal
`product_catalog.seed.seed_ids()` and that the declarations equal the seed constants.
The declarations are product-catalog-owned constants in `product_catalog/seed.py` (or a
small `product_catalog/seed_declarations.py` imported by `seed.py` and the migration-
parity test); the six-archetype/eight-modifier definitions are service-catalog-owned
constants in `service_catalog/seed.py`. The two components share no runtime code or
import for these constants — each owns its seed data (both are static). The columns stay nullable and no
`NOT NULL`/`VALIDATE` constraint is added: arbitrary pre-change non-seed rows are not
migrated (proposal assumption, VS-ADV-1). Reads include `archetype`/`modifiers` when
present; rows without them are the recorded residual (none exist beyond seeds in the
showcase env, where the backfill covers every seed id).

#### Idempotency, callback and correlation storage

No new DynamoDB table or key pattern. Registry creates and product-specification creates
reuse the existing Powertools idempotency table (`IDEMPOTENCY_TABLE_NAME`, keys scoped to
the authenticated principal by `tmf_handler(idempotency=IdempotencySpec(required=True))`).
There are no durable executions and no callbacks in this change, so the DynamoDB
callback-correlation table and TTL keys are untouched. Correlation ids flow through the
existing `X-Correlation-Id` header, logs, audit rows, outbox `correlationid` extension and
the forwarded `X-Correlation-Id`/`traceparent` headers on cross-calls.

#### Concurrency, OCC hot spots and write-skew

- Every read and write uses `galaxy_common.db.transaction(work, provider=...)` with the
  delivered jittered-backoff OCC retry (5 attempts; exhausted → `503 ServiceUnavailable`).
  No handler retries on its own. Outbox rows are written through the repository
  unit-of-work listener, so an OCC-aborted attempt's outbox row is discarded and only the
  committed attempt publishes. Non-retryable application errors raised inside a
  transaction body (400/409) abort it and are returned as-is; only retryable OCC conflicts
  (SQLSTATE 40001) retry the whole body.
- **Local registry invariants are serialized by one shared guard row** (F-1 fix; the
  delivered `*_promotion_family_guard` precedent, migration 0066):
  `service_catalog_registry_guard(guard_key text PRIMARY KEY, row_version integer)` with
  the single constant guard key `archetype-registry`. Every transaction that creates,
  edits or retires an archetype or modifier definition **and** the transaction that
  transitions a fulfillment pattern `published → retired` (the pattern retirement guard)
  starts by upserting the guard row (`INSERT ... ON CONFLICT (guard_key) DO UPDATE SET
  row_version = row_version + 1`). Concurrency is resolved by OCC on that row:
  1. A concurrent registry writer commits first → the loser's commit conflicts on the
     guard row (`40001`) → `db.transaction` retries the **whole** transaction body (≤ 5
     with jittered backoff); the retry re-reads the committed winner's rows and re-runs
     the local validation rules 4a–4g and local guards, so the violation is returned as a
     clean `400` naming the pattern/modifier or `409` naming the referrer (e.g. two
     active archetypes over one pattern → one `201`, the other `400` naming the winning
     archetype; pattern retirement vs archetype create → one wins, the other `409` naming
     the archetype or `400` naming the retired pattern; modifier retirement/domain edit
     vs archetype create/edit → one wins, the other `409` naming the archetype or `400`
     naming the modifier state/value) and nothing is stored by the loser. If the conflict
     persists after 5 attempts → `503 ServiceUnavailable`, no outbox row.
  2. `UNIQUE(code)` (`uq_sc_archetype_code` / `uq_sc_modifier_code`) still arbitrates
     duplicate-code creation (`23505` → `409 StateConflict` naming the existing
     definition; a failed command does not consume its `Idempotency-Key`).
  3. The guard row is a single tiny hot row by design (all registry writes serialize on
     it); at the showcase's human-driven registry write volume (< 5 ops/s, occasional
     collisions) this is acceptable. It is not a lock: there is no `SELECT FOR UPDATE`,
     no wait and no deadlock — only OCC collisions are handled by the retry wrapper.
  4. Each transaction still touches only its own definition row(s) (archetype variants
     are replaced wholesale in the same transaction: `DELETE` by `archetype_id`, then
     insert positions `0..n-1`); the guard row is the only shared row. Registry edits are
     not last-writer-wins: every registry write transaction serializes via the guard row
     and re-validates before committing.
- **Guard vs activation write skew** (cross-database, ADR-0035): each guard handler
  performs its peer read (active product specifications, all environments) and each
  product-catalog revalidating handler performs its registry read **immediately before**
  its OCC-retried write transaction; peer reads are never performed inside the retried
  transaction body (an OCC retry does not multiply outbound calls; the bounded-call
  budget holds: ≤ 2 GETs per product-catalog mutation, ≤ 2 collection pages per guard,
  1 GET per resolution). Inside the retried transaction body, after the guard upsert and
  a fresh load of local state, the handler re-applies the candidate edit, re-runs local
  validation rules 4a–4g and local guards, and re-evaluates the candidate against the
  active-specification declarations already fetched (held in memory for the request).
  The sub-second window between the peer read and the commit remains the accepted
  residual at showcase configuration volume (threat-model R-1, ADR-0035 decision 4).

### Workflows

There are no durable functions, no plan items, no callbacks, no `wait_for_condition`, no
per-step retry policy, no compensation steps, no PONR flag, no jeopardy timer and no
1-year rollover guard in this change: the HLD's Non-Goals exclude orchestration. No durable
function is created or invoked, so there is no invocation type or qualified alias design
either. The flows below are synchronous request flows plus the existing outbox-publish/
sweeper recovery; the only retries in this change are the delivered DSQL OCC retries and
the existing hub-sweeper republish (at-least-once, consumers dedupe on `eventId`).

**A — `createArchetype` (service-catalog)**

1. `tmf_handler` authentication (missing/invalid token → 401), required `Idempotency-Key`
   (missing → 400 `MissingIdempotencyKey`); a replay with the same key returns the stored
   original response without running steps 2+.
2. Fail-closed Cedar `manageArchetypeRegistry` decision (deny → 403, VP unavailable → 503
   `PolicyServiceUnavailable`).
3. Closed parse (`extra="forbid"`, lengths, code pattern, arrays ≤ 20, `applicableModifiers`
   non-empty unique, `patternVariants` shape; `status` rejected) → 400 naming the key.
4. Single `db.transaction` whose **whole body** (guard upsert + local validation) is the
   OCC-retried unit: the body first upserts the shared guard row (fixed SQL literal,
   `guard_key = 'archetype-registry'`; `registry_repository.upsert_registry_guard`), then
   loads the base pattern and every variant pattern with their steps, the modifier
   definitions for each `applicableModifiers` code, and the other active archetypes'
   pattern references. Validation order inside the transaction body (first failure wins;
   a failure raises the TMF error and aborts the transaction, rolling back the guard
   increment and storing nothing):
   a. every referenced pattern exists and is `published` (unknown/draft/test/retired → 400
      naming pattern and state);
   b. every referenced pattern has exactly one `ponr`-flagged step, and that step has a
      non-empty `name` (zero / multiple / unnamed → 400 naming the pattern and step(s));
   c. default `ponrMilestone` equals the base pattern's PONR step name; each variant's
      effective milestone (override if present else default) equals that variant pattern's
      PONR step name (mismatch → 400 naming milestone, pattern and variant);
   d. every `applicableModifiers` code exists and is `active` (unknown/retired → 400 naming
      code and state);
   e. every variant condition is non-empty, each `modifier` is in `applicableModifiers` and
      is `enumerated` (integer rejected), each modifier appears at most once per condition,
      each `value` is in the definition's `allowedValues`;
   f. variant conditions are pairwise disjoint (a condition is a conjunction of
      `modifier=value`; two conditions can both match iff for every shared modifier they
      assign the same value; overlap → 400 naming both conditions and any shared modifier);
   g. a pattern referenced by an active archetype (as base or variant) is not referenced by
      another active archetype (400 naming the pattern and the other archetype). This is
      evaluated against the candidate's base + variant pattern ids and the other active
      archetypes; the candidate's own duplicate reference does not by itself fail.
   Because the pattern retirement transaction upserts the same guard row, a create racing
   a pattern retirement serializes here and re-validates rule 4a against the committed
   retirement (or the retirement re-validates its archetype reference guard against the
   committed create).
5. Still in the same transaction, after validation passes: insert the archetype
   (`status='active'`), insert variant rows (`position` 0..n-1), write one audit row
   (`created`, `new_values` = the definition, `environment='dev'`), insert the outbox row
   `ArchetypeStateChangeEvent` (`active`) — all atomic; `23505` on `code` → 409
   `StateConflict` naming the existing definition. An OCC conflict against a concurrent
   registry writer or pattern retirement retries the whole body and re-validates against
   the winner's committed state, yielding the clean 400/409 naming it; retry exhaustion →
   503, nothing stored.
6. Post-commit publish through the existing hub boundary; a publish failure is absorbed
   and the sweeper recovers. Return 201 + `Location`.

**B — `patchArchetype` / `patchModifier` (service-catalog)**

1. Validate `fields=` (400) → fail-closed Cedar decision (403/503) → canonical UUID id
   (non-UUID → 404) → closed parse in the delivered detection order: null values → 400;
   immutable keys (`code`; `valueType` for a modifier) → dedicated 400; unknown keys → 400;
   state-idempotent `Idempotency-Key` optional.
2. Pre-flight read-only transaction (**not authoritative** — its results are re-derived
   inside the write transaction): load the definition (404 if absent) and (archetype) its
   variants; compute the effective modifier domain with stored bounds/list; evaluate the
   state rules that need no peer/local-guard data: `retired → active` → 409
   `StateConflict`; same-status re-application is a state no-op (any content edits still
   apply, no event); retirement `active → retired` and content edits proceed. Determine
   which patch fields are present and whether the edit touches a guarded field.
3. **Peer read trigger** (the exact list): archetype edits touching `applicableModifiers`,
   `ponrMilestone`, `pattern` or `patternVariants`, and archetype retirement; modifier
   value-domain edits (`allowedValues`, `minimum`, `maximum`) and modifier retirement.
   When triggered, call `ProductCatalogClient.list_active_product_specs(archetype=<loaded archetype code> if archetype else None, authorization=caller_token, ...)` across all
   environments (`lifecycleStatus=active`, no environment filter; for a modifier, no
   archetype filter — all active specs) **before** the write transaction and hold the
   returned declarations for the request. Failure — timeout (including the shared paging
   deadline), 5xx, 401/403, malformed, oversize, or the collection not exhausted within
   the page/time budget (`X-Total-Count` vs accumulated, F-2) — → 503 `UpstreamUnavailable`
   naming product-catalog; nothing stored, no audit, no event. Content-only edits
   (archetype `name`, `description`; modifier `name`, `description`, `effect`) skip the
   peer read.
4. Single `db.transaction` whose **whole body** (guard upsert + local validation + local
   guards + candidate-vs-peer evaluation + write) is the OCC-retried unit:
   a. first upsert the shared guard row (`guard_key = 'archetype-registry'`;
      `registry_repository.upsert_registry_guard`, fixed SQL literal);
   b. re-load the definition and (archetype) its variants inside the transaction (fresh
      snapshot; 404 if absent) and re-check the current state (`retired → active` 409;
      same-status state no-op; current status);
   c. re-apply the candidate edit in memory (arrays replaced wholesale; a modifier integer
      bound edit combines with the stored other bound and rejects `minimum > maximum` or a
      domain-field mismatch with 400; for an archetype edit touching `pattern`,
      `ponrMilestone`, `applicableModifiers` or `patternVariants`, re-run validation rules
      4a–4g against fresh local data — including the reservation rule for an `active`
      candidate; a retired candidate skips reservation; content-only edits skip rule
      4a–4g revalidation). A validation failure raises the 400 naming the item and aborts
      the transaction, rolling back the guard increment and storing nothing;
   d. local guards (fresh local reads, inside the transaction): for a modifier retirement,
      any active archetype listing the modifier in `applicableModifiers` → 409
      `StateConflict` naming the archetype; for a modifier enumerated-domain edit
      (`allowedValues`), evaluate every active archetype's `patternVariants[].condition`
      pairs against the candidate definition — any condition whose `modifier` is the
      edited modifier and whose `value` is not in the candidate `allowedValues` → 409
      `StateConflict` naming the archetype (F-3 fix; integer modifiers cannot appear in
      conditions); for an archetype candidate the inference/pattern/modifier checks
      already run in step c;
   e. evaluate every active product-specification declaration fetched in step 3 against
      the candidate state (candidate archetype or modifier definition) using the shared
      declaration rules; any invalid declaration → 409 `StateConflict` naming the
      specification version; an empty peer list is "no active declarations";
   f. write the content edit / retirement (`UPDATE ... WHERE id = %s`) / variant
      replacement, one audit row (`updated` with only changed fields' old/new values; or
      `lifecycleTransition` old/new status for retirement), and the outbox row only when
      this call retired the definition (`active → retired`) — atomic;
   g. an OCC conflict on the guard row against a concurrent registry writer or pattern
      retirement retries the whole body (≤ 5 with jittered backoff); the retry re-runs
      a–f on the winner's committed state and returns the clean 400/409 naming the
      winner when an invariant now fails; retry exhaustion → 503, nothing
      stored/audited/published.
5. Post-commit publish only for a retirement; reload and return 200 with `fields=`
   projection.

**C — `resolveArchetype` (service-catalog, read-only)**

1. Authn only (no Cedar, no idempotency); validate `productSpecificationVersionId` present
   and non-empty (400 `InvalidInput`); canonicalise UUID (non-UUID → 404 `ResolutionNotFound`).
2. Peer read: `ProductCatalogClient.get_product_spec(version_id, forwarded token)` (single
   GET, no cache). 404 → 404 `ResolutionNotFound` naming the version; any other failure →
   503 `UpstreamUnavailable` naming product-catalog; parse the bounded view
   (`lifecycleStatus`, `archetype`, `modifiers`).
3. Local read transaction: load the archetype by `code` (`WHERE code = %s`), its variants,
   the modifier definitions for its applicable modifiers, and the base/variant pattern
   steps via the existing `repository.load_pattern` (published pattern content).
4. Stale/retired checks: no archetype with that code → 409 `StaleDeclaration` naming the
   archetype code; archetype `retired` → 409 `StateConflict` naming the retired archetype;
   declaration revalidated against the archetype (every applicable modifier present
   exactly once, no non-applicable modifier, definition `active`, value allowed, bounds
   within definition bounds and min ≤ max) → any mismatch 409 `StaleDeclaration` naming
   the offending modifier/value (or archetype).
5. Variant match: evaluate each variant's condition against the declared modifiers (a
   condition matches iff every pair's declared value equals the pair's `value`; only
   enumerated declarations participate). Pairwise disjointness guarantees at most one;
   deterministic order-independent result. None → base; one → that variant.
6. Resolve pattern: variant pattern or base pattern; derive the PONR step id by finding
   the pattern's single `ponr=true` step with a non-empty `name` (the save-time invariant;
   if the published content somehow violates it → defensive 409 `StateConflict` naming the
   pattern and step, never a partial result). Effective milestone name = variant override
   if present else archetype default; verify it equals the PONR step name. Compute
   `resolvedPattern` (`id`, `href`, `version`, `lifecycleStatus: published`) and
   `ponrMilestone` (`name`, `stepId`). Return 200. No writes, no outbox, no events, no
   audit.

**D — product-catalog declaration flows**

- `createProductSpecification`: delivered order (parse closed → authorize with payload
  environment → effective window → characteristics → service links) then, because the
  declaration is now required, peer read the registry (≤ 2 GETs: `GET /archetype?code=
  <archetype>&limit=1` and `GET /modifier?status=active&limit=1000`, forwarded caller
  token), validate the declaration (rules in **Guard and validation rules** below) → any
  problem 400 `InvalidInput` naming the item, peer failure 503 `UpstreamUnavailable`
  naming the archetype and modifier registry; then the existing single transaction (insert
  spec + children + audit row now including `archetype`/`modifiers`). Creation publishes
  no event.
- `updateProductSpecification`: delivered order (pre-read environment → `fields=` →
  authorize → load → closed parse → nulls → effective window → transition validity →
  content-edit permission → content payload validation) plus:
  - if `archetype` or `modifiers` is present: validate the patch declaration against the
    effective declaration (stored + patch, arrays replaced wholesale) via registry peer
    read immediately before the transaction → 400 on invalid (stored unchanged), 503 on
    peer failure; active/retired immutability already returned 409 `StateConflict`;
  - if `lifecycleStatus` is `test` or `active`: revalidate the effective declaration
    against the current registry (peer read) → stale → 409 `StaleDeclaration` naming the
    item, state unchanged, no event; peer failure → 503 `UpstreamUnavailable` naming the
    registry; on success the transition proceeds as delivered and publishes one
    `ProductSpecificationStateChangeEvent`.
  - Audit diff includes `archetype`/`modifiers` old/new when changed.
- `approvePromotionRequest`: unchanged copy semantics — copies the declaration verbatim,
  **no registry read** (ADR-0035; VS-ADV-1 residual).
- `rollbackPromotionRequest`: before the transaction, when a rollback point exists, read
  the rollback point's stored declaration and revalidate it against the current registry
  (peer read) → stale → 409 `StaleDeclaration` naming the item (promotion stays
  `promoted`, rollback point stays `retired`, promoted version stays `active`, no event or
  audit); peer failure → 503 `UpstreamUnavailable` naming the registry (unchanged, no
  event); valid → the delivered state swap proceeds.

**E — `updateFulfillmentPattern` retirement (service-catalog, guard serialization)**

`PatternService.update` when `target == "retired"`: validation/auth as delivered; in one
`db.transaction` the body first upserts the shared registry guard row, then loads the
pattern, runs the delivered service-specification referrer check and the new archetype
referrer check (`service_catalog_archetype.pattern_id = %s` and the
`service_catalog_archetype_variant.pattern_id = %s` join to its archetype, fixed SQL
literals using the 0059/0061 indexes; any archetype, active or retired, as base or
variant → 409 `StateConflict` naming the archetype, pattern stays `published`, no
event), and only then updates `published → retired` and writes the outbox
`FulfillmentPatternStateChangeEvent`. A concurrent archetype create/edit transaction
upserts the same guard row, so the two serialize: whichever commits second retries and
re-validates against the winner's committed state and returns a clean 409 naming the
archetype or 400 naming the retired pattern (nothing changed); OCC exhaustion → 503.

All write flows end in one `db.transaction` (atomic change + outbox where applicable +
audit); nothing is stored, audited or published on any failure path.

### Handlers

Both components keep one router Lambda each (`service_catalog.router.handler`,
`product_catalog.router.handler`); no new Lambda, API or queue. New service-catalog routes
are added to `router._ROUTES` and dispatch to new modules:

| Route | Module / attribute | Trigger | Input model | Domain / side effects | Idempotency | Events |
|---|---|---|---|---|---|---|
| `GET /archetype` | `archetypes.list_handler` | HTTP API → router | query: `offset, limit, fields, status, code` | `registry_repository.list_archetypes` (fixed SQL, `fields=` post-query projection) | none | none |
| `POST /archetype` | `archetypes.create_handler` | HTTP API → router | `ArchetypeCreate` (closed Pydantic) | `archetypes.create` validation rules 4a–4g; insert archetype + variants + audit + outbox | required | 1 `ArchetypeStateChangeEvent` (`active`) |
| `GET /archetype/{id}` | `archetypes.item_handler` (GET) | HTTP API → router | path id | `registry_repository.load_archetype` + variants | none | none |
| `PATCH /archetype/{id}` | `archetypes.item_handler` (PATCH) | HTTP API → router | `ArchetypeUpdate` (closed) | `archetypes.patch` (candidate, peer guard, single transaction, audit, optional outbox) | optional | 1 only on retirement |
| `GET /modifier` | `modifiers.list_handler` | HTTP API → router | query: `offset, limit, fields, status, code` | `registry_repository.list_modifiers` | none | none |
| `POST /modifier` | `modifiers.create_handler` | HTTP API → router | `ModifierCreate` (`oneOf` enumerated/integer, closed) | `modifiers.create` domain validation; insert + audit + outbox | required | 1 `ModifierStateChangeEvent` (`active`) |
| `GET /modifier/{id}` | `modifiers.item_handler` (GET) | HTTP API → router | path id | `registry_repository.load_modifier` | none | none |
| `PATCH /modifier/{id}` | `modifiers.item_handler` (PATCH) | HTTP API → router | `ModifierUpdate` (closed) | `modifiers.patch` (domain, peer guard, single transaction, audit, optional outbox) | optional | 1 only on retirement |
| `GET /archetypeResolution` | `resolution.resolve_handler` | HTTP API → router | query `productSpecificationVersionId` | `resolution.resolve` (peer single-version read, local validation, variant match, PONR derive) | none | none |

- Existing `POST/PUT/PATCH/DELETE /archetype[/{id}]` and `/modifier[/{id}]` other than the
  listed methods fall through to the router's TMF `404`; `DELETE` is never routed.
  `GET /archetypeResolution` only; other methods 404. `POST /fulfillmentPattern/{id}` etc.
  unchanged.
- New modules: `service_catalog/archetypes.py`, `service_catalog/modifiers.py`,
  `service_catalog/resolution.py`, `service_catalog/registry_repository.py` (parameterized
  SQL literals only — including `upsert_registry_guard(conn, guard_key)`; no DELETE
  statement for archetype/modifier rows; variant `DELETE` by `archetype_id` is allowed
  only as part of the variant replacement in the same transaction). Existing files
  changed: `router.py` (routes), `product_catalog_client.py` (collection read + extended
  view), `events.py` (archetype/modifier outbox event writers), `seed.py` (registry
  seed), `patterns.py` (`PatternService.update`: when `target == "retired"` its
  transaction body upserts the shared registry guard row **before** `_check_gate`, so the
  archetype-reference retirement guard is serialized with archetype/modifier writes),
  `audit.py` (`_AUDIT_ENTITY_TYPES`), and
  `packages/py-common/src/galaxy_common/audit.py` (`SERVICE_CATALOG_ENTITY_TYPES`).
- Product-catalog handlers: `specifications.create_specification`,
  `specifications.update_specification` and `promotions.rollback_promotion_request` call
  the new bounded `ServiceCatalogClient` (module
  `services/product-catalog/src/product_catalog/service_catalog_client.py`) via the
  existing `deps` provider seam; `specifications.py`/`domain.py` gain the declaration
  validation; `repository.py` adds `archetype_code`/`modifiers` to `_SPEC_COLUMNS`,
  `create_specification`, `update_specification_content` (or a dedicated
  `update_declaration`), `copy_specification`, `list_specifications` (archetype filter)
  and `_row_to_spec`; `specifications.py` updates `_ALLOWED_FIELDS` / `_REQUIRED_FIELDS`
  and `spec_to_resource`.
- Custom-resource handlers: `service_catalog.seed.lambda_handler` and
  `product_catalog.seed.lambda_handler` (CloudFormation ContentSeed) run idempotent inserts
  directly in final state with deterministic UUIDv5 ids and **no** outbox rows or events;
  neither calls the peer API at deploy time. Deploy order remains
  `ProductCatalog → ServiceCatalog`.

**Guard and validation rules (shared semantics).** Product-catalog validation of a
declaration against the registry and service-catalog's candidate guard evaluation use one
problem model (code, message) so both produce the same 400/409 naming:

1. `archetype` must resolve to a registry definition; unknown → "Archetype '<code>' does
   not exist"; `retired` → "Archetype '<code>' is in state 'retired'" (400 on create/patch;
   stale → 409 `StaleDeclaration` on transition/rollback/resolution).
2. `modifiers` must contain exactly one declaration for each code in the archetype's
   `applicableModifiers`: missing → "modifier '<code>' is required by archetype '<archetype>'";
   extra/non-applicable → "modifier '<code>' is not applicable to archetype '<archetype>'";
   duplicate → naming the modifier.
3. Each declared modifier must resolve to an `active` definition; unknown/retired → naming
   the modifier and state.
4. Enumerated declaration: `value` must be in the definition's `allowedValues` → naming
   modifier and value; no bounds. Integer declaration: both `minimum` and `maximum`
   present, `minimum ≤ maximum`, and both within the definition's
   `[minimum, maximum]` → naming the modifier and bounds. A domain shape mismatch is
   400 naming the modifier.
5. Declarations are normalised (sorted by modifier code) before storage/audit; the
   declaration array is replaced wholesale by PATCH.
6. For an archetype guard candidate: an active specification declaration remains valid iff
   rules 1–4 pass against the candidate (status active, applicable modifier set, modifier
   definitions unchanged). For a modifier candidate: rules 1–4 pass with the candidate
   definition (its new allowed values/bounds/status); a modifier retirement also fails
   locally when any active archetype lists it in `applicableModifiers` (409 naming the
   archetype); a modifier enumerated-domain edit (`allowedValues`) also fails locally when
   any active archetype's `patternVariants[].condition` names that modifier with a value
   no longer in the candidate `allowedValues` (409 naming the archetype). Integer
   modifiers cannot appear in conditions, so their bound edits are guarded only by the
   active-specification check.

### Integration

No simulator, connector, JSONata mapping, queue, callback or external system is added.
Integration consists of two synchronous catalog-to-catalog REST edges on the existing
HTTP APIs:

- **`ProductCatalogClient` extension** (`service-catalog`, existing module): add
  `list_active_product_specs(*, archetype: str | None, authorization: str,
  correlation_id: str, traceparent: str)` calling
  `GET {base}/productSpecification?lifecycleStatus=active&limit=100&fields=archetype,modifiers`
  (plus `archetype=<code>` when given; no `environment` filter — all environments), paged
  via `offset` under a shared 3 s total deadline and at most 10 pages; each page capped
  at 1 MiB; 1 s connect timeout; no redirects; no retries; header sanitisation (no
  CR/LF/NUL); token never logged. **The collection must be exhausted (F-2 fix):** after
  each page the client requires a present, non-negative integer `X-Total-Count` and
  `X-Result-Count`, and computes `remaining = X-Total-Count - (offset + len(items))`; it
  returns the accumulated list only when `remaining == 0` (and `X-Result-Count` matches
  the returned page). Reaching the 10-page cap or the shared deadline with `remaining >
  0`, or a missing/malformed/inconsistent `X-Total-Count`/`X-Result-Count`, raises
  `TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="UpstreamUnavailable",
  message="product-catalog is unavailable ...")` → 503 naming product-catalog; a partial
  list is never returned or evaluated, so the all-environment guard cannot silently
  truncate the active-specification set. Existing `get_product_spec` view gains
  `archetype: str | None` and `modifiers: tuple[ModifierDeclarationView, ...]` (enumerated
  `value` or integer `minimum`/`maximum`), parsed defensively; unknown/missing optional
  declaration fields yield `None`/empty (legacy row). Error mapping: `200` parse;
  single-GET `404` → caller-mapped `404 NotFound` (resolution) or `503` (guard
  collection, unexpected); anything else (401/403, 3xx, 5xx, timeout including the shared
  paging deadline, DNS/TLS, malformed, oversize, page-cap/deadline before exhaustion,
  inconsistent `X-Total-Count`) → the same fixed `503 UpstreamUnavailable`. Injectables:
  `connection_factory` (existing) for fail-closed tests.
- **`ServiceCatalogClient`** (new, `product-catalog`): fixed base URL. Endpoint resolution:
  env `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER` names the SSM parameter
  (`/galaxy/<env>/service-catalog/api-endpoint`); `get_parameter` (boto3 SSM `GetParameter`,
  `WithDecryption=False`) is called once per execution environment on first use.
  **Before the resolved URL is used or cached it must pass the deployment-fixed allowlist
  (F-4 fix):** scheme exactly `https`; no userinfo, query or fragment; port absent or
  443; host matches the API Gateway execute-api pattern for the deployment region
  `^[a-z0-9]+\.execute-api\.us-east-2\.amazonaws\.com$`; path exactly
  `/tmf-api/serviceCatalogManagement/v5` (no extra/trailing segments). Any parameter fetch
  error/timeout, missing/empty value or URL outside the allowlist → fail-closed `503
  UpstreamUnavailable` naming the archetype and modifier registry **before any outbound
  request is attempted**; a rejected URL is never cached. Only a validated URL is cached
  in a module-level variable for the execution environment. Methods:
  - `get_archetype(code, *, authorization, correlation_id, traceparent)` →
    `GET {base}/archetype?code=<urlencoded code>&limit=1` (one GET; first item with exact
    code; empty page → "not found" result); parses
    `{code, status, applicableModifiers, ponrMilestone}`.
  - `list_active_modifiers(*, authorization, correlation_id, traceparent)` →
    `GET {base}/modifier?status=active&limit=1000` (one GET; parses
    `{code, valueType, allowedValues, minimum, maximum, status}`). Total call budget per
    declaration validation is two GETs.
  - Closed/bounded parsing identical to the delivered client (stdlib `http.client`,
    1 s connect / 3 s total, 1 MiB cap, no redirects, no retries, header sanitisation,
    canonical code pattern validation before the call so path/query tricks are excluded,
    token never logged, failures raised `from None`). Error mapping: `200` parse; any
    non-200 / timeout / transport / malformed / oversize / URL outside the allowlist →
    `503 UpstreamUnavailable` naming the archetype and modifier registry. Injectable:
    `connection_factory`, `parameter_resolver` callable for unit tests.
- **Headers forwarded on both edges:** `Authorization` (the caller's own bearer token,
  never logged), `X-Correlation-Id` (effective id), `traceparent`. Base URLs are fixed
  configuration/SSM constrained by the pinned host/path allowlist above, never derived
  from request data (SSRF guard equivalent). No cookies, no redirects, no peer caching.
- **Test doubles / fakes:** existing in-memory/fakedb repositories extended
  (`services/service-catalog/tests/memstore.py`, `sc_fakedb.py`, `service_catalog_fakedb.py`;
  `services/product-catalog/tests/product_catalog_fakedb.py`); fake `ProductCatalogPort`
  and fake `ServiceCatalogPort` with failure controls (timeout, 5xx, malformed, oversize,
  retired/inactive, empty page, X-Total-Count inconsistent, more pages than the 10-page
  cap, deadline expiry mid-paging); SSM `parameter_resolver` stub returning a valid URL
  or an out-of-allowlist host/port/path/scheme; `connection_factory` injection for
  client fail-closed tests; local integration tests run one component real and the peer
  stubbed. No simulators.

### MCP and agents

No MCP tool, AgentCore Gateway target, ADK agent, model profile or eval set changes in
this change (proposal Out of scope; HLD Agents and MCP). The new read operations
(`listArchetype`, `getArchetype`, `listModifier`, `getModifier`, `resolveArchetype`) are
TMF630-shaped and authentication-only, so a later change can expose them through
AgentCore Gateway without redesign. No evaluation cases are added; future agent consumers
must treat registry and tool output as untrusted input (AGENTS.md §2.5).

### UI

No UI route, screen, component or live-update channel changes in this change. Galaxy
Studio screens for archetype/modifier maintenance, the product-specification declaration
form and resolution preview are out of scope (proposal Out of scope); the API surface and
validation messages are shaped to support them later. No AppSync Events channel added. No
authorization rule changes beyond the Cedar action recorded in **Security and IAM**.

### Security and IAM

**Per-function permissions** (existing roles, additive grants only):

| Function | Existing grants retained | Change |
|---|---|---|
| `ProductCatalogApiFunction` (router) | DSQL `DbConnect`/`DbConnectAdmin`, `verifiedpermissions:IsAuthorized` on policy-store ARN, idempotency table DynamoDB verbs, `secretsmanager:GetSecretValue` on `galaxy/dev/product-catalog/m2m-client-secret*` | **+ one** `ssm:GetParameter` on `arn:aws:ssm:us-east-2:<account>:parameter/galaxy/<env>/service-catalog/api-endpoint` (exact ARN, no wildcard, no `ssm:*`). No new DSQL/DynamoDB/Secrets/VP grant. |
| `ServiceCatalogApiFunction` (router) | DSQL connect, `verifiedpermissions:IsAuthorized`, idempotency DynamoDB verbs, `secretsmanager:GetSecretValue` on `galaxy/dev/service-catalog/m2m-client-secret*`, existing `GALAXY_PRODUCT_CATALOG_URL` env | **No IAM change** (new tables/indexes in the same cluster; new Cedar action is a `CfnPolicy` in the existing policy store; new SSM parameter is created by CloudFormation, not by the Lambda). |
| `ServiceCatalogMigrationFunction` / `ProductCatalogMigrationFunction` | Existing DSQL admin grants | No change (new migration files applied by the same runner). |
| `ServiceCatalog` / `ProductCatalog` ContentSeed functions | Existing DSQL admin grants, no network | No change (seed rows only, no peer calls). |
| Expiry sweep functions | Existing grants | No change. |

No runtime role holds `ssm:PutParameter`: the parameter is written only by the deployment
role through `ServiceCatalogStack`'s CloudFormation-managed `ssm.StringParameter`
(parameter create/update is a CloudFormation/deployment action, not a Lambda grant).
`ProductCatalogApiFunction` holds `ssm:GetParameter` on the exact deterministic ARN only;
`ServiceCatalogApiFunction`, both migration functions, both ContentSeed functions and the
expiry-sweep functions hold no SSM grant. Build verification asserts this in the infra
tests / `cdk synth` / `cdk-nag` (the exact-ARN assertion plus an assertion that no stack
role policy contains `ssm:PutParameter`; threat-model V-6, F-4).

**Cedar / Verified Permissions** (existing policy store; validation mode OFF, reference
schema updated in `infra/lib/identity-stack.ts`):

- New policy `name/serviceCatalogManageArchetypeRegistry` in `ServiceCatalogStack`:

  ```cedar
  permit(principal, action == GalaxyIdentity::Action::"manageArchetypeRegistry", resource)
  when { principal is User && (principal.roles.contains("admin")
        || principal.roles.contains("serviceDesigner")) };
  ```

  `principal is User` only (a `Client` principal has no `roles` and fails closed); `admin`
  also rides the delivered `adminFullAccess` blanket. No `forbid` policy for
  `manageArchetypeRegistry` (definitions are environment-less; the delivered
  `manageServiceCatalog` dev-only authoring forbid does not attach to this action).
- `product-catalog` mutations keep `manageProductSpecification` (`catalogManager`) and
  the existing `approveCatalogPromotion`/`rollbackCatalogPromotion` permits; no change.
- Registry reads and `archetypeResolution` are authentication-only (no Cedar call), as
  delivered catalog reads.
- Reference schema: add `manageArchetypeRegistry` under `GalaxyIdentity.actions`
  (`principalTypes: ['User']`, resource type `ArchetypeRegistryResource`).
- **No audience change:** cross-component calls forward the caller's token; human callers
  (web PKCE client id) are already in both catalogs' `GALAXY_AUTH_AUDIENCE`. A machine
  client whose token is not in `product-catalog`'s audience (e.g. service-ordering or
  orchestration M2M) calling `archetypeResolution` would be rejected by product-catalog
  and mapped to a fail-closed `503`; no audience is added in this change (ADR-0035).

**Secrets:** none new. Existing, unchanged, referenced by ARN/name only and never logged:
`galaxy/dev/service-catalog/m2m-client-secret` and
`galaxy/dev/product-catalog/m2m-client-secret` (M2M hub publication). The SSM parameter is
a non-secret standard `String` endpoint URL.

**Callback authentication:** not applicable (no callbacks introduced).

**Input validation and SSRF:** all request bodies parsed with closed Pydantic models
(`extra="forbid"`), bounded strings/arrays (variants ≤ 20, condition pairs ≤ 20,
applicable modifiers ≤ 20, allowed values ≤ 50, descriptions ≤ 2000, lookup codes
validated against the pinned patterns before any URL construction); canonical-UUID path
ids; parameterized SQL only, fixed SQL literals, no interpolation of `fields=`/filters into
SQL; the SSM-sourced base URL is validated against the pinned API Gateway host/path
allowlist (`https`, no userinfo/query/fragment, port 443 or absent, host
`^[a-z0-9]+\.execute-api\.us-east-2\.amazonaws\.com$`, path exactly
`/tmf-api/serviceCatalogManagement/v5`) before first use and cached only after validation;
no redirects; 1 MiB response caps; cross-calls carry the forwarded token and are never
logged; no DELETE SQL for archetype/modifier definitions; event listener treats events as
untrusted data.

**Governance integrity and threat-model follow-through:** no DELETE route/statement;
retire-never-delete; no reactivation; guards fail closed and write no audit row/event on
rejection; pattern-retirement guard spans all archetypes (active and retired); local
same-database invariants (pattern reservation, referenced-pattern `published`, active
modifier references and variant-condition values) are serialized by the shared
`service_catalog_registry_guard` row and re-validated inside the OCC-retried transaction
body (F-1 fix). Residuals to be examined by the security reviewer: (1) cross-database
guard-vs-activation write skew (sub-second, peer re-read immediately before the write
transaction, accepted at showcase volume; ADR-0035 decision 4 / threat-model R-1); (2)
VS-ADV-1 (legacy active rows without declaration; promotion approval copies verbatim; no
general backfill) and VS-ADV-2 (new active archetype may reuse a retired archetype's
pattern); (3) M2M resolution callers fail closed until an audience change is requested;
(4) new SSM `GetParameter` grant / missing-parameter or out-of-allowlist URL failure mode
(503) and the host/path allowlist pin, with no runtime `ssm:PutParameter` (F-4); (5)
`manageArchetypeRegistry` vs `manageServiceCatalog` action separation. Dependency audits:
no new third-party dependency (stdlib `http.client`, existing boto3/pydantic/psycopg);
`pip-audit` and `npm audit` run in the build tasks.

### Configuration

- **Environment variables** (existing router Lambdas): product-catalog
  `ProductCatalogApiFunction` adds
  `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER=/galaxy/<env>/service-catalog/api-endpoint`
  (`<env>` from stack context `env`, default `dev`; the value is the parameter name, not
  the URL). `ServiceCatalogApiFunction` keeps `GALAXY_PRODUCT_CATALOG_URL` unchanged. No
  new feature flags; `GALAXY_POLICY_FORCE_FAIL` stays test-only and never set. Client
  timeouts/caps are code constants (connect 1 s, total 3 s, 1 MiB, guard max 10 pages).
- **SSM parameter:** `/galaxy/<env>/service-catalog/api-endpoint`, standard `String`
  (not `SecureString`, no `KMS` needed), value = the service-catalog API base URL
  `${apiEndpoint}${API_BASE}` (scheme://host + `/tmf-api/serviceCatalogManagement/v5`),
  declared in `ServiceCatalogStack` as a CDK `ssm.StringParameter` with the deterministic
  name; created/written only by CloudFormation (the deployment role) — no runtime role
  holds `ssm:PutParameter`; created when `ServiceCatalog` deploys (after `ProductCatalog`,
  which resolves it at first request only, never at deploy time). Product-catalog's role
  is granted `ssm:GetParameter` on its deterministic ARN only, and validates the resolved
  URL against the pinned API Gateway host/path allowlist before use. A missing/mis-scoped
  parameter, a malformed URL or a URL outside the allowlist fails closed as `503
  UpstreamUnavailable` naming the registry.
- **Configuration metadata:** existing `component`/`project`/`env` tags inherited; no
  parameter store secrets; no new IAM user, role or always-on resource; no VPC/NAT.

### Error model

TMF `Error` body (`code` = status string, `reason` non-empty, `message` names the offending
item, never exception text/secrets). Mapping used by the new code:

| Status | Reason | When (both catalogs unless noted) |
|---|---|---|
| 400 | `InvalidInput` | Closed-payload/filter/query validation; archetype/modifier create or edit validation (unpublished pattern, PONR/milestone mismatch, inactive modifier, malformed/overlapping condition, invalid domain, duplicate code handled as 409); product-catalog declaration validation on create/patch (missing/unknown/retired/inapplicable/duplicate modifier, disallowed value, invalid bounds); immutable key; missing/empty resolution query param |
| 400 | `MissingIdempotencyKey` | Creation without required `Idempotency-Key` |
| 401 | `Unauthorized` (detail reasons `MissingToken`/`InvalidToken`/`ExpiredToken`/`InvalidTokenType`/`InvalidAudience`) | Missing/invalid token |
| 403 | `Forbidden` | Cedar deny (`serviceDesigner`/`manageArchetypeRegistry` for registry mutations; `catalogManager` for product-spec mutations; dev-only authoring forbid) |
| 404 | `NotFound` | Unknown archetype/modifier id (also non-UUID); product-catalog unknown spec id |
| 404 | `NotFound` (`ResolutionNotFound`) | Resolution called with unknown/malformed product specification version id (message names the version) |
| 409 | `StateConflict` | Duplicate `code` (create, naming existing definition); reactivation; guarded archetype/modifier edit or retirement naming the active specification version, active archetype or active archetype variant condition; a lost shared-guard-row race that re-validates against the winner naming the winning archetype/pattern/modifier state; retiring a pattern referenced by an archetype (naming the archetype); resolving a retired archetype (naming it); declaration change on active/retired product spec; invalid lifecycle transition; version conflict; promotion guards as delivered |
| 409 | `StaleDeclaration` | Product-catalog transition to `test`/`active` or promotion rollback where the declaration no longer matches the registry (names archetype/modifier/value); service-catalog resolution where the version's declaration is stale (names archetype/modifier/value) |
| 409 | `AlreadyProcessed`/`DryRunRequired`/`NotYetEffective`/… | Unchanged delivered product-catalog/promotion reasons |
| 500 | `InternalServerError` | Contained unexpected failure, generic message |
| 503 | `PolicyServiceUnavailable` | Policy service unavailable (fail closed) |
| 503 | `UpstreamUnavailable` | Peer catalog unavailable/timeout/5xx/401-403/malformed/oversize, SSM parameter missing/malformed **or resolved URL outside the pinned host/path allowlist**, or a guard collection not exhausted within the page/time budget (10-page cap or shared deadline with `X-Total-Count` remaining > 0, or inconsistent/missing `X-Total-Count`): product-catalog naming the **archetype and modifier registry**; service-catalog guards and resolution naming **product-catalog**. Nothing stored/changed/audited/published. |
| 503 | `ServiceUnavailable` / `CommandInProgress` | DSQL OCC retries exhausted (including repeated conflicts on the shared `service_catalog_registry_guard` row); concurrent duplicate command in progress |

Downstream error mapping (clients): non-200 (except the resolution single-GET `404` →
`404`) is never propagated as a peer's raw error; it becomes the fixed
`503 UpstreamUnavailable` message naming the unavailable peer (message names the status
class only, never headers or bodies). Product-catalog's registry lookup treats an empty
archetype collection as "archetype not found" (400 `InvalidInput` or 409
`StaleDeclaration` by context) and a retired definition as an invalid/stale declaration
(400 create/patch; 409 transition/rollback); service-catalog's guard treats an empty
active-specification page as "no active declarations". Peer `404` on a specification
single GET at resolution is `404 NotFound`. A registry write that loses the shared
guard-row serialization retries inside `db.transaction`; when the retry re-validates
against the winner's committed state it returns the clean 400/409 named above (never a
500 or an opaque 503); only retry exhaustion maps to 503 `ServiceUnavailable`. Error
paths perform no write, no audit and no outbox row; OCC `UniqueViolation` maps to 409 and
`OccExhausted`/DB unavailability to 503.

### Test design hooks

- **Repository fakes / controls:** extend the delivered fakedb/memstore fixtures with the
  three new tables plus `service_catalog_registry_guard` (+ style of the existing
  `service_catalog_fakedb.py`, `sc_reference_data_fakedb.py`); fake `ProductCatalogPort`
  returning active declaration views or raising timeout/malformed/oversize/5xx, with
  explicit controls for a collection not exhausted within the page/time budget (more
  than 10 pages with `remaining > 0`), a shared-deadline expiry mid-paging and a
  missing/inconsistent `X-Total-Count`; fake `ServiceCatalogPort` returning
  archetypes/modifiers or per-case failures; injectable `connection_factory` and
  `parameter_resolver` (the latter returning valid URLs and out-of-allowlist
  host/port/path/scheme variants); test control for "registry unreachable" and "product
  catalog unreachable" on every guarded route (assert 503 naming the peer, nothing
  stored, no audit, no outbox).
- **Concurrency and guard-row tests (F-1):** extend the delivered
  `services/service-catalog/tests/concurrentdb.py` snapshot-isolation/commit-time-OCC
  harness (PK/unique entries for `service_catalog_archetype`,
  `service_catalog_archetype_variant`, `service_catalog_modifier` and
  `service_catalog_registry_guard`) and add cases: (a) two concurrent `POST /archetype`
  over the same published pattern (different codes) → exactly one 201 and one 400 naming
  the other archetype; (b) `PATCH /fulfillmentPattern` `published → retired` interleaved
  with archetype create referencing that pattern → one wins, the other 409 naming the
  archetype or 400 naming the retired pattern; (c) modifier retirement and modifier
  `allowedValues` domain edit interleaved with archetype create/edit adding the
  modifier/value → one wins, the other 409/400 naming the archetype or modifier; (d) a
  mutation check suppressing the guard-row upsert and asserting the invariant test fails
  (mirroring the delivered CT-1 mutation check); (e) post-scenario invariant reads assert
  no violated invariant (never two active archetypes on one pattern, never an active
  archetype on a retired pattern/modifier/disallowed condition); (f) OCC conflict on every
  attempt → 503 with no outbox row.
- **Test data:** deterministic seed ids from both `seed_ids()`; a published base pattern
  with one named PONR step (`Delivery confirmed` for the `ship-and-bill` scenario), a
  second published pattern with `Construction complete`, a pattern without a PONR step, a
  pattern with two PONR steps, a pattern with an unnamed PONR step, a draft pattern, a
  retired pattern, a retired modifier (`surgeProtection`), an active archetype
  (`managed-hardware-service` applying all eight) and active product specification
  versions in `dev`/`test`/`prod` (including one declaring `install=pro`, one
  `billingModel=flatRecurring`, one draft stale `billingModel`) for the 409 guard and
  stale-resolution scenarios; an active archetype variant condition `install=pro` for
  the F-3 modifier domain edit test.
- **Modifier domain edit vs variant conditions (F-3):** with an active archetype whose
  variant condition is `install=pro` and no active specification declaring `pro`,
  removing `pro` from `install.allowedValues` returns 409 `StateConflict` naming the
  archetype and leaves the domain unchanged; removing an unused value not referenced by
  any active archetype condition or declaration still succeeds (200).
- **SSM endpoint allowlist and IAM (F-4):** `ServiceCatalogClient` tests inject
  `parameter_resolver` values for a valid `https://<id>.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v5`
  and for an out-of-allowlist host, wrong region host, non-443 port, wrong/base-altered
  path and `http` scheme; each invalid URL returns 503 naming the archetype and modifier
  registry and the injected `connection_factory` is never called; the valid URL is cached
  and used; infra tests assert the `ssm:GetParameter` grant is the exact ARN and no
  stack/runtime role policy contains `ssm:PutParameter`.
- **Migration tests:** order/idempotency for `0055–0066` and `0030–0033`; parity of
  migration 0032 literals with product-catalog `seed_ids()`; vocabulary parity between
  DDL CHECK, `galaxy_common.audit` constants and contract enums; `ALTER TABLE ASYNC
  VALIDATE` handled by the runner.
- **Seed tests:** re-run idempotency (no duplicate rows, no outbox rows); six active
  archetypes with the exact names/codes; `managed-hardware-service` lists all eight
  modifiers and its construction variant (`buildRequired=yes`, pattern published with
  `Construction complete` PONR step, override); eight active modifiers with exact domains
  (`delivery` = onNet/offNet/partner/external; `quantitySeat` integer 1..10000 with no
  allowedValues); seven published seed patterns with dry-run rows and single named PONR
  steps; product-catalog seed declarations and backfill of already-deployed seed rows;
  existing product-catalog seed/activation tests updated for the BREAKING declaration.
- **Contract tests:** Schemathesis over both updated OpenAPI files (including new
  operations, examples and error responses); AsyncAPI message payloads validated with the
  event-hub `TmfEventPayload` envelope (subject, `correlationid`, no `orderid`,
  `id = eventId`); redocly lint clean and `@asyncapi/cli validate` clean.
- **Traceability:** the test-engineer maps all 119 scenarios (product-catalog 35,
  service-catalog 49, fulfillment-patterns 35) to passing tests in
  `factory/test-report.md`; every fail-closed scenario has an explicit injection test.
- **Deploy smoke sequence:** after both stacks and seeds deploy — `GET /archetype?status=active`
  returns the six seeded archetypes (and `managed-hardware-service` lists eight modifiers
  with the construction variant); `GET /modifier?status=active` lists eight; create a
  product specification with a valid declaration (201, response carries it); create an
  archetype for a freshly published pattern (201, `Location`); resolve the created
  specification version (200 with resolved pattern and PONR name+stepId); retire a
  non-referenced archetype (200); verify a `catalogManager`-only caller gets 403 on
  archetype create and a `serviceDesigner` succeeds; verify no DELETE route (404); verify
  the `manageArchetypeRegistry` publish/source-component binding and the SSM parameter
  resolve (declaration create, not 503).

#### Seed catalogue (resolves HLD Open Question 1)

Service-catalog seed constants (all inserted `ON CONFLICT DO NOTHING`, deterministic
UUIDv5 under the seeded `SEED_NAMESPACE`, no outbox rows, no events; `status` `active`,
`published` patterns with matching dry-run rows):

| Archetype code | Name | Base pattern | Default `ponrMilestone` | `applicableModifiers` | Variants |
|---|---|---|---|---|---|
| `shared-connectivity` | Shared Connectivity | seeded published `shared-connectivity` base (v2 of seeded CFS) | `Service activated` | siteBound, equipmentOwnership, delivery, billingModel, install, highAvailability | none |
| `dedicated-connectivity` | Dedicated Connectivity | seeded published `dedicated-connectivity` base | `Handoff complete` | siteBound, delivery, buildRequired, billingModel, install, highAvailability | none |
| `managed-hardware-service` | Managed Hardware + Service | seeded published `managed-hardware-service` base (PONR step `Service activated`) | `Service activated` | **all eight**: siteBound, equipmentOwnership, delivery, buildRequired, billingModel, install, highAvailability, quantitySeat | one: condition `[{modifier: buildRequired, value: yes}]` → seeded published construction pattern (PONR step `Construction complete`), override `Construction complete` |
| `unified-communications` | Unified Communications | seeded published `unified-communications` base | `Numbers activated` | siteBound, equipmentOwnership, delivery, billingModel, install, highAvailability, quantitySeat | none |
| `pure-service` | Pure Service | seeded published `pure-service` base | `Service activated` | billingModel, quantitySeat, highAvailability | none |
| `professional-services` | Professional Services | seeded published `professional-services` base | `Acceptance signed` | siteBound, billingModel, quantitySeat | none |

Seven new published seed patterns (six bases + one construction) are attached to the
already-seeded CFS service specification (`Managed SD-WAN Site`, other versions of that
spec — versions 2..8 after the delivered Act-1 version 1), each with a matching
`service_catalog_dry_run` row over the canonical content hash. Each pattern uses the
delivered two-step `callSystem` shape (`prepare` → named PONR step, both `oso`/`cosmos`
operations valid under `GALAXY_KNOWN_SYSTEMS`, retry policy and timeout/jeopardy set, one
`ponr: true` step with a non-empty `name` equal to the milestone in the table; the
construction pattern's PONR step id `construction-complete`, name `Construction complete`).
Base PONR step ids: `service-activated`, `handoff-complete`, `numbers-activated`,
`acceptance-signed`. The exact step `operation` values are seed data (editable; design
records only the invariants the specs pin: published, one named PONR step, name equal to
the archetype/variant milestone, and `managed-hardware-service` applying all eight
modifiers with the construction variant).

Eight modifier definitions (seeded active; `status` `active`; names/effects verbatim from
baseline §4.2):

| Code | Name | Effect | `valueType` | Domain |
|---|---|---|---|---|
| `siteBound` | Site-bound | Enables address validation, site enrichment and tech scheduling | enumerated | `yes`, `no` |
| `equipmentOwnership` | Equipment ownership | Toggles ship, return and equipment inventory steps | enumerated | `rental`, `byo`, `purchase` |
| `delivery` | Delivery | Inserts partner ordering steps; external records the third-party circuit with no ordering step; affects lead time | enumerated | `onNet`, `offNet`, `partner`, `external` |
| `buildRequired` | Build required | Inserts ROE, construction and cost approval; affects lead time | enumerated | `yes`, `no` |
| `billingModel` | Billing model | Determines billing payload and trigger timing | enumerated | `flatRecurring`, `tiered`, `perSeat`, `usage`, `oneTime`, `milestone` |
| `install` | Install | Toggles tech dispatch | enumerated | `self`, `pro`, `takeover`, `none` |
| `highAvailability` | High availability | Duplicates equipment and service steps | enumerated | `yes`, `no` |
| `quantitySeat` | Quantity / seat | Per-unit provisioning and billing | integer | minimum 1, maximum 10000 (no `allowedValues`) |

Product-catalog seed declarations (same seed run of the product-catalog ContentSeed and
migration 0032 backfill of the deterministic seed ids):

- `agreement-demo-bundle` (`OTT Security + DIA bundle`): `archetype: managed-hardware-service`;
  `modifiers`: siteBound `yes`, equipmentOwnership `rental`, delivery `onNet`, buildRequired
  `no`, billingModel `flatRecurring`, install `self`, highAvailability `no`, quantitySeat
  `1..50`.
- `lifecycle-demo-connectivity` (`Enterprise DIA circuit (legacy)`): `archetype:
  dedicated-connectivity`; `modifiers`: siteBound `yes`, delivery `onNet`, buildRequired
  `no`, billingModel `flatRecurring`, install `pro`, highAvailability `no`.
- `Effective Dates Demo` seed versions (`dev` v1/v2 and `test` v1): `archetype:
  pure-service`; `modifiers`: billingModel `usage`, quantitySeat `1..10`, highAvailability
  `no`.

Seed ids are deterministic UUIDv5 values derived from the seeded namespaces recorded in
each `seed.py` (`service_catalog.seed.SEED_NAMESPACE` and
`product_catalog.seed.SEED_NAMESPACE`); the migration backfill literals are kept in
parity by test. No event or audit row is written by either seed.
