# `services/service-catalog` — the service catalog component

The Galaxy service-catalog component (change `add-service-catalog`, change 2 of
the order-walking-skeleton initiative): TMF633 v5 service specifications
(CFS/RFS) with versioning and an enforced lifecycle, versioned decomposition
rules that map a product specification version to those services, and
versioned, data-defined fulfillment patterns with a side-effect-free dry run
and content-hash-gated publication — plus effective dates, environments,
approved promotions with rollback and an immutable configuration-audit trail
(change `add-catalog-effective-dates-and-promotion`; see
[Effective dates, environments and promotions](#effective-dates-environments-and-promotions-add-catalog-effective-dates-and-promotion)),
and the **archetype and modifier registry** with modifier-aware pattern
resolution and a configurable soft-PONR milestone (change
`add-archetype-registry`; see
[Archetype and modifier registry](#archetype-and-modifier-registry-add-archetype-registry)).
It is the second component to publish
events and the first to call another component (product-catalog). Everything
downstream — service ordering (change 5) and orchestration (change 6) —
decomposes and fulfills orders from the data this component stores.

Contracts: [`contracts/openapi/service-catalog.yaml`](../../contracts/openapi/service-catalog.yaml)
(the API, 1.2.0) and [`contracts/asyncapi/service-catalog.yaml`](../../contracts/asyncapi/service-catalog.yaml)
(the state-change events, 1.1.0). Specs:
[`specs/service-catalog`](../../openspec/changes/archive/2026-12-06-add-service-catalog/specs/service-catalog/spec.md)
and [`specs/fulfillment-patterns`](../../openspec/changes/archive/2026-12-06-add-service-catalog/specs/fulfillment-patterns/spec.md),
plus the reference-data delta
[`openspec/changes/archive/2026-12-28-add-reference-data-management/specs/service-catalog/spec.md`](../../openspec/changes/archive/2026-12-28-add-reference-data-management/specs/service-catalog/spec.md)
(10 requirements / 27 scenarios). Design:
[`openspec/changes/archive/2026-12-06-add-service-catalog/design.md`](../../openspec/changes/archive/2026-12-06-add-service-catalog/design.md)
and [`openspec/changes/archive/2026-12-28-add-reference-data-management/design.md`](../../openspec/changes/archive/2026-12-28-add-reference-data-management/design.md).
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
| `archetype` | list / create / get / patch (content edit, retirement) — **no DELETE** | Galaxy extension, TMF630 style (`add-archetype-registry`) | reads auth-only; mutations need `serviceDesigner` (`manageArchetypeRegistry`) |
| `modifier` | list / create / get / patch (content, value domain, retirement) — **no DELETE** | Galaxy extension, TMF630 style (`add-archetype-registry`) | reads auth-only; mutations need `serviceDesigner` (`manageArchetypeRegistry`) |
| `archetypeResolution` | `GET` only — read-only resolution query (`?productSpecificationVersionId=<uuid>`) | Galaxy extension, TMF630 style (`add-archetype-registry`) | auth-only (no Cedar call, no `Idempotency-Key`) |
| `promotionRequest` | list / create / get + `POST .../{id}/approve` / `reject` / `cancel` / `rollback` — sources are spec **or** decomposition-rule versions (`sourceType`) | Galaxy extension, TMF630 style (`add-catalog-effective-dates-and-promotion`) | reads auth-only; create/cancel need `serviceDesigner` (`manageServiceCatalog`, dev context); approve/reject admin-only (`approveCatalogPromotion` — **no permit policy**, admin rides the `adminFullAccess` blanket); rollback needs `serviceDesigner` (`rollbackCatalogPromotion`) |
| `auditRecord` | list / get — **read-only** (any write method → 405 `MethodNotAllowed`) | Galaxy extension, TMF630 style (`add-catalog-effective-dates-and-promotion`) | reads auth-only |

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
  specification version per environment**; activating a version retires its
  predecessor in the same transaction. Lifecycle `draft → active → retired`; content edits on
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
  - **G1** — one active rule per product spec version **per environment**: a
    `service_catalog_rule_head` guard row per `(product_spec_id, environment)`, written on every activation/retirement.
  - **G2** — a spec cannot be retired/deleted while an active rule targets it
    (and vice versa): rule activation bumps every target spec's `row_version`.
  - **G3** — attach vs. pattern retire/edit, pattern create vs. spec retire:
    attach bumps the pattern row and the spec row; pattern create/delete bumps
    the owning spec row.

## Capability-target call steps (`add-capability-registry`)

The fulfillment-pattern DSL 1.0 `callSystem` step gains an **additive
capability-target form** (`capability` matching `^[a-z][A-Za-z0-9]{0,63}$`,
optional `mappingId`/`parameters`, and no `system`, `operation`,
`completionMode` or `pollInterval`) alongside the unchanged delivered
system-target form (ADR-0036, contract 1.2.0). **No service-catalog source
changed** — pattern save, publish and dry run already call the shared
`galaxy_fulfillment_dsl` validator/expander, which now understand both target
forms.

- **Save / publish / dry-run validate syntax and target exclusivity only.**
  `POST /fulfillmentPattern`, content `PATCH`, the lifecycle transitions and
  `POST /fulfillmentPattern/{id}/dryRun` call the shared validator:
  - an invalid capability name (`ActivateService`, `activate_service`) is
    `400 InvalidPattern` with `errors[]` naming the step and
    `field: capability` (`InvalidStep`);
  - a `capability` declared alongside `system`, `operation`, `completionMode`
    or `pollInterval` is `400 InvalidPattern` with one `ConflictingTarget`
    issue per conflicting field (naming the step and the field);
  - a `callSystem` step declaring neither target form is `400 InvalidPattern`
    with `MissingField` naming `system`, `operation` and `completionMode`;
  - **an unregistered capability is accepted at save, `test` movement, dry run
    and publish — save and dry run make NO integration-hub call and never
    check capability-registry membership.** Registry membership is validated
    at routing resolution when the orchestration plan item is created (an
    unregistered capability is then `400 UnknownCapability` on the sync plan
    build, or a logged + acknowledged rejection on the async path). This keeps
    pattern authoring decoupled from registry state.
- **Dry run previews capability steps unresolved.** A capability-target step
  appears in the plan preview carrying `capability` only — no `adapterId`,
  `routingRuleId`, `system`, `operation`, `completionMode` or `pollInterval`
  — even when a matching routing rule exists in the hub (the dry run never
  calls the hub and stays pure/side-effect-free). `PlanPreviewItem.capability`
  is the additive contract field.
- **Backward compatible.** `dslVersion` stays `1.0` (`dslVersion` `1.1` is
  rejected `400 InvalidPattern` naming `dslVersion`); existing system-targeted
  patterns read and dry-run unchanged, with the delivered canonical shape and
  golden content hash unchanged; no re-publication or rebuild is needed.
- **Contract (`contracts/openapi/service-catalog.yaml` 1.2.0):**
  `CallSystemStep` documents the two exclusive target forms (the `allOf`
  composition keeps the delivered shape; exclusivity/completeness are enforced
  by the shared validator), `PlanPreviewItem` gains optional `capability`
  (`^[a-z][A-Za-z0-9]{0,63}$`), `PatternValidationError.code` gains
  `ConflictingTarget`, and `info.description` states syntax-only save
  validation and the unresolved dry-run preview.

Tests: `services/service-catalog/tests/test_patterns.py` and
`test_api_patterns.py` cover the capability-target scenarios.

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

## Effective dates, environments and promotions (`add-catalog-effective-dates-and-promotion`)

The service-catalog mirror of the product-catalog governance surface (same
design, ADRs 0026/0027, runbook and demo script — see
[`docs/runbooks/catalog-promotion-and-expiry.md`](../../docs/runbooks/catalog-promotion-and-expiry.md)
and
[`docs/demo/add-catalog-effective-dates-and-promotion.md`](../../docs/demo/add-catalog-effective-dates-and-promotion.md)):

- **Effective dates** on **specification versions** only (rules carry no
  effective dates — they inherit effective behavior through promotion):
  optional `validFrom`/`validTo`, patchable only while `draft`/`test` (409
  `StateConflict` on `active`/`retired`), `validTo <= validFrom` → `400`.
  The `test → active` transition before `validFrom` → `409 NotYetEffective`
  naming the date, no event.
- **Expiry sweep:** `service_catalog.sweep.handler` on the same schedule
  (stack context `expirySweepIntervalMinutes`, default 15 minutes), retiring
  expired `active` specs with exactly one retirement + one
  `ServiceSpecificationStateChangeEvent` per version — **plus the
  reference-guard**: a candidate is **skipped** (counted `ExpirySweepSkipped`)
  when an **active decomposition rule in the same environment** targets it
  (a dev rule does not guard a `test` spec).
- **Environments** on specs **and** decomposition rules: assigned at creation
  (default `dev`), immutable (`400` on patch), filterable on both
  collections. Direct authoring is **dev-only** via the `has`-guarded
  fail-closed forbid `serviceCatalogDevOnlyAuthoringForbid` (non-dev → `403
  Forbidden`); `test`/`prod` are promotion-only. Spec uniqueness is per
  `(family_key, environment, version_number)`; rule uniqueness per
  `(product_spec_id, environment, version_number)`. Fulfillment patterns are
  **not** environment-scoped (pattern promotion is deferred — their mutations
  carry the `"dev"` context constant).
- **Decomposition resolution is environment-aware:** evaluate / rule-head
  resolution picks the **highest-environment active rule** for a product spec
  version (`prod` > `test` > `dev`) — dev-only behavior is preserved
  bit-for-bit until the first promotion. The rule-head guard row is keyed
  `(product_spec_id, environment)` (migrations `0044`–`0047` copy-swap).
- **Promotion requests** (`promotionRequest`): the product-catalog mirror
  with a **`sourceType` discriminator** (`specification` |
  `decompositionRule`) on the create payload and list filters. Same state
  machine (`pendingApproval → promoted | rejected | cancelled | rolledBack`),
  same guards (active source 409 `StateConflict`, next-environment 400,
  one-pending-per-family 409 `PendingPromotionExists`, requester-only
  cancel, admin-only approve/reject with `SelfApprovalDisallowed` /
  `NotYetEffective` / `SourceExpired` / `NotPendingApproval` 409s,
  most-recent-only rollback with `NotMostRecentPromotion` /
  `AlreadyRolledBack` and the TM-03 0-rows pin). Spec apply copies
  characteristics verbatim and the `fulfillment_pattern_id` pointer verbatim
  (pattern content is global). **Rule apply** copies the rule row plus its
  ordered target rows (target order preserved) and upserts the rule head for
  the target environment; the applied rule is `active` and the target
  environment's active rule is retired as the rollback point.
- **Audit trail** (`auditRecord`, read-only, `405` on every write method):
  entity types `serviceSpecification`, `decompositionRule`,
  `promotionRequest`; same action vocabulary, filters, paging and auth-only
  read model as product-catalog.
- **Storage:** `service_catalog_promotion_request` (with `source_type`),
  `service_catalog_promotion_family_guard` and
  `service_catalog_audit_record` (migrations `0025`–`0054` — environment /
  effective-date columns and uniqueness re-keys on specs and rules, the
  rule-head copy-swap, the three new tables and their async indexes).

## Archetype and modifier registry (`add-archetype-registry`)

The fulfillment vocabulary the product catalog declares against: the six
**archetypes** (standardized fulfillment models), the eight **modifier**
definitions they apply, and the read-only **resolution** that turns a product
specification version's declaration into a published fulfillment pattern and an
effective soft point-of-no-return (PONR) milestone. Defined by ADRs
[`0034`](../../docs/adr/0034-archetype-and-modifier-registry-service-catalog.md)
and
[`0035`](../../docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md);
runbook
[`docs/runbooks/archetype-registry-operations.md`](../../docs/runbooks/archetype-registry-operations.md);
demo script
[`docs/demo/add-archetype-registry.md`](../../docs/demo/add-archetype-registry.md).

- **`archetype`** — a closed, TMF630-style definition: `code`
  (`^[a-z][a-z0-9-]{0,63}$`, unique, immutable), `name`, optional
  `description`, `status` (`active`/`retired`), `pattern` (a `published`
  fulfillment-pattern version reference), `ponrMilestone` (the default soft-PONR
  milestone **name**), `applicableModifiers` (1..20 unique active modifier
  codes) and optional `patternVariants` (≤ 20 modifier-conditioned variants,
  each a non-empty conjunction `condition[]{modifier,value}` + `pattern` +
  optional `ponrMilestone` override). `GET /archetype` filters by `status` and
  `code` (exact, combinable) with `offset`/`limit`, `fields=` and
  `X-Total-Count`/`X-Result-Count` (filtered total).
- **`modifier`** — a closed definition: `code` (`^[a-z][A-Za-z0-9]{0,63}$`,
  unique, immutable), `name`, optional `description`, `effect` (mandatory),
  `valueType` (`enumerated` or `integer`, immutable), and either `allowedValues`
  (1..50 unique) or integer `minimum`/`maximum` (`minimum <= maximum`). Every
  definition starts `active`; `status` is reached only through `PATCH`.
- **Validation at save time (create and every guarded edit; nothing is stored
  on failure):** every referenced base/variant pattern exists and is
  `published` and carries exactly one `ponr: true` step with a non-empty
  `name`; the default `ponrMilestone` equals the base pattern's PONR step name
  and each variant's effective milestone (override else default) equals its
  pattern's PONR step name; every `applicableModifiers` code exists and is
  `active`; every variant condition is non-empty, names only applicable
  `enumerated` modifiers with allowed values (integer modifiers cannot appear
  in a condition), and the conditions are pairwise disjoint; a pattern
  referenced as base or variant by an active archetype is **reserved** and
  cannot be referenced by another active archetype. Errors are TMF `400`
  naming the pattern, step, milestone, modifier, value, variant or other
  archetype.
- **Cannot be done — `DELETE` does not exist.** retire-never-delete is
  structural: `/archetype[/{id}]` and `/modifier[/{id}]` have no `DELETE`
  route or statement, and any other method/shape answers the delivered TMF
  `404`. `active → retired` (`PATCH {"status": "retired"}`) is the only
  deactivation: `200` + exactly one state-change event in the same
  transaction. Reactivation (`retired → active`) is `409 StateConflict`,
  state unchanged, no event; re-applying the current status is a `200` no-op
  (content edits still apply, no event); content edits are audited with
  prior/new values and publish nothing. Definitions carry no environment, no
  versioning and no promotion; edits take effect for later resolutions
  immediately.
- **Guards that protect active declarations (fail closed):** an archetype edit
  touching `applicableModifiers`, `ponrMilestone`, `pattern` or
  `patternVariants`, an archetype retirement, a modifier value-domain edit
  (`allowedValues`, `minimum`, `maximum`) and a modifier retirement re-read
  product-catalog's active product-specification collection
  (`lifecycleStatus=active`, **all environments**) immediately before the
  write transaction; any declaration that would become invalid is refused
  with `409 StateConflict` naming the active specification version (or a local
  guard: a modifier listed in an active archetype's `applicableModifiers` —
  naming the archetype; an `allowedValues` edit that would invalidate an
  active archetype's variant condition — naming the archetype). Content-only
  edits (`name`, `description`, and `effect` on a modifier) skip the peer
  read. An unreachable product catalog is `503 UpstreamUnavailable` naming
  product-catalog, nothing stored, audited or published.
- **Shared guard row (write-skew serialization):** every transaction that
  creates, edits or retires an archetype or modifier, and the `published →
  retired` pattern update, upserts the single `service_catalog_registry_guard`
  row (`guard_key = 'archetype-registry'`, migration `0066`) first, inside the
  OCC-retried `db.transaction`; local validation rules re-run on the retry
  against the winner's committed state and return a clean `400`/`409` naming
  it. OCC retries exhausted → `503 ServiceUnavailable`, nothing stored.
- **Resolution — read-only `GET /archetypeResolution?productSpecificationVersionId=<uuid>`:**
  authenticates only (no Cedar, no `Idempotency-Key`), reads the product
  specification version from product-catalog with the caller's forwarded
  bearer token (one bounded GET; `404` → `404` `NotFound` naming the version;
  any other failure → `503 UpstreamUnavailable` naming product-catalog), then
  loads the archetype, its variants, the modifier definitions and the pattern
  steps locally. Returns `200 ArchetypeResolution`:
  `productSpecificationVersionId`, `archetype {id, code, name}`,
  `modifiers[]` (the stored declaration), `matchedVariant` (`ArchetypeVariant`
  or `null`), `resolvedPattern {id, href, version, lifecycleStatus: published}`
  and `ponrMilestone {name, stepId}` — the `stepId` is derived from the
  resolved pattern's single PONR-flagged named step, never stored. Rules: the
  version's declaration is revalidated against the registry (stale → `409
  StaleDeclaration` naming the modifier/value); a retired archetype → `409
  StateConflict` naming it; the variant whose condition matches every declared
  pair wins (pairwise disjointness guarantees at most one; none → the base
  pattern); deterministic for the same declaration and registry state. No
  writes, audit, outbox or events.
- **Events:** exactly one `galaxy.service-catalog.ArchetypeStateChangeEvent`
  or `ModifierStateChangeEvent` per successful **create** (status `active`)
  and **retirement** (status `retired`), written to `service_catalog_outbox`
  in the same DSQL transaction; zero on content edits, rejections, resolution
  and seeding. Payload `data.event.archetype`/`modifier` = `{id, code, name?,
  status}`, `subject` = definition id, `correlationid` extension, **no
  `orderid`**.
- **Audit:** entity types `archetype` and `modifier` (additive to
  `service_catalog_audit_record`'s CHECK); actions `created`, `updated` (with
  prior/new values) and `lifecycleTransition`; registry definitions are
  environment-less, so their audit rows are written with `environment = 'dev'`.
- **Authorization:** registry mutations make one fail-closed Cedar decision
  for the new action `manageArchetypeRegistry` (`principal is User` with
  `serviceDesigner`, or `admin` through the delivered `adminFullAccess`
  blanket); deny → `403 Forbidden`, VP outage → `503 PolicyServiceUnavailable`.
  Reads and resolution are auth-only. **`manageServiceCatalog` is unchanged**
  (service specs, decomposition rules, patterns and pattern dry runs);
  `manageReferenceData` is unchanged; `catalogManager` alone is not sufficient
  for registry mutations.
- **Storage / migrations `0055`–`0066`:** `service_catalog_archetype` (0055),
  `service_catalog_archetype_variant` (0056), `service_catalog_modifier`
  (0057), five `CREATE INDEX ASYNC` indexes (0058–0062) on `status`,
  `pattern_id` and `archetype_id` — `applicable_modifiers`, `condition` and
  `allowed_values` are jsonb evaluated in memory and never indexed;
  `service_catalog_audit_record` entity-type CHECK extension (`0063` drop,
  `0064` re-add `NOT VALID`, `0065` `ALTER TABLE ASYNC … VALIDATE CONSTRAINT`);
  `service_catalog_registry_guard` (0066). `service_catalog_outbox` is reused
  with no DDL change.

**Seed catalogue** (idempotent seed, deterministic UUIDv5 ids, inserted in
final state with no outbox or audit rows): six `active` archetypes, eight
`active` modifier definitions and seven new `published` patterns attached to
the seeded CFS `Managed SD-WAN Site` as versions 2..8 (each with a matching
`service_catalog_dry_run` row and exactly one named PONR step).

| Archetype code | Name | Default `ponrMilestone` | Applicable modifiers | Variants |
|---|---|---|---|---|
| `shared-connectivity` | Shared Connectivity | `Service activated` | siteBound, equipmentOwnership, delivery, billingModel, install, highAvailability | none |
| `dedicated-connectivity` | Dedicated Connectivity | `Handoff complete` | siteBound, delivery, buildRequired, billingModel, install, highAvailability | none |
| `managed-hardware-service` | Managed Hardware + Service | `Service activated` | **all eight** | `buildRequired=yes` → construction pattern (`Construction complete`) |
| `unified-communications` | Unified Communications | `Numbers activated` | siteBound, equipmentOwnership, delivery, billingModel, install, highAvailability, quantitySeat | none |
| `pure-service` | Pure Service | `Service activated` | billingModel, quantitySeat, highAvailability | none |
| `professional-services` | Professional Services | `Acceptance signed` | siteBound, billingModel, quantitySeat | none |

| Modifier code | Name | `valueType` | Domain |
|---|---|---|---|
| `siteBound` | Site-bound | enumerated | `yes`, `no` |
| `equipmentOwnership` | Equipment ownership | enumerated | `rental`, `byo`, `purchase` |
| `delivery` | Delivery | enumerated | `onNet`, `offNet`, `partner`, `external` |
| `buildRequired` | Build required | enumerated | `yes`, `no` |
| `billingModel` | Billing model | enumerated | `flatRecurring`, `tiered`, `perSeat`, `usage`, `oneTime`, `milestone` |
| `install` | Install | enumerated | `self`, `pro`, `takeover`, `none` |
| `highAvailability` | High availability | enumerated | `yes`, `no` |
| `quantitySeat` | Quantity / seat | integer | `1`–`10000` (no `allowedValues`) |

Seeded patterns (versions 2–8 under the seeded CFS): Shared Connectivity v2
(PONR `Service activated`), Dedicated Connectivity v3 (`Handoff complete`),
Managed Hardware + Service v4 (`Service activated`), Unified Communications v5
(`Numbers activated`), Pure Service v6 (`Service activated`), Professional
Services v7 (`Acceptance signed`), and the construction variant
`Managed Hardware + Service - Construction` v8 (`Construction complete`).

## Authentication and authorization model

**Authentication — handler-side JWT (Cognito).** Every route authenticates
before any work (required-by-default, RS256/JWKS, audience = the web client +
the service-catalog M2M client ids), so 401s keep the TMF `Error` body.

**Authorization — Cedar via Verified Permissions, fail closed.** Every
mutation of service specifications, decomposition rules and fulfillment
patterns, and the pattern dry run (a "mutation" for authz: it writes a dry-run
record) makes one fail-closed `IsAuthorized` decision for the action
`manageServiceCatalog` before any work: deny → TMF `403` + `denied` audit
entry; policy service unavailable → `503 PolicyServiceUnavailable` (never
allow). The permit lives in the existing `GalaxyIdentity` policy store
(`name/serviceDesignerManageServiceCatalog`, created by this change's stack):
`principal is User` with the **`serviceDesigner`** role (seeded as a Cognito
group + an `identity_role` row); the delivered `adminFullAccess` blanket permit
covers admins. **`catalogManager` alone is not sufficient.** Reads and
`evaluate` are auth-only.

Registry mutations (`POST`/`PATCH` on `/archetype` and `/modifier`) make one
fail-closed decision for the **separate** action `manageArchetypeRegistry`
(permit `name/serviceCatalogManageArchetypeRegistry` in the same policy store,
`principal is User` with `serviceDesigner`; admin via the same blanket): deny
→ `403 Forbidden`, VP unavailable → `503 PolicyServiceUnavailable`. Definitions
are environment-less, so no dev-only authoring forbid attaches to this action.
Registry reads and `archetypeResolution` are auth-only. The publish binding
(`name/serviceCatalogPublishBinding`) pins the component's dedicated M2M
client to `sourceComponent == "service-catalog"` (ADR-0003) — the same client
claiming any other source is rejected 403 at the hub boundary.

## Events

Seven event types (CloudEvents 1.0, `source = urn:galaxy:service-catalog`,
`correlationid` extension = the acting request's, **no `orderid`**), written to
`service_catalog_outbox` in the **same DSQL transaction** as the state change
and published post-commit through the hub publish boundary with the
component's dedicated M2M client (secret read at run time, cached 55 min per
warm environment). Publication is at-least-once: a publish failure is absorbed
(the response is unaffected, a `PublishFailures` metric is recorded) and the
hub outbox sweeper republishes via the `GALAXY_OUTBOX_TABLES` registry.
Consumers dedupe on `eventId` (== the outbox row id == `data.eventId`). The two
registry events are declared in `contracts/asyncapi/service-catalog.yaml`
1.1.0; the promotion event (subject = the promotion request id) fires on every
promotion state change.

| `type` | Subject | Fires on |
|---|---|---|
| `galaxy.service-catalog.ServiceSpecificationStateChangeEvent` | spec version id | each spec lifecycle transition |
| `galaxy.service-catalog.DecompositionRuleStateChangeEvent` | rule version id | rule activation/retirement — **two** events when activation retires a predecessor |
| `galaxy.service-catalog.FulfillmentPatternStateChangeEvent` | pattern version id | each pattern lifecycle transition |
| `galaxy.service-catalog.ReferenceDataStateChangeEvent` | entry id | each successful reference-data **create** (status `active`) and **retirement** (status `retired`) — payload `data.event.referenceData = {id, type, code, name, status}` |
| `galaxy.service-catalog.ArchetypeStateChangeEvent` | archetype definition id | each successful archetype **create** (status `active`) and **retirement** (status `retired`) — payload `data.event.archetype = {id, code, name?, status}` |
| `galaxy.service-catalog.ModifierStateChangeEvent` | modifier definition id | each successful modifier **create** (status `active`) and **retirement** (status `retired`) — payload `data.event.modifier = {id, code, name?, status}` |
| `galaxy.service-catalog.PromotionStateChangeEvent` | promotion request id | each promotion state change (`pendingApproval`, `promoted`, `rejected`, `cancelled`, `rolledBack`); approval emits the applied version's `ServiceSpecificationStateChangeEvent` `active` + the predecessor's `retired` — or the `DecompositionRuleStateChangeEvent` variants for `sourceType: decompositionRule` |

Creation (of specs, rules and patterns), attach/detach, dry run, reference-data
and registry **content edits**, archetype resolution, seeding and rejected
changes publish **nothing**. A pattern retirement that is refused by the
archetype guard publishes no `FulfillmentPatternStateChangeEvent` (the pattern
stays `published`).

## Data model and migrations

The shared DSQL cluster tables (Foundation stack), all owned by
`service-catalog`, all `service_catalog_`-prefixed (design › Data model) —
including the `add-catalog-effective-dates-and-promotion` and
`add-archetype-registry` additions:

| Table | Contents |
|---|---|
| `service_catalog_spec` | one row per spec version; `UNIQUE(family_key, version_number)`; `fulfillment_pattern_id` (the single `fulfillable` source); `row_version` OCC guard |
| `service_catalog_characteristic` | typed definition columns; `allowed_values` jsonb (never filtered on) |
| `service_catalog_pattern` | canonical `content` jsonb + promoted `spec_id`, `version_number`, `lifecycle_status`, `content_sha256`; `UNIQUE(spec_id, version_number)` |
| `service_catalog_dry_run` | one row per (pattern, hash) that dry-ran successfully; upsert + prune to the 3 most recent per pattern (TM-SC-4); deleted with the pattern |
| `service_catalog_rule` | rule document jsonb + promoted `product_spec_id`, `version_number`, `lifecycle_status` |
| `service_catalog_rule_target` | typed target rows (declared order = evaluation order) so "who references this spec" is an indexed query |
| `service_catalog_rule_head` | **guard row** (D9a): one per `(product_spec_id, environment)`, `active_rule_id` (the `0044`–`0047` copy-swap widened the key) |
| `service_catalog_reference_data` | the reference-data registry (`add-reference-data-management`): `type`/`status` text + CHECK enums, `UNIQUE (type, code)` (`uq_sc_reference_data_type_code`), `attributes` jsonb (never filtered on), `created_by` (caller `sub`) + timestamps |
| `service_catalog_archetype` | archetype definitions (`add-archetype-registry`, 0055): `UNIQUE(code)` (`uq_sc_archetype_code`), `status` text + CHECK `active`/`retired`, typed `pattern_id` (base pattern), `ponr_milestone`, `applicable_modifiers` jsonb (never filtered on), `created_by` + timestamps |
| `service_catalog_archetype_variant` | archetype variant rules (0056): `archetype_id`, `position` (`UNIQUE(archetype_id, position)`, `>= 0`), `pattern_id`, optional `ponr_milestone_override`, `condition` jsonb |
| `service_catalog_modifier` | modifier definitions (0057): `UNIQUE(code)` (`uq_sc_modifier_code`), `effect`, `value_type` CHECK `enumerated`/`integer`, `minimum`/`maximum`, `allowed_values` jsonb, `status` CHECK, `ck_sc_modifier_domain` domain CHECK |
| `service_catalog_registry_guard` | **shared guard row** (0066): `guard_key` PK (constant `archetype-registry`), `row_version` — the write-skew serializer for registry invariants |
| `service_catalog_promotion_request` | promotion requests (`add-catalog-effective-dates-and-promotion`): same shape as product-catalog's **plus** `source_type` CHECK (`specification`/`decompositionRule`) |
| `service_catalog_promotion_family_guard` | one guard row per family — the write-skew serializer |
| `service_catalog_audit_record` | the immutable audit trail (entity types `serviceSpecification`/`decompositionRule`/`promotionRequest`/`archetype`/`modifier`) |
| `service_catalog_outbox` | py-common `OUTBOX_DDL` renamed (parity unit test proves the derivation) |

No FKs between tables (DSQL: enforced in the transaction); enums are `text` +
`CHECK`; every filtered/sorted column is typed and indexed with
`CREATE INDEX ASYNC` (index files in `migrations/` 0008–0062 — `0023`/
`0024` are the reference-data `type`/`status` indexes, `0025`–`0054` are the
environment / effective-date columns, uniqueness re-keys, the rule-head
copy-swap and the promotion/audit tables, `0058`–`0062` are the archetype /
variant / modifier status and pattern-reference indexes — plus the outbox
`published_at` index in `outbox/0002`). `migrations/0001..0066` and
`outbox/0001..0002` hold one DDL statement per file, applied by the
`Galaxy-dev-ServiceCatalog` stack's migration custom resource (byte-identical
bundled copies, parity enforced by a unit test; re-deploys are no-ops). The
registry migrations are `0055`–`0066`: the three definition tables, the five
async indexes, the audit entity-type CHECK extension (`0063`–`0065`: drop,
re-add `NOT VALID`, `ALTER TABLE ASYNC … VALIDATE CONSTRAINT`) and the
`service_catalog_registry_guard` table (`0066`). No new DynamoDB tables:
idempotency uses the shared `galaxy-idempotency` table (handlers
`service-catalog.createSpec` / `.createRule` / `.createPattern`,
`referenceData.create`, `archetype.create` and `modifier.create` required;
`.patch*`/`.delete*`/`.attach`/`.dryRun`/`archetype.item`/`modifier.item`
optional).

**Seed content** (idempotent seed custom resource, deterministic UUIDv5 ids,
no outbox rows, inserted directly in final state): CFS **Managed SD-WAN Site**
(characteristic `bandwidthMbps` integer required 10–1000) `active`; RFS
**Edge Activation** `active`; the Act-1 pattern v1 `published` with a matching
dry-run record, attached to the CFS (fulfillable); the registry catalogue of
[Archetype and modifier registry](#archetype-and-modifier-registry-add-archetype-registry)
(seven published patterns as CFS versions 2..8 with dry-run rows, six active
archetypes, eight active modifiers — no outbox or audit rows). No rule is
seeded — it needs a product spec id from product-catalog (the demo script
creates it).

## Integration seams

- **product-catalog (outbound read, ADR-0005 / ADR-0035):** the base URL is
  the fixed stack output `GALAXY_PRODUCT_CATALOG_URL` — never derived from
  request data — and every call forwards the **caller's bearer** plus
  `X-Correlation-Id`/`traceparent`; stdlib `http.client`, 1 s connect / 10 s
  total, no retry, no redirects, ≤ 1 MiB.
  - **Rule save/activate** performs ≤ 1 GET of a product spec version. The id
    must be a canonical UUID (a non-UUID is rejected `400 UnknownReference`
    **without** an upstream call). Mapping: 404 → `400 UnknownReference`;
    5xx/timeout/3xx/401/403/malformed → `503 UpstreamUnavailable` (the token is
    never logged, never in an error body). Product-spec **state** is checked
    point-in-time at activation (`test`/`active`); a rule may be saved for a
    version in any state. A target not named in the product spec's
    `serviceLinks` is accepted and recorded as `productLinkCheck: notLinked`
    (board m-0107/m-0137).
  - **Registry guards** (`add-archetype-registry`) read the active
    product-specification collection: `GET /productSpecification?lifecycleStatus=active&limit=100&fields=archetype,modifiers`
    (plus `archetype=<code>` for an archetype guard; **no environment filter**
    — all environments), paged via `offset` under a shared 10 s deadline and at
    most 10 pages. Each page must carry integer `X-Total-Count` and
    `X-Result-Count`; the client returns the list only when
    `remaining = X-Total-Count - (offset + len(items)) == 0` — a page cap or
    deadline before exhaustion, or a missing/malformed/inconsistent header,
    raises a fail-closed `503 UpstreamUnavailable` naming product-catalog and
    never evaluates a partial list. An empty page is "no active declarations".
  - **Archetype resolution** performs one GET of
    `GET /productSpecification/{id}`; a peer `404` becomes `404 NotFound`
    naming the version, any other failure `503 UpstreamUnavailable` naming
    product-catalog. No result is cached.
- **Known systems (design › D6):** system-targeted call-step `system` values
  are names validated against the `KnownSystems` provider interface
  (`known_systems.py`). The only implementation today is `ConfigKnownSystems`,
  reading `GALAXY_KNOWN_SYSTEMS` (default `cosmos,oso,nrm,cpq`; stack-level,
  non-secret). Change 7 (integration-hub) swaps in a registry-backed
  implementation without touching validation code or the contract. Mapping ids
  and operations are opaque strings. A **capability-target** step bypasses this
  check (its name is validated for syntax only — see
  [Capability-target call steps](#capability-target-call-steps-add-capability-registry)).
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
| Cedar deny on a mutation or dry run (no `serviceDesigner` for `manageServiceCatalog` — specs, rules, patterns, dry run, `manageArchetypeRegistry` — archetype/modifier mutations; reference data: no `order-operations`/`admin` for `manageReferenceData`) | 403 | `Forbidden` (+ `denied` audit) |
| VP unavailable on a mutation | 503 | `PolicyServiceUnavailable` (fail closed; reads unaffected) |
| Unknown or non-UUID id | 404 | `NotFound` |
| Resolution with an unknown or malformed `productSpecificationVersionId` | 404 | `NotFound` (contract response `ResolutionNotFound`) — `message` names the version |
| Malformed JSON/params, unknown/immutable key, nested/unknown `fields=`, empty `offset=`/`limit=`, supplied `lifecycleStatus` on create, bad characteristic definition, invalid `status`/`code` filter, oversize body | 400 | `InvalidInput` — `message` names the offending field/key |
| Reference-data: unknown/missing or cross-component `type`, reserved catch-all `code`/`name` (case-insensitive, create or patch), empty/oversized `code`/`name`, `description` > 2000, serialized `attributes` > 16 KB, `code` outside `^[A-Za-z0-9._-]{1,128}$`, create carrying `status`, immutable `type`/`code` on patch | 400 | `InvalidInput` — `message` names the offending value/key (OM-CAT-19) |
| Archetype/modifier validation failure at create or guarded edit: key outside a closed create/PATCH allow-list (incl. `status` on create, immutable `code`, immutable `valueType`), `null` patch value, malformed code, unknown/unpublished pattern (names pattern and state), pattern without exactly one named PONR step, `ponrMilestone`/variant override not naming the pattern's PONR step, unknown/retired `applicableModifiers`, invalid modifier domain (empty/duplicate `allowedValues`, missing bounds, `minimum` > `maximum`, domain-field mismatch), empty/non-applicable/integer/duplicate/disallowed variant condition value, overlapping variant conditions, pattern reserved by another active archetype, missing/empty `productSpecificationVersionId`, unknown `fields=` attribute | 400 | `InvalidInput` — `message` names the offending item |
| Creation without `Idempotency-Key` (spec, rule, pattern, reference-data entry, archetype, modifier) | 400 | `MissingIdempotencyKey` |
| DSL validator failure (incl. `ConflictingTarget` for a `capability` alongside a system-target field, and `MissingField` for a `callSystem` with neither target form) | 400 | `InvalidPattern` + `errors[]` (`stepId`, `field`, `code` — the six-phase catalogue in the [DSL README](../../packages/fulfillment-dsl/README.md)) |
| Dry-run sample invalid (empty sites with fan-out, duplicate/oversize site ids, > 500 items) | 400 | `InvalidSample` |
| Predicate or mapping not valid against declared characteristics | 400 | `InvalidCondition` / `InvalidMapping` — names the characteristic |
| Product spec version / service spec / pattern / `copyFrom` not found | 400 | `UnknownReference` — names the id |
| Rule target not `active` / product spec version not `test`/`active` at activation | 400 | `ReferenceNotActive` — names id and state |
| Target role ≠ spec role or ≠ product link role | 400 | `RoleMismatch` |
| Attach: pattern not `published` or belongs to another spec | 400 | `InvalidPatternReference` — names both |
| Invalid transition, active/published immutability, referenced retire/delete, attach to non-active spec, pattern on retired spec | 409 | `StateConflict` — names the referrer where applicable |
| Reference-data: duplicate `(type, code)` on create (irrespective of status) / reactivation of a retired entry | 409 | `StateConflict` — the duplicate names the existing entry; state unchanged, no event |
| Registry: duplicate archetype/modifier `code` on create (irrespective of status, names the existing definition); reactivation of a retired definition; guarded archetype/modifier edit or retirement that would invalidate an active product-specification declaration (names the version, or the active archetype/modifier state); `allowedValues` edit invalidating an active archetype variant condition (names the archetype); retiring a modifier listed in an active archetype's `applicableModifiers` (names the archetype); retiring a published pattern referenced by an archetype, base or variant, active or retired (names the archetype, pattern stays `published`, no event); resolving a retired archetype (names it); a lost shared-guard-row race re-validating against the winner | 409 | `StateConflict` — state unchanged, nothing stored, no audit, no event |
| Registry transition to `test`/`active` or promotion rollback whose declaration no longer matches the registry; resolution of a stale declaration | 409 | **`StaleDeclaration`** — names the archetype/modifier/value; state/promotion unchanged, no event/audit |
| Activation before `validFrom` / promotion approval before `validFrom` | 409 | **`NotYetEffective`** — names the date; state/request unchanged, no event |
| Promotion approval whose source `validTo` has passed (spec sources only — rules carry no effective dates) | 409 | **`SourceExpired`** — names the date; request stays `pendingApproval`, no event (TM-04) |
| Self-approval / self-rejection; second pending promotion for the family; approve/reject/cancel on a non-`pendingApproval` request; non-most-recent rollback; already-rolled-back rollback; promotion create/approval on a non-`active` source; rollback swap whose applied version is no longer `active` (TM-03) | 409 | **`SelfApprovalDisallowed`** / **`PendingPromotionExists`** / **`NotPendingApproval`** / **`NotMostRecentPromotion`** / **`AlreadyRolledBack`** / `StateConflict` — nothing changed, request stays as it was |
| Any write method (POST/PUT/PATCH/DELETE) on an `auditRecord` path | 405 | **`MethodNotAllowed`** — structural; no record written |
| Non-dev authoring (create/patch/link/delete on `test`/`prod` specs or rules) | 403 | `Forbidden` — "test and prod accept configuration only through promotion" |
| Non-admin approve/reject; non-role promotion create; non-requester cancel | 403 | `Forbidden` — Cedar deny / application check |
| `validTo <= validFrom`; promotion target not the next environment; rollback/reject without a non-empty reason; `environment` on a PATCH | 400 | `InvalidInput` — message names the offending value/key |
| Publish without a dry run of the current content hash | 409 | `DryRunRequired` |
| Explicit `version` already exists in the family | 409 | `AlreadyProcessed` |
| OCC retries exhausted (incl. repeated conflicts on the shared `service_catalog_registry_guard` row) / DSQL unavailable | 503 | `ServiceUnavailable` — nothing stored, no outbox row |
| Concurrent duplicate idempotent command | 503 | `CommandInProgress` |
| product-catalog unavailable to rule save/activate: 5xx/timeout/transport/401/403/3xx/malformed | 503 | `UpstreamUnavailable` — names product-catalog |
| product-catalog unavailable to a registry guard or resolution: timeout (incl. the shared paging deadline), 5xx, 401/403, 3xx, malformed, oversize, page cap (10 pages) or deadline with `X-Total-Count` remaining > 0, missing/inconsistent totals, or a single-GET failure other than 404 | 503 | `UpstreamUnavailable` — names product-catalog; nothing stored/changed/audited/published |
| Any unexpected failure | 500 | `InternalServerError` — contained, no internal detail |

Validation always precedes mutation, and a committed mutation always returns
2xx. A hub publish failure is **not** an API error — it is absorbed
post-commit and recovered by the sweeper.

## Configuration

Environment variables (set by the `Galaxy-dev-ServiceCatalog` stack; no secret
values in config). The stack also creates one non-secret SSM standard `String`
parameter, `/galaxy/<env>/service-catalog/api-endpoint` (the API base URL),
written by CloudFormation only — no service-catalog Lambda holds an SSM grant;
product-catalog reads it through its single scoped `ssm:GetParameter` grant
(see `services/product-catalog/README.md`). The stack adds the Cedar policy
`name/serviceCatalogManageArchetypeRegistry` to the existing policy store; the
`manageArchetypeRegistry` action is declared in the identity reference schema.
No new environment variable and no new secret for the registry.

| Variable | Purpose |
|---|---|
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | DSQL connection (user `admin`, IAM token) |
| `GALAXY_VP_POLICY_STORE_ID` | Cedar policy store |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | JWT verification (audience = web client + service-catalog M2M client) |
| `IDEMPOTENCY_TABLE_NAME` | shared idempotency table (DynamoDB) |
| `GALAXY_HUB_PUBLISH_URL` | hub-boundary publish endpoint |
| `GALAXY_M2M_CLIENT_ID` | the dedicated publisher client |
| `GALAXY_AUTH_TOKEN_ENDPOINT` | client-credentials token exchange |
| `GALAXY_PRODUCT_CATALOG_URL` | the fixed product-catalog API base (ProductCatalog stack output) — rule reads, registry guard active-specification reads and archetype resolution |
| `GALAXY_PRODUCT_CATALOG_TIMEOUT_SECONDS` | upstream read timeout (default `3`; connect fixed 1 s) |
| `GALAXY_KNOWN_SYSTEMS` | known-system ids for call steps (default `cosmos,oso,nrm,cpq`) |
| `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` | **optional** comma-separated override of the reserved catch-all list (read on every validation call; unset/empty → the py-common default constant). Tuning it is a config change, never a code release — see the [runbook](../../docs/runbooks/reference-data-operations.md) |
| `GALAXY_POLICY_FORCE_FAIL` | **test-only** fail-closed toggle — never set by the stack |

The **sweep Lambda** (`service_catalog.sweep.handler`) runs with a reduced
environment — `GALAXY_DSQL_HOST`/`REGION`/`USER`, `GALAXY_HUB_PUBLISH_URL`,
`GALAXY_M2M_CLIENT_ID`, `GALAXY_AUTH_TOKEN_ENDPOINT` only: **no** JWT
issuer/JWKS/audience (no inbound tokens), no `IDEMPOTENCY_TABLE_NAME`, no VP
store id. Its schedule rate comes from the stack context
`expirySweepIntervalMinutes` (default `15`;
`cdk deploy Galaxy-dev-ServiceCatalog -c expirySweepIntervalMinutes=30`).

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
uv run pytest -q                          # unit tests (1228 passing — no AWS: fakes + moto)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Or from the repo root: `npm run test` (runs this workspace's pytest among all
workspaces). Contract tests (Schemathesis against the OpenAPI contract), the
concurrency suite (CT-1..CT-7) and the real-AWS integration suite
(`tests/integration/test_service_catalog_dev.py`, run after the deploy) are
delivered — see
`openspec/changes/archive/2026-12-28-add-reference-data-management/factory/test-report.md`. The
registry contract/integration suites for `add-archetype-registry` (task 8.1+)
land with the change's test stage.

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3g, §5).
Demo notes: `docs/demo/add-service-catalog.md`.

## Links

- Contracts: `contracts/openapi/service-catalog.yaml` (1.2.0 — documents both
  `callSystem` target forms and `PlanPreviewItem.capability`),
  `contracts/asyncapi/service-catalog.yaml`
- Specs: `openspec/changes/archive/2026-12-06-add-service-catalog/specs/service-catalog/spec.md`,
  `openspec/changes/archive/2026-12-06-add-service-catalog/specs/fulfillment-patterns/spec.md`;
  reference-data delta:
  `openspec/changes/archive/2026-12-28-add-reference-data-management/specs/service-catalog/spec.md`;
  effective-dates/promotion/audit delta:
  `openspec/changes/archive/2026-12-21-add-catalog-effective-dates-and-promotion/specs/service-catalog/spec.md`;
  archetype-registry deltas:
  `openspec/changes/archive/2026-12-28-add-archetype-registry/specs/service-catalog/spec.md`,
  `openspec/changes/archive/2026-12-28-add-archetype-registry/specs/fulfillment-patterns/spec.md`,
  capability-target call-step delta:
  `openspec/changes/archive/2026-12-29-add-capability-registry/specs/fulfillment-patterns/spec.md`
- Change: `openspec/changes/archive/2026-12-06-add-service-catalog/` (proposal, design, tasks,
  `factory/threat-model.md`);
  `openspec/changes/archive/2026-12-28-add-reference-data-management/` (proposal, design, tasks,
  `factory/threat-model.md`);
  `openspec/changes/archive/2026-12-28-add-archetype-registry/` (proposal, design, tasks,
  `openspec/changes/archive/2026-12-29-add-capability-registry/` (proposal, design, tasks,
  `factory/threat-model.md`)
- ADRs: `docs/adr/0021-reference-data-registry-per-component-tmf630.md` (the
  registry lives per component, TMF630-style),
  `docs/adr/0026-catalog-environments-and-approved-promotion.md` (environments
  and approved promotion),
  `docs/adr/0027-catalog-expiry-sweep-scheduled-retirement.md` (scheduled
  expiry retirement),
  `docs/adr/0034-archetype-and-modifier-registry-service-catalog.md`
  (archetype/modifier registry, pattern-owned PONR, guard row),
  `docs/adr/0035-catalog-registry-validation-edges-forwarded-token.md`
  (synchronous fail-closed validation edges, SSM endpoint parameter),
  `docs/adr/0005-catalog-to-catalog-reads-forward-caller-token.md`
  (product-catalog reads), `docs/adr/0006-fulfillment-pattern-dsl-versioned-data-contract.md`
  (the DSL contract), `docs/adr/0007-decomposition-rule-conditions-restricted-predicates.md`
  (rule conditions), `docs/adr/0036-capability-targeted-call-steps-additive-dsl-form.md`
  (capability-target call steps); plus the platform ADRs 0001/0003/0004 (publish
  boundary, M2M identity, identities stack)
- Shared library: `packages/fulfillment-dsl` (`galaxy_fulfillment_dsl`);
  shared reference-data validator: `packages/py-common`
  (`galaxy_common.reference_data`)
- Deploy/teardown runbook: `docs/runbooks/deploy-dev.md`;
  reference-data operations runbook:
  `docs/runbooks/reference-data-operations.md`;
  promotion and expiry runbook:
  `docs/runbooks/catalog-promotion-and-expiry.md`;
  archetype-registry operations runbook:
  `docs/runbooks/archetype-registry-operations.md`
- Demo notes: `docs/demo/add-service-catalog.md`,
  `docs/demo/add-reference-data-management.md`,
  `docs/demo/add-catalog-effective-dates-and-promotion.md`,
  `docs/demo/add-archetype-registry.md`,
  `docs/demo/add-capability-registry.md`
