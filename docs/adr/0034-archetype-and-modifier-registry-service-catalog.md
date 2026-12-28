# ADR-0034: Archetype and modifier registry in service-catalog — TMF630 resource families, pattern-owned soft-PONR milestone, reference-data governance

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-archetype-registry, HLD stage)
- **Change:** `add-archetype-registry` (OM-ARC-01, OM-CAT-02, OM-LIF-01)
- **Applies to:** `services/service-catalog` (HTTP routes, DSQL tables, seed,
  Cedar policy, pattern retirement guard); `services/product-catalog` stores the
  declaration and consumes the registry (see ADR-0035). `packages/fulfillment-dsl`
  is unchanged.

## Context

Roadmap row 1 of `consolidate-requirements-and-close-stakeholder-gaps` requires
the six fulfillment archetypes of baseline §4.1 to be expressed on the delivered
fulfillment-pattern DSL, the eight modifiers of §4.2 as governed definitions, a
modifier-keyed pattern resolution, the soft point of no return (OM-LIF-01) as a
configurable milestone per archetype and modifier, and OM-ARC-01 governance (a
new archetype needs its own published pattern; variations are modifiers and
pattern variants).

Constraints that shape the decision:

- AGENTS.md §2.1 fixes component ownership; a new `archetype-registry` component
  would need its own stack, API, role model and agent for a handful of catalog
  governance rows (the same reasoning as ADR-0021).
- Patterns already live in `service-catalog` (TMF633 extension
  `fulfillmentPattern`): steps carry an optional `name`, a `ponr` flag, a retry
  policy and a timeout; the lifecycle is `draft → test → published → retired`
  with a dry-run gate, and a `published` pattern version MUST NOT be modified.
- ADR-0021 established the per-component TMF630-style registry pattern:
  retire-never-delete, no DELETE route, content editable in place and audited,
  no read cache, sync-only command entry (deviation from §8.2 by precedent).
- ADR-0026 scopes environments and promotion to versioned catalog configuration;
  the proposal's assumption (and this change's specs) place archetype and
  modifier definitions under operational reference-data governance: no
  environments, no versioning, no promotion.
- DSQL (§8.4): no `CREATE TYPE`; `text` + `CHECK` for enums; `jsonb` is not
  indexable; `CREATE INDEX ASYNC`; OCC retries; snapshot isolation allows write
  skew.
- The specification fixes: one published pattern must carry exactly one
  PONR-flagged step, which must be named; the archetype default and a variant
  override must equal that step's name; variants are pairwise disjoint
  conditions over applicable enumerated modifiers; a pattern referenced by an
  active archetype is reserved and cannot be referenced by another active
  archetype or retired; archetype/modifier mutations require the service-designer
  role and publish one event on create/retirement, in the same transaction, with
  everything else silent.

## Decision

1. **The registry lives in `service-catalog`.** `/archetype` and `/modifier` are
   new TMF630-style Galaxy extension resource families under the existing
   `/tmf-api/serviceCatalogManagement/v5` API, served by the existing router
   Lambda. Archetype resolution is a read-only `archetypeResolution` operation
   on the same API. No new service, stack, HTTP API, Lambda, queue or secret.
2. **Storage is normalized where it is queried, `jsonb` where it is evaluated
   in the application.** Three new DSQL tables:
   `service_catalog_archetype` (typed `code` unique, `name`, `description`,
   `status` text + CHECK `active|retired`, typed `pattern_id` for the base
   reference, `ponr_milestone`, `applicable_modifiers` jsonb),
   `service_catalog_archetype_variant` (typed `archetype_id`, `pattern_id`,
   optional `ponr_milestone_override`, `condition` jsonb) and
   `service_catalog_modifier` (typed `code` unique, `name`, `effect`,
   `value_type` text + CHECK `enumerated|integer`, `minimum`, `maximum`,
   `allowed_values` jsonb, `status` text + CHECK). Every field used to filter,
   deduplicate, reserve a pattern or guard retirement is a typed column with an
   async index; the jsonb columns are evaluated in memory and never filtered or
   sorted. No DELETE route exists and no DELETE statement is written.
3. **The referenced published pattern is the single source of truth for the PONR
   boundary.** An archetype references published pattern versions for its base
   and its variants. Save-time validation rejects a referenced pattern that is
   unknown, draft, test or retired; a pattern with zero, several or an unnamed
   PONR-flagged step; a default `ponrMilestone` that does not name the base
   pattern's PONR step; and a variant whose effective milestone (override if
   given, else the archetype default) does not name the variant pattern's PONR
   step. The registry stores milestone **names only**; the resolution derives
   the step id from the resolved pattern version (published pattern content is
   immutable, so the derivation is stable). Variant conditions are conjunctive
   pairs over applicable enumerated modifiers with allowed values, non-empty and
   pairwise disjoint; the integer modifier cannot appear in a condition.
4. **Governance follows the reference-data pattern (ADR-0021).** `active →
   retired` only; a retired definition cannot be reactivated (409); retirement
   and content edits are audited with prior and new values; content is editable
   in place while active and takes effect for later resolutions immediately; no
   versioning and no environments; reads hit DSQL directly with no cache;
   commands are sync REST only (deviation from §8.2, identical to ADR-0021
   decision 6, seam preserved). Exactly one
   `galaxy.service-catalog.ArchetypeStateChangeEvent` or
   `galaxy.service-catalog.ModifierStateChangeEvent` is written to the existing
   `service_catalog_outbox` in the same transaction on create or retirement and
   published after commit; content edits, rejections, resolution and seeds
   publish nothing.
5. **Authorization uses one new fail-closed Cedar action.** `manageArchetypeRegistry`
   is added to the existing Verified Permissions policy store, permitted for the
   `serviceDesigner` role (`principal is User`; `admin` through the delivered
   blanket), evaluated before any work; a policy-store outage denies. The
   ADR-0026 dev-only authoring forbid does not apply because archetype and
   modifier definitions carry no environment. Reads and resolution require a
   valid token and no Cedar decision, consistent with delivered catalog reads.
6. **Pattern retirement and reservation guards are local to `service-catalog`.**
   The delivered pattern retirement guard (service-specification references) is
   extended to refuse retiring a published pattern referenced as base or variant
   by **any** archetype, active or retired (409 naming the archetype, pattern
   stays published, no event). Reservation refuses a new reference from an
   active archetype to a pattern already referenced as base or variant by
   another active archetype (400 naming the pattern and the other archetype).
7. **Guard scope.** Service-catalog edits (`applicableModifiers`, `ponrMilestone`,
   `pattern`, `patternVariants`; modifier value domain) and retirements are
   refused (409 naming an active product specification version) when an active
   declaration would become invalid, considering active versions in every
   environment, and fail closed with 503 naming product-catalog when it cannot
   be reached. Resolution is read-only and reports stale declarations and retired
   archetypes as 409.
8. **Local registry invariants are serialized by one shared guard row** (threat-model
   finding F-1). Local registry invariants (pattern reservation, referenced-pattern
   published, active modifier references and variant-condition values) are serialized
   by one shared DSQL guard row
   `service_catalog_registry_guard(guard_key='archetype-registry', row_version)`
   upserted first in every transaction that writes an archetype or modifier definition
   or retires a fulfillment pattern (the delivered `*_promotion_family_guard`
   precedent, migration 0066); local validation rules 4a-4g and local guards run
   inside the OCC-retried transaction body after the guard upsert, so a concurrent
   conflicting writer collides (`40001`), retries, sees the winner's committed state
   and returns a clean 400/409 naming it.

## Consequences

- **Positive:** zero new infrastructure — the idle cost stays near zero; no new
  stacks, APIs, functions, queues, identities or secrets; the existing outbox
  and its sweeper already cover the new event tables/rows; schema, route,
  authorization and audit conventions are identical in shape to the delivered
  reference-data registry, shortening the build and review.
- **Positive:** storing milestone names only keeps the pattern the single source
  of truth for the PONR boundary, so changing a pattern's PONR step requires a
  new pattern version and cannot silently diverge from the registry; resolution
  always returns the step id of the pattern version it returns.
- **Negative (accepted):** the registry has no environments or versioning, so
  archetype/modifier configuration cannot be promoted dev → test → prod in this
  change (deferred by the proposal; reference-data governance fits the roadmap
  row).
- **Negative (accepted):** sync-only command entry deviates from §8.2 until a
  consumer needs async (seam preserved; same posture as ADR-0021).
- **Negative (accepted):** a pattern referenced by any archetype, even a retired
  one, can never be retired; designers must publish a new pattern version when
  an archetype needs different content. Pattern reuse by a new active archetype
  over a pattern held by a retired archetype is permitted (VS-ADV-2).
- **Negative (accepted):** content edits take effect immediately for later
  resolutions with no cache, so a resolution can observe a change milliseconds
  after commit; intentional per the "takes effect immediately" requirement.
- **Negative (accepted):** concurrent registry writes serialize on the single
  guard row (`service_catalog_registry_guard`, constant key `archetype-registry`);
  OCC retries (<= 5, jittered; exhaustion → 503) absorb collisions and the loser
  re-runs validation against the winner's committed state and returns a clean
  400/409 naming it. The row is not a lock (no `SELECT FOR UPDATE`, no wait, no
  deadlock); at the showcase's human-driven write volume this is acceptable.
- **Risk:** the guard-vs-activation write-skew window between the two catalogs
  remains a cross-database residual (handled in ADR-0035; local invariants are
  closed by decision 8).

## Alternatives rejected

1. **A new `archetype-registry` component** — new stack, API, role model and
   agent for catalog governance rows; splits the vocabulary from the catalog
   domain that owns the patterns it references (same reasoning as ADR-0021).
2. **Storing archetype configuration on the pattern** — patterns are free-form
   (recorded divergence D3), versioned for execution, and not governed for
   product metadata; the registry adds governance data on top without
   constraining pattern authoring.
3. **Versioned, environment-promoted archetype/modifier definitions** — out of
   scope; reference-data-style `active`/`retired` fits this roadmap row and
   avoids duplicating promotion mechanics.
4. **A DELETE endpoint or soft-delete flag** — contradicts retire-never-delete
   and the audit/reference history requirements; retirement is the only
   deactivation.
5. **One jsonb document per archetype (variants inline)** — pattern-reference
   reservation and retirement guards could not be indexed and would need full
   scans; a child table keeps typed indexed references.
6. **Storing the PONR step id alongside the milestone name** — a second source
   of truth that can drift from the pattern; the pattern version is the
   authority and its published content is immutable.
7. **Caching or projecting registry data** — contradicts the immediate-effect
   requirement and the fail-closed behavior on registry unavailability.
8. **Reusing the delivered `manageServiceCatalog` Cedar action** — it is guarded
   by the ADR-0026 environment-scoped forbid, which would attach an environment
   meaning to environment-less resources and mix action semantics.
9. **Enforcing the declaration only at activation** — leaves `draft`/`test`
   specifications untyped and OM-CAT-02 unmet (rejected in the proposal).
