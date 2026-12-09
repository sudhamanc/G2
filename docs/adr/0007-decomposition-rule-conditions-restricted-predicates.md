# ADR-0007: Decomposition-rule conditions are restricted typed predicates, evaluated by one shared pure library

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** solution-architect (factory: add-service-catalog, HLD stage)
- **Change:** add-service-catalog

## Context

A decomposition rule picks CFS/RFS targets for a product specification version
and characteristic values. Two consumers evaluate it: this change (the
`evaluate` read operation and the specs' determinism scenarios) and
`service-ordering` (change 5) at order time, repeatedly, for orders that may be
amended for over a year. The result for the same input must never change
depending on library versions or evaluator quirks. AGENTS.md §2.3 reserves
JSONata for system payload mappings, not for catalog selection logic.

## Decision

1. A rule `condition` is **data**: an optional list of predicates combined with
   implicit AND. A predicate is `{characteristic, op, value}` with
   `op ∈ {eq, in, between}` (`between` is inclusive, numeric only). No free-form
   expressions, no code, no OR (use two rule versions on different product spec
   versions, or `in`). An absent condition always matches.
2. Predicates are type-checked at save time against the product specification
   version's declared characteristics (name exists; value type compatible with
   op). Undeclared characteristic → 400.
3. Evaluation lives in one **pure, dependency-free module** (the same package
   as the pattern expansion, `galaxy_fulfillment_dsl`, see Decision D3 in
   design.md). It returns targets in the **rule's declared order**, stamped
   with the rule version number; per-site targets expand in the **order sites
   are given**. No clock, randomness or I/O.
4. A rule version is stored whole (jsonb document + promoted typed columns for
   product spec version id, version number and state); active versions are
   immutable (new version required).

## Consequences

- Behavior is trivially testable and replayable; service-ordering imports the
  same function, so previews and real decomposition cannot drift.
- Expressiveness is limited (no OR/NOT/regex). Richer conditions need a new
  `conditionVersion` and an OpenSpec change; the field is carried from day one.
- Stored rules never need re-evaluation under a different engine, which matters
  for year-long orders.

## Alternatives

- **JSONata conditions now:** rejected; non-deterministic across library
  versions, hard to validate statically against declared characteristics, and
  larger blast radius for an unvalidated expression language.
- **Python/CEL expressions:** rejected; code-like, security surface, no static
  type check at save.
- **Per-component evaluators (catalog and ordering each implement):** rejected;
  guaranteed drift.
