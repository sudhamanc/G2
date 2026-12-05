# `services/product-catalog` — the product catalog component

The Galaxy TMF620 product-catalog anchor (change `add-product-catalog`,
change 1 of the order-walking-skeleton initiative): versioned product
specifications with an enforced lifecycle, typed characteristic definitions,
service-specification links and transactional-outbox state-change events.

Contract: [`contracts/openapi/product-catalog.yaml`](../../contracts/openapi/product-catalog.yaml)
(the API) and [`contracts/asyncapi/product-catalog.yaml`](../../contracts/asyncapi/product-catalog.yaml)
(the `ProductSpecificationStateChangeEvent`). Spec:
[`openspec/changes/add-product-catalog/specs/product-catalog/spec.md`](../../openspec/changes/add-product-catalog/specs/product-catalog/spec.md).
Design: [`openspec/changes/add-product-catalog/design.md`](../../openspec/changes/add-product-catalog/design.md).

## Resources

Six operations under the base path `/tmf-api/productCatalogManagement/v5`
(TMF620 v5), all dispatched by the single Lambda entry point
`product_catalog.router.handler` (an unknown route gets a TMF-shaped 404
carrying the request's correlation id):

| Resource | Operations | Shape | Access |
|---|---|---|---|
| `productSpecification` | list / create / get / patch / delete | TMF620 v5 | reads auth-only; mutations need `catalogManager` |
| `productSpecification/{id}/serviceLink` | add | Galaxy extension (link is a child of the version) | `catalogManager` |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection (a post-query projection allow-list), `PATCH` with
`application/merge-patch+json`, the TMF `Error` schema on every failure,
`Idempotency-Key` required on create and serviceLink, `X-Correlation-Id`
(bounded at 128 characters) on every request and response.

## Domain model

- **Version-as-row** (design › D2): every version is a distinct
  `product_specification` row with its own UUID `id`, an integer
  `version_number` and a `family_key` (a server-derived slug of the family
  name — never caller-controlled). `UNIQUE(family_key, version_number)` makes
  concurrent version creation race-safe. Creating a version never mutates prior
  versions.
- **Lifecycle** (design › D3): `draft → test → active → retired`, changed via
  `PATCH` on `lifecycleStatus`. The only allowed transitions are `draft → test`,
  `test → active` and `active → retired`; anything else is a TMF `409`
  (`StateConflict`). An `active` (or `retired`) version is immutable in place —
  a content edit is a `409` stating a new draft version must be created.
- **Merge-patch allowlist** (design › §3.5, threat-model TM-01): a PATCH may
  carry only `{name, description, characteristics, serviceLinks,
  lifecycleStatus}`; any other key (including `familyName`, `version`, `id`,
  `href`, `createdAt`, `updatedAt`) is a `400` naming the key, in every
  lifecycle state. The create payload is closed the same way (`lifecycleStatus`
  on create → `400`).
- **Characteristics** (design › D4): typed definitions (`valueType`, `required`,
  `cardinality`, optional `constraints`) validated at authoring time; order-item
  **value** validation against them is product-ordering's obligation (change 4).
- **Service links** (design › D5): TMF633 references with a role (`CFS`/`RFS`),
  shape-validated only; existence checking arrives with the service catalog
  (change 2).
- **Delete guard** (design › D6): delete succeeds (204) only for an
  **unreferenced, non-active** version; `product_spec_usage` (the change-4 seam)
  and the `active` state are the two 409 guards, checked in the same
  transaction as the delete.

## Authentication and authorization model

**Authentication — handler-side JWT (Cognito).** Every handler is built with
`tmf_handler(fn, auth=AuthConfig(...))` — required-by-default, RS256/JWKS
against the Cognito pool, audience = the PKCE + dedicated M2M client ids (the
delivered identity-access pattern; auth is at the handler, not the gateway, so
401s keep the TMF `Error` body).

**Authorization — Cedar via Verified Permissions, fail closed.** Every mutation
makes one `galaxy_common.policy.authorize` decision
(`manageProductSpecification` on `ProductSpecification`): deny → TMF `403`;
policy service unavailable → TMF `503` (never allow). **Reads are auth-only**
(design › D8 — the catalog is global with no scoping dimension, so a read
decision could only ever be "allow").

## Events

Every successful lifecycle transition publishes exactly one
`ProductSpecificationStateChangeEvent` (CloudEvents 1.0,
`type = galaxy.product-catalog.ProductSpecificationStateChangeEvent`,
`source = urn:galaxy:product-catalog`, `subject` = the version id,
`correlationid` = the acting request's, **no `orderid`**). The outbox row
(`product_catalog_outbox`) is written in the **same DSQL transaction** as the
state change, then published after commit through the hub publish boundary with
the component's **dedicated M2M client** (ADR-0003 — the secret lives only in
Secrets Manager, `galaxy/dev/product-catalog/m2m-client-secret`). Publication
is at-least-once: a publish failure is absorbed (the 200 is unaffected) and the
hub outbox sweeper recovers the row via the `GALAXY_OUTBOX_TABLES` registry.

## Configuration

| Variable | Purpose |
|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | DSQL connection (user `admin`, ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | JWT verification |
| `IDEMPOTENCY_TABLE_NAME` | shared idempotency table (DynamoDB) |
| `GALAXY_HUB_PUBLISH_URL` | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | client-credentials token exchange |

Secrets: `galaxy/dev/product-catalog/m2m-client-secret` (Secrets Manager only).

## Local commands

```sh
uv sync --all-packages          # from the repo root (installs all members + dev groups)
cd services/product-catalog
uv run ruff check .             # lint
uv run ruff format --check .    # format check
uv run mypy --strict src        # type check
uv run pytest -q                # unit tests (no AWS — fakes + moto)
```
