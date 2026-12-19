# `services/product-catalog` — the product catalog component

The Galaxy TMF620 product-catalog anchor (change `add-product-catalog`,
change 1 of the order-walking-skeleton initiative): versioned product
specifications with an enforced lifecycle, typed characteristic definitions,
service-specification links and transactional-outbox state-change events.
The catalog is the anchor of the ordering chain — change 2 (service-catalog)
links service specs **from** product spec versions, and change 4
(product-ordering) validates orders **against** published versions (a
`retired` version only for `modify`/`delete` lifecycle items — see
[Seeded demo content](#seeded-demo-content)) and their characteristic
constraints.

Contracts: [`contracts/openapi/product-catalog.yaml`](../../contracts/openapi/product-catalog.yaml)
(the API) and [`contracts/asyncapi/product-catalog.yaml`](../../contracts/asyncapi/product-catalog.yaml)
(the `ProductSpecificationStateChangeEvent` and the
`ReferenceDataStateChangeEvent`). Spec:
[`openspec/changes/add-product-catalog/specs/product-catalog/spec.md`](../../openspec/changes/add-product-catalog/specs/product-catalog/spec.md)
(8 requirements / 28 scenarios) plus the reference-data delta
[`openspec/changes/add-reference-data-management/specs/product-catalog/spec.md`](../../openspec/changes/add-reference-data-management/specs/product-catalog/spec.md)
(10 requirements / 27 scenarios). Design:
[`openspec/changes/add-product-catalog/design.md`](../../openspec/changes/add-product-catalog/design.md)
and [`openspec/changes/add-reference-data-management/design.md`](../../openspec/changes/add-reference-data-management/design.md).

## Resources

Operations under the base path `/tmf-api/productCatalogManagement/v5`
(TMF620 v5), all dispatched by the single Lambda entry point
`product_catalog.router.handler` (an unknown route gets a TMF-shaped 404
carrying the request's correlation id):

| Resource | Operations | Shape | Access |
|---|---|---|---|
| `productSpecification` | list / create / get / patch / delete | TMF620 v5 | reads auth-only; mutations need `catalogManager` |
| `productSpecification/{id}/serviceLink` | add | Galaxy extension (link is a child of the version) | `catalogManager` |
| `referenceData` | list / create / get / patch (incl. retirement) — **no DELETE** | Galaxy extension, TMF630 style (`add-reference-data-management`) | reads auth-only; mutations need `order-operations` or `admin` (`manageReferenceData`) |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection (a post-query projection allow-list — it never reaches the SQL
text; an unknown attribute → 400), `PATCH` with
`application/merge-patch+json`, the TMF `Error` schema on every failure,
`Idempotency-Key` **required** on create and serviceLink (optional on
PATCH/DELETE — the state machine is idempotent by design), `X-Correlation-Id`
(bounded at 128 characters, TM-03) on every request and response.

## Domain model

- **Version-as-row** (design › D2): every version is a distinct
  `product_specification` row with its own UUID `id`, an integer
  `version_number` and a `family_key` (a server-derived slug of the family
  name — never caller-controlled). `UNIQUE(family_key, version_number)` makes
  concurrent version creation race-safe (unique violation → 409
  `AlreadyProcessed`). Creating a version never mutates prior versions.
  There is no separate family resource and no "current version" pointer —
  orders cite a specific version id.
- **Lifecycle** (design › D3): `draft → test → active → retired`, changed via
  `PATCH` on `lifecycleStatus`. The only allowed transitions are `draft → test`,
  `test → active` and `active → retired`; anything else (including backwards
  moves and no-ops) is a TMF `409` (`StateConflict`) naming `current → target`,
  state unchanged, **no event**. `retired` is terminal. An `active` (or
  `retired`) version is immutable in place — a content edit is a `409`
  ("Active versions are immutable; create a new draft version");
  `lifecycleStatus` patches remain the transition mechanism on active versions
  (`active → retired` is legal).
- **Merge-patch allowlist** (design › §3.5, threat-model TM-01): a PATCH may
  carry only `{name, description, characteristics, serviceLinks,
  lifecycleStatus}`; any other key (including `familyName`, `version`, `id`,
  `href`, `createdAt`, `updatedAt`) is a `400` naming the key, in every
  lifecycle state — checked **before** the state-based 409s, so an
  immutable-field patch on an active version is a 400, never applied. Arrays
  are replaced wholesale; `null` → 400. The create payload is closed the same
  way (`extra="forbid"` / `additionalProperties: false` against `{name,
  description, familyName, version, characteristics, serviceLinks}` —
  `lifecycleStatus` on create → 400; states are reached only through enforced
  transitions). Validation order: 404 → unknown-key 400 → transition 409 →
  content permission 409 → content validation 400 → apply.
- **Characteristics** (design › D4): typed definitions (`valueType` ∈
  `string|integer|decimal|boolean`, `required`, `cardinality {min, max}`,
  optional `constraints {allowedValues, minValue, maxValue}`) validated at
  authoring time — every 400 names the offending characteristic and stores
  nothing. Order-item **value** validation against them is product-ordering's
  obligation (change 4); the catalog only stores and exposes them.
- **Service links** (design › D5): TMF633 references with a role (`CFS`/`RFS`),
  shape-validated only (empty reference or bad role → 400); existence checking
  arrives with the service catalog (change 2). Linking is a content edit —
  rejected with 409 on `active`/`retired` versions. No unlink operation in
  this change.
- **Delete guard** (design › D6): delete succeeds (204) only for an
  **unreferenced, non-active** version; `product_spec_usage` (the change-4
  seam) and the `active` state are the two 409 guards, checked in the same
  transaction as the delete. Child rows are removed explicitly (no FK-cascade
  reliance); a subsequent read → 404.

## Reference-data registry (`add-reference-data-management`)

The operational vocabulary the platform runs on — **vendors, access
providers and reason codes** — maintained by operations **without a code
release**. One `referenceData` resource family (Galaxy extension, TMF630
style) under the same API base:

- **Fixed types** (`REFERENCE_DATA_TYPES`): `vendor`, `accessProvider`,
  `reasonCode`. An unknown or missing `type` is a TMF `400` naming the value;
  a cross-component type (e.g. `milestoneCode`) is rejected here too. Adding
  a *type* is a code change by design — entries within a type are pure data.
- **Entry shape** (closed create payload `{type, code, name, description,
  attributes}`; any other key — including `status` — is a `400` naming the
  key): `code` matches `^[A-Za-z0-9._-]{1,128}$`, `name` ≤ 256 chars,
  `description` ≤ 2000 chars, `attributes` is jsonb capped at 16 KB
  serialized (never filtered or indexed on). Entries always start `active`;
  status is reached only through the state machine below.
- **Uniqueness**: `UNIQUE (type, code)` — exact and **case-sensitive**
  (`ACME` and `acme` are distinct codes); a duplicate pair is a TMF `409`
  `StateConflict` naming the existing entry (SQLSTATE `23505` → reload → 409,
  race-safe by constraint). The same `code` under a **different** type is
  accepted. Uniqueness holds irrespective of status — a retired code can
  never be reused.
- **No catch-all values (OM-CAT-19)**: a `code` or `name` matching a reserved
  catch-all token (`Generic`, `Unknown`, `N/A`, `None`, `Other`, `Misc`,
  `TBD`, `Various`, `Multiple`, `All`, `Default`) is rejected with a TMF
  `400` naming the offending value — nothing stored, no event. The check is
  the shared [`py-common`](../../packages/py-common) validator
  (`galaxy_common.reference_data`): **case-insensitive** after NFKC
  normalization, Cc/Cf-character stripping and whitespace trim (so `GENERIC`,
  `Ｕｎｋｎｏｗｎ`, `Gen\u200beric` and `" Generic "` are all caught; stored
  values are never rewritten). Enforced at create (`code` then `name`) and at
  patch (the new `name` only — `code`/`type` are immutable). The token list
  is tunable by config, never by API: env override
  `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` (comma-separated, read on every
  call; unset/empty → the default constant). Operations runbook:
  [`docs/runbooks/reference-data-operations.md`](../../docs/runbooks/reference-data-operations.md).
- **Retire-never-delete lifecycle**: `PATCH {"status": "retired"}` on an
  active entry → `200` + one event (guarded conditional update
  `WHERE status = 'active'` + outbox row in the same transaction — a
  concurrent retire is effect-free). A retired entry stays readable with its
  status exposed; **reactivation is refused** (`PATCH {"status": "active"}`
  on retired → `409 StateConflict`, state unchanged, no event). Re-applying
  the entry's current status is a `200` no-op with no event; content-only
  patches (`name`/`description`/`attributes`) publish nothing. **No DELETE
  route exists in the contract or the router at all** — retire-never-delete
  is structural (ADR-0021 decision 2).
- **Authorization**: every mutation makes one fail-closed Cedar decision
  (`manageReferenceData` on `ReferenceData`) before any work — permitted for
  the `order-operations` role and admin (delivered `adminFullAccess`
  blanket); deny → `403` + `denied` audit, VP unavailable → `503`
  `PolicyServiceUnavailable` + `failed` audit. **Reads are auth-only** (no
  Cedar call — there is no scoping dimension on catalog data).
- **Idempotent creation**: `Idempotency-Key` **required** on create
  (principal-scoped, shared `galaxy-idempotency` table; a replay returns the
  original status and entry id; a failed command does not consume its key).
- **Events**: every successful create and retirement publishes exactly one
  `galaxy.product-catalog.ReferenceDataStateChangeEvent` (see
  [Events](#events)); every rejection path publishes nothing.
- **Storage**: `product_catalog_reference_data` (migrations `0008`–`0010` —
  table + two `CREATE INDEX ASYNC` on `type`/`status`); `UNIQUE(type, code)`
  + `text` + `CHECK` enums (DSQL has no `CREATE TYPE`); `attributes` jsonb
  never indexed. No cache and no projection — reads hit DSQL directly, so a
  new entry is visible to every reader immediately (no deploy anywhere in
  the write-to-visible path).

Demo script:
[`docs/demo/add-reference-data-management.md`](../../docs/demo/add-reference-data-management.md).

## Authentication and authorization model

**Authentication — handler-side JWT (Cognito).** Every handler is built with
`tmf_handler(fn, auth=AuthConfig(...))` — required-by-default, RS256/JWKS
against the Cognito pool, audience = the PKCE + dedicated M2M client ids (the
delivered identity-access pattern; auth is at the handler, not the gateway, so
401s keep the TMF `Error` body).

**Authorization — Cedar via Verified Permissions, fail closed.** Every mutation
makes one `galaxy_common.policy.authorize` decision
(`manageProductSpecification` on `ProductSpecification`) before any work:
deny → TMF `403` + `denied` audit entry; policy service unavailable → TMF
`503` `PolicyServiceUnavailable` + `failed` audit entry (never allow). The
permit lives in the existing `GalaxyIdentity` policy store
(`name/catalogManagerManageProductSpecification`, created by this change's
stack): `principal is User` with the `catalogManager` role; the delivered
`adminFullAccess` blanket permit covers admins. **Reads are auth-only**
(design › D8 — the catalog is global with no scoping dimension, so a read
decision could only ever be "allow").

## Events

Two event types, both written to `product_catalog_outbox` in the **same DSQL
transaction** as the change and published post-commit (mechanics below):

| `type` | Subject | Fires on |
|---|---|---|
| `galaxy.product-catalog.ProductSpecificationStateChangeEvent` | the version id | each successful spec lifecycle transition |
| `galaxy.product-catalog.ReferenceDataStateChangeEvent` | the entry id | each successful reference-data **create** (status `active`) and **retirement** (status `retired`) |

Every successful lifecycle transition publishes exactly one
`ProductSpecificationStateChangeEvent` (CloudEvents 1.0,
`type = galaxy.product-catalog.ProductSpecificationStateChangeEvent`,
`source = urn:galaxy:product-catalog`, `subject` = the version id,
`correlationid` = the acting request's, **no `orderid`** — the event is not
order-scoped). Payload:
`data.event.productSpecification = {id, name, version, familyName,
lifecycleStatus}`. Creation publishes nothing (creation is not a transition);
rejected transitions publish nothing.

`ReferenceDataStateChangeEvent` payload:
`data.event.referenceData = {id, type, code, name, status}`. Content-only
patches publish nothing; every rejection path (400/403/409/503) publishes
nothing — exactly one event per accepted create/retirement, zero otherwise.

The outbox row (`product_catalog_outbox`) is written in the **same DSQL
transaction** as the state change (`OutboxWriter`, with `assert_no_secrets`
before the row; row `id` == envelope `eventId`), then published after commit
through the hub publish boundary (`POST /tmf-api/event/v4/publish`, ADR-0001)
with the component's **dedicated M2M client** (ADR-0003 — the secret lives
only in Secrets Manager, `galaxy/dev/product-catalog/m2m-client-secret`, read
at run time and cached 55 min per warm environment). Publication is
at-least-once: a publish failure is absorbed (the 200 is unaffected, a
`PublishFailures` metric is recorded) and the hub outbox sweeper recovers the
row via the `GALAXY_OUTBOX_TABLES` registry — no retry in the API path
(retry ownership is layered, AGENTS.md §2.4). Consumers dedupe on `eventId`.

## Data model and migrations

Six tables in the shared DSQL cluster (Foundation stack), all owned by
`product-catalog`, all `product_`-prefixed (design › §2):

| Table | Contents |
|---|---|
| `product_specification` | one row per version; `UNIQUE(family_key, version_number)`; `lifecycle_status` text + CHECK enum (DSQL has no `CREATE TYPE`) |
| `product_characteristic` | typed definition columns; `value_constraints` jsonb (never filtered on — DSQL's "jsonb is not indexable" rule) |
| `product_service_link` | TMF633 references; role CHECK (`CFS`/`RFS`); non-empty-reference CHECK |
| `product_spec_usage` | the order-reference registry (change-4 seam; **no writer yet** — the delete guard reads it) |
| `product_catalog_reference_data` | the reference-data registry (`add-reference-data-management`): `type`/`status` text + CHECK enums, `UNIQUE (type, code)`, `attributes` jsonb (never filtered on), `created_by` (caller `sub`) + timestamps |
| `product_catalog_outbox` | py-common `OUTBOX_DDL` renamed per the m-0027/D9 resolution (a parity unit test proves the derivation) |

Foreign keys are plain `REFERENCES` without cascade — the delete path removes
child rows explicitly in the same transaction. `CREATE INDEX ASYNC` files
cover the collection filter, child loads and the reference-data `type`/
`status` filters.

`migrations/0001..0010` (six tables + five async indexes — `0008`–`0010` are
the reference-data table and its two indexes) and `outbox/0001..0002` hold
one DDL statement per file, applied by the `Galaxy-dev-ProductCatalog` stack's
`Custom::GalaxyProductCatalogMigrations` custom resource (byte-identical
bundled copies, parity enforced by a unit test; `schema_migrations` ledger —
re-deploys are no-ops). No new DynamoDB tables: idempotency uses the shared
`galaxy-idempotency` table (principal-scoped keys; failed commands do not
consume their key).

## Seeded demo content

The ContentSeed custom resource (`Galaxy-dev-ProductCatalog` stack) seeds two
demo product specifications at deploy time — deterministic UUIDv5 ids,
`ON CONFLICT DO NOTHING`, idempotent re-seed (a re-deploy is a no-op):

| Spec | Id | Content | Purpose |
|---|---|---|---|
| Agreement Demo Bundle (`product-spec:agreement-demo-bundle`) | `2649e528-4c24-5fdf-a6b7-995c8d204650` | `active` v1; `bandwidthMbps` (integer, required, 10–1000) + `ottSecurity` (boolean) | the catalog-validation seed the agreement-path templates reference (`add-intake-routing-and-agreement`) |
| **Lifecycle Demo DIA** (`product-spec:lifecycle-demo-connectivity`) — *Enterprise DIA circuit (legacy)* | `ee2ff0aa-fe4d-5c52-a316-25bac14436df` | `active` v1; one required characteristic `bandwidthMbps` (integer, 10–1000) | the dedicated spec the CPQ simulator's `retired-*` templates cite (`allow-retired-versions-for-lifecycle-orders`) |

The lifecycle-demo spec is the retired-version demo fixture:

- **Seeded `active` — never seeded retired.** The demo/smoke retires it
  through the delivered TMF620 transition (`PATCH {"lifecycleStatus":
  "retired"}`; retirement is terminal — a re-run finds it already `retired`
  and the PATCH 409 is skipped).
- A **retired version remains readable** with its full content unchanged, its
  `lifecycleStatus` exposed and its constraints still enforced — the signal
  order intake uses for the action-aware reference rule (`retired` accepted
  for `modify`/`delete` lifecycle items, rejected for `add`/`noChange` new
  sales; spec scenario PC-1, pinned by
  `services/product-catalog/tests/test_pc1_retired_version_readable.py`).
- The id derivation `uuid5(SEED_NAMESPACE,
  "product-spec:lifecycle-demo-connectivity")` is **kept in sync** with
  `simulators/cpq/src/cpq_simulator/seed.py`
  (`LIFECYCLE_DEMO_PRODUCT_SPEC_ID`) — the `AGREEMENT_DEMO_PRODUCT_SPEC_ID`
  pattern. The dedicated spec keeps the demo's retirement from breaking the
  `happy`/agreement scenarios, which reference the other seed spec.
- Demo script:
  [`docs/demo/allow-retired-versions-for-lifecycle-orders.md`](../../docs/demo/allow-retired-versions-for-lifecycle-orders.md).

## Error model

| Failure | Status | `reason` |
|---|---|---|
| Missing / invalid / expired token, wrong audience | 401 | `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` |
| Cedar deny on a mutation (product spec: no `catalogManager`; reference data: no `order-operations`/`admin`) | 403 | `Forbidden` (+ `denied` audit) |
| VP unavailable on a mutation | 503 | `PolicyServiceUnavailable` (+ `failed` audit — fail closed) |
| Unknown specification or reference-data id (also malformed/non-UUID reference-data ids) | 404 | `NotFound` |
| Invalid payload (missing `name`, bad `valueType`, contradictory range, numeric bound on a non-numeric type, duplicate characteristic name, empty link reference, bad role, **any key outside the merge-patch allowlist**, `X-Correlation-Id` > 128 chars, `null` in a merge-patch, unknown `fields=` attribute) | 400 | `InvalidInput` — `message` names the offending field/key |
| Reference-data: unknown/missing `type`, reserved catch-all `code`/`name` (case-insensitive, create or patch), empty/oversized `code`/`name`, `description` > 2000, serialized `attributes` > 16 KB, `code` outside `^[A-Za-z0-9._-]{1,128}$`, create carrying `status`, immutable `type`/`code` on patch | 400 | `InvalidInput` — `message` names the offending value/key (OM-CAT-19) |
| Command without `Idempotency-Key` (create, serviceLink, reference-data create) | 400 | `MissingIdempotencyKey` |
| Invalid lifecycle transition (backwards, no-op, retired→*) | 409 | `StateConflict` — state unchanged, no event |
| Content edit / link on an `active` or `retired` version | 409 | `StateConflict` — "Active versions are immutable; create a new draft version" |
| Delete of an `active` or referenced version | 409 | `StateConflict` — still readable |
| Reference-data: duplicate `(type, code)` on create (irrespective of status) / reactivation of a retired entry | 409 | `StateConflict` — the duplicate names the existing entry; state unchanged, no event |
| Explicit `version` conflict / concurrent version collision | 409 | `AlreadyProcessed` |
| OCC retries exhausted | 503 | `ServiceUnavailable` |
| Concurrent duplicate command in progress | 503 | `CommandInProgress` |
| Any unexpected failure | 500 | `InternalServerError` — contained, no internal detail |

A hub publish failure is **not** an API error — it is absorbed post-commit and
recovered by the sweeper.

## Integration with the delivered platform

- **Event hub** (`services/event-hub`, consumed as-is): publish boundary
  (ADR-0001) with the dedicated M2M client bound to
  `context.sourceComponent == "product-catalog"`
  (`name/productCatalogPublishBinding` — the same client claiming any other
  source is rejected 403 fail closed, ADR-0003/TM-02); the hub's scheduled
  outbox sweeper recovers `product_catalog_outbox` rows via the additive
  `GALAXY_OUTBOX_TABLES` registry entry
  (`'demo_outbox,product_catalog_outbox'` — the only event-hub touch).
- **Identity-access** (`services/identity-access`, consumed as-is): Cognito
  pool + JWKS for authentication; the `catalogManager` role is seeded
  additively by this change's stack (an `identity_role` row `is_system=true` +
  a declarative Cognito group — the `eventOperator` pattern); the dedicated
  M2M confidential client `galaxy-dev-product-catalog-m2m` is provisioned by
  the delivered `m2m-provisioner` asset with its secret written straight to
  Secrets Manager.
- **No external-system integration** — no simulator dependency, no callbacks,
  no SSRF surface (the only outbound call is the fixed hub publish URL from
  stack config).

## Seams for later changes (not built here)

- **Change 2 (service-catalog):** existence checking of the stored
  `product_service_link` references — a validation hook in the link write
  path (`domain.validate_service_link`), not a schema change.
- **Change 4 (product-ordering):** the **writer** of `product_spec_usage`
  rows (mechanism — internal API or event consumer — is change 4's design
  choice; the table is the fixed seam) and order-side validation of order-item
  values against the exposed characteristic constraints and `lifecycleStatus`
  (the action-aware reference rule — a `retired` version is order-referenceable
  only by `modify`/`delete` lifecycle items; `add`/`noChange` and `draft`/`test`
  references are rejected — change
  `allow-retired-versions-for-lifecycle-orders`).
- **Future MCP/agents/UI:** the OpenAPI contract doubles as the future
  AgentCore Gateway tool surface for the `catalog-design` agent and the
  generated-client source for the Studio catalog designer (change 9 of the
  initiative) — kept strictly TMF620/TMF630-conformant so it needs no rework.

## Configuration

Environment variables (set by the `Galaxy-dev-ProductCatalog` stack; no SSM
parameters, no secret values in config):

| Variable | Purpose |
|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | DSQL connection (user `admin`, ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | JWT verification (audience = PKCE + dedicated M2M client ids) |
| `IDEMPOTENCY_TABLE_NAME` | shared idempotency table (DynamoDB) |
| `GALAXY_HUB_PUBLISH_URL` | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | client-credentials token exchange |
| `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` | **optional** comma-separated override of the reserved catch-all list (read on every validation call; unset/empty → the py-common default constant). Tuning it is a config change, never a code release — see the [runbook](../../docs/runbooks/reference-data-operations.md) |
| `GALAXY_POLICY_FORCE_FAIL` | **test-only** fail-closed toggle — never set by the stack |

Secrets: `galaxy/dev/product-catalog/m2m-client-secret` (Secrets Manager
only; the value is never logged, cached or returned).

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv run pytest -q                          # unit tests (254 passing — no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Or from the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). Contract tests (Schemathesis against the OpenAPI contract,
`tests/contract/test_product_catalog_contract.py`) and the real-AWS
integration suite (`GALAXY_RUN_CLOUD_TESTS=1`, run after the deploy) are
delivered — see
`openspec/changes/add-reference-data-management/factory/test-report.md`.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3e, §5).
Demo notes: `docs/demo/add-product-catalog.md`.

## Links

- Contracts: `contracts/openapi/product-catalog.yaml`,
  `contracts/asyncapi/product-catalog.yaml`
- Spec: `openspec/changes/add-product-catalog/specs/product-catalog/spec.md`;
  reference-data delta:
  `openspec/changes/add-reference-data-management/specs/product-catalog/spec.md`
- Change: `openspec/changes/add-product-catalog/` (proposal, design, tasks,
  `factory/threat-model.md`);
  `openspec/changes/add-reference-data-management/` (proposal, design, tasks,
  `factory/threat-model.md`);
  `openspec/changes/allow-retired-versions-for-lifecycle-orders/` (the
  lifecycle-demo seed spec + the per-state reference rule, spec text only)
- ADRs: `docs/adr/0021-reference-data-registry-per-component-tmf630.md` (the
  registry lives per component, TMF630-style),
  `docs/adr/0003-per-component-m2m-publisher-identity.md` (the dedicated
  publisher identity), `docs/adr/0001-hub-boundary-publish-api.md` (the
  publish boundary this component calls)
- Architecture page: `docs/architecture/product-catalog.md`
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`;
  reference-data operations runbook:
  `docs/runbooks/reference-data-operations.md`
- Demo notes: `docs/demo/add-product-catalog.md`,
  `docs/demo/allow-retired-versions-for-lifecycle-orders.md`,
  `docs/demo/add-reference-data-management.md`