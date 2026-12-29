# Architecture: product-catalog (TMF620)

> Capability page for the `product-catalog` component, delivered by the
> OpenSpec change `add-product-catalog` (change 1 of 9 in the
> [order-walking-skeleton](../roadmap/order-walking-skeleton.md) initiative).
> The system-wide picture lives in
> [`architecture-brief.md`](architecture-brief.md); this page covers the one
> capability this change delivers. Component README:
> [`services/product-catalog/README.md`](../../services/product-catalog/README.md).

## What it is

The product catalog is the anchor of the ordering chain: it says what a
product is, which version of it is active, and what its characteristics
allow. Orders arriving from CPQ are validated against the published catalog
version they reference (enforced by product-ordering, change 4), and service
catalog decomposition rules link product specification versions to the
services that fulfill them (change 2).

One Python service (`services/product-catalog`), one Lambda
(`product_catalog.router.handler`), one HTTP API (`galaxy-dev-product-catalog`,
base path `/tmf-api/productCatalogManagement/v5`), served from the shared
Aurora DSQL cluster. Plain event-driven Lambdas — no durable executions, no
coordinator, no UI, no agent, no simulator in this change.

## Component map (this change's view)

```mermaid
graph TD
    subgraph Callers ["Callers"]
        CM["🛠️ Catalog manager<br/>(Cognito JWT, catalogManager role)"]
        PO["📥 product-ordering<br/>change 4 — planned consumer"]
        SC["🧮 service-catalog<br/>change 2 — planned link checker"]
        LIS["👂 Hub-registered listener<br/>(any consumer)"]
    end

    subgraph New ["☁️ Galaxy-dev-ProductCatalog — delivered by add-product-catalog"]
        PAPI["🌐 galaxy-dev-product-catalog<br/>API Gateway HTTP API"]
        PFN["🧩 product-catalog Lambda<br/>Python 3.13, galaxy_common"]
        PDB[("🗄️ product_specification · product_characteristic<br/>product_service_link · product_spec_usage<br/>product_catalog_outbox — DSQL")]
    end

    subgraph Existing ["Delivered platform — consumed as-is"]
        COG["🔑 Cognito pool"]
        VP["🛡️ Verified Permissions<br/>GalaxyIdentity store"]
        FDB[("🗄️ shared DSQL cluster")]
        IDEM[("⚡ galaxy-idempotency")]
        SEC["🔒 Secrets Manager<br/>m2m-client-secret"]
        HUB["🔌 event-hub<br/>publish boundary + sweeper"]
        BUS[["📨 EventBridge bus galaxy-events"]]
    end

    CM -->|HTTPS + Bearer JWT| PAPI
    PO -.->|planned: validate active versions| PAPI
    SC -.->|planned: link existence check| PAPI
    PAPI -->|proxy| PFN
    PFN -->|JWT verify| COG
    PFN -->|IsAuthorized fail closed| VP
    PFN -->|SQL via IAM auth token| FDB
    PDB --- FDB
    PFN -->|idempotency| IDEM
    PFN -->|token exchange| SEC
    PFN -->|POST /publish after commit| HUB
    HUB -->|PutEvents| BUS
    BUS -.->|rule match, per-listener queue| LIS
    HUB -.->|sweeper republishes unpublished rows| PDB
```

## TMF surface

TMF620 v5 `ProductSpecification` under TMF630 conventions (contract:
[`contracts/openapi/product-catalog.yaml`](../../contracts/openapi/product-catalog.yaml)):

| Operation | Method + path | Idempotency-Key | AuthZ |
|---|---|---|---|
| `listProductSpecification` | `GET /productSpecification` (`offset`/`limit`, `fields=`, filters `lifecycleStatus`, `name`) | n/a | auth-only |
| `createProductSpecification` | `POST /productSpecification` → `201` + `Location` | **required** | `manageProductSpecification` |
| `getProductSpecification` | `GET /productSpecification/{id}` | n/a | auth-only |
| `updateProductSpecification` | `PATCH /productSpecification/{id}` (`application/merge-patch+json`) | optional | `manageProductSpecification` |
| `deleteProductSpecification` | `DELETE /productSpecification/{id}` → `204` | optional | `manageProductSpecification` |
| `addProductSpecificationServiceLink` | `POST /productSpecification/{id}/serviceLink` → `200` | **required** | `manageProductSpecification` |

Auth: handler-side Cognito JWT (RS256/JWKS) on every route; one fail-closed
Cedar decision per **mutation** (`manageProductSpecification`, `catalogManager`
role or admin; deny → 403, VP unavailable → 503). Reads are auth-only — the
catalog is global with no scoping dimension (design › D8).

## Lifecycle state machine

```mermaid
stateDiagram-v2
    [*] --> draft: create (always)
    draft --> test: PATCH lifecycleStatus
    test --> active: PATCH lifecycleStatus
    active --> retired: PATCH lifecycleStatus
    retired --> [*]
    note right of draft
        Any other transition
        (backwards, no-op,
        draft → retired, …)
        → 409 StateConflict,
        state unchanged, no event
    end note
```

Versioning invariants: every version is a distinct resource (`UNIQUE(family_key,
version_number)`); creating a version never mutates prior versions; `active`
(and `retired`) versions are immutable in place — a content edit is a 409
naming "create a new draft version"; the merge-patch payload is closed against
the allowlist `{name, description, characteristics, serviceLinks,
lifecycleStatus}` (any other key → 400 in every state, TM-01). Delete succeeds
only for an unreferenced, non-active version (`product_spec_usage` + `active`
are the two 409 guards).

## Event flow — one event per successful transition

```mermaid
sequenceDiagram
    participant CM as 🛠️ Catalog manager
    participant FN as 🧩 product-catalog Lambda
    participant DB as 🗄️ DSQL
    participant HUB as 🔌 event-hub publish boundary
    participant BUS as 📨 galaxy-events bus
    participant SWP as 🧹 hub outbox sweeper
    participant LIS as 👂 registered listener

    CM->>FN: PATCH /productSpecification/{id} {lifecycleStatus: "active"}
    FN->>FN: JWT auth + Cedar (fail closed)
    FN->>FN: validate transition (test → active)
    alt invalid transition
        FN-->>CM: 409 StateConflict; state unchanged; NO event
    end
    FN->>DB: transaction: UPDATE lifecycle_status<br/>+ OutboxWriter.write(product_catalog_outbox) — same transaction
    DB-->>FN: committed (state change + event row atomic)
    FN->>HUB: HubPublisher.publish(envelope) — dedicated M2M token, after commit
    alt publish succeeds
        HUB->>BUS: PutEvents (validated envelope)
        BUS->>LIS: rule match → delivery queue
        FN->>DB: mark row published (conditional update)
    else hub unreachable
        FN->>FN: log + PublishFailures metric, move on (the 200 is unaffected)
    end
    FN-->>CM: 200 updated resource
    Note over SWP: async recovery (only if the publish failed) — row unpublished > 60 s
    SWP->>HUB: republish through the same boundary
    HUB->>BUS: PutEvents
    BUS->>LIS: delivered (consumers dedupe on eventId)
```

Envelope (contract:
[`contracts/asyncapi/product-catalog.yaml`](../../contracts/asyncapi/product-catalog.yaml)):
`type = galaxy.product-catalog.ProductSpecificationStateChangeEvent`,
`source = urn:galaxy:product-catalog`, `subject` = the specification **version**
id, `correlationid` = the acting request's, **no `orderid`** (non-order event),
`data.eventId` == envelope `id`. Payload
`data.event.productSpecification = {id, name, version, familyName,
lifecycleStatus}`. Exactly one event per successful transition; zero for
rejected transitions and for creation. Publication is at-least-once — the hub
sweeper recovers unpublished rows via the `GALAXY_OUTBOX_TABLES` registry
(`demo_outbox,product_catalog_outbox`).

## Security posture

- Handler-side JWT auth (no gateway authorizer — 401s keep the TMF `Error` body).
- One fail-closed Cedar decision per mutation; reads auth-only.
- Dedicated M2M publisher client bound to `sourceComponent == "product-catalog"`
  (ADR-0003) — the same client claiming any other source is rejected 403.
- The client secret lives only in Secrets Manager
  (`galaxy/dev/product-catalog/m2m-client-secret`); `assert_no_secrets` runs
  before every outbox row is written.
- Mass assignment closed by the explicit merge-patch allowlist (TM-01);
  `X-Correlation-Id` bounded at 128 characters (TM-03); parameterized SQL only;
  no caller-supplied URL is ever fetched (no SSRF surface).
- Full detail: `openspec/changes/archive/2026-12-06-add-product-catalog/factory/threat-model.md`.

## Seams (deliberately not built here)

| Seam | Owner | What arrives |
|---|---|---|
| `product_spec_usage` writer + order-side validation | change 4 (product-ordering) | order references registered; orders validated against active versions and characteristic constraints |
| Service-link existence checking | change 2 (service-catalog) | validation hook in the link write path — no schema change |
| MCP tools / `catalog-design` agent | later change | the OpenAPI contract doubles as the AgentCore Gateway tool surface |
| Studio catalog designer | change 9 (wire-walking-skeleton-demo) | the contract is the generated-client source |

## Related decisions and docs

- ADR-0003 — per-component M2M publisher identity
  ([`docs/adr/0003-per-component-m2m-publisher-identity.md`](../adr/0003-per-component-m2m-publisher-identity.md))
- ADR-0001 — hub-boundary publish API (the boundary this component calls)
  ([`docs/adr/0001-hub-boundary-publish-api.md`](../adr/0001-hub-boundary-publish-api.md))
- Design (HLD + LLD): `openspec/changes/archive/2026-12-06-add-product-catalog/design.md`
- Spec delta: `openspec/changes/archive/2026-12-06-add-product-catalog/specs/product-catalog/spec.md`
- Deploy/teardown runbook: [`docs/runbooks/deploy-dev.md`](../runbooks/deploy-dev.md) (§3e, §5)
- Demo notes: [`docs/demo/add-product-catalog.md`](../demo/add-product-catalog.md)