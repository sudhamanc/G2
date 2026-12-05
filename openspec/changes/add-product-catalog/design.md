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
- **Deploy blocker m-0076 → ADR-0004 (design-fix):** the hub's
  `GALAXY_AUTH_AUDIENCE` omitted the catalog's dedicated M2M client, so the
  publish call failed closed with `401 InvalidAudience` before the Cedar binding
  ran. The fix is a **stack-topology change**: the component M2M publisher
  identities move to a dedicated `Galaxy-dev-ComponentIdentities` registry stack
  (deployed before EventHub), which the hub can reference without the
  `EventHub ↔ ProductCatalog` cycle. The dedicated-client security model is
  preserved (no audience relaxation). See ADR-0004, D9 and the deployment view.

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
- **D9 — Dedicated M2M client for product-catalog publishing, provisioned by
  the `ComponentIdentities` registry stack (ADR-0003, as amended by ADR-0004).**
  A dedicated confidential Cognito client (`galaxy-dev-product-catalog-m2m`)
  publishes as `urn:galaxy:product-catalog`; its secret is written straight to
  Secrets Manager and a Cedar policy pins it to
  `context.sourceComponent == "product-catalog"` (D10). The shared
  `galaxy-dev-m2m` stays bound to `demo`. **Amendment (ADR-0004):** the client
  is provisioned by the new `Galaxy-dev-ComponentIdentities` registry stack
  (deployed after `Identity`, before `EventHub`), **not** by the catalog's own
  stack — the hub's `GALAXY_AUTH_AUDIENCE` must list the client id, and the hub
  cannot depend on a component stack that already depends on it for
  `hubPublishUrl` (a cycle). The catalog stack consumes its client id from
  `ComponentIdentities` and keeps its own Cedar binding policy. See the
  deployment view and ADR-0004.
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
1. Deploy the new `Galaxy-dev-ComponentIdentities` stack (after Identity,
   before EventHub — ADR-0004): the publisher-identity registry provisions the
   dedicated M2M client + secret via the delivered `m2m-provisioner` asset.
   Get-or-create by client name **adopts** the already-deployed
   `galaxy-dev-product-catalog-m2m` client (`2mkkg96kbb5eg0o7rdls3mfvk2`) and
   its secret — no duplicate client, no regeneration, no downtime.
2. Redeploy `Galaxy-dev-EventHub` (additive — the m-0076 fix):
   `GALAXY_AUTH_AUDIENCE` gains `componentM2mClientIds` (from ComponentIdentities)
   so the catalog's dedicated M2M token passes audience validation before the
   Cedar `publishEvent` binding is evaluated. The sweeper registry already
   carries `product_catalog_outbox` (validated against py-common's
   `^[a-z_][a-z0-9_]*$` before interpolation, per D9).
3. Redeploy `Galaxy-dev-ProductCatalog`: it now **consumes** its client id from
   ComponentIdentities (`GALAXY_M2M_CLIENT_ID` + the `productCatalogPublishBinding`
   policy interpolation) and **removes** its local M2M provisioner/provider/
   custom resource (the client + secret survive — the provisioner's Delete is a
   no-op). The seed still creates the `catalogManager` role row + Cognito group;
   the `manageProductSpecification` and `productCatalogPublishBinding` Cedar
   policies stay in this stack; DSQL migrations are unchanged.
4. Smoke: unauthenticated call → TMF 401; `catalogManager` create → 201 +
   `Location`; non-role caller → 403; draft→retired jump → 409; activate a
   `test` version → exactly one event on the bus, delivered to a registered
   listener (now provable — the audience fix); duplicate `Idempotency-Key` →
   original result; and the TM-02 real-Cedar proof (the dedicated client
   accepted as `product-catalog`, 403 as any other source).
5. **Rollback:** `cdk destroy` the product-catalog and component-identities
   stacks and revert the EventHub audience + sweeper-registry entries. No data
   migration exists to reverse; the catalog tables are new and nothing else
   reads them yet. The dedicated M2M client + secret are retained after destroy
   (the provisioner's Delete is a no-op) — remove them explicitly per the
   teardown runbook.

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

    subgraph CIStack ["☁️ Galaxy-dev-ComponentIdentities — [new, ADR-0004]"]
        CI["🪪 ComponentIdentities<br/>M2M publisher-identity registry<br/>(provisions client + secret)"]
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
    CI -.->|deploys: provisions M2M client + secret<br/>(get-or-create — adopts the existing client)| SEC
    CI -.->|deploys: component client ids → GALAXY_AUTH_AUDIENCE| HUB
    CI -.->|deploys: product-catalog client id → GALAXY_M2M_CLIENT_ID| PFN

    classDef new fill:#e8f5e9,stroke:#2e7d32,color:#1b3d1e
    classDef existing fill:#eceff1,stroke:#607d8b,color:#263238
    classDef planned fill:#fff8e1,stroke:#f9a825,color:#4e3c00,stroke-dasharray: 5 5
    class PAPI,PFN,PDB,CI new
    class COG,VP,FDB,IDEM,SEC,HUB,BUS existing
    class PO,SC planned
```

**Deployment view (amended by ADR-0004).** The catalog ships as **two** stacks
plus an additive hub change, in this deploy order:

```text
Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog
```

- **`Galaxy-dev-ComponentIdentities`** (new, ADR-0004) — the publisher-identity
  **registry**. Deployed after `Identity`, before `EventHub`. For each publishing
  component (initially just `product-catalog`) it reuses the delivered
  `infra/lambda/m2m-provisioner` asset (get-or-create by client name) to
  provision the confidential M2M client and write its secret straight to Secrets
  Manager, and exposes a `component → client id` map plus the comma-joined id
  list. It depends only on `Identity` (user pool). **Migration:** provisioning
  with the same `ClientName`/`SecretName` **adopts** the already-deployed client
  (`2mkkg96kbb5eg0o7rdls3mfvk2`) and secret — no duplicate, no regeneration;
  removing the catalog stack's old M2M custom resource does not delete them
  (the provisioner's Delete is a no-op, TM-06/T-21).
- **`Galaxy-dev-EventHub`** (additive change) — gains a `componentM2mClientIds`
  input; `GALAXY_AUTH_AUDIENCE` becomes
  `webClientClientId,identityM2mClientId,<component ids>`. The Cedar
  `publishEvent` action and D10 per-client binding logic are unchanged. This is
  what lets the catalog's dedicated M2M token pass audience validation before
  the Cedar binding is evaluated (the m-0076 blocker).
- **`Galaxy-dev-ProductCatalog`** (new) — the catalog API + router Lambda,
  DSQL-migration + seed custom resources, the `catalogManager` role seed + group,
  the `manageProductSpecification` and `productCatalogPublishBinding` Cedar
  policies, and the API function's `GetSecretValue` grant scoped to the
  product-catalog secret path. It **consumes** its M2M client id from
  `ComponentIdentities` (for `GALAXY_M2M_CLIENT_ID`) and `hubPublishUrl` from
  `EventHub`; it **no longer provisions** the M2M client itself (that moved to
  `ComponentIdentities`).

The dependency graph is acyclic: `ComponentIdentities → Identity`;
`EventHub → {Identity, ComponentIdentities}`; `ProductCatalog → {Identity,
ComponentIdentities, EventHub}`. Everything is deployed to `us-east-2` with
profile `aws-toolkit`, tagged `project=galaxy`, `env=dev`,
`component=<stack>`, `cdk-nag` clean, via the shared `GalaxyPythonFunction` /
`GalaxyHttpApi` constructs. No VPC anywhere — DSQL is reached with an IAM auth
token from the Lambda.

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
- **Stack discipline:** one stack per component group plus the shared
  `Galaxy-dev-ComponentIdentities` publisher-identity registry (ADR-0004),
  shared `GalaxyPythonFunction` / `GalaxyHttpApi` constructs, `cdk-nag` clean,
  tagged `project=galaxy`, `env=dev`, `component=<stack>`; deploy order
  Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog.
- **IAM:** service/execution roles only, least privilege per function (DSQL
  connect, VP `IsAuthorized`, Cognito JWKS fetch, Secrets Manager `GetSecretValue`
  scoped to the product-catalog secret path, hub publish URL egress); no IAM
  users, no roles assigned to team members.

## Detailed design

*(Owned by the **technical-designer**, LLD stage. Answers the seven question
groups the HLD listed, resolves the HLD's contract-stage open questions, and
is the buildable source for `tasks.md`. Contracts:
`contracts/openapi/product-catalog.yaml` and
`contracts/asyncapi/product-catalog.yaml` — both lint clean with the Redocly
CLI.)*

### 1. Contracts

**Files (new):**

| File | Kind | Contents |
|---|---|---|
| `contracts/openapi/product-catalog.yaml` | OpenAPI 3.1 | TMF620 v5-shaped `productSpecification` resource, base path `/tmf-api/productCatalogManagement/v5` |
| `contracts/asyncapi/product-catalog.yaml` | AsyncAPI 3.0 | `ProductSpecificationStateChangeEvent` channel; envelope referenced from `contracts/asyncapi/event-hub.yaml` (not redefined), concrete `data.event` body defined locally as a subset of the `ProductSpecification` resource |

**Operations (6):**

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listProductSpecification` | `GET /productSpecification` (`offset`/`limit`, `fields=`, filters `lifecycleStatus`, `name` exact-match; `X-Total-Count`/`X-Result-Count`) | n/a (read) | auth-only (D8) |
| `createProductSpecification` | `POST /productSpecification` → `201` + `Location` | **required** | `manageProductSpecification` |
| `getProductSpecification` | `GET /productSpecification/{id}` | n/a (read) | auth-only |
| `updateProductSpecification` | `PATCH /productSpecification/{id}` (`application/merge-patch+json`) — content edits **and** `lifecycleStatus` transitions (D3) | optional (state-idempotent by domain design) | `manageProductSpecification` |
| `deleteProductSpecification` | `DELETE /productSpecification/{id}` → `204` (usage/active guard) | optional | `manageProductSpecification` |
| `addProductSpecificationServiceLink` | `POST /productSpecification/{id}/serviceLink` → `200` + the **updated specification** (the link is a child of the version, not a standalone resource; the spec scenario requires `200`) | **required** | `manageProductSpecification` |

**Resource shape decisions (resolves HLD Open Question 1):**

- **Version-as-resource fields:** `id`, `href`, `@type: "ProductSpecification"`,
  `name`, `description`, `lifecycleStatus` (`draft|test|active|retired` — the
  project convention; the published TMF620 enum differs, proposal assumption),
  `version` (integer ≥ 1), `familyName`, `characteristics[]`, `serviceLinks[]`,
  `createdAt`, `updatedAt`. The internal `family_key` slug is **not exposed**
  (no consumer needs it; orders cite a version id).
- **Characteristics are nested definitions** (not a standalone resource):
  `name`, `valueType` (`string|integer|decimal|boolean`), `required` (default
  false), `cardinality {min ≥ 0 default 0, max ≥ 1 or null default 1}`,
  `constraints {allowedValues[], minValue, maxValue}`. TMF620's published
  `productSpecCharacteristic` shape differs; Galaxy's typed-definition shape is
  what change 4 validates order values against, and it is recorded here.
- **Service links are nested** (`id` server-assigned, `serviceSpecification`
  TMF633 reference — at least one of `id`/`href` non-empty, `role: CFS|RFS`).
  No unlink operation in this change (the seam is the table + validation
  hook; change 2 adds existence checking, not unlinks).
- **`fields=` allow-list:** every attribute of the `ProductSpecification`
  schema (including nested members); an unknown attribute → TMF 400.
- **Versioning on create:** `familyName` optional (defaults to `name`);
  `version` optional — the server assigns `max(version_number) + 1` within the
  family (see §3.2); an explicit `version` is honoured and a conflict → 409
  `AlreadyProcessed`. Creation always starts in `draft`; the create payload is
  **closed** (`additionalProperties: false`, §3.5) against `{name,
  description, familyName, version, characteristics, serviceLinks}` — any
  other key, including `lifecycleStatus`, → 400 naming the key (states are
  reached only through enforced transitions).
- **Versioning note:** `info.version: 1.0.0` (Galaxy contract version); the
  TMF API version is carried by the base path (`/v5`), per the delivered
  contract convention. Breaking changes to this contract require a new
  OpenSpec change and a base-path version bump.

**Event contract:** `galaxy.product-catalog.ProductSpecificationStateChangeEvent`,
`source: urn:galaxy:product-catalog`, `subject` = the specification **version**
id, `correlationid` = the acting PATCH's correlation id, **no `orderid`** (the
event name contains no `Order` — the hub's order-scoped rule accepts its
absence), `data.eventId` == envelope `id`. Payload
`data.event.productSpecification = {id, name, version, familyName,
lifecycleStatus}` — exactly one event per successful transition, zero for
rejected transitions, zero for creation. Note: the illustrative example in
`contracts/asyncapi/event-hub.yaml` shows an older placeholder name
(`…LifecycleChangeEvent`); the spec delta is binding and names the event
`ProductSpecificationStateChangeEvent` — the example is not a contract
obligation and is corrected opportunistically by the event-hub owner.

### 2. Data model

Five new tables in the shared DSQL cluster (Foundation stack), all owned by
`product-catalog`, all prefixed `product_`. Migrations live in
`services/product-catalog/migrations/NNNN_<name>.sql` (one DDL statement per
file, DSQL rule 9) plus the outbox DDL in `services/product-catalog/outbox/`,
applied by the stack's migration custom resource (§6) with
`galaxy_common.db.migrate` semantics (`schema_migrations` ledger, async-index
job wait).

**`product_specification`** — one row per version (D2):

```sql
CREATE TABLE product_specification (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  family_key       text NOT NULL,
  family_name      text NOT NULL,
  version_number   integer NOT NULL,
  name             text NOT NULL,
  description      text,
  lifecycle_status text NOT NULL DEFAULT 'draft',
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_spec_family_version
    UNIQUE (family_key, version_number),
  CONSTRAINT ck_product_spec_lifecycle
    CHECK (lifecycle_status IN ('draft', 'test', 'active', 'retired'))
);
```

`lifecycle_status` is a typed column (the collection filter) with a text +
CHECK enum (DSQL has no `CREATE TYPE`). `UNIQUE(family_key, version_number)`
is the concurrency guard for version creation (§3.2).

**`product_characteristic`** — typed definition columns; constraints in
`jsonb` (D4 — nothing filters or sorts on them, so the "jsonb is not
indexable" rule is respected):

```sql
CREATE TABLE product_characteristic (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  specification_id uuid NOT NULL REFERENCES product_specification(id),
  name             text NOT NULL,
  value_type       text NOT NULL,
  required         boolean NOT NULL DEFAULT false,
  min_cardinality  integer NOT NULL DEFAULT 0,
  max_cardinality  integer,
  value_constraints jsonb NOT NULL DEFAULT '{}'::jsonb,
  CONSTRAINT uq_product_char_name
    UNIQUE (specification_id, name),
  CONSTRAINT ck_product_char_value_type
    CHECK (value_type IN ('string', 'integer', 'decimal', 'boolean')),
  CONSTRAINT ck_product_char_min_card CHECK (min_cardinality >= 0),
  CONSTRAINT ck_product_char_max_card
    CHECK (max_cardinality IS NULL OR max_cardinality >= 1)
);
```

`value_constraints` holds `{allowedValues, minValue, maxValue}` only. Foreign
keys are **plain `REFERENCES` without `ON DELETE CASCADE`** — the delete path
removes child rows explicitly in the same transaction (§3.4), so no reliance
on cascade behaviour the DSQL subset does not document.

**`product_service_link`** — TMF633 references, shape-checked (D5):

```sql
CREATE TABLE product_service_link (
  id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  specification_id           uuid NOT NULL REFERENCES product_specification(id),
  service_specification_id   text,
  service_specification_href text,
  role                       text NOT NULL,
  created_at                 timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT ck_product_link_role CHECK (role IN ('CFS', 'RFS')),
  CONSTRAINT ck_product_link_ref CHECK (
    (service_specification_id IS NOT NULL AND service_specification_id <> '')
    OR (service_specification_href IS NOT NULL AND service_specification_href <> '')
  )
);
```

The **change-2 seam**: existence checking of `service_specification_id`
against the service catalog is added there — a validation hook in the link
write path (`domain.validate_service_link`), not a schema change.

**`product_spec_usage`** — the order-reference registry (D6, the change-4
seam; **no writer in this change** — integration tests seed rows directly):

```sql
CREATE TABLE product_spec_usage (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  specification_id   uuid NOT NULL REFERENCES product_specification(id),
  consumer_component text NOT NULL,
  external_ref       text NOT NULL,
  created_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_product_spec_usage
    UNIQUE (specification_id, consumer_component, external_ref)
);
```

The unique constraint's leading column (`specification_id`) serves the delete
guard's lookup — no extra index. Change 4 registers order references here
(mechanism — internal API or event consumer — is its design choice; the table
is the fixed seam and needs no schema change).

**`product_catalog_outbox`** — py-common `OUTBOX_DDL` with the table renamed
(the m-0027/D9 resolution, confirmed m-0052; a parity unit test proves the
statement-for-statement derivation, exactly as `demo_outbox` does):

```sql
CREATE TABLE IF NOT EXISTS product_catalog_outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE INDEX ASYNC product_catalog_outbox_published_at_idx
  ON product_catalog_outbox (published_at);
```

**Async indexes** (one file each, `CREATE INDEX ASYNC` per DSQL rule 6):

- `0005_idx_product_spec_lifecycle` — `product_specification(lifecycle_status)`
  (the collection filter);
- `0006_idx_product_characteristic_spec` — `product_characteristic(specification_id)`
  (child load on read; the unique constraint's index may already cover it —
  kept explicit for query-plan clarity at showcase scale);
- `0007_idx_product_service_link_spec` — `product_service_link(specification_id)`.

**DynamoDB:** no new tables. Idempotency uses the shared `galaxy-idempotency`
table (Foundation), principal-scoped keys via the delivered
`IdempotencyGateway`. No callback-correlation table exists — the catalog has
no inbound callbacks (no external system integration in this change).

**OCC hot spots and retry strategy:**

| Hot spot | Conflict source | Strategy |
|---|---|---|
| `product_specification` row (PATCH transition) | two concurrent transitions of one version | whole-transaction retry, `galaxy_common.db.transaction` (5 attempts, jittered backoff); exhaustion → `OccExhaustedError` → TMF 503. The transition re-validates against the **fresh** state on retry, so a lost race becomes a clean 409, never a double event |
| Version creation (`max+1` + INSERT) | two concurrent creates of the same family version | `UNIQUE(family_key, version_number)` is the guard: one INSERT wins; the loser gets `UniqueViolation` → TMF 409 `AlreadyProcessed` (non-retryable by design — a retry would just recompute the same number). A failed command does **not** consume its `Idempotency-Key` (Powertools deletes the IN_PROGRESS record), so the client can retry the same key and get a fresh `max+1` |
| `product_catalog_outbox` | publisher vs sweeper marking `published_at` | conditional `UPDATE … WHERE id = %s AND published_at IS NULL` — no OCC conflict by construction (a no-op means the other side won); double-publish is effect-free (consumers dedupe on `eventId`) |
| Idempotency records | concurrent duplicate commands | Powertools conditional writes + the gateway's bounded wait (`CommandInProgress` → 503) |

### 3. Domain model

Pure modules (`domain.py`) — no I/O, fully unit-testable.

**3.1 Lifecycle state machine.**

```python
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "draft":   {"test"},
    "test":    {"active"},
    "active":  {"retired"},
    "retired": set(),
}
```

A PATCH carrying `lifecycleStatus` succeeds iff the target is in
`ALLOWED_TRANSITIONS[current]`; anything else (including a no-op or a
backwards move) → TMF 409 `StateConflict` with a message naming
`current → target`, state unchanged, **no event**. Transitions are the only
way out of `draft`/`test`/`active`; `retired` is terminal.

**3.2 Version-creation algorithm.**

1. `family_name = payload.familyName ?? payload.name`;
   `family_key = slug(family_name)` — lowercase, runs of non-`[a-z0-9]` →
   `-`, trimmed (resolves HLD Open Question 3: the client supplies the family
   **name**; the key is derived server-side, never caller-controlled SQL or
   free-form identifiers). Collision caveat accepted at showcase scale: two
   distinct family names that slugify identically share a family (documented;
   the unique constraint still prevents version-number races).
2. `version_number = payload.version ?? (SELECT COALESCE(MAX(version_number), 0) + 1 FROM product_specification WHERE family_key = %s)` — computed **inside** the INSERT transaction.
3. INSERT the version row; `UniqueViolation` → TMF 409 `AlreadyProcessed`
   (explicit-version conflict or a concurrent server-assigned collision).
4. INSERT characteristics and links (same transaction). Prior versions are
   never touched — creating a version cannot mutate them by construction.

**3.3 Characteristic-definition validation** (create, and PATCH replacement
sets — authoring time, per the spec delta):

- `name`: non-empty, unique within the version → else 400 naming the
  characteristic;
- `valueType` ∈ `{string, integer, decimal, boolean}` → else 400 naming it;
- `cardinality`: `min ≥ 0`, `max ≥ 1` or null, `min ≤ max` → else 400;
- `constraints`: `minValue`/`maxValue` allowed only for `integer`/`decimal`
  (a bound on `string`/`boolean` → 400); `minValue ≤ maxValue` → else 400;
  `allowedValues`, when present, a non-empty array;
- every 400 names the offending characteristic in `message` (the spec
  scenario requires it); nothing is stored on any 400.

Order-item **value** validation against these constraints is change 4's
obligation; the catalog stores and exposes them only.

**3.4 Delete guard and child cleanup.** DELETE succeeds (204) iff: the
version exists (else 404), `lifecycle_status <> 'active'` (an active version
→ 409 — retire it; deletion is not the path for sellable specifications), and
`NOT EXISTS (SELECT 1 FROM product_spec_usage WHERE specification_id = %s)`
(referenced → 409, still readable). On success, one transaction deletes
`product_characteristic`, `product_service_link` and the version row (no FK
cascade reliance). A subsequent read → 404.

**3.5 Merge-patch semantics.** RFC 7386 merge-patch over an **explicit
mutable-field allowlist** (threat-model TM-01 / board m-0056 — the single
source of truth for what a PATCH may carry):

```python
MUTABLE_FIELDS = {"name", "description", "characteristics", "serviceLinks",
                  "lifecycleStatus"}
IMMUTABLE_AFTER_CREATION = {"familyName", "version", "id", "href",
                            "createdAt", "updatedAt"}
```

- **Unknown keys are rejected, never ignored.** Any PATCH key outside
  `MUTABLE_FIELDS` → TMF 400 `InvalidInput` **naming the offending key**, in
  every lifecycle state — including the immutable-after-creation fields
  (`familyName`, `version`, `id`, `href`, `createdAt`, `updatedAt`), which are
  therefore **never patchable in any state**: a generic RFC 7386 application
  cannot move a version between families, renumber it, or corrupt resource
  identity, on a draft *or* an active version. Rejecting (rather than silently
  ignoring) matches the `fields=` unknown-attribute convention and stops a
  client assuming a key applied. The handler enforces this at the Pydantic
  boundary (`extra="forbid"` on the update model), mirroring the contract's
  `additionalProperties: false` on `ProductSpecificationUpdate`.
- **Content fields** (`name`, `description`, `characteristics`,
  `serviceLinks` — the allowlist minus `lifecycleStatus`): editable only while
  the version is `draft` or `test`; on `active` **or** `retired` → 409 "active
  versions are immutable; create a new draft version", stored version
  unchanged. Arrays are **replaced wholesale** when present; `null` values →
  400 (no partial-delete semantics in this change).
- **Lifecycle field** (`lifecycleStatus`): the transition mechanism, allowed
  on any state per §3.1 — including `active → retired` (the one legal patch
  on an active version).
- **Validation order:** load (404) → **unknown-key check (400)** → transition
  validity (409) → content-edit permission (409) → content payload validation
  (400) → apply. The unknown-key check runs **before** the state-based 409s:
  `PATCH {familyName: "x"}` on a draft *and* on an active version is a 400
  naming `familyName` — never a 409, never applied. A PATCH with a valid
  transition + invalid content gets the 400 and applies nothing (single
  transaction).
- **The create payload is closed the same way** (§1): `additionalProperties:
  false` / `extra="forbid"` against `{name, description, familyName, version,
  characteristics, serviceLinks}`; any other key — including
  `lifecycleStatus` — → 400 naming the key.

### 4. Handlers

**Module layout** (`services/product-catalog`, Python 3.13, `uv` workspace
member on `galaxy_common`):

```text
services/product-catalog/
  pyproject.toml
  README.md
  src/product_catalog/
    __init__.py
    config.py          # env-var configuration (typed, fail-fast)
    deps.py            # injectable deps: connection provider, VP client, secrets, publisher
    router.py          # path dispatch → per-route tmf_handlers (identity_access.router pattern)
    specifications.py  # the five resource handlers (list/create/item/serviceLink)
    domain.py          # state machine, version numbering, validation rules (pure)
    repository.py      # parameterized SQL work functions for db.transaction
    events.py          # EventSpec construction + post-commit publish ordering
    m2m.py             # dedicated M2M token provider (demo/m2m.py pattern)
  migrations/          # 0001..0007 (four tables + three async indexes)
  outbox/              # 0001..0002 (product_catalog_outbox + async index)
  tests/               # unit / contract / integration (see §7)
```

**Router dispatch** (`product_catalog.router.handler`, the Lambda entry point
wired by the stack): match the first path segment equal to
`productSpecification`, then method + remaining segments:

| Route | Handler | `tmf_handler` configuration |
|---|---|---|
| `GET /productSpecification` | `list` | `auth=AuthConfig(...)`, no idempotency gateway |
| `POST /productSpecification` | `create` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| `GET|PATCH|DELETE /productSpecification/{id}` | `item` | `auth=AuthConfig(...)`, `IdempotencySpec(required=False)` (GETs bypass the gateway — ICA-13) |
| `POST /productSpecification/{id}/serviceLink` | `service_link` | `auth=AuthConfig(...)`, `IdempotencySpec(required=True)` |
| anything else | TMF-shaped 404 (the router's, like `identity_access.router`) | — |

`AuthConfig`: `issuer=GALAXY_AUTH_ISSUER`, `audience` = the PKCE + dedicated
M2M client ids (`GALAXY_AUTH_AUDIENCE`, comma-separated), `jwks_url` =
`GALAXY_AUTH_JWKS_URL` — the delivered handler-side pattern, so 401s keep the
TMF `Error` body (D1).

**Request-boundary validation (TM-03):** `X-Correlation-Id` is bounded at
**128 characters** — longer → TMF 400 `InvalidInput` — because the value
flows into logs, audit entries and the event's `correlationid` extension; a
caller must not be able to bloat every log line and envelope. The contract
parameter carries `maxLength: 128`; the handler enforces it alongside the
delivered `resolve_correlation_id` validation.

**Authorization (D8).** Every mutation handler calls the delivered
`galaxy_common.policy.authorize()` before any work:

```python
authorize(
    action="manageProductSpecification",
    resource="ProductSpecification",
    resource_id=<version id for item/serviceLink ops, None for create>,
    vp_client=deps.get_vp_client(),
    provider=deps.get_provider(),
)
```

Reads (list/get) make **no Cedar call** (auth-only — no scoping dimension
exists; D8). Fail-closed mapping is the delivered one: deny → 403 + `denied`
audit entry; VP unavailable → 503 `PolicyServiceUnavailable` + `failed` audit
entry.

**Cedar policies** (additive `CfnPolicy` resources in the **existing**
`GalaxyIdentity` store, created by this change's stack; `name/`-prefixed VP
names per the delivered ICA fix):

```cedar
// name/catalogManagerManageProductSpecification
permit(principal,
       action == GalaxyIdentity::Action::"manageProductSpecification",
       resource)
  when { principal is User && principal.roles.contains("catalogManager") };
```

```cedar
// name/productCatalogPublishBinding (ADR-0003, amended by ADR-0004 — pins the
// dedicated client). <ClientId> is NOT a literal in the source: the client id
// only exists at deploy time (the ComponentIdentities registry provisions it,
// §6a), so the CDK interpolates the consumed m2mClientId (ComponentIdentities'
// ClientId output token, §6c) into the CfnPolicy definition text and
// CloudFormation resolves it at deploy — the delivered event-hub
// DemoPublishBinding precedent (infra/lib/event-hub-stack.ts,
// 'name/demoPublishBinding').
permit(principal == Client::<ClientId token consumed from ComponentIdentities>,
       action == GalaxyIdentity::Action::"publishEvent",
       resource)
  when { context.sourceComponent == "product-catalog" };
```

The delivered `adminFullAccess` blanket permit covers admins for mutations.
Cross-kind confusion is default-denied: the mutation policy requires
`principal is User`; the publish binding pins one client to one source
component (the hub boundary puts `context.sourceComponent` in the decision —
the delivered D10 pattern). **Build verification with real Cedar** (the
m-0015 lesson — moto cannot prove this): the dedicated client publishing as
`urn:galaxy:product-catalog` is accepted; the **same client** claiming any
other source component is rejected 403 fail closed at the hub boundary.

**Role seed** (the `eventOperator` pattern): the stack's seed custom resource
get-or-creates the `identity_role` row `name='catalogManager'`,
`is_system=true`, and the stack declares the `catalogManager` Cognito group
against the imported user pool. No existing role, group or policy is edited.

### 5. Event publication

**EventSpec / outbox / publish ordering** (`events.py`, per transition):

```python
spec = EventSpec(
    component="product-catalog",
    event_type="ProductSpecificationStateChangeEvent",
    subject=version_id,                      # the envelope subject
    event={"productSpecification": {
        "id": version_id, "name": name,
        "version": version_number, "familyName": family_name,
        "lifecycleStatus": new_state,
    }},
    order_id=None,                           # non-order event: orderid omitted
)
```

Inside the **same `db.transaction`** as the `lifecycle_status` UPDATE:
`OutboxWriter(table="product_catalog_outbox").write(conn, spec,
correlation_id=<request correlation id>)` — the envelope is built by
`build_envelope` (`type`/`source`/`subject`/`correlationid` per §1;
`assert_no_secrets` runs before the row is written; row `id` == envelope
`eventId`). **After commit:** `HubPublisher.publish(row.envelope)`; on success
a conditional `UPDATE product_catalog_outbox SET published_at = now() WHERE id
= %s AND published_at IS NULL`; on `HubPublishError` the handler logs +
records the `PublishFailures` metric and **moves on** — the 200 is unaffected
and the hub sweeper republishes the row (at-least-once; retry ownership is
layered, AGENTS.md §2.4 — no retry in the API path). Rejected transitions
never reach this code (the 409 path writes nothing).

**Token provider** (`m2m.py`, the delivered `event_hub/demo/m2m.py` pattern,
parameterized for this component): read the client secret from Secrets
Manager (`galaxy/dev/product-catalog/m2m-client-secret` — the SecretString IS
the secret), exchange at `GALAXY_AUTH_TOKEN_ENDPOINT` with
`GALAXY_M2M_CLIENT_ID` (client-credentials grant), cache the token 55 min per
warm environment; the secret value is never logged, cached or returned.
`HubPublisher(token_provider=m2m.m2m_token_provider(),
url=os.environ["GALAXY_HUB_PUBLISH_URL"])`.

**Sweeper registry** (the only event-hub touch): the `Galaxy-dev-EventHub`
stack's sweeper function env `GALAXY_OUTBOX_TABLES` changes from
`'demo_outbox'` to `'demo_outbox,product_catalog_outbox'` — additive config,
each name regex-validated by the sweeper before interpolation (D9/T-7). No
sweeper code change; the hub-owned `event_sweep_state` quarantine bookkeeping
applies to the new table unchanged.

### 6. CDK stack and deployment wiring (amended by ADR-0004)

The catalog ships as **two new stacks** plus an additive hub change, because the
hub's `GALAXY_AUTH_AUDIENCE` must list each publisher's dedicated M2M client id
and the hub cannot depend on a component stack that already depends on it
(a cycle — m-0076). Deploy order (stack dependency):

**Foundation → Identity → ComponentIdentities → EventHub → ProductCatalog**

The dependency graph is acyclic: `ComponentIdentities → Identity`;
`EventHub → {Identity, ComponentIdentities}`; `ProductCatalog → {Identity,
ComponentIdentities, EventHub}`. All stacks deploy to `us-east-2` with profile
`aws-toolkit`, tagged `project=galaxy`, `env=dev`, `component=<stack>`,
`cdk-nag` clean.

#### 6a. `Galaxy-dev-ComponentIdentities` (new — publisher-identity registry)

`infra/lib/component-identities-stack.ts`. Depends **only** on Identity
(`userPoolId`, `userPoolArn`). It is a registry of publishing components —
initially one entry `{ component: 'product-catalog', clientName:
'galaxy-dev-product-catalog-m2m', secretName:
'galaxy/dev/product-catalog/m2m-client-secret' }` — and for each entry it
provisions the dedicated M2M publisher identity. Future publishers
(product-ordering, service-ordering, orchestration, …) each add one registry
entry; no cycle, no split of their stacks, no touching Identity.

| Construct | Notes |
|---|---|
| M2M provisioner + `Custom::GalaxyComponentM2MClient` | reuse the delivered `infra/lambda/m2m-provisioner` asset with properties `{UserPoolId, ClientName, SecretName}`: confidential client, secret written **straight to Secrets Manager** (never CFN state/outputs/logs), only the client id returned. **Get-or-create by client name** — it **adopts** the already-deployed `galaxy-dev-product-catalog-m2m` client (`2mkkg96kbb5eg0o7rdls3mfvk2`) and its existing secret: no duplicate client, no secret regeneration, no downtime. Delete is a no-op (TM-06/T-21) — the teardown runbook removes client + secret explicitly |
| Outputs | `PublisherClientIds` (a `component → client id` map) and `ComponentM2mClientIdList` (comma-joined ids, consumed by EventHub for the audience) |

**IAM (provisioner function only):** `cognito-idp` client-management actions +
`secretsmanager:CreateSecret/PutSecretValue/DescribeSecret` scoped to the
registry's secret paths (the identity stack's provisioner grants). No VP, no
DSQL, no DynamoDB. No IAM users, no roles for team members, no VPC.

#### 6b. `Galaxy-dev-EventHub` (additive change — two inputs)

1. **Sweeper registry (§5):** `GALAXY_OUTBOX_TABLES` gains
   `product_catalog_outbox`.
2. **Audience (the m-0076 fix):** a new `componentM2mClientIds` input (from
   ComponentIdentities) is folded into the hub API function's
   `GALAXY_AUTH_AUDIENCE` = `webClientClientId,identityM2mClientId,<component
   ids>`, so the catalog's dedicated M2M token passes `tmf_handler` audience
   validation **before** the Cedar `publishEvent` binding is evaluated. The
   Cedar `publishEvent` action and the D10 per-client binding logic are
   unchanged; nothing else in EventHub changes.

#### 6c. `Galaxy-dev-ProductCatalog` (new)

`infra/lib/product-catalog-stack.ts`. Props come from the existing stacks'
outputs: `dsqlClusterEndpoint`, `dsqlClusterArn`, `idempotencyTableName`,
`policyStoreId`, `policyStoreArn`, `userPoolId`, `userPoolArn`,
`webClientClientId`, `hubPublishUrl` (EventHub output), `authTokenEndpoint`
(Identity output), **`m2mClientId` (ComponentIdentities output — the
product-catalog publisher client id, consumed not provisioned)**.

| Construct | Notes |
|---|---|
| `ProductCatalogApiFunction` | `GalaxyPythonFunction` (entry `services/product-catalog`, handler `product_catalog.router.handler`). Env: `GALAXY_DSQL_HOST/REGION`, **`GALAXY_DSQL_USER='admin'`** (ICA-12: the deployed cluster has only the `admin` database role — every delivered function connects as `admin`), `GALAXY_VP_POLICY_STORE_ID`, `GALAXY_AUTH_ISSUER`, `GALAXY_AUTH_JWKS_URL`, `GALAXY_AUTH_AUDIENCE` (PKCE + the consumed dedicated M2M client id), `IDEMPOTENCY_TABLE_NAME`, `GALAXY_HUB_PUBLISH_URL`, **`GALAXY_M2M_CLIENT_ID` (the consumed ComponentIdentities client id)**, `GALAXY_AUTH_TOKEN_ENDPOINT`. `GALAXY_POLICY_FORCE_FAIL` is **never** set by the stack (test-only) |
| `ProductCatalogApi` | `GalaxyHttpApi` (`galaxy-dev-product-catalog`), **authorizer seam deliberately unset** (handler-side auth, D1), route `ANY /tmf-api/productCatalogManagement/v5/<proxy+>` → the function, default stage throttle (rate 100 / burst 50, TM-04) |
| `MigrationFunction` + `Custom::GalaxyProductCatalogMigrations` | byte-identical bundled copies of `services/product-catalog/migrations/` + `outbox/` (parity unit test, the event-hub pattern); `GALAXY_DSQL_USER='admin'`; idempotent via the `schema_migrations` ledger |
| `SeedFunction` + `Custom::GalaxyProductCatalogSeed` | get-or-create the `catalogManager` `identity_role` row (`is_system=true`); depends on the migrations resource (the ledger + tables exist before any row is inserted) |
| `CatalogManagerGroup` | `cognito.UserPoolGroup` against the **imported** user pool (additive; the identity stack's groups untouched) |
| `CfnPolicy` ×2 | `name/catalogManagerManageProductSpecification` and `name/productCatalogPublishBinding` (§4) in the existing policy store. **These are CDK `CfnPolicy` constructs — not seed-custom-resource work** (TM-02 resolution; the seed resource carries only the `catalogManager` role row, and the group is the declarative `CatalogManagerGroup`). The publish binding interpolates the **consumed** `m2mClientId` (from ComponentIdentities), not a local custom resource; CFN resolves it at deploy |
| Outputs | `ApiEndpoint` |

**Removed from this stack (moved to ComponentIdentities, §6a):** the M2M
provisioner function, its `cr.Provider`, and `Custom::GalaxyProductCatalogM2MClient`.
Removing the custom resource does **not** delete the client or secret (the
provisioner's Delete is a no-op); they survive and are adopted by
ComponentIdentities.

**IAM grants — least privilege per function:**

- *API function:* `dsql:DbConnect` + `dsql:DbConnectAdmin` (cluster ARN — the
  ICA-12 `admin`-role pattern); `verifiedpermissions:IsAuthorized`
  (**policy-store ARN**, the delivered deploy-smoke lesson — never a
  hand-built ARN string); `secretsmanager:GetSecretValue` scoped to
  `secret:galaxy/dev/product-catalog/m2m-client-secret*`; DynamoDB
  **all five idempotency verbs** — `GetItem`, `PutItem`, `UpdateItem`,
  `ConditionCheckItem`, `DeleteItem` on the shared idempotency table (the
  m-0015 lesson: a missing verb 500s every command at deploy smoke while all
  reads pass; the grant list is copied verbatim from the identity stack).
- *Migration/seed functions:* `dsql:DbConnect` + `DbConnectAdmin` (cluster
  ARN) only — no VP, no Secrets Manager, no DynamoDB.
- The M2M-provisioner grant now lives in ComponentIdentities (§6a), not here.
- No IAM users, no roles for team members, no VPC anywhere.

**Smoke (deploy verification, per the Migration Plan):** unauthenticated call
→ TMF 401; `catalogManager` create → 201 + `Location`; non-role caller → 403;
draft→retired jump → 409; activate a `test` version → exactly one event on
the bus, **delivered to a registered listener** (provable now that the hub
audience includes the dedicated client — ADR-0004; listener leg after the
EventHub redeploy — Migration Plan step 0); duplicate `Idempotency-Key` →
original result. The m-0015 lesson applies: at least one **real-AWS** command
check (create with `Idempotency-Key` through the deployed stack) before the
change is "done" — moto-based contract tests cannot catch IAM gaps.

### 7. Test design hooks

**Levels (galaxy-testing conventions):**

- **Unit** (pure, no AWS): `domain.py` — every state-machine edge (including
  the four transition scenarios and retired-terminal), version numbering
  (`max+1`, explicit-version conflict, slug derivation), characteristic
  validation (each 400 rule, offending-name in the message), link shape
  rules, merge-patch content/lifecycle split and validation order;
  **the mutable-field allowlist and the immutability guard (TM-01 hooks):
  `PATCH {familyName: "x"}` and `{version: 99}` → 400 naming the key on a
  draft *and* on an active version (never a 409, never applied); unknown-key
  rejection on the create payload; `X-Correlation-Id` > 128 → 400**;
  `repository.py` SQL against the in-memory fake executor (parameterized
  statements only); router dispatch; error mapping table (§4).
- **Contract** (Schemathesis against
  `contracts/openapi/product-catalog.yaml`): a WSGI harness wrapping the
  router handler with fakes — fake connection provider, fake VP client
  (allow/deny/unavailable), moto for the DynamoDB idempotency table — the
  `tests/contract/identity_wsgi.py` pattern. Covers the 400/401/403/404/409
  response shapes, paging headers and `fields=` for every operation.
- **Integration** (real AWS, `GALAXY_RUN_CLOUD_TESTS=1`): the full lifecycle
  against the deployed stack with real Cognito tokens (`galaxy-admin` for the
  admin blanket permit, `galaxy-pm` for the 403 branch — a caller without
  `catalogManager`); idempotency duplicate → original result; the
  **`product_spec_usage` 409 branch is seeded by inserting a usage row
  directly via an admin DSQL connection in test setup** (the writer arrives
  with change 4; the table is the fixed seam); teardown deletes seeded rows.
- **Event leg:** register a hub listener (TMF688 `POST /hub` on the event-hub
  API) with query `eventType=ProductSpecificationStateChangeEvent`, PATCH
  `test → active` with a known `X-Correlation-Id`, then poll the listener's
  delivery queue: exactly one envelope with `subject` = the version id,
  `correlationid` = the request's, `data.event.productSpecification.lifecycleStatus
  = "active"`, and `orderid` absent. **Depends on the EventHub redeploy**
  (m-0044/m-0045/m-0046 fixes — Migration Plan step 0); until then the
  catalog's own legs (outbox row written in the same transaction, publish
  attempted, sweeper recovery) are provable and the listener leg is marked
  blocked-on-redeploy, never silently skipped.
- **Traceability:** every one of the 28 spec-delta scenarios maps to at least
  one test above; the matrix lands in `factory/test-report.md` (test-engineer).

### Workflows, MCP/agents, UI — none in this change (seams noted)

- **Workflows:** none — the catalog is plain event-driven Lambdas (no durable
  executions, no callbacks, no PONR/jeopardy/rollover concerns; those are
  orchestration's, change 5+). The seam: the outbox + event contract is what
  future consumers (plan coordinator, Studio ops views) will subscribe to.
- **MCP/agents:** none (proposal scope). The seam:
  `contracts/openapi/product-catalog.yaml` is kept strictly TMF620/TMF630-
  conformant so it doubles as the future AgentCore Gateway tool surface for
  the `catalog-design` agent without rework.
- **UI:** none (Studio catalog designer is change 9). The seam: the contract
  is the generated-client source for `packages/api-clients`.

### Security and IAM (summary for the threat model)

Trust boundaries and controls are the HLD's Security section, now concrete:
handler-side JWT auth (no gateway authorizer); one fail-closed Cedar decision
per mutation (`manageProductSpecification`, `principal is User` +
`catalogManager` role, admin via the delivered blanket permit); reads
auth-only; the dedicated M2M publish client bound to
`sourceComponent == "product-catalog"` (ADR-0003); the secret only in Secrets
Manager (`galaxy/dev/product-catalog/m2m-client-secret`), written by the
provisioner custom resource, read at run time by `m2m.py`; `assert_no_secrets`
on every outbox envelope before the row is written; parameterized SQL only;
**mass assignment is closed by the explicit mutable-field allowlist (§3.5):
unknown and immutable-after-creation keys → 400 naming the key in every
lifecycle state, and the contract's `additionalProperties: false` on
`ProductSpecificationUpdate`/`ProductSpecificationCreate` makes Schemathesis
exercise it (TM-01 closure)**; `X-Correlation-Id` is bounded at 128 chars
(TM-03); no caller-supplied URL is ever fetched (the only outbound call is the
fixed
hub publish URL from stack config — no SSRF surface); no inbound callbacks
(no callback authentication needed in this change); no PII (catalog data is
internal and non-sensitive).

### Configuration

| Variable | Set by | Purpose |
|---|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | this stack (Foundation outputs) | DSQL connection; user `admin` (ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | this stack (Identity output) | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | this stack (Identity outputs) | JWT verification; audience = PKCE + dedicated M2M client ids |
| `IDEMPOTENCY_TABLE_NAME` | this stack (Foundation output) | shared idempotency table |
| `GALAXY_HUB_PUBLISH_URL` | this stack (EventHub output) | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | this stack (ComponentIdentities output — consumed, not provisioned; ADR-0004) | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | this stack (Identity output) | client-credentials token exchange |
| `GALAXY_POLICY_FORCE_FAIL` | **never** (test-only) | fail-closed toggle for unit tests |

Secrets: `galaxy/dev/product-catalog/m2m-client-secret` (Secrets Manager
only; no SSM parameters, no secret values in config, logs or responses).
Feature flags: none.

### Error model

| Failure | Status | `code` / `reason` |
|---|---|---|
| Missing / malformed / bad-signature / expired token; wrong token type or audience | 401 | `401` / `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` (delivered auth reasons) |
| Cedar deny (no `catalogManager` role on a mutation) | 403 | `403` / `Forbidden` + `denied` audit entry |
| VP unavailable / timeout on a mutation | 503 | `503` / `PolicyServiceUnavailable` + `failed` audit entry (fail closed) |
| Unknown specification id | 404 | `404` / `NotFound` |
| Invalid payload: missing `name`, unsupported `valueType`, contradictory range/cardinality, numeric bound on a non-numeric type, duplicate characteristic name, empty link reference, bad role, **any key outside the mutable-field allowlist on a PATCH or create payload** (including `familyName`, `version`, `lifecycleStatus`, `id`, `href`, `createdAt`, `updatedAt` — in every lifecycle state; the message names the offending key), **`X-Correlation-Id` longer than 128 characters**, `null` in a merge-patch, unknown `fields=` attribute | 400 | `400` / `InvalidInput` — `message` names the offending field/characteristic/key |
| Command without `Idempotency-Key` (create, serviceLink) | 400 | `400` / `MissingIdempotencyKey` |
| Invalid lifecycle transition (incl. backwards, no-op, retired→active) | 409 | `409` / `StateConflict` — state unchanged, no event |
| Content edit / link on an `active` or `retired` version | 409 | `409` / `StateConflict` — "active versions are immutable; create a new draft version" |
| Delete of a referenced version, or of an `active` version | 409 | `409` / `StateConflict` — still readable |
| Explicit `version` conflict, or concurrent server-assigned version collision | 409 | `409` / `AlreadyProcessed` (py-common's `UniqueViolation` mapping) |
| OCC retries exhausted | 503 | `503` / `ServiceUnavailable` |
| Concurrent duplicate command still in progress | 503 | `503` / `CommandInProgress` |
| Any unexpected failure | 500 | `500` / `InternalServerError` — contained, no internal detail (RC-02) |

There are no downstream system errors to map (no external-system integration
in this change); the hub publish failure is **not** an API error — it is
absorbed post-commit and recovered by the sweeper (§5).

### Resolved HLD open questions

1. **Exact TMF620 v5 contract shape** — resolved in §1 and the contract
   file (field names, nested characteristics/links, `fields=` allow-list,
   filters, `Idempotency-Key` placement). Does not change the specs.
2. **How change 4 registers order references** — still change 4's design
   choice; the `product_spec_usage` seam is fixed (§2) and needs no schema
   change either way.
3. **`family_key` verbatim vs derived** — resolved: the client supplies
   `familyName`; `family_key` is a server-derived slug (§3.2), never
   caller-controlled.