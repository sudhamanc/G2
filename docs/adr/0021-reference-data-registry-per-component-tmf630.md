# ADR-0021: Reference-data registry — per-component TMF630-style resource family, data-maintained entries, retire-never-delete; sync-only maintenance entry

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-reference-data-management, HLD stage)
- **Change:** add-reference-data-management
- **Applies to:** `services/product-catalog`, `services/service-catalog`; additive
  Cedar policies in the same stacks; Galaxy Studio reference-data screens.

## Context

Roadmap row 22 (OM-CAT-19) requires an operational reference-data registry —
vendors, access providers and reason codes in `product-catalog`; milestone and
jeopardy codes in `service-catalog` — maintainable by order operations
**without a code release**, and forbidding catch-all placeholder values
("Generic", "Unknown", …) that destroy traceability in orders, fallout and
jeopardy handling. Downstream changes (roadmap #6 capability routing by
vendor, #14 KPI/jeopardy reporting) will build consumers on this registry.

Constraints that shape the decision:

- AGENTS.md §2.1 fixes component ownership boundaries; a new standalone
  component would need its own stack, API, role model and agent — disproportionate
  for a handful of low-cardinality vocabularies, and it splits the vocabulary
  away from the catalog domain it describes.
- The catalog cluster is running a parallel wave (#21, #28); deltas here are
  strictly ADD-only (board m-1469 decision 6, factory arbitration m-1476).
- DSQL rules (§8.4): no `CREATE TYPE`, `jsonb` not indexable, `CREATE INDEX
  ASYNC`, OCC retries.
- §8.2 says every inbound command API supports sync **and** async entry.
- §5's caching rule covers *immutable versioned catalog data*; reference data is
  mutable and the spec demands entries take effect for every reader immediately.

## Decision

1. **The registry lives in the two existing catalog services**, one
   `referenceData` resource family per component under the existing API bases
   (`/tmf-api/productCatalogManagement/v5/referenceData`,
   `/tmf-api/serviceCatalogManagement/v5/referenceData`), served by the existing
   router Lambdas. `product-catalog` owns types `vendor`, `accessProvider`,
   `reasonCode`; `service-catalog` owns `milestoneCode`, `jeopardyCode`. The
   per-component **type set is fixed in code** (a data-defined enum, not an API):
   adding a type is a code change; entries within a type are pure data. No new
   service, stack, HTTP API or event-hub machinery.
2. **Storage:** one DSQL table per component
   (`product_catalog_reference_data`, `service_catalog_reference_data`) with
   `UNIQUE(type, code)`, `text` + `CHECK` for `type` and `status`, and
   `attributes` as `jsonb` that is never filtered or sorted on. Retirement is
   the only deactivation (`active → retired`, guarded conditional update);
   there is **no DELETE route and no reactivation** — a retired entry stays
   readable with `status` exposed so consumers enforce active-only references
   at the point of use.
3. **Catch-all rejection (OM-CAT-19)** is a shared `py-common` validator: the
   reserved token list (`Generic`, `Unknown`, `N/A`, `None`, `Other`, `Misc`,
   `TBD`, `Various`, `Multiple`, `All`, `Default` — case-insensitive) is a
   governance **config constant** with an environment-variable override, checked
   against `code` and `name` at create and at patch. It is deliberately *not*
   API-maintainable data: the list enforces the rule, and letting operations
   edit the rule through the registry it governs would be circular.
4. **Role gating:** one new fail-closed Cedar action `manageReferenceData`
   (existing `GalaxyIdentity::Action` namespace) in both catalog stacks,
   permitted for the already-seeded `order-operations` role and admin (via the
   delivered `adminFullAccess` blanket), `principal is User` only — no system
   clients. Reads require a valid token and **no Cedar decision** (no
   customer-scoping dimension; same rationale as product-catalog D8).
5. **No read cache.** Reads hit DSQL directly; the §5 in-memory caching rule
   applies to immutable versioned catalog data and explicitly excludes this
   mutable registry. "Takes effect immediately for every reader, no deploy" is
   then true by construction — there is nothing to invalidate.
6. **Sync-only command entry (deviation from §8.2).** Reference-data
   maintenance is a low-volume, human-driven admin operation; this change
   delivers the sync REST entry only. The handler shape (thin handler over a
   domain service via `tmf_handler` + Powertools idempotency) keeps the seam
   open for a later queue entry without rework, matching the precedent set by
   the delivered catalogs.

## Consequences

- Positive: zero new infrastructure (idle cost stays ≈ $0); no new stacks,
  APIs, functions, secrets or hub changes (the outbox tables
  `product_catalog_outbox` / `service_catalog_outbox` are already registered
  with the sweeper); the `(type, code, status)` contract is a stable seam for
  future consumers (#6, #14) which add entries as data or host their own types
  in their own component following this pattern.
- Positive: retire-never-delete keeps full history readable for audit and
  fallout traceability; `UNIQUE(type, code)` makes duplicate creates race-safe
  under OCC retry.
- Negative (accepted): adding a reference-data *type* still requires a code
  change — by design (m-1469: "no code release" is about data, not schema).
- Negative (accepted): a catch-all synonym outside the reserved list can still
  be stored; the list is the observable, testable form of the requirement's
  intent, and the env override allows tuning it without a code release.
- Negative (accepted): sync-only entry deviates from §8.2 until a consumer
  needs async; the seam is preserved.
- Consumers must enforce "reference an active entry only" themselves — this
  change delivers and governs the registry, not point-of-use validation
  (explicit out of scope).

## Alternatives rejected

- **A single shared reference-data service or resource family across
  components** — splits vocabulary ownership from the catalog domains it
  describes, breaks the §2.1 component/API boundaries, and needs a new stack +
  API + role model for little gain. (Also rejected by m-1469.)
- **Open type registration (types as data/API)** — contradicts the requirement
  ("no code release" is about values, not schema) and would let catch-all
  *categories* creep in unchecked.
- **Event-driven or TTL read caches / projections** — adds an invalidation
  surface and a staleness window against the spec's "immediately, every
  reader" requirement, for a table of a few hundred rows.
- **DELETE endpoint with soft-delete flag** — the spec defines retirement as
  the only deactivation and never exposes delete; a DELETE route would imply
  hard-delete semantics TMF630 reserves for unreferenced drafts.
- **Async (queue) command entry now** — no consumer requires it; deferred per
  Decision 6.