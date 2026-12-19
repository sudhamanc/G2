# `services/service-catalog` — the service catalog component

The Galaxy service-catalog component (change `add-service-catalog`, change 2 of
the order-walking-skeleton initiative): TMF633 v5 service specifications
(CFS/RFS) with versioning and an enforced lifecycle, versioned decomposition
rules that map a product specification version to those services, and
versioned, data-defined fulfillment patterns with a side-effect-free dry run
and content-hash-gated publication. It is the second component to publish
events and the first to call another component (product-catalog). Everything
downstream — service ordering (change 5) and orchestration (change 6) —
decomposes and fulfills orders from the data this component stores.

Contracts: [`contracts/openapi/service-catalog.yaml`](../../contracts/openapi/service-catalog.yaml)
(the API) and [`contracts/asyncapi/service-catalog.yaml`](../../contracts/asyncapi/service-catalog.yaml)
(the four state-change events). Specs:
[`specs/service-catalog`](../../openspec/changes/add-service-catalog/specs/service-catalog/spec.md)
and [`specs/fulfillment-patterns`](../../openspec/changes/add-service-catalog/specs/fulfillment-patterns/spec.md),
plus the reference-data delta
[`openspec/changes/add-reference-data-management/specs/service-catalog/spec.md`](../../openspec/changes/add-reference-data-management/specs/service-catalog/spec.md)
(10 requirements / 27 scenarios). Design:
[`openspec/changes/add-service-catalog/design.md`](../../openspec/changes/add-service-catalog/design.md)
and [`openspec/changes/add-reference-data-management/design.md`](../../openspec/changes/add-reference-data-management/design.md).
Pure DSL logic (models, validator, expander, evaluator) lives in the shared
library [`packages/fulfillment-dsl`](../../packages/fulfillment-dsl) — this
component imports it; service-ordering and orchestration will import the same
library so preview and real plan building cannot drift (design D3).

## Resources

Operations under the base path `/tmf-api/serviceCatalogManagement/v5`,
all dispatched by the single Lambda entry point `service_catalog.router.handler`
(an unknown route gets a TMF-shaped 404 carrying the request's correlation id):

| Resource | Operations | Shape | Access |
|---|---|---|---|
| `serviceSpecification` | list / create / get / patch / delete | TMF633 v5 | reads auth-only; mutations need `serviceDesigner` |
| `serviceSpecification/{id}/fulfillmentPatternRef` | attach (PUT) / detach (DELETE) | Galaxy extension (singular sub-resource, idempotent) | `serviceDesigner` |
| `decompositionRule` | list / create / get / patch (edit, activate, retire) / delete | TMF630-style custom resource | reads auth-only; mutations need `serviceDesigner` |
| `POST /decompositionEvaluation` | evaluate the active rule for an order item | command-style **read** (no state change, no event) | auth-only |
| `fulfillmentPattern` | list / create (steps or `copyFrom`) / get / patch / delete | TMF630-style custom resource (TMF633 extension per AGENTS.md §2.1) | reads auth-only; mutations need `serviceDesigner` |
| `POST /fulfillmentPattern/{id}/dryRun` | dry-run a draft/test version against a sample order item | plan preview; writes only a hash record | `serviceDesigner` |
| `referenceData` | list / create / get / patch (incl. retirement) — **no DELETE** | Galaxy extension, TMF630 style (`add-reference-data-management`) | reads auth-only; mutations need `order-operations` or `admin` (`manageReferenceData`) |

TMF630 conventions throughout: `id`/`href`/`@type` identity fields,
`offset`/`limit` paging with `X-Total-Count`/`X-Result-Count` (collection order
is always `created_at, id`), `fields=` selection (**top-level only** — a nested
name is a 400; allow-lists are stated per resource in the contract), `PATCH`
with `application/merge-patch+json`, the TMF `Error` schema on every failure,
`Idempotency-Key` **required** on all three creations (optional on
PATCH/DELETE/attach/dry-run), `X-Correlation-Id` (`^[A-Za-z0-9._-]{1,64}$`,
otherwise a generated id is substituted and echoed) on every request and
response. Empty `offset=`/`limit=` → 400.

## Domain model

- **Service specifications** (design › D1, D10, D11): version-as-row with
  `UNIQUE(family_key, version_number)` (family key is a server-derived slug),
  typed characteristics (`valueType` ∈ `string|integer|decimal|boolean`,
  `required`, numeric `minValue ≤ maxValue`, `allowedValues`), lifecycle
  `draft → test → active → retired` (only those transitions; anything else is
  `409 StateConflict` naming `current → target`, state unchanged, no event).
  Content is editable in `draft`/`test` only; `serviceRole` is immutable in
  every state. `fulfillable` is **derived, never stored independently**: true
  iff the spec carries a pattern reference to a `published` version (the
  reference column is the single source). Attach/detach is a pointer update —
  allowed on `active` specs, publishes no event. Delete succeeds (204) only for
  `draft`/`test` with no rule target and no pattern reference; retire of an
  `active` spec targeted by an active rule is refused (409 naming the rule).
- **Decomposition rules** (ADR-0007): versioned per product specification
  version (`UNIQUE(product_spec_id, version_number)`), each with a restricted
  typed condition (`eq`/`in`/`between`, AND, ≤ 20 predicates, one per
  characteristic — never free-form code), ordered targets (`serviceRole`,
  `multiplicity` `perItem`/`perSite`, characteristic mappings) and a
  `productLinkCheck` record. Exactly **one active rule version per product
  specification version**; activating a version retires its predecessor in the
  same transaction. Lifecycle `draft → active → retired`; content edits on
  `draft` only. `POST /decompositionEvaluation` is deterministic: the same
  input always yields the same output; outcomes `MATCHED`,
  `NO_APPLICABLE_RULE`, `NO_ACTIVE_RULE` are all HTTP 200.
- **Fulfillment patterns** (ADR-0006): versioned per service specification
  *version* (a pattern belongs to one spec version id; a new spec version
  starts without a pattern — copy it with `copyFrom`). The document is the
  DSL 1.0 (`{dslVersion, steps}`), stored as canonical jsonb with a
  `content_sha256`. Lifecycle `draft → test → published → retired`;
  **publish requires a successful dry run of the exact current content hash**
  (else `409 DryRunRequired`); editing content invalidates a prior dry run;
  published/retired versions are never deleted and stay readable by id forever
  (in-flight plans keep resolving). The weak `ETag` on GET is derived from the
  content hash, so published versions are cacheable indefinitely.
- **Guard-row concurrency** (design › D9): DSQL snapshot isolation allows
  write skew, so every cross-row invariant forces a write to a shared row that
  makes concurrent violators conflict (`40001`, retried — the whole unit of
  work including reads is re-run, ≤ 5 attempts, then `503 ServiceUnavailable`
  with nothing committed):
  - **G1** — one active rule per product spec version: a
    `service_catalog_rule_head` guard row per product spec version, written on
    every activation/retirement.
  - **G2** — a spec cannot be retired/deleted while an active rule targets it
    (and vice versa): rule activation bumps every target spec's `row_version`.
  - **G3** — attach vs. pattern retire/edit, pattern create vs. spec retire:
    attach bumps the pattern row and the spec row; pattern create/delete bumps
    the owning spec row.

## Reference-data registry (`add-reference-data-management`)

The operational vocabulary for service design and fulfillment — **milestone
codes and jeopardy codes** — maintained by operations **without a code
release**. One `referenceData` resource family (Galaxy extension, TMF630
style) under the same API base; the exact mirror of the product-catalog
registry (same shared validation, same state machine, same event semantics):

- **Fixed types** (`REFERENCE_DATA_TYPES`): `milestoneCode`, `jeopardyCode`.
  An unknown or missing `type` is a TMF `400` naming the value — including a
  **cross-component type** (e.g. `reasonCode`, which product-catalog owns).
  Adding a *type* is a code change by design; entries within a type are pure
  data.
- **Entry shape** (closed create payload `{type, code, name, description,
  attributes}`): `code` matches `^[A-Za-z0-9._-]{1,128}$`, `name` ≤ 256,
  `description` ≤ 2000, `attributes` jsonb capped at 16 KB serialized (never
  filtered or indexed on). Entries always start `active`.
- **Uniqueness**: `UNIQUE (type, code)` (`uq_sc_reference_data_type_code`) —
  exact and **case-sensitive**; a duplicate pair is a TMF `409`
  `StateConflict` naming the existing entry; the same `code` under a different
  type is accepted; a retired code can never be reused.
- **No catch-all values (OM-CAT-19)**: a reserved catch-all token in `code`
  or `name` (case-insensitive after NFKC normalization, Cc/Cf stripping and
  trim — the shared [`py-common`](../../packages/py-common) validator
  `galaxy_common.reference_data`) is rejected with a TMF `400` naming the
  offending value; nothing stored, no event. Enforced at create and at patch
  (the new `name` only). Token list tunable by config only: env override
  `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` (comma-separated, read on every
  call; unset/empty → the default constant). Runbook:
  [`docs/runbooks/reference-data-operations.md`](../../docs/runbooks/reference-data-operations.md).
- **Retire-never-delete lifecycle**: `PATCH {"status": "retired"}` → `200` +
  one event (guarded update + outbox row in the same transaction); retired
  entries stay readable; **reactivation is refused** (`409 StateConflict`);
  re-applying the current status is a `200` no-op; content-only patches
  publish nothing. **No DELETE route exists** — structural
  (ADR-0021 decision 2).
- **Authorization**: mutations make one fail-closed Cedar decision
  (`manageReferenceData` on `ReferenceData`) before any work — `order-operations`
  or admin; deny → `403` + audit, VP unavailable → `503` fail closed. Reads
  are auth-only. **`serviceDesigner` alone is not sufficient** for
  reference-data mutations (the action is its own permit).
- **Idempotent creation**: `Idempotency-Key` **required** on create
  (principal-scoped; replay returns the original result; a failed command
  does not consume its key).
- **Events**: exactly one
  `galaxy.service-catalog.ReferenceDataStateChangeEvent` per successful
  create/retirement; zero on every rejection and for content edits.
- **Storage**: `service_catalog_reference_data` (migrations `0022`–`0024` —
  table + two `CREATE INDEX ASYNC` on `type`/`status`; the delivered `sc_`
  constraint naming). No cache, no projection — reads hit DSQL directly, so
  entries are visible to every reader immediately.

Demo script:
[`docs/demo/add-reference-data-management.md`](../../docs/demo/add-reference-data-management.md).

## Authentication and authorization model

**Authentication — handler-side JWT (Cognito).** Every route authenticates
before any work (required-by-default, RS256/JWKS, audience = the web client +
the service-catalog M2M client ids), so 401s keep the TMF `Error` body.

**Authorization — Cedar via Verified Permissions, fail closed.** Every
mutation and the dry run (a "mutation" for authz: it writes a dry-run record)
makes one fail-closed `IsAuthorized` decision for the action
`manageServiceCatalog` before any work: deny → TMF `403` + `denied` audit
entry; policy service unavailable → `503 PolicyServiceUnavailable` (never
allow). The permit lives in the existing `GalaxyIdentity` policy store
(`name/serviceDesignerManageServiceCatalog`, created by this change's stack):
`principal is User` with the **`serviceDesigner`** role (seeded as a Cognito
group + an `identity_role` row); the delivered `adminFullAccess` blanket permit
covers admins. **`catalogManager` alone is not sufficient.** Reads and
`evaluate` are auth-only. The publish binding
(`name/serviceCatalogPublishBinding`) pins the component's dedicated M2M
client to `sourceComponent == "service-catalog"` (ADR-0003) — the same client
claiming any other source is rejected 403 at the hub boundary.

## Events

Four event types (CloudEvents 1.0, `source = urn:galaxy:service-catalog`,
`correlationid` extension = the acting request's, **no `orderid`**), written to
`service_catalog_outbox` in the **same DSQL transaction** as the state change
and published post-commit through the hub publish boundary with the
component's dedicated M2M client (secret read at run time, cached 55 min per
warm environment). Publication is at-least-once: a publish failure is absorbed
(the response is unaffected, a `PublishFailures` metric is recorded) and the
hub outbox sweeper republishes via the `GALAXY_OUTBOX_TABLES` registry.
Consumers dedupe on `eventId`.

| `type` | Subject | Fires on |
|---|---|---|
| `galaxy.service-catalog.ServiceSpecificationStateChangeEvent` | spec version id | each spec lifecycle transition |
| `galaxy.service-catalog.DecompositionRuleStateChangeEvent` | rule version id | rule activation/retirement — **two** events when activation retires a predecessor |
| `galaxy.service-catalog.FulfillmentPatternStateChangeEvent` | pattern version id | each pattern lifecycle transition |
| `galaxy.service-catalog.ReferenceDataStateChangeEvent` | entry id | each successful reference-data **create** (status `active`) and **retirement** (status `retired`) — payload `data.event.referenceData = {id, type, code, name, status}` |

Creation (of specs, rules and patterns), attach/detach, dry run, reference-data
content edits and rejected transitions publish **nothing**.

## Data model and migrations

Eight tables in the shared DSQL cluster (Foundation stack), all owned by
`service-catalog`, all `service_catalog_`-prefixed (design › Data model):

| Table | Contents |
|---|---|
| `service_catalog_spec` | one row per spec version; `UNIQUE(family_key, version_number)`; `fulfillment_pattern_id` (the single `fulfillable` source); `row_version` OCC guard |
| `service_catalog_characteristic` | typed definition columns; `allowed_values` jsonb (never filtered on) |
| `service_catalog_pattern` | canonical `content` jsonb + promoted `spec_id`, `version_number`, `lifecycle_status`, `content_sha256`; `UNIQUE(spec_id, version_number)` |
| `service_catalog_dry_run` | one row per (pattern, hash) that dry-ran successfully; upsert + prune to the 3 most recent per pattern (TM-SC-4); deleted with the pattern |
| `service_catalog_rule` | rule document jsonb + promoted `product_spec_id`, `version_number`, `lifecycle_status` |
| `service_catalog_rule_target` | typed target rows (declared order = evaluation order) so "who references this spec" is an indexed query |
| `service_catalog_rule_head` | **guard row** (D9a): one per product spec version, `active_rule_id` |
| `service_catalog_reference_data` | the reference-data registry (`add-reference-data-management`): `type`/`status` text + CHECK enums, `UNIQUE (type, code)` (`uq_sc_reference_data_type_code`), `attributes` jsonb (never filtered on), `created_by` (caller `sub`) + timestamps |
| `service_catalog_outbox` | py-common `OUTBOX_DDL` renamed (parity unit test proves the derivation) |

No FKs between tables (DSQL: enforced in the transaction); enums are `text` +
`CHECK`; every filtered/sorted column is typed and indexed with
`CREATE INDEX ASYNC` (16 index files in `migrations/` 0008–0024 — `0023`/
`0024` are the reference-data `type`/`status` indexes — plus the outbox
`published_at` index in `outbox/0002`). `migrations/0001..0024` and
`outbox/0001..0002` hold one DDL statement per file, applied by the
`Galaxy-dev-ServiceCatalog` stack's migration custom resource (byte-identical
bundled copies, parity enforced by a unit test; re-deploys are no-ops). No new
DynamoDB tables: idempotency uses the shared `galaxy-idempotency` table
(handlers `service-catalog.createSpec` / `.createRule` / `.createPattern` and
`referenceData.create` required; `.patch*`/`.delete*`/`.attach`/`.dryRun`
optional).

**Seed content** (idempotent seed custom resource, deterministic UUIDv5 ids,
no outbox rows, inserted directly in final state): CFS **Managed SD-WAN Site**
(characteristic `bandwidthMbps` integer required 10–1000) `active`; RFS
**Edge Activation** `active`; the Act-1 pattern v1 `published` with a matching
dry-run record, attached to the CFS (fulfillable). No rule is seeded — it
needs a product spec id from product-catalog (the demo script creates it).

## Integration seams

- **product-catalog (outbound read, ADR-0005):** rule save/activate performs
  ≤ 1 GET (`GALAXY_PRODUCT_CATALOG_URL`, fixed stack output — never derived
  from request data) with the **caller's bearer forwarded** plus correlation
  headers; stdlib `http.client`, 1 s connect / 3 s total, no retry, no
  redirects, ≤ 1 MiB. The product spec id must be a canonical UUID (a non-UUID
  is rejected `400 UnknownReference` **without** an upstream call). Mapping:
  404 → `400 UnknownReference`; 5xx/timeout/3xx/401/403/malformed → `503
  UpstreamUnavailable` (the token is never logged, never in an error body).
  Product-spec **state** is checked point-in-time at activation (`test`/
  `active`); a rule may be saved for a version in any state. A target not
  named in the product spec's `serviceLinks` is accepted and recorded as
  `productLinkCheck: notLinked` (board m-0107/m-0137: links are informational
  until a spec says otherwise).
- **Known systems (design › D6):** call-step `system` values are names
  validated against the `KnownSystems` provider interface
  (`known_systems.py`). The only implementation today is `ConfigKnownSystems`,
  reading `GALAXY_KNOWN_SYSTEMS` (default `cosmos,oso,nrm,cpq`; stack-level,
  non-secret). Change 7 (integration-hub) swaps in a registry-backed
  implementation without touching validation code or the contract. Mapping ids
  and operations are opaque strings.
- **Event hub** (`services/event-hub`, consumed as-is): publish boundary
  (ADR-0001) + the additive `GALAXY_OUTBOX_TABLES` registry entry
  (`service_catalog_outbox`).
- **No external-system integration otherwise** — no simulators, no callbacks,
  no SSRF surface (the only outbound calls are the fixed product-catalog URL
  and the fixed hub publish URL).

## Error model

| Failure | Status | `reason` |
|---|---|---|
| Missing / invalid / expired token, wrong audience | 401 | `MissingToken`, `InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience` |
| Cedar deny on a mutation or dry run (no `serviceDesigner`; reference data: no `order-operations`/`admin`) | 403 | `Forbidden` (+ `denied` audit) |
| VP unavailable on a mutation | 503 | `PolicyServiceUnavailable` (fail closed; reads unaffected) |
| Unknown or non-UUID id | 404 | `NotFound` |
| Malformed JSON/params, unknown/immutable key, nested/unknown `fields=`, empty `offset=`/`limit=`, supplied `lifecycleStatus` on create, bad characteristic definition, oversize body | 400 | `InvalidInput` — `message` names the offending field/key |
| Reference-data: unknown/missing or cross-component `type`, reserved catch-all `code`/`name` (case-insensitive, create or patch), empty/oversized `code`/`name`, `description` > 2000, serialized `attributes` > 16 KB, `code` outside `^[A-Za-z0-9._-]{1,128}$`, create carrying `status`, immutable `type`/`code` on patch | 400 | `InvalidInput` — `message` names the offending value/key (OM-CAT-19) |
| Creation without `Idempotency-Key` | 400 | `MissingIdempotencyKey` |
| DSL validator failure | 400 | `InvalidPattern` + `errors[]` (`stepId`, `field`, `code` — the six-phase catalogue in the [DSL README](../../packages/fulfillment-dsl/README.md)) |
| Dry-run sample invalid (empty sites with fan-out, duplicate/oversize site ids, > 500 items) | 400 | `InvalidSample` |
| Predicate or mapping not valid against declared characteristics | 400 | `InvalidCondition` / `InvalidMapping` — names the characteristic |
| Product spec version / service spec / pattern / `copyFrom` not found | 400 | `UnknownReference` — names the id |
| Rule target not `active` / product spec version not `test`/`active` at activation | 400 | `ReferenceNotActive` — names id and state |
| Target role ≠ spec role or ≠ product link role | 400 | `RoleMismatch` |
| Attach: pattern not `published` or belongs to another spec | 400 | `InvalidPatternReference` — names both |
| Invalid transition, active/published immutability, referenced retire/delete, attach to non-active spec, pattern on retired spec | 409 | `StateConflict` — names the referrer where applicable |
| Reference-data: duplicate `(type, code)` on create (irrespective of status) / reactivation of a retired entry | 409 | `StateConflict` — the duplicate names the existing entry; state unchanged, no event |
| Publish without a dry run of the current content hash | 409 | `DryRunRequired` |
| Explicit `version` already exists in the family | 409 | `AlreadyProcessed` |
| OCC retries exhausted / DSQL unavailable | 503 | `ServiceUnavailable` |
| Concurrent duplicate idempotent command | 503 | `CommandInProgress` |
| product-catalog 5xx/timeout/transport/401/403/3xx/malformed | 503 | `UpstreamUnavailable` |
| Any unexpected failure | 500 | `InternalServerError` — contained, no internal detail |

Validation always precedes mutation, and a committed mutation always returns
2xx. A hub publish failure is **not** an API error — it is absorbed
post-commit and recovered by the sweeper.

## Configuration

Environment variables (set by the `Galaxy-dev-ServiceCatalog` stack; no SSM
parameters, no secret values in config):

| Variable | Purpose |
|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | DSQL connection (user `admin`, IAM token) |
| `GALAXY_VP_POLICY_STORE_ID` | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | JWT verification (audience = web client + service-catalog M2M client) |
| `IDEMPOTENCY_TABLE_NAME` | shared idempotency table (DynamoDB) |
| `GALAXY_HUB_PUBLISH_URL` | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | client-credentials token exchange |
| `GALAXY_PRODUCT_CATALOG_URL` | the fixed product-catalog API base (ProductCatalog stack output) |
| `GALAXY_PRODUCT_CATALOG_TIMEOUT_SECONDS` | upstream read timeout (default `3`; connect fixed 1 s) |
| `GALAXY_KNOWN_SYSTEMS` | known-system ids for call steps (default `cosmos,oso,nrm,cpq`) |
| `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` | **optional** comma-separated override of the reserved catch-all list (read on every validation call; unset/empty → the py-common default constant). Tuning it is a config change, never a code release — see the [runbook](../../docs/runbooks/reference-data-operations.md) |
| `GALAXY_POLICY_FORCE_FAIL` | **test-only** fail-closed toggle — never set by the stack |

Limits (`MAX_STEPS=200`, pattern body ≤ 256 KB, `MAX_EXPANDED_ITEMS=500`,
`MAX_SITES=100`, general body ≤ 64 KB) are code constants stated by the
contract — not runtime-configurable.

Secrets: `galaxy/dev/service-catalog/m2m-client-secret` (Secrets Manager
only; the value is never logged, cached or returned). The caller's bearer
forwarded to product-catalog is held in memory for the request and excluded
from logs by the redaction filter.

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv run pytest -q                          # unit tests (575 passing — no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Or from the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). Contract tests (Schemathesis against the OpenAPI contract), the
concurrency suite (CT-1..CT-7) and the real-AWS integration suite
(`tests/integration/test_service_catalog_dev.py`, run after the deploy) are
delivered — see
`openspec/changes/add-reference-data-management/factory/test-report.md`.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3g, §5).
Demo notes: `docs/demo/add-service-catalog.md`.

## Links

- Contracts: `contracts/openapi/service-catalog.yaml`,
  `contracts/asyncapi/service-catalog.yaml`
- Specs: `openspec/changes/add-service-catalog/specs/service-catalog/spec.md`,
  `openspec/changes/add-service-catalog/specs/fulfillment-patterns/spec.md`;
  reference-data delta:
  `openspec/changes/add-reference-data-management/specs/service-catalog/spec.md`
- Change: `openspec/changes/add-service-catalog/` (proposal, design, tasks,
  `factory/threat-model.md`);
  `openspec/changes/add-reference-data-management/` (proposal, design, tasks,
  `factory/threat-model.md`)
- ADRs: `docs/adr/0021-reference-data-registry-per-component-tmf630.md` (the
  registry lives per component, TMF630-style),
  `docs/adr/0005-catalog-to-catalog-reads-forward-caller-token.md`
  (product-catalog reads), `docs/adr/0006-fulfillment-pattern-dsl-versioned-data-contract.md`
  (the DSL contract), `docs/adr/0007-decomposition-rule-conditions-restricted-predicates.md`
  (rule conditions); plus the platform ADRs 0001/0003/0004 (publish boundary,
  M2M identity, identities stack)
- Shared library: `packages/fulfillment-dsl` (`galaxy_fulfillment_dsl`);
  shared reference-data validator: `packages/py-common`
  (`galaxy_common.reference_data`)
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`;
  reference-data operations runbook:
  `docs/runbooks/reference-data-operations.md`
- Demo notes: `docs/demo/add-service-catalog.md`,
  `docs/demo/add-reference-data-management.md`