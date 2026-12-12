# ADR-0019: Intake routing rules are restricted typed predicates evaluated over the submitted order, with complexity signals expressed as catalog-declared characteristics until archetypes land

- **Status:** Accepted
- **Date:** 2026-12-12
- **Deciders:** solution-architect (factory: add-intake-routing-and-agreement, HLD stage)
- **Change:** add-intake-routing-and-agreement

## Context

OM-INT-03 requires complexity-first intake routing: an order takes the agreement
path if any of {custom product, custom SOW, Dedicated Connectivity requiring
build, staggered/customer-driven site dates} applies, with site count as a
secondary rule over a configurable threshold (default 10). OM-INT-03a requires
the rules to be configurable by product ops. The spec requires each rule to map
conditions over "the order's product specification references, item
characteristics, site (`place`) count and site requested dates" to a required
path, and the platform to ship a default rule set.

Two constraints shape the design:

1. **Archetypes and modifiers do not exist yet** (roadmap change 1,
   `add-archetype-registry`). The baseline's complexity signals have no
   archetype/modifier data to reference today.
2. **ADR-0007** already established, for decomposition rules, that a rule
   `condition` is **data**: a list of restricted typed predicates
   (`{characteristic, op, value}`, `op ∈ {eq, in, between}`, implicit AND),
   type-checked at save time, evaluated by one shared pure library — not
   free-form expressions (JSONata/CEL/Python were rejected as non-deterministic,
   a security surface, or drift-prone).

Routing evaluation runs on **every** submission (sync, async, revisions), before
acceptance, so it must be fast, deterministic and free of external dependencies.

## Decision

1. **A routing rule `condition` is data**: a list of restricted typed predicates
   combined with implicit AND, evaluated by one shared pure, dependency-free
   module (the same pattern as ADR-0007). No free-form expressions, no code, no
   I/O, no clock/randomness. The rule set is evaluated **first-match-wins** over
   the rules' stored order (design D9); the first enabled matching rule
   determines the required path (`transactional` | `agreement`).
2. **The condition vocabulary operates over the submitted order only — no catalog
   read at routing time.** The condition fields are:
   - `productSpecification.id` (the referenced spec id),
   - `itemCharacteristic.<name>` (a characteristic value carried on any order
     item),
   - `siteCount` (the number of `place` entries),
   - site requested-date fields (representation is an LLD detail).
   The operator set extends ADR-0007's `{eq, in, between}` with numeric/date
   comparisons `{gt, gte, lt, lte}` so the site-count threshold ("exceeds 10")
   and date bounds are first-class. The vocabulary is versioned
   (`conditionVersion`) so richer conditions can be added without migrating
   stored rules.
3. **Complexity signals are expressed as catalog-declared characteristics that
   CPQ submits as item characteristics, until archetypes/modifiers (roadmap
   change 1) land.** The default rule set therefore conditions on characteristic
   names (e.g. a custom-product flag, a SOW-type value, a build-required
   connectivity flag, a site-dates-mode value) rather than on archetype data that
   does not exist. When change 1 lands, the condition vocabulary gains
   archetype+modifier references and the default rules are re-expressed; the
   `conditionVersion` field carries the migration.
4. **Save-time validation is a vocabulary check, not a catalog check:** a
   condition referencing an unknown field, or a target path other than
   `transactional`/`agreement`, is rejected `400` (the spec's "invalid rule
   payload" scenario). Because routing is global (not per-product-spec), the
   predicate is **not** type-checked against a specific spec's declared
   characteristics the way ADR-0007 does for decomposition rules; the order's
   characteristics are validated against the spec separately, at catalog
   validation.
5. **The shipped default rule set is seeded as DSQL data** (idempotent seed,
   stable ids), not hard-coded: four agreement-path rules (custom product, custom
   SOW, build-required dedicated connectivity, staggered/customer-driven site
   dates) plus a secondary site-count rule with a configurable threshold defaulting
   to 10. Product ops can disable/reorder/re-threshold them without redeployment.

## Consequences

- Routing evaluation is a pure function of the submitted order: fast,
  deterministic, replayable, and it adds **no catalog dependency or latency** to
  the mis-routed rejection path (a mis-routed order is rejected before any
  catalog or agreement read).
- Behavior is trivially testable; the same pure module can be reused by any
  future consumer (e.g. a dry-run/preview), preventing drift.
- Expressiveness is limited (AND within a rule; OR across rules via first-match).
  Richer conditions need a new `conditionVersion` + an OpenSpec change — the
  field is carried from day one.
- The interim characteristic-based signals are a stopgap: they depend on CPQ
  submitting the declared characteristics and on catalog managers declaring them.
  This is a data-quality coupling, recorded as a risk in design.md.

## Alternatives

- **JSONata / CEL / Python expressions for routing conditions:** rejected — the
  same reasons ADR-0007 rejected them for decomposition rules: non-determinism
  across library versions, a security surface, no static save-time validation,
  and drift risk for orders amended over a year.
- **Read the catalog at routing time to resolve complexity signals (e.g. a
  spec-level "custom" flag):** rejected — it adds a catalog dependency and
  latency to every submission (including the mis-routed rejection path) and a
  catalog-outage failure mode to routing, for no benefit: the signals are
  catalog-declared *characteristics*, whose values are submitted on the order
  items and validated against the spec at catalog validation.
- **Hard-code the default rule set in code:** rejected — OM-INT-03a requires the
  rules to be configurable by product ops, and a hard-coded set cannot be
  disabled/reordered/re-thresholded through the API without redeployment.
- **Wait for archetypes/modifiers (change 1) before shipping routing:** rejected —
  OM-INT-03/03a/03b are due now; the characteristic-based signals deliver the
  baseline's complexity-first routing with data that exists today, and the
  `conditionVersion` seam lets change 1 upgrade it.