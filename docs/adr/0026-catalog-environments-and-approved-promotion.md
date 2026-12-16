# ADR-0026: Catalog environments as data, approval-gated next-environment promotion with single-step rollback — inside the existing catalog components

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-catalog-effective-dates-and-promotion, HLD stage)
- **Change:** `add-catalog-effective-dates-and-promotion` (OM-CAT-13/15/17)
- **Applies to:** `services/product-catalog`, `services/service-catalog`; additive
  Cedar policies and stack entries in the same stacks.

## Context

Roadmap row 21 requires a governed path for catalog configuration to move from
dev to test to prod (OM-CAT-15): today the delivered catalogs
(`add-product-catalog` 2026-12-06, `add-service-catalog` 2026-12-06) are
single-environment — every version is a row with
`UNIQUE(family_key, version_number)`, one Lambda router, one HTTP API, and
mutations gated by the Cedar actions `manageProductSpecification` /
`manageServiceCatalog`. Analyst scope decisions m-1490 fixed: environments are
**catalog data inside one deployment**, direct authoring is **dev-only**,
promotion applies **synchronously on approval**, and the **platform-admin**
role approves with no self-approval. The parallel catalog-cluster changes
(#22 reference data, #28 retired-version reference rules) are ADD-only and
must not be modified (factory arbitration m-1476).

Constraints that shape the decision: AGENTS.md §2.1 (component ownership),
§8.4 (DSQL: typed columns for every filtered field, no `CREATE TYPE`,
`CREATE INDEX ASYNC`, OCC retries), §8.6 (Cedar authorization, approval
separation), §8.2 (idempotent commands). DSQL snapshot isolation allows write
skew, so cross-row invariants ("one pending promotion per family",
"one active rule per product spec version") need guard writes or
re-validate-on-retry checks — the delivered D9 pattern.

## Decision

1. **Environment is a typed column on the versioned resources.**
   `product_specification`, `service_catalog_spec` and `service_catalog_rule`
   gain `environment text NOT NULL DEFAULT 'dev'` (CHECK `dev|test|prod`),
   assigned at creation, immutable afterwards, filterable on collections
   (async index). Version numbering becomes **per (family, environment)**:
   the delivered unique constraints
   `UNIQUE(family_key, version_number)` / `UNIQUE(product_spec_id,
   version_number)` are replaced by the same triples **including
   `environment`**. Every existing row is `dev`, so the `DEFAULT` backfills
   and no data migration is needed. *Alternative rejected:* a separate
   environment row/table per deployment — the showcase runs one deployment
   (m-1490 decision 1) and a second store would duplicate every invariant.

2. **Dev-only direct authoring is enforced by Cedar, not only by code.**
   The authoring calls (`manageProductSpecification`,
   `manageServiceCatalog`) are evaluated with `context.environment`; an
   **explicit Cedar forbid** on those actions — written in the `has`-guarded
   form `unless { context has environment && context.environment == "dev" }`
   (threat-model TM-01 fix; the plain `when { context.environment != "dev" }`
   form is **fail-open** when the key is absent, because Cedar raises an
   evaluation error on a missing key and the forbid is not processed) — fires
   for every non-dev evaluation, so create/patch naming `test`/`prod` (or
   patching a non-dev version) is 403 fail-closed, **a missing `environment`
   context key also denies rather than allowing**, and an outage of the
   decision path cannot leak writes into higher environments. Promotion
   operations use **their own actions** so the forbid never blocks them:
   - `approveCatalogPromotion` (new, per component) — permitted only via the
     delivered `adminFullAccess` blanket (platform admin); no role
     permission for anyone else, so a catalog manager / service designer gets
     403 on approval by construction;
   - `rollbackCatalogPromotion` (new, per component) — permitted for the
     authoring role (`catalogManager` / `serviceDesigner`) plus admin.
   Promotion **creation** reuses the existing authoring action (the spec
   requires the author role there) — it is evaluated with the `"dev"`
   constant (the request row is dev-side configuration and does not write
   the target environment), so the forbid does not fire. Under the
   `has`-guarded form this constant is **required**: a missing `environment`
   key would deny (the LLD › Handlers context matrix pins the constant on
   promotion create/cancel). *Alternative rejected:* a
   plain domain-layer `if environment != dev: 403` — works, but bypasses the
   §8.6 authorization path and would not fail closed on VP errors.

3. **`promotionRequest` is a TMF630-style Galaxy-extension resource family in
   each existing component** (`/tmf-api/productCatalogManagement/v5/promotionRequest`,
   `/tmf-api/serviceCatalogManagement/v5/promotionRequest`), served by the
   existing router Lambdas. One table per component
   (`product_promotion_request`, `service_catalog_promotion_request`) with
   typed columns for everything filtered: `source_type`
   (`specification|decompositionRule` in service-catalog; specifications only
   in product-catalog), `family_key`, `source_version_id`,
   `target_environment`, `state` (CHECK `pendingApproval|promoted|rejected|
   cancelled|rolledBack`), `requester_id`, `approver_id`, `reason`,
   `rejection_reason`, `rollback_point_version_id`, `applied_version_id`.
   Only **next-environment** moves (dev→test, test→prod) are accepted (400
   otherwise). **One pending request per family** is enforced by a
   re-validate-on-OCC-retry guarded check inside the creation transaction
   (DSQL write-skew note above); creation requires `Idempotency-Key` through
   the delivered `IdempotencyGateway`. *Alternative rejected:* a
   partial unique index on the pending state — DSQL subset support for
   partial indexes is not documented; the OCC-guarded check uses only
   delivered machinery.

4. **Approval applies the promotion synchronously, atomically, in one DSQL
   transaction per component.** The transaction: (a) re-checks the request is
   `pendingApproval`, the approver is not the requester (409), the source's
   `validFrom` has passed (409, request stays pending), the source version is
   still `active` (409 — pins the promoted content to the creation-time
   content, threat-model TM-02), and the source's `validTo` has not passed
   (409 `SourceExpired`, threat-model TM-04); (b) copies the source
   version **and its child rows** (characteristics, service links; rule
   targets) into the target environment as `max(version_number)+1` for
   `(family, environment)`, created directly in state `active`; (c) retires
   the target environment's active predecessor **in the same transaction** and
   records it as the rollback point (`rollback_point_version_id`); (d) moves
   the request to terminal `promoted`; (e) writes audit rows and outbox rows
   (`PromotionStateChangeEvent` + the retired/activated version's
   state-change events). Any failure rolls the whole transaction back: the
   request stays `pendingApproval` and the target environment is unchanged.
   Promotion is a **write by the approval action**, never by the authoring
   actions, which is what keeps decision 2's forbid from catching it.
   *Alternative rejected:* an async apply (approved-but-not-applied window,
   coordinator, more failure modes) — m-1490 decision 3 explicitly rules the
   gap out; at showcase scale the single transaction is small and short.

5. **Rollback is one step, most-recent-only, once per promotion.** A `promoted`
   request can be rolled back only if it is the **most recent applied
   promotion of its family in its target environment** (409 otherwise) and has
   not been rolled back (409). The transaction restores the rollback point to
   `active` and retires the promoted version; with no rollback point the
   promoted version is retired, leaving no active version. **The
   `retired → active` re-activation is an internal promotion operation with
   its own guarded path** — it is *not* a client lifecycle `PATCH`, so it does
   not violate the delivered requirement that client-requested transitions out
   of `retired` are 409 (that requirement governs the API transition set,
   which is untouched). Rollback requires a non-empty reason (400), is
   audited, and publishes `PromotionStateChangeEvent` plus the affected
   versions' state-change events. *Alternative rejected:* a `superseded`
   state instead of retiring the predecessor — the spec scenarios name
   `retired` explicitly and it would fork the lifecycle vocabulary.

6. **Decomposition-rule heads become per environment.** The delivered guard
   row `service_catalog_rule_head` (one active rule per product spec version)
   gains `environment` in its key — `(product_spec_id, environment)` — so
   "at most one active rule per product spec version" holds **within an
   environment** while dev and test each carry their own active rule. An
   environment-ambiguous read (rule `evaluate`, decomposition head lookup)
   resolves to the **highest environment that has an active rule**
   (prod > test > dev), which preserves today's dev-only behaviour exactly
   (only dev rows exist until a first promotion).

## Consequences

- **Positive:** zero new services, stacks, HTTP APIs, secrets or event-hub
  machinery — idle cost stays ≈ $0. Promotions, approvals and rollbacks are
  single-component single-transaction operations, so atomicity and the
  "on failure the request stays pending" guarantee come from DSQL, not from a
  saga. The forbid-based dev-only authoring fails closed on VP outage.
- **Positive:** the unique-constraint replacement is a pure widening — every
  existing row is `dev`, so behaviour of delivered endpoints is unchanged
  (all data lives in one environment, numbering identical).
- **Negative (accepted):** the unique-constraint swap and the rule-head key
  change are the only *modifications* to delivered tables in this cluster;
  they are additive DDL (new column + replaced constraint) and must be
  verified against the DSQL subset at LLD (`ALTER TABLE ADD CONSTRAINT`,
  constraint drop feasibility).
- **Negative (accepted):** a promoted rule copy carries its target service
  spec ids **verbatim** — a dev rule targeting dev specs keeps those ids
  after promotion into test. Cross-environment target equivalence is not in
  the specs; same-environment reference validation stays a rule-authoring
  concern and is flagged for a later change.
- **Negative (accepted):** `retired → active` exists only behind the
  rollback path; future readers must not read it as a general lifecycle
  transition (the API contract states retired is terminal for clients).
- **Risk:** write skew on "one pending per family" and "most recent
  promotion" — mitigated by re-validating inside the OCC-retried transaction
  (the delivered D9/D3 pattern); a lost race becomes a clean 409, never a
  second pending request or a double apply.

## Alternatives rejected

1. **Separate Galaxy deployments (or databases) per environment.** Rejected
   by m-1490 decision 1: the showcase runs one deployment; per-environment
   stores would duplicate every invariant, the audit trail and the promotion
   mechanism itself.
2. **Hotfix authoring allowed in test.** Rejected (m-1490): it would break
   "promotion is the single audited, approvable path into test/prod"; can be
   added later as a Cedar policy change if product owners want it.
3. **Asynchronous promotion application** (approved → queued → applied by a
   coordinator). Rejected: adds an approved-but-not-applied gap the m-1490
   decision rules out, plus coordinator code and failure modes, for a
   transaction that copies a handful of rows at showcase scale.
4. **Global (cross-environment) version numbering.** Rejected: the spec
   requires the target environment to *continue its own* numbering; global
   numbering would make dev and test versions interleave and break the
   per-environment rollback story.
5. **A `superseded` predecessor state instead of `retired`.** Rejected: the
   spec scenarios assert `retired`, and reusing the delivered state keeps one
   lifecycle vocabulary and one event type.