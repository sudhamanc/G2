# `services/product-catalog` — the product catalog component

The Galaxy TMF620 product-catalog anchor (change `add-product-catalog`,
change 1 of the order-walking-skeleton initiative): versioned product
specifications with an enforced lifecycle, typed characteristic definitions,
service-specification links and transactional-outbox state-change events —
plus effective dates, environments, approved promotions with rollback and an
immutable configuration-audit trail (change
`add-catalog-effective-dates-and-promotion`, see
[Effective dates, environments and promotions](#effective-dates-environments-and-promotions-add-catalog-effective-dates-and-promotion)),
and the required product-specification **archetype and modifier declaration**
validated against the service-catalog registry (change `add-archetype-registry`,
see
[Archetype and modifier declaration](#archetype-and-modifier-declaration-add-archetype-registry)).
The catalog is the anchor of the ordering chain — change 2 (service-catalog)
links service specs **from** product spec versions, and change 4
(product-ordering) validates orders **against** published versions (a
`retired` version only for `modify`/`delete` lifecycle items — see
[Seeded demo content](#seeded-demo-content)) and their characteristic
constraints.

Contracts: [`contracts/openapi/product-catalog.yaml`](../../contracts/openapi/product-catalog.yaml)
(the API, 1.2.0) and [`contracts/asyncapi/product-catalog.yaml`](../../contracts/asyncapi/product-catalog.yaml)
(the `ProductSpecificationStateChangeEvent` and the
`ReferenceDataStateChangeEvent`; unchanged by `add-archetype-registry`). Spec:
[`openspec/changes/archive/2026-12-06-add-product-catalog/specs/product-catalog/spec.md`](../../openspec/changes/archive/2026-12-06-add-product-catalog/specs/product-catalog/spec.md)
(8 requirements / 28 scenarios), plus the reference-data delta
[`openspec/changes/archive/2026-12-28-add-reference-data-management/specs/product-catalog/spec.md`](../../openspec/changes/archive/2026-12-28-add-reference-data-management/specs/product-catalog/spec.md)
(10 requirements / 27 scenarios) and the archetype-declaration delta
[`openspec/changes/archive/2026-12-28-add-archetype-registry/specs/product-catalog/spec.md`](../../openspec/changes/archive/2026-12-28-add-archetype-registry/specs/product-catalog/spec.md).
Design:
[`openspec/changes/archive/2026-12-06-add-product-catalog/design.md`](../../openspec/changes/archive/2026-12-06-add-product-catalog/design.md),
[`openspec/changes/archive/2026-12-28-add-reference-data-management/design.md`](../../openspec/changes/archive/2026-12-28-add-reference-data-management/design.md)
and
[`openspec/changes/archive/2026-12-28-add-archetype-registry/design.md`](../../openspec/changes/archive/2026-12-28-add-archetype-registry/design.md).

## Resources

Operations under the base path `/tmf-api/productCatalogManagement/v5`
(TMF620 v5), all dispatched by the single Lambda entry point
`product_catalog.router.handler` (an unknown route gets a TMF-shaped 404
carrying the request's correlation id):

| Resource | Operations | Shape | Access |
|---|---|---|---|
| `productSpecification` | list / create / get / patch / delete — every version declares a required `archetype` + `modifiers` declaration (`add-archetype-registry`) | TMF620 v5 | reads auth-only; mutations need `catalogManager` |
| `productSpecification/{id}/serviceLink` | add | Galaxy extension (link is a child of the version) | `catalogManager` |
| `referenceData` | list / create / get / patch (incl. retirement) — **no DELETE** | Galaxy extension, TMF630 style (`add-reference-data-management`) | reads auth-only; mutations need `order-operations` or `admin` (`manageReferenceData`) |
| `promotionRequest` | list / create / get + `POST .../{id}/approve` / `reject` / `cancel` / `rollback` | Galaxy extension, TMF630 style (`add-catalog-effective-dates-and-promotion`) | reads auth-only; create/cancel need `catalogManager` (`manageProductSpecification`, dev context); approve/reject admin-only (`approveCatalogPromotion` — **no permit policy**, admin rides the `adminFullAccess` blanket); rollback needs `catalogManager` (`rollbackCatalogPromotion`) |
| `auditRecord` | list / get — **read-only** (any write method → 405 `MethodNotAllowed`) | Galaxy extension, TMF630 style (`add-catalog-effective-dates-and-promotion`) | reads auth-only |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count`, `fields=`
selection (a post-query projection allow-list — it never reaches the SQL
text; an unknown attribute → 400; `archetype` and `modifiers` are in the
allow-list and the required-field set so a `fields=` selection always returns
them), `PATCH` with `application/merge-patch+json`, the TMF `Error` schema on
every failure, `Idempotency-Key` **required** on create and serviceLink
(optional on PATCH/DELETE — the state machine is idempotent by design),
`X-Correlation-Id` (bounded at 128 characters, TM-03) on every request and
response. `GET /productSpecification` filters by `lifecycleStatus`, `name`,
`environment` and `archetype` (all exact match, combinable).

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

## Effective dates, environments and promotions (`add-catalog-effective-dates-and-promotion`)

Catalog governance: when a version is sellable, which environment it belongs
to, the only audited path into `test`/`prod`, and who changed what. Design:
[`design.md`](../../openspec/changes/archive/2026-12-21-add-catalog-effective-dates-and-promotion/design.md);
ADRs [`0026`](../../docs/adr/0026-catalog-environments-and-approved-promotion.md)
(environments + approved promotion) and
[`0027`](../../docs/adr/0027-catalog-expiry-sweep-scheduled-retirement.md)
(scheduled expiry retirement). Runbook:
[`docs/runbooks/catalog-promotion-and-expiry.md`](../../docs/runbooks/catalog-promotion-and-expiry.md).
Demo script:
[`docs/demo/add-catalog-effective-dates-and-promotion.md`](../../docs/demo/add-catalog-effective-dates-and-promotion.md).

- **Effective dates** on specification versions: optional `validFrom` /
  `validTo` (ISO 8601 date-times; absent = unbounded), exposed and filterable
  on the collection. Settable at creation; patchable **only while the version
  is `draft`/`test`** — a patch changing them on an `active` (or `retired`)
  version is a `409 StateConflict` (delivered immutability vocabulary);
  `validTo <= validFrom` is a `400 InvalidInput` naming both dates, nothing
  stored.
- **Activation gate:** the `test → active` transition re-checks `validFrom`
  (database `now()`) — a transition requested before `validFrom` is a `409`
  **`NotYetEffective`** naming the date; state unchanged, **no event**.
- **Expiry sweep:** a scheduled Lambda (`product_catalog.sweep.handler`,
  EventBridge Scheduler, default `rate(15 minutes)` — stack context
  `expirySweepIntervalMinutes`) retires every `active` version whose
  `validTo` has passed. Per candidate, one small transaction with a
  conditional `active → retired` update (0 rows → skip — overlapping runs and
  manual retirements in between are no-ops: **exactly one retirement, exactly
  one event**), an audit row (`expiryRetired`, actor `product-catalog-sweep`,
  `actorType: system`) and an outbox row reusing the delivered
  `ProductSpecificationStateChangeEvent`. Retirement never alters content —
  in-flight orders stay on the exact version they started with. The sweep
  Lambda has **no inbound auth** (IAM-only invocation; its authority is its
  role — no JWT, no VP, no idempotency grants).
- **Environments** (`dev` / `test` / `prod`): every version belongs to one,
  assigned at creation (default `dev`), **immutable** (a patch naming
  `environment` → `400 InvalidInput`), exposed and filterable on the
  collection. Configuration is authored directly **only in `dev`** — a
  `has`-guarded fail-closed Cedar forbid
  (`productCatalogDevOnlyAuthoringForbid`, TM-01) denies
  `manageProductSpecification` unless `context.environment == "dev"`;
  `test`/`prod` receive content exclusively through approved promotions.
  Non-dev authoring → `403 Forbidden` ("test and prod accept configuration
  only through promotion"). The `authorize` wrapper additionally fails `503`
  `PolicyServiceUnavailable` if a call site ever omits the context key
  (defense-in-depth). Version uniqueness is per `(family_key, environment,
  version_number)`.
- **Promotion requests** (`promotionRequest`, Galaxy extension): move a
  version to the **next** environment only (`dev → test`, `test → prod`; any
  other target → `400` naming the allowed target). Closed create payload
  `{sourceVersionId, targetEnvironment, reason}`; `Idempotency-Key`
  **required**; state `pendingApproval → promoted | rejected | cancelled |
  rolledBack` (all terminal). Guards, first failure wins: source exists
  (404) → source is **`active`** (409 `StateConflict` — TM-02; the content is
  pinned at creation) → next-environment (400) → **one pending request per
  family** (409 `PendingPromotionExists` naming the open request). Cancel is
  **requester-only** (403 otherwise).
  - **Approve/reject** (`approveCatalogPromotion` — admin-only via the
    `adminFullAccess` blanket; **no permit policy exists**, every other role
    implicit-denies 403): the **approver must not be the requester** (409
    **`SelfApprovalDisallowed`**); the source must still be `active` (409
    `StateConflict`); `validFrom` must have passed (409 `NotYetEffective`)
    and `validTo` must not have (409 **`SourceExpired`** — TM-04; the request
    stays `pendingApproval`, nothing written, no event). Rejection requires a
    non-empty reason. Approval applies **atomically in one DSQL
    transaction**: the version is copied into the target environment
    **directly `active`** with its child rows (new UUIDs, payloads verbatim),
    the target's active predecessor is retired and recorded as
    `rollbackPointVersionId`, then audit + outbox rows. Any failure aborts
    everything — request stays `pendingApproval`, target unchanged.
  - **Rollback** (`rollbackCatalogPromotion` — author role + admin): the
    **most recent** promotion per `(family, target environment)` only (409
    `NotMostRecentPromotion` naming the newer request), once only (409
    `AlreadyRolledBack`), non-empty `reason` required (400, states
    unchanged). One atomic transaction swaps the rollback point back to
    `active` and the applied version to `retired` — both state-guarded; a
    0-row match on either (e.g. the expiry sweep already retired the applied
    version) → `409 StateConflict` with **nothing changed** (TM-03, no
    partial swap). With no rollback point (the family's first promotion in
    that environment) the applied version is retired only, leaving none
    `active`.
- **Audit trail** (`auditRecord`, Galaxy extension, **read-only**): every
  successful configuration change — create, update, lifecycle transition,
  deletion, serviceLink add/delete, promotion create/approve/reject/cancel/
  apply/rollback, expiry retirement — writes an immutable record (actor,
  timestamp, action, target, environment, field-level `oldValues`/`newValues`
  for updates, correlation id) **in the same transaction** as the change;
  rejected operations write nothing. `GET /auditRecord` (filters `entityId`,
  `entityType`, `action`, `actorId`, `environment`; paging + totals; `fields=`
  allow-list; newest first) and `GET /auditRecord/{id}`; **reads are
  auth-only**. The router refuses **any write method** on both audit paths
  with a TMF-shaped `405 MethodNotAllowed`, and no DML path against the audit
  table exists (structural immutability).
- **Storage:** `product_promotion_request`, `product_promotion_family_guard`
  (the write-skew serializer for one-pending-per-family) and
  `product_catalog_audit_record` (migrations `0011`–`0029` — the environment/
  effective-date columns and constraint swaps, the three new tables and their
  async indexes).

## Archetype and modifier declaration (`add-archetype-registry`)

Every product specification version declares the fulfillment **archetype** it
maps to and one modifier declaration per modifier that archetype applies
(OM-CAT-02). The registry (archetypes, modifier definitions, resolution) is
owned by `service-catalog`; this component stores and validates the
declaration. ADRs
[`0034`](../../docs/adr/0034-archetype-and-modifier-registry-service-catalog.md)
and
[`0035`](../../docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md);
runbook
[`docs/runbooks/archetype-registry-operations.md`](../../docs/runbooks/archetype-registry-operations.md);
demo script
[`docs/demo/add-archetype-registry.md`](../../docs/demo/add-archetype-registry.md).

- **Shape (closed):** `archetype` (a code matching
  `^[a-z][a-z0-9-]{0,63}$`) and `modifiers` (1..20 entries, each a closed
  `ModifierDeclaration` — `{modifier, value}` for an enumerated modifier or
  `{modifier, minimum, maximum}` for the integer modifier; unknown keys and
  `null` values are rejected). Declarations are **normalised** (sorted by
  modifier code) before storage and audit; a PATCH replaces the array
  wholesale.
- **Required (BREAKING):** `createProductSpecification` requires `archetype`
  and `modifiers`; payloads without them are a `400 InvalidInput`. The
  `ProductSpecification` resource schema and every read response carry them;
  `GET /productSpecification` exposes the `archetype` filter
  (`?archetype=managed-hardware-service`).
- **Validation against the registry (rules 1–4; every failure a `400`
  naming the offending item, nothing stored, no audit):**
  1. the `archetype` resolves to an `active` registry definition — unknown
     `Archetype '<code>' does not exist`, retired `Archetype '<code>' is in
     state 'retired'`;
  2. exactly one declaration for each code in the archetype's
     `applicableModifiers` — missing `modifier '<code>' is required by
     archetype '<archetype>'`, extra or non-applicable `modifier '<code>' is
     not applicable to archetype '<archetype>'`, duplicate `modifier '<code>'
     is declared more than once`;
  3. each declared modifier resolves to an `active` definition (`Modifier
     '<code>' does not exist` / `Modifier '<code>' is in state '<state>'`);
  4. an enumerated `value` is in the definition's `allowedValues` (`Modifier
     '<code>' value '<value>' is not allowed; allowed: …`); integer
     declarations carry both bounds, `minimum <= maximum`, within the
     definition's bounds; a domain-shape mismatch names the modifier.
  A malformed `archetype` is caught **before** any registry call (`400` naming
  `archetype`).
- **Inbound peer read:** validation reads the registry with the caller's own
  forwarded bearer token plus `X-Correlation-Id`/`traceparent` — at most two
  bounded GETs (`GET /archetype?code=<code>&limit=1` and
  `GET /modifier?status=active&limit=1000`), 1 s connect / 10 s total, 1 MiB
  cap, no redirects, no retries, token never logged. An unreachable or
  invalid registry is **fail closed**: `503 UpstreamUnavailable` naming the
  archetype and modifier registry, nothing stored/changed/audited, no event.
- **Lifecycle:** the declaration is content — editable while `draft`/`test`
  via `PATCH` (`archetype`/`modifiers` are on the merge-patch allow-list), a
  `409 StateConflict` ("Active versions are immutable; create a new draft
  version") on an `active`/`retired` version, carried verbatim through
  promotions, and filterable by `archetype`. A patch touching `archetype` or
  `modifiers` is validated against the effective declaration (stored + patch,
  array replaced wholesale) via a registry read immediately before the write
  (`400` invalid with the stored version unchanged; `503` registry
  unavailable).
- **Transition and rollback revalidation:** transitions to `test` or `active`
  revalidate the stored declaration against the current registry before
  committing — a stale declaration (retired or unknown archetype/modifier,
  missing applicable modifier, disallowed value, invalid bounds) is `409
  StaleDeclaration` naming the item, state unchanged, no event; an
  unreachable registry is `503 UpstreamUnavailable` naming the registry, state
  unchanged, no event. A successful transition publishes exactly one
  `ProductSpecificationStateChangeEvent` as delivered; a rejected one
  publishes nothing. `rollbackPromotionRequest` revalidates the rollback
  point's stored declaration the same way before the rollback transaction
  (stale → `409 StaleDeclaration`, peer failure → `503`, both with
  promotion/versions unchanged and no event or audit).
- **Promotion approval** copies the declaration verbatim into the new version
  with **no registry read** (recorded residual VS-ADV-1: a version approved
  before a registry change carries the declaration it was approved with).
- **Legacy rows:** the columns are nullable; a pre-change row without a
  declaration reads without the `archetype`/`modifiers` keys (no error) and
  registry guards ignore declaration-less active rows. Every seeded row is
  backfilled by migration `0032`; arbitrary pre-existing rows are not migrated
  (accepted residual VS-ADV-1).
- **Audit:** declaration changes are recorded with prior/new values in the
  existing `updated`/`lifecycleTransition` audit records (entity type
  `productSpecification`); no new entity type and no new event.
- **Storage / migrations `0030`–`0033`:** `0030` adds the nullable
  `archetype_code` text column, `0031` the nullable `modifiers` jsonb column,
  `0032` an idempotent DML backfill of the deterministic seed rows only (seed
  ids embedded as UUIDv5 literals kept in parity with
  `product_catalog.seed.seed_ids()`), `0033` adds
  `CREATE INDEX ASYNC idx_product_spec_archetype ON product_specification (archetype_code)`.
  `modifiers` is jsonb and is never filtered or sorted in SQL.
- **Seed declarations** (inserted directly by the ContentSeed and mirrored by
  the `0032` backfill — no registry call at deploy time): `OTT Security + DIA
  Bundle` → `managed-hardware-service` with all eight modifiers; `Enterprise
  DIA circuit (legacy)` → `dedicated-connectivity` with six; the `Effective
  Dates Demo` versions (`dev` v1/v2, `test` v1) → `pure-service` with three.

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
decision could only ever be "allow"). The declaration validation's registry
read (`add-archetype-registry`, ADR-0035) forwards the caller's own bearer
token and `X-Correlation-Id`/`traceparent`; service-catalog reads are
authentication-only, so no new role, audience or credential is introduced, and
the promotion approve/rollback permissions are unchanged.

## Events

Event types, all written to `product_catalog_outbox` in the **same DSQL
transaction** as the change and published post-commit (mechanics below):

| `type` | Subject | Fires on |
|---|---|---|
| `galaxy.product-catalog.ProductSpecificationStateChangeEvent` | the version id | each successful spec lifecycle transition |
| `galaxy.product-catalog.ReferenceDataStateChangeEvent` | the entry id | each successful reference-data **create** (status `active`) and **retirement** (status `retired`) |
| `galaxy.product-catalog.PromotionStateChangeEvent` | the promotion request id | each promotion state change (`pendingApproval`, `promoted`, `rejected`, `cancelled`, `rolledBack`) — `correlationid` present, **no `orderid`**, `data.eventId` == envelope id; approval additionally emits the applied version's `active` and the predecessor's `retired` `ProductSpecificationStateChangeEvent`s |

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

**`add-archetype-registry` adds no event type and no payload field**: a
declaration change is an ordinary content edit (audited with prior/new
values), a transition still publishes one
`ProductSpecificationStateChangeEvent` and a rejected declaration validation
publishes nothing.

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
`product-catalog`, all `product_`-prefixed (design › §2) — plus the three
`add-catalog-effective-dates-and-promotion` tables below:

| Table | Contents |
|---|---|
| `product_specification` | one row per version; `UNIQUE(family_key, version_number)`; `lifecycle_status` text + CHECK enum (DSQL has no `CREATE TYPE`); nullable `archetype_code` text + `modifiers` jsonb declaration (`add-archetype-registry`, never filtered/sorted in SQL) |
| `product_characteristic` | typed definition columns; `value_constraints` jsonb (never filtered on — DSQL's "jsonb is not indexable" rule) |
| `product_service_link` | TMF633 references; role CHECK (`CFS`/`RFS`); non-empty-reference CHECK |
| `product_spec_usage` | the order-reference registry (change-4 seam; **no writer yet** — the delete guard reads it) |
| `product_catalog_reference_data` | the reference-data registry (`add-reference-data-management`): `type`/`status` text + CHECK enums, `UNIQUE (type, code)`, `attributes` jsonb (never filtered on), `created_by` (caller `sub`) + timestamps |
| `product_promotion_request` | promotion requests (`add-catalog-effective-dates-and-promotion`): `state`/`target_environment`/`source` CHECK enums, typed columns for every filtered field, `rollback_point_version_id`/`applied_version_id` |
| `product_promotion_family_guard` | one guard row per family — the write-skew serializer for one-pending-per-family and rollback-vs-promotion races |
| `product_catalog_audit_record` | the immutable audit trail (ADR-0021 shape + `environment`); `old_values`/`new_values`/`context` jsonb never filtered on |
| `product_catalog_outbox` | py-common `OUTBOX_DDL` renamed per the m-0027/D9 resolution (a parity unit test proves the derivation) |

Foreign keys are plain `REFERENCES` without cascade — the delete path removes
child rows explicitly in the same transaction. `CREATE INDEX ASYNC` files
cover the collection filter (`lifecycleStatus`, `name`, `environment`,
`archetype`), child loads and the reference-data `type`/`status` filters.

`migrations/0001..0033` (six tables + async indexes; `0008`–`0010` are the
reference-data table and its two indexes; `0011`–`0029` are the environment/
effective-date columns, the `(family, environment, version)` uniqueness
re-key, the expiry index and the promotion/audit tables; `0030`–`0033` are
the `add-archetype-registry` declaration: `archetype_code` column, `modifiers`
column, the seed-row-only DML backfill and `idx_product_spec_archetype`) and
`outbox/0001..0002` hold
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

Each seeded version also carries a valid **archetype + modifiers declaration**
(`add-archetype-registry`; inserted directly by the seed, no registry call,
and mirrored by migration `0032`’s seed-row backfill): the Agreement Demo
Bundle declares `managed-hardware-service` with all eight modifiers, the
Lifecycle Demo DIA spec declares `dedicated-connectivity` with six, and the
`Effective Dates Demo` seed versions (`dev` v1/v2, `test` v1) declare
`pure-service` with three. The constants live in
`product_catalog/seed_declarations.py` and are kept in parity with the
backfill literals and `seed_ids()` by
`tests/test_product_catalog_migrations.py`.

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
| Invalid payload (missing `name`, bad `valueType`, contradictory range, numeric bound on a non-numeric type, duplicate characteristic name, empty link reference, bad role, **any key outside the merge-patch allowlist**, `X-Correlation-Id` > 128 chars, `null` in a merge-patch, unknown `fields=` attribute, invalid `archetype` filter) | 400 | `InvalidInput` — `message` names the offending field/key |
| Reference-data: unknown/missing `type`, reserved catch-all `code`/`name` (case-insensitive, create or patch), empty/oversized `code`/`name`, `description` > 2000, serialized `attributes` > 16 KB, `code` outside `^[A-Za-z0-9._-]{1,128}$`, create carrying `status`, immutable `type`/`code` on patch | 400 | `InvalidInput` — `message` names the offending value/key (OM-CAT-19) |
| Archetype/modifier declaration failure at create or patch (missing `archetype` or `modifiers`, malformed archetype code, unknown/retired archetype or modifier, missing/duplicate/non-applicable modifier, disallowed value, missing/out-of-range/inverted quantity bounds, declaration shape mismatch) | 400 | `InvalidInput` — `message` names the archetype, modifier, value or bounds (e.g. `modifier 'install' is required by archetype 'managed-hardware-service'`, `Modifier 'install' value 'sneaky' is not allowed; allowed: self, pro, takeover, none`) |
| Command without `Idempotency-Key` (create, serviceLink, reference-data create, promotion create) | 400 | `MissingIdempotencyKey` |
| Invalid lifecycle transition (backwards, no-op, retired→*) | 409 | `StateConflict` — state unchanged, no event |
| Content edit / link / declaration change on an `active` or `retired` version | 409 | `StateConflict` — "Active versions are immutable; create a new draft version" |
| Delete of an `active` or referenced version | 409 | `StateConflict` — still readable |
| Reference-data: duplicate `(type, code)` on create (irrespective of status) / reactivation of a retired entry | 409 | `StateConflict` — the duplicate names the existing entry; state unchanged, no event |
| Stale declaration on a transition to `test`/`active` or on promotion rollback | 409 | **`StaleDeclaration`** — names the archetype/modifier/value; state/promotion unchanged, no event or audit |
| Activation before `validFrom` / promotion approval before `validFrom` | 409 | **`NotYetEffective`** — names the date; state/request unchanged, no event |
| Promotion approval whose source `validTo` has passed | 409 | **`SourceExpired`** — names the date; request stays `pendingApproval`, no event (TM-04) |
| Self-approval / self-rejection of a promotion | 409 | **`SelfApprovalDisallowed`** — request stays `pendingApproval` |
| Second pending promotion for the family | 409 | **`PendingPromotionExists`** — names the open request id |
| Approve/reject/cancel on a non-`pendingApproval` request | 409 | **`NotPendingApproval`** |
| Rollback of a non-most-recent promotion | 409 | **`NotMostRecentPromotion`** — names the newer request id; nothing changes |
| Rollback of an already-rolled-back request | 409 | **`AlreadyRolledBack`** |
| Promotion create/approval on a non-`active` source; effective-date change on an `active` version; rollback swap whose applied version is no longer `active` (e.g. the sweep retired it — TM-03) | 409 | `StateConflict` — nothing changed, request stays as it was |
| Any write method (POST/PUT/PATCH/DELETE) on an `auditRecord` path | 405 | **`MethodNotAllowed`** — structural; no record written |
| Non-dev authoring (create/patch/link/delete naming a `test`/`prod` environment) | 403 | `Forbidden` — "test and prod accept configuration only through promotion" |
| Non-admin approve/reject; non-role promotion create; non-requester cancel | 403 | `Forbidden` — Cedar deny / application check |
| `validTo <= validFrom`; promotion target not the next environment; rollback/reject without a non-empty reason; `environment` on a PATCH | 400 | `InvalidInput` — message names the offending value/key |
| Explicit `version` conflict / concurrent version collision | 409 | `AlreadyProcessed` |
| OCC retries exhausted | 503 | `ServiceUnavailable` |
| Concurrent duplicate command in progress | 503 | `CommandInProgress` |
| Archetype and modifier registry unavailable or invalid: SSM endpoint parameter missing/empty, malformed or outside the pinned host/path allowlist, timeout, non-200, malformed or oversize response — declaration validation at create/patch, transition revalidation and promotion rollback | 503 | `UpstreamUnavailable` — names the archetype and modifier registry; nothing stored/changed/audited, no event |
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
- **service-catalog registry** (`add-archetype-registry`, ADR-0035): the
  standalone `ServiceCatalogClient` reads archetypes and active modifier
  definitions with the caller's forwarded bearer token (`Authorization`,
  `X-Correlation-Id`, `traceparent`) — at most two bounded GETs per
  validation, 1 s connect / 10 s total, 1 MiB cap, no redirects, no retries,
  token never logged. The base URL is fixed configuration resolved at runtime
  from the SSM parameter named by `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER`
  (`/galaxy/<env>/service-catalog/api-endpoint`), read once per execution
  environment with `ssm:GetParameter` (`WithDecryption=False`) and cached only
  after it passes the pinned allowlist (`https`, no userinfo/query/fragment,
  port absent or 443, host `^[a-z0-9]+\.execute-api\.us-east-2\.amazonaws\.com$`,
  path exactly `/tmf-api/serviceCatalogManagement/v5`). A missing/malformed
  parameter or an out-of-allowlist URL fails closed as `503 UpstreamUnavailable`
  naming the archetype and modifier registry **before** any outbound request;
  a rejected URL is never cached. All failures map to the fixed 503 with no
  upstream body/headers. The seam is injectable (`deps.get_service_catalog_client()`
  / `set_service_catalog_client()`).
- **No external-system integration** — no simulator dependency, no callbacks,
  no SSRF surface (the only outbound calls are the fixed hub publish URL and
  the allowlisted service-catalog registry base from stack config).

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

Environment variables (set by the `Galaxy-dev-ProductCatalog` stack; no secret
values in config; one non-secret SSM parameter name, see below):

| Variable | Purpose |
|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | DSQL connection (user `admin`, ICA-12) |
| `GALAXY_VP_POLICY_STORE_ID` | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | JWT verification (audience = PKCE + dedicated M2M client ids) |
| `IDEMPOTENCY_TABLE_NAME` | shared idempotency table (DynamoDB) |
| `GALAXY_HUB_PUBLISH_URL` | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | client-credentials token exchange |
| `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER` | **name** of the SSM parameter holding the service-catalog API base URL — `/galaxy/<env>/service-catalog/api-endpoint` (the value is the parameter name, not the URL; `<env>` from stack context `env`, default `dev`) |
| `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` | **optional** comma-separated override of the reserved catch-all list (read on every validation call; unset/empty → the py-common default constant). Tuning it is a config change, never a code release — see the [runbook](../../docs/runbooks/reference-data-operations.md) |
| `GALAXY_POLICY_FORCE_FAIL` | **test-only** fail-closed toggle — never set by the stack |

**SSM endpoint parameter (`add-archetype-registry`, ADR-0035).** The
`Galaxy-dev-ServiceCatalog` stack owns the standard `String` parameter
`/galaxy/<env>/service-catalog/api-endpoint` (for the dev environment,
`/galaxy/dev/service-catalog/api-endpoint`; the API base URL, written only by
CloudFormation — no runtime role holds `ssm:PutParameter`). The
`ProductCatalogApiFunction` resolves it at first use (`GetParameter`,
`WithDecryption=False`), validates the URL against the pinned API Gateway
allowlist before using or caching it, and caches only a validated URL per
execution environment (`reset_endpoint_cache()` in tests). The function's only
new IAM grant is `ssm:GetParameter` on the exact parameter ARN
(`arn:aws:ssm:us-east-2:<account>:parameter/galaxy/<env>/service-catalog/api-endpoint`,
no wildcard, no `ssm:*`). A missing/malformed parameter or an out-of-allowlist
URL is a fail-closed `503 UpstreamUnavailable` naming the archetype and
modifier registry.

The **sweep Lambda** (`product_catalog.sweep.handler`) runs with a reduced
environment — `GALAXY_DSQL_HOST`/`REGION`/`USER`, `GALAXY_HUB_PUBLISH_URL`,
`GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT` only: **no** JWT
issuer/JWKS/audience (no inbound tokens), no `IDEMPOTENCY_TABLE_NAME`, no VP
store id, no `GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER`. Its schedule rate
comes from the stack context `expirySweepIntervalMinutes` (default `15`;
`cdk deploy Galaxy-dev-ProductCatalog -c expirySweepIntervalMinutes=30`).

Secrets: `galaxy/dev/product-catalog/m2m-client-secret` (Secrets Manager
only; the value is never logged, cached or returned). No new secret is
introduced by `add-archetype-registry`.

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv run pytest -q                          # unit tests (572 passing — no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Or from the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). Contract tests (Schemathesis against the OpenAPI contract,
`tests/contract/test_product_catalog_contract.py`) and the real-AWS
integration suite (`GALAXY_RUN_CLOUD_TESTS=1`, run after the deploy) are
delivered — see
`openspec/changes/archive/2026-12-28-add-reference-data-management/factory/test-report.md`. The
declaration contract/integration suites for `add-archetype-registry` (task
8.1+) land with the change's test stage.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3e, §5).
Demo notes: `docs/demo/add-product-catalog.md`.

## Links

- Contracts: `contracts/openapi/product-catalog.yaml`,
  `contracts/asyncapi/product-catalog.yaml`
- Spec: `openspec/changes/archive/2026-12-06-add-product-catalog/specs/product-catalog/spec.md`;
  reference-data delta:
  `openspec/changes/archive/2026-12-28-add-reference-data-management/specs/product-catalog/spec.md`;
  effective-dates/promotion/audit delta:
  `openspec/changes/archive/2026-12-21-add-catalog-effective-dates-and-promotion/specs/product-catalog/spec.md`;
  archetype-declaration delta:
  `openspec/changes/archive/2026-12-28-add-archetype-registry/specs/product-catalog/spec.md`
- Change: `openspec/changes/archive/2026-12-06-add-product-catalog/` (proposal, design, tasks,
  `factory/threat-model.md`);
  `openspec/changes/archive/2026-12-28-add-reference-data-management/` (proposal, design, tasks,
  `factory/threat-model.md`);
  `openspec/changes/archive/2026-12-23-allow-retired-versions-for-lifecycle-orders/` (the
  lifecycle-demo seed spec + the per-state reference rule, spec text only);
  `openspec/changes/archive/2026-12-28-add-archetype-registry/` (the archetype + modifier
  declaration, proposal/design/tasks/threat model)
- ADRs: `docs/adr/0021-reference-data-registry-per-component-tmf630.md` (the
  registry lives per component, TMF630-style),
  `docs/adr/0026-catalog-environments-and-approved-promotion.md` (environments
  and approved promotion),
  `docs/adr/0027-catalog-expiry-sweep-scheduled-retirement.md` (scheduled
  expiry retirement),
  `docs/adr/0034-archetype-and-modifier-registry-service-catalog.md`
  (the registry and guard rules),
  `docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md`
  (synchronous fail-closed validation edges, SSM endpoint parameter),
  `docs/adr/0003-per-component-m2m-publisher-identity.md` (the dedicated
  publisher identity), `docs/adr/0001-hub-boundary-publish-api.md` (the
  publish boundary this component calls)
- Architecture page: `docs/architecture/product-catalog.md`
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`;
  reference-data operations runbook:
  `docs/runbooks/reference-data-operations.md`;
  promotion and expiry runbook:
  `docs/runbooks/catalog-promotion-and-expiry.md`;
  archetype-registry operations runbook:
  `docs/runbooks/archetype-registry-operations.md`
- Demo notes: `docs/demo/add-product-catalog.md`,
  `docs/demo/allow-retired-versions-for-lifecycle-orders.md`,
  `docs/demo/add-reference-data-management.md`,
  `docs/demo/add-catalog-effective-dates-and-promotion.md`,
  `docs/demo/add-archetype-registry.md`