# Design

> **Ownership:** everything in this file up to (but not including)
> `## Detailed design` — the template sections plus `## High-level design` —
> is owned by the **solution-architect** (HLD stage). `## Detailed design` is
> owned by the **technical-designer** (LLD stage) and is intentionally a
> placeholder listing the questions it must answer.

## Context

See `proposal.md` for motivation. What shapes the approach:

- **Delivered foundation (consume as-is, no rework):** `packages/py-common`
  (`galaxy_common`: `tmf_handler` with required-by-default auth, TMF resource/
  error models, DSQL `transaction` with bounded OCC retry, `OutboxWriter` +
  `HubPublisher` + the CloudEvents/TMF688 envelope, idempotency, fail-closed
  `authorize`), `services/identity-access` (Cognito pool + Verified
  Permissions store + the handler-side JWT and Cedar patterns), and
  `services/event-hub` (TMF688 hub, the hub-boundary publish endpoint —
  ADR-0001, the only write path to the `galaxy-events` bus — per-registration
  delivery, the scheduled outbox sweeper and the `GALAXY_OUTBOX_TABLES`
  registry).
- **Decided architecture:** AGENTS.md §2 (component map, TMF620 for
  product-catalog), §5 (Python 3.13, API Gateway HTTP API + Lambda, Aurora
  DSQL, EventBridge custom bus, Cognito + Verified Permissions) and §7 (us-east-2
  only, no VPC/NAT, Free-plan services, idle cost ≈ $0).
- **Position in the initiative:** change 1 of 9 in the order-walking-skeleton
  roadmap. The catalog is the anchor: change 2 (service-catalog) links service
  specs **from** product spec versions, and change 4 (product-ordering)
  validates orders **against** active versions and their characteristic
  constraints. This change builds the catalog and the seams for those two
  consumers; it builds neither.
- **Board resolution m-0027/m-0028 (confirmed by the architect, m-0052):**
  each publisher owns a component-prefixed outbox table in the shared DSQL
  cluster (py-common `OUTBOX_DDL`, table renamed per the event-hub design's
  D9); the single hub sweeper iterates the CDK-maintained `GALAXY_OUTBOX_TABLES`
  registry. This change adds `product_catalog_outbox` to that registry.
- **Event-hub fixes pending redeploy:** the m-0044/m-0045/m-0046 defects
  (bus name on describe/disable rule, EventBridge delivery grant on hub-owned
  queues, dead-letter listing) are fixed in code (commits 364c270, 6d36557,
  ce1a04a/d70a3e2) and await the next `Galaxy-dev-EventHub` deploy. The demo
  story "a registered listener receives the event" depends on that redeploy —
  see Migration Plan.

## Goals / Non-Goals

**Goals (design-level):**

- A TMF620-conformant `productSpecification` resource with TMF630 conventions,
  served by one Python service on the delivered `galaxy_common` patterns.
- Versioning where **every version is a distinct row/resource**; creating a
  version never mutates prior versions; active versions are immutable in place.
- The lifecycle state machine `draft → test → active → retired` enforced in the
  domain layer, with exactly one `ProductSpecificationStateChangeEvent` per
  successful transition, written to the outbox in the same transaction.
- Role-gated mutations through the **delivered** Cedar policy service, with a
  new `catalogManager` role seeded additively (the `eventOperator` pattern).
- Seams — not implementations — for change 2 (service-spec link existence
  checking) and change 4 (order-reference registration and active-version
  validation).

**Non-Goals:**

- No UI, no ADK agent, no MCP tool exposure, no simulator (proposal scope).
- No order-side validation (change 4) and no service-spec existence checking
  (change 2) — the catalog only exposes state, versions and constraints.
- No durable executions, no plan coordination — the catalog is plain
  event-driven Lambdas.
- No async (queue) command entry in this change: the spec delta requires sync
  REST only; `tmf_handler` + the idempotency gateway keep the seam open for a
  later queue entry without rework.
- No seed product data — demo specifications are created through the API
  (proposal assumption).

## Decisions

- **D1 — One service, one Lambda, one HTTP API.** `services/product-catalog`
  exposes one HTTP API (`galaxy-dev-product-catalog`, base path
  `/tmf-api/productCatalogManagement/v5`) dispatched by a single router Lambda
  (`product_catalog.router.handler`), exactly the identity-access and
  event-hub shape. Auth is handler-side (`tmf_handler(auth=AuthConfig(...))`)
  so 401s keep the TMF `Error` body. *Alternative rejected:* per-resource
  Lambdas — more cold-start surface and IAM boilerplate for zero benefit at
  showcase scale.
- **D2 — Version-as-row; family grouping by `family_key` + `version_number`.**
  Each version is a distinct `product_specification` row with its own UUID id,
  an integer version number and a family key; `UNIQUE(family_key,
  version_number)` makes concurrent version creation race-safe (unique
  violation → TMF 409, OCC retry absorbs the rest). There is **no separate
  family resource and no "current version" pointer** (proposal assumption:
  orders cite a specific version id). *Alternative rejected:* a family header
  row with a current-version pointer — one more table, one more consistency
  surface, and the spec explicitly does not need it.
- **D3 — Lifecycle via `PATCH` on `lifecycleStatus`; content edits only on
  `draft`/`test`.** The only allowed transitions are `draft → test`,
  `test → active`, `active → retired`; anything else → TMF 409
  (`StateConflict`), state unchanged, **no event**. A `PATCH` touching content
  fields (name, description, characteristics, links) on an `active` **or**
  `retired` version → TMF 409 stating a new draft version must be created;
  `lifecycleStatus` patches remain the transition mechanism on active versions
  (active → retired is legal). *Alternative rejected:* a dedicated
  `POST /{id}/transition` action — TMF620 changes lifecycle state via PATCH; a
  custom action would drift from the published shape.
- **D4 — Characteristics are child rows with typed columns; constraints in
  `jsonb`.** `value_type` (`string|integer|decimal|boolean`), `required`,
  cardinality bounds are typed columns; allowed values and numeric min/max live
  in a `constraints` jsonb column — nothing filters or sorts on them, so DSQL's
  "jsonb is not indexable" rule is respected. Definitions are validated at
  authoring time (unsupported type, min > max → TMF 400 naming the offending
  characteristic, nothing stored). Order-item **value** validation against
  these constraints is change 4's obligation; the catalog only stores and
  exposes them.
- **D5 — Service-spec links are child rows with shape validation only.** Each
  link carries a TMF633 reference (non-empty id or href) and a role
  (`CFS|RFS`); bad shape → 400, nothing stored. Existence checking of the
  referenced service spec is **deferred to change 2** (the service catalog does
  not exist yet); the link table and the validation hook point are the seam.
- **D6 — Delete guard via a `product_spec_usage` registry (the change-4 seam).**
  Delete succeeds (204) only for an **unreferenced, non-active** version;
  referenced versions → TMF 409. "Referenced" is decided by rows in
  `product_spec_usage` (spec version id + consumer component + external ref).
  In this change the table exists and the delete path checks it, but **no
  writer exists yet** — change 4 (product-ordering) registers order references
  (mechanism — internal API or event consumer — is its design choice; the
  table is the fixed seam). Integration tests seed a usage row to prove the
  409 branch today. *Alternative rejected:* deferring the whole delete guard to
  change 4 — the spec delta delivers the 409 scenario in this change.
- **D7 — Events via the transactional outbox and the hub boundary (ADR-0001),
  table `product_catalog_outbox`.** Every successful transition writes the
  outbox row in the **same DSQL transaction** as the state change
  (`OutboxWriter`), then publishes right after commit via `HubPublisher`
  (M2M token from Secrets Manager); on publish failure the component logs and
  moves on — the hub sweeper recovers the row (at-least-once; consumers dedupe
  on `eventId`). Table name per the m-0027/D9 resolution (confirmed m-0052);
  `product_catalog_outbox` is added to the sweeper's `GALAXY_OUTBOX_TABLES`
  registry as an additive event-hub stack config change.
- **D8 — AuthN/AuthZ: handler-side JWT; Cedar for mutations only; reads are
  auth-only.** Mutations (create/update/transition/link/delete) require a
  Cedar decision `manageProductSpecification` under the existing
  `GalaxyIdentity::Action` namespace, permitted for users whose roles contain
  `catalogManager` (admin is covered by the delivered blanket
  `adminFullAccess`); deny → 403 + audit, VP unavailable → 503 fail closed.
  Reads require a valid access token and **no Cedar call**: the catalog is
  global (no customer-scoping dimension), so a decision would add latency and
  a failure surface without an authorization dimension — the spec's read
  requirement is authentication only. The `catalogManager` role is seeded
  additively (`identity_role` row `is_system=true` + Cognito group), the
  delivered `eventOperator` pattern. *Alternative rejected:* a
  `readProductSpecification` Cedar action for any authenticated principal —
  one more VP call per read for a decision that can only ever be "allow".
- **D9 — Dedicated M2M client for product-catalog publishing (ADR-0003).**
  The stack provisions a confidential Cognito client, writes its secret
  straight to Secrets Manager, and adds a Cedar policy pinning it to
  `context.sourceComponent == "product-catalog"` (D10). The shared
  `galaxy-dev-m2m` stays bound to `demo`.
- **D10 — No new platform machinery.** Everything platform-side (bus, publish
  boundary, sweeper, idempotency table, DSQL cluster, policy store, Cognito)
  is consumed as-is; the only touches to existing stacks are **additive**
  (Cedar policies, role seed, sweeper registry entry, M2M client).

## Risks / Trade-offs

- **[Hub publish is a synchronous hop after commit]** → Accepted (ADR-0001):
  the outbox row is already committed, so a hub outage delays, never loses, an
  event; the sweeper recovers. The API response never blocks on the bus.
- **[No writer for `product_spec_usage` until change 4]** → The 409 delete
  branch is proven by seeded rows in integration tests; when change 4 lands it
  only adds a writer, never a schema change. Risk: change 4 picks a mechanism
  that does not fit the table — mitigated because the table is minimal
  (spec id + consumer + external ref) and the seam is documented here.
- **[Reads skip Cedar]** → A future customer-scoping requirement on the catalog
  would need a decision path added. Accepted: the spec defines reads as
  auth-only, and the `authorize()` helper makes adding a decision a
  one-line change when a scoping dimension exists.
- **[Event-hub fixes pending redeploy]** → The demo's "listener receives the
  event" leg cannot be proven until `Galaxy-dev-EventHub` is redeployed with
  commits 364c270 / 6d36557 / ce1a04a+d70a3e2. Migration Plan step 0 makes
  this explicit; the catalog's own scenarios (outbox row written, publish
  attempted) are provable regardless.
- **[OCC conflicts on concurrent version creation / transitions]** → Bounded
  jittered retry (py-common, 5 attempts) absorbs them; exhaustion maps to TMF
  503, never a silent double-write. The `UNIQUE(family_key, version_number)`
  guard makes double version creation impossible even under retry.
- **[Secrets Manager secret per component]** → ~$0.40/month each (ADR-0003);
  same accepted category as the delivered identity secrets. No hourly-charged
  service is introduced.

## Migration Plan

All changes are **additive**; no existing table, policy or stack behavior
changes.

0. **(Dependency, outside this change)** Redeploy `Galaxy-dev-EventHub` with
   the m-0044/m-0045/m-0046 fixes so registered listeners actually receive
   delivery — required before the demo leg "a registered listener receives the
   event" can be proven.
1. Deploy the new `Galaxy-dev-ProductCatalog` stack (after EventHub, per the
   stack dependency order Foundation → Identity → EventHub → components):
   DSQL migrations via the `Custom::GalaxyMigrations` pattern (idempotent,
   `schema_migrations` ledger); seed custom resource creates the
   `catalogManager` role row + Cognito group, the additive Cedar policies
   (`manageProductSpecification`, the M2M publish binding) and the dedicated
   M2M client with its secret written straight to Secrets Manager.
2. Additive config change to the event-hub stack: `GALAXY_OUTBOX_TABLES`
   gains `product_catalog_outbox` (validated against py-common's
   `^[a-z_][a-z0-9_]*$` before interpolation, per D9).
3. Smoke: unauthenticated call → TMF 401; `catalogManager` create → 201 +
   `Location`; non-role caller → 403; draft→retired jump → 409; activate a
   `test` version → exactly one event on the bus, delivered to a registered
   listener; duplicate `Idempotency-Key` → original result.
4. **Rollback:** `cdk destroy` the product-catalog stack and revert the
   sweeper-registry entry. No data migration exists to reverse; the catalog
   tables are new and nothing else reads them yet.

## Open Questions

- Exact TMF620 v5 contract shape (field names, link sub-resource naming,
  `fields=` allow-list) — contract stage; does not change the specs.
- How change 4 registers order references (internal API vs event consumer) —
  the `product_spec_usage` seam is fixed; the mechanism is change 4's design
  choice and does not change this change's specs or tasks.
- Whether `family_key` is client-supplied verbatim or derived (slug) from the
  family name — contract detail; both satisfy "a family name".

## High-level design

### Component view

New elements are marked **[new]**; everything else is delivered. External
systems (simulated) are shown only where a seam exists in this change — none
do; the catalog has no external-system integration.

```mermaid
graph TD
    subgraph Callers ["Callers"]
        CM["🛠️ Catalog manager<br/>(Cognito JWT, catalogManager role)"]
        PO["📥 product-ordering<br/>change 4 — planned consumer"]
        SC["🧮 service-catalog<br/>change 2 — planned link checker"]
        LIS["👂 Hub-registered listener<br/>(any consumer, e.g. demo)"]
    end

    subgraph New ["☁️ Galaxy-dev-ProductCatalog — [new]"]
        PAPI["🌐 galaxy-dev-product-catalog<br/>API Gateway HTTP API"]
        PFN["🧩 product-catalog Lambda<br/>Python 3.13, galaxy_common"]
        PDB[("🗄️ product_specification<br/>product_characteristic<br/>product_service_link<br/>product_spec_usage<br/>product_catalog_outbox — DSQL")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito pool<br/>galaxy-dev-users"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster<br/>Foundation")]
        IDEM[("⚡ galaxy-idempotency<br/>DynamoDB")]
        SEC["🔒 Secrets Manager<br/>M2M client secret"]
        HUB["🔌 event-hub<br/>publish boundary + sweeper"]
        BUS[["📨 EventBridge bus<br/>galaxy-events"]]
    end

    CM -->|HTTPS + Bearer JWT| PAPI
    PO -.->|planned: validate active versions| PAPI
    SC -.->|planned: link existence check| PAPI
    PAPI -->|proxy| PFN
    PFN -->|JWT verify JWKS RS256| COG
    PFN -->|IsAuthorized fail closed| VP
    PFN -->|SQL via IAM auth token| FDB
    PDB --- FDB
    PFN -->|idempotency Get/Put| IDEM
    PFN -->|token exchange, secret read| SEC
    PFN -->|POST /publish after commit, M2M token| HUB
    HUB -->|PutEvents validated| BUS
    BUS -.->|rule match, per-listener queue| LIS
    HUB -.->|sweeper republishes unpublished rows<br/>GALAXY_OUTBOX_TABLES += product_catalog_outbox| PDB

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class PAPI,PFN,PDB new
    class COG,VP,FDB,IDEM,SEC,HUB,BUS existing
    class PO,SC planned
```

**Deployment view:** one new CDK stack `Galaxy-dev-ProductCatalog` (Lambda +
HTTP API via the shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs,
migration and seed custom resources), deployed to `us-east-2` with profile
`aws-toolkit`, tagged `project=galaxy`, `env=dev`,
`component=product-catalog`, `cdk-nag` clean. No VPC anywhere — DSQL is
reached with an IAM auth token from the Lambda. Additive touches to existing
stacks: event-hub sweeper registry entry, Cedar policies, role/group seed, M2M
client (D9/ADR-0003).

### Responsibilities and TMF mapping

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `product-catalog` **[new]** | Product specification versions: create/read/patch/delete, lifecycle state machine, versioning, typed characteristics, service-spec links (shape only), delete guard, outbox events | TMF620 v5 ProductCatalogManagement — `productSpecification` (base path `/tmf-api/productCatalogManagement/v5`) | `product-catalog` |
| `event-hub` (delivered) | Publish boundary (ADR-0001), envelope validation, bus delivery, outbox sweeper recovery | TMF688 v4 (`POST /publish`, hub/listener) | `event-hub` |
| `identity-access` (delivered) | JWT authentication, Cedar authorization decisions, role directory | TMF672-shaped (role/group seeding) | `identity-access` |
| `product-ordering` (change 4, planned) | **Consumer:** validates order items against active versions + characteristic constraints; **writer** of `product_spec_usage` rows | TMF622 (its own API); reads catalog via REST | `product-ordering` |
| `service-catalog` (change 2, planned) | **Consumer:** adds existence checking for the service-spec references the catalog stores | TMF633 (its own API) | `service-catalog` |

### Key flows

**Flow 1 — Sync path: create a draft specification (idempotent).**

```mermaid
sequenceDiagram
    participant CM as 🛠️ Catalog manager
    participant API as 🌐 galaxy-dev-product-catalog
    participant FN as 🧩 product-catalog Lambda
    participant VP as 🛡️ Verified Permissions
    participant DB as 🗄️ DSQL (shared cluster)
    participant IDEM as ⚡ galaxy-idempotency

    CM->>API: POST /productSpecification + Bearer JWT + Idempotency-Key
    API->>FN: proxy event (X-Correlation-Id)
    FN->>FN: resolve correlation id; verify JWT (RS256, cached JWKS)
    alt token missing/invalid/expired
        FN-->>CM: 401 TMF Error (MissingToken/InvalidToken/ExpiredToken)
    end
    FN->>VP: IsAuthorized manageProductSpecification (fail closed)
    alt Cedar denies
        FN-->>CM: 403 TMF Error + denied audit entry
    else VP unavailable
        FN-->>CM: 503 TMF Error + failed audit entry (never allow)
    end
    FN->>IDEM: idempotency check (principal-scoped key)
    alt duplicate key, original succeeded
        FN-->>CM: original 201 + same resource id (no second spec)
    end
    FN->>FN: validate payload + characteristic definitions
    alt invalid (no name, value type image, min > max)
        FN-->>CM: 400 TMF Error naming the offending field; nothing stored
    end
    FN->>DB: transaction: INSERT product_specification (draft, version 1 of family)<br/>+ characteristics (+ links)
    DB-->>FN: committed
    FN-->>CM: 201 + Location + body (id, href, @type)
```

No event is published on creation — creation is not a lifecycle transition
(spec: exactly one event per *transition*).

**Flow 2 — Lifecycle transition with event publication (sync API + async
recovery).**

```mermaid
sequenceDiagram
    participant CM as 🛠️ Catalog manager
    participant FN as 🧩 product-catalog Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub publish boundary
    participant BUS as 📨 galaxy-events bus
    participant SWP as 🧹 hub outbox sweeper (rate 1 min)
    participant LIS as 👂 registered listener

    CM->>FN: PATCH /productSpecification/{id} {lifecycleStatus: "active"}
    FN->>FN: auth + Cedar (as flow 1)
    FN->>DB: load version (OCC)
    FN->>FN: validate transition test → active (allowed set)
    alt invalid transition (e.g. draft → retired)
        FN-->>CM: 409 TMF Error (StateConflict); state unchanged; NO event
    end
    FN->>DB: transaction: UPDATE lifecycle_status='active'<br/>+ OutboxWriter.write(product_catalog_outbox) — same transaction
    DB-->>FN: committed (state change + event row atomic)
    FN->>HUB: HubPublisher.publish(envelope) — M2M token, after commit (ADR-0001 hop)
    alt publish succeeds
        HUB->>BUS: PutEvents (validated envelope)
        BUS->>LIS: rule match → delivery queue
        FN->>DB: mark row published
    else hub unreachable / rejects
        FN->>FN: log + metric, move on (the 200 is unaffected)
    end
    FN-->>CM: 200 updated resource

    Note over SWP: async recovery (only if the publish above failed) — row unpublished > 60 s
    SWP->>DB: select eligible rows (LIMIT 100)
    SWP->>HUB: republish through the same boundary
    HUB->>BUS: PutEvents
    BUS->>LIS: delivered (consumers dedupe on eventId)
    SWP->>DB: mark published (conditional update, OCC-safe)
```

Envelope: `type = galaxy.product-catalog.ProductSpecificationStateChangeEvent`,
`source = urn:galaxy:product-catalog`, `subject` = the specification version
id, `correlationid` = the acting request's correlation id, **no `orderid`**
(the event name contains no `Order`, so the hub's order-scoped rule accepts
its absence). Payload identifies the specification and its new
`lifecycleStatus`.

**Flow 3 — Main failure paths (guard rails).**

```mermaid
sequenceDiagram
    participant CM as 🛠️ Caller
    participant FN as 🧩 product-catalog Lambda
    participant VP as 🛡️ Verified Permissions
    participant DB as 🗄️ DSQL

    Note over CM,DB: A — editing an active version in place
    CM->>FN: PATCH {characteristics: ...} on an active version
    FN->>FN: content edit on active/retired version
    FN-->>CM: 409 TMF Error — "active versions are immutable;<br/>create a new draft version"; stored version unchanged

    Note over CM,DB: B — deleting a referenced version
    CM->>FN: DELETE /productSpecification/{id}
    FN->>DB: SELECT product_spec_usage WHERE specification_id = id
    alt usage rows exist (written by change 4; seeded in tests today)
        FN-->>CM: 409 TMF Error; specification still readable
    else unreferenced and not active
        FN->>DB: DELETE (204); subsequent read → 404
    end

    Note over CM,DB: C — authorization failures (fail closed)
    CM->>FN: any mutation without catalogManager role
    FN->>VP: IsAuthorized
    VP-->>FN: deny
    FN-->>CM: 403 TMF Error + denied audit entry
    CM->>FN: any mutation, VP error/timeout
    VP--xFN: error
    FN-->>CM: 503 TMF Error + failed audit entry (never a silent allow)

    Note over CM,DB: D — concurrency
    CM->>FN: two concurrent "create version 2 of family X"
    FN->>DB: INSERT (family_key, version_number)
    DB-->>FN: unique violation on one; OCC retry on the other
    FN-->>CM: one version created; the loser gets 409 or the retried result
```

### Events

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Produced | `galaxy.product-catalog.ProductSpecificationStateChangeEvent` | `product-catalog` (outbox → hub boundary) | Any hub-registered listener (none required by this change; future: product-ordering catalog-cache invalidation, Studio ops views) | Announce each successful lifecycle transition (`draft→test`, `test→active`, `active→retired`) with the new `lifecycleStatus` |
| Consumed | — | — | — | This change consumes no events (no coordinator, no projections to feed) |

Envelope invariants (enforced at the hub boundary, ADR-0001): `subject` =
specification version id; `correlationid` extension required and preserved
end to end; `orderid` omitted (non-order event); `data.eventId` == envelope
`id` (consumers dedupe on it); exactly one event per transition, zero for
rejected transitions. Contract: a new `contracts/asyncapi/` channel referencing
the platform envelope in `contracts/asyncapi/event-hub.yaml` (LLD).

### Data ownership

| Data | Owner | Notes |
|---|---|---|
| `product_specification` (versions: family_key, version_number, name, description, lifecycle_status) | `product-catalog` | `UNIQUE(family_key, version_number)`; `lifecycle_status` text + CHECK (DSQL has no CREATE TYPE); async index on `lifecycle_status` for the collection filter |
| `product_characteristic` (typed definitions + constraints) | `product-catalog` | child of a version; constraints jsonb (never filtered on) |
| `product_service_link` (TMF633 references, role CFS/RFS) | `product-catalog` | child of a version; existence checking arrives with change 2 |
| `product_spec_usage` (order-reference registry) | `product-catalog` (table) | **writer arrives with change 4**; delete guard reads it now |
| `product_catalog_outbox` | `product-catalog` | py-common `OUTBOX_DDL` shape, renamed per D9/m-0027; the hub sweeper reads it via the registry |
| `galaxy-idempotency` (DynamoDB) | platform (Foundation) | shared; principal-scoped keys |
| `identity_*` tables, Cognito, Cedar store | `identity-access` | consumed as-is; this change adds rows/policies additively, never edits existing ones |

**Read models / projections:** none in this change. Status projections are an
orchestration concern (AGENTS.md §2.2 rule 7); the catalog serves its own
resources directly from DSQL.

### Integration

| System | Direction | Transport | Auth | Behavior in this change |
|---|---|---|---|---|
| Event hub publish boundary | outbound | sync HTTP `POST /tmf-api/event/v4/publish` after commit | M2M client credentials (dedicated client, ADR-0003) | Publishes the state-change envelope; failure is absorbed by the outbox sweeper (no retry in the API path — retry ownership is layered, AGENTS.md §2.4) |
| Hub outbox sweeper | inbound (recovery) | scheduled Lambda reading `product_catalog_outbox` | n/a (IAM) | Republishes rows unpublished past 60 s; registry entry added additively |
| Cognito / Verified Permissions | outbound | HTTPS (JWKS, `IsAuthorized`) | — | Delivered authN/authZ patterns, fail closed |
| product-ordering (change 4) | inbound (planned) | sync REST reads of active versions + constraints; `product_spec_usage` writer (mechanism TBD) | M2M or user JWT (change 4's choice) | Seam only — the catalog exposes `lifecycleStatus` and characteristic constraints; it performs no order-side validation |
| service-catalog (change 2) | inbound (planned) | link existence checking against the stored references | — | Seam only — links are stored with shape validation; the checker arrives with change 2 |
| External systems (CPQ, Cosmos, OSO, NRM, inventories) | — | — | — | **None.** The catalog has no external-system integration and no simulator dependency |

### Agents and MCP

None in this change (proposal scope). The seam: the component's OpenAPI
contract (`contracts/openapi/product-catalog.yaml`) is the future MCP tool
surface via AgentCore Gateway, and the `catalog-design` agent will consume
those tools — both deferred to a later change. The contract written here is
therefore kept strictly TMF620/TMF630-conformant so it doubles as the tool
schema without rework.

### Security

The security reviewer builds the threat model from this section.

- **Trust boundaries:** (1) internet → API Gateway HTTP API (no gateway
  authorizer — auth is handler-side so 401s keep the TMF `Error` body, the
  delivered pattern); (2) Lambda → DSQL (IAM auth token, no VPC); (3) Lambda →
  hub publish boundary (M2M token); (4) Lambda → Cognito JWKS / Verified
  Permissions (AWS-internal).
- **AuthN:** Cognito JWT, RS256 against cached JWKS, `token_use=access`,
  audience = PKCE + M2M client ids (delivered `galaxy_common.auth`).
- **AuthZ:** one fail-closed Cedar decision per **mutation**
  (`manageProductSpecification`; roles `catalogManager`, admin via
  `adminFullAccess`); deny → 403 + audit, VP error → 503 + audit. Reads are
  auth-only (D8 — no scoping dimension exists). Cross-kind confusion is
  default-denied: the publish binding pins the M2M client to
  `sourceComponent == "product-catalog"` (D10), and mutation policies require
  `principal is User`.
- **Secrets:** the M2M client secret lives **only** in Secrets Manager
  (written by the provisioning custom resource, never in CloudFormation
  state); `OutboxWriter` runs `assert_no_secrets` before any row is written;
  the redaction filter masks secret-shaped values in logs. No PII exists in
  this change — catalog data is internal, non-sensitive.
- **Input validation:** every payload validated at the boundary (Pydantic v2);
  invalid → TMF 400 naming the field; SQL is parameterized only; no
  caller-supplied URL is ever fetched (no SSRF surface — the catalog makes no
  outbound calls except the fixed hub publish URL from stack config).
- **Idempotency:** creation requires `Idempotency-Key` (principal-scoped,
  shared `galaxy-idempotency` table); failed commands do not consume their key.

### NFRs

- **Latency (sync APIs):** p95 ≤ 500 ms for CRUD/transition calls (DSQL
  single-digit-ms queries, one Cedar call ~10–50 ms typical with a 3 s
  fail-closed ceiling). The post-commit hub publish adds one synchronous hop
  (ADR-0001) but never gates the outcome: a publish failure still returns the
  200, and the sweeper recovers the event.
- **Showcase volumes:** ≤ 1,000 product specifications, ≤ 10,000 versions,
  ≤ 100 lifecycle events/day — trivial for every service used; no batching,
  caching or partitioning needed.
- **Availability:** no singletons and no always-on compute; Lambda and DSQL
  are multi-AZ; a hub outage delays events (sweeper recovery) but never blocks
  catalog APIs; a Cedar outage fails mutations closed (503) while reads keep
  working — an accepted, documented posture.
- **Idle cost ≈ $0:** no hourly-charged service is introduced. New/used
  resources are all usage-based: Lambda, API Gateway HTTP API, DSQL
  ACU-seconds (shared cluster), DynamoDB on-demand (shared table), Cognito,
  Verified Permissions, EventBridge (publish volume negligible, within free
  tier; no new rules or schedules). One additional Secrets Manager secret
  (~$0.40/month, ADR-0003) — the same accepted category as the delivered
  identity secrets. `cdk destroy` removes everything.

### AWS fit

- **Region:** every resource in `us-east-2`; no cross-Region feature; no
  us-east-1 resources (no CloudFront in this change).
- **No VPC/NAT:** DSQL via IAM auth token from Lambda; no VPC-bound service.
- **Free plan:** no MSK, Kinesis, Neptune, MemoryDB, ElastiCache; nothing
  requiring paid-plan activation.
- **Stack discipline:** one stack per component group (`Galaxy-dev-ProductCatalog`),
  shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs, `cdk-nag` clean,
  tagged `project=galaxy`, `env=dev`, `component=product-catalog`; deploy
  order Foundation → Identity → EventHub → ProductCatalog.
- **IAM:** service/execution roles only, least privilege per function (DSQL
  connect, VP `IsAuthorized`, Cognito JWKS fetch, Secrets Manager `GetSecretValue`
  scoped to the product-catalog secret path, hub publish URL egress); no IAM
  users, no roles assigned to team members.

## Detailed design

*(Placeholder — owned by the technical-designer in the LLD stage. Not written
yet.)*

### For detailed design

The LLD must answer, at minimum:

1. **Contract:** the OpenAPI 3.1 shape of the TMF620 v5 `productSpecification`
   resource — field names/types, the characteristics and service-link
   sub-resource representation (nested vs standalone resource), `fields=`
   allow-list, filter parameters (`lifecycleStatus`, `name`), and the
   `Idempotency-Key` requirement placement; plus the AsyncAPI channel for
   `ProductSpecificationStateChangeEvent` referencing the platform envelope.
2. **DSQL DDL:** exact `product_*` table DDL respecting DSQL limits (text +
   CHECK enums, `CREATE INDEX ASYNC`, UUID PKs, the `UNIQUE(family_key,
   version_number)` guard, jsonb constraints column), the `product_catalog_outbox`
   DDL derived from py-common `OUTBOX_DDL`, and the migration file layout.
3. **Domain model:** the lifecycle state machine, transition validation, the
   version-creation algorithm (family resolution, version numbering under
   concurrency), characteristic definition validation rules, and the merge-patch
   semantics (which fields are content vs lifecycle).
4. **Handler wiring:** router dispatch layout, `tmf_handler` auth/idempotency
   configuration per route, the `authorize()` action name and Cedar policy
   texts, and the error mapping table (which failure → which TMF status/code).
5. **Event publication:** `EventSpec`/`build_envelope` usage, the
   `HubPublisher` token provider wiring (M2M exchange from Secrets Manager),
   post-commit publish ordering, and the sweeper registry entry.
6. **CDK stack:** construct layout, migration/seed custom resources, the
   dedicated M2M client provisioning (ADR-0003), additive Cedar policies, IAM
   grants per function (including **all five** idempotency-table verbs — the
   m-0015 lesson), and the event-hub stack's `GALAXY_OUTBOX_TABLES` change.
7. **Test strategy hooks:** which scenarios map to unit vs contract
   (Schemathesis) vs integration tests; how the `product_spec_usage` 409
   branch is seeded; how the event leg is asserted against a registered
   listener.