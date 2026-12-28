# ADR-0034: Capability-targeted call steps are an additive `capability` form on the delivered `callSystem` step — syntax-validated at save, resolved at plan-item creation, `dslVersion` unchanged; a fulfillment-patterns spec delta is required

- **Status:** Accepted
- **Date:** 2026-12-26
- **Deciders:** solution-architect (factory: add-capability-registry, HLD stage)
- **Change:** add-capability-registry
- **Resolves:** board red-flag m-2847 (major), validation advisory VAL-A2 (minor)

## Context

OM-FUL-01/02/03 (via `docs/requirements/order-manager-requirements.md`) require
workflows to invoke abstract **capabilities** rather than vendor APIs, with
routing by order context and new vendors onboarded by configuration alone. The
change expresses that with a capability-target form on a fulfillment-pattern
call step (orchestration delta, "Capability call steps resolve to an adapter at
plan-item creation"), and the orchestration delta requires plan building to
reject an unregistered capability with a TMF-shaped 400 naming it.

The delivered DSL (ADR-0006) does not have that form today:

- `packages/fulfillment-dsl/src/galaxy_fulfillment_dsl/models.py` defines
  `CallSystemStep` with `system`, `operation`, `completionMode` required and
  `extra="forbid"`; `validate.py` phase 3 requires `_REQUIRED["callSystem"] =
  ("system", "operation", "completionMode")` and phase 4 checks `system`
  against the `known_systems` seam; `expand.py` previews the step attributes.
- `service-catalog` saves and dry-runs patterns through the same shared library
  (`patterns.py`); the OpenAPI step variants are `allOf` compositions in
  `contracts/openapi/service-catalog.yaml`.
- `openspec/specs/fulfillment-patterns/spec.md` (delivered): a call step's
  required fields are system, operation and completion mode, and a call step
  without an operation is rejected.

The proposal Assumptions declare that the delivery must update the pattern
schema/validation surface to accept capability targets and validate them
against the capability registry, while roadmap row 6 scoped the spec deltas to
`integration-hub` and `orchestration` only. The spec-validator recorded this as
m-2847 and asked the HLD to decide (a) how a call step declares a capability,
(b) the DSL/validation/contract change and backward compatibility, and (c)
whether a `fulfillment-patterns` spec delta is required.

Two constraints from the orchestration delta shape the answer:

1. Its scenario "An unregistered capability fails plan building" starts from a
   **published** pattern containing a step that invokes a capability not
   registered in the capability registry. If pattern save/publish rejected
   unregistered capability names, that published state could not be reached
   through the API (capabilities have no delete operation).
2. The delivered dry run is side-effect-free by construction and the DSL
   validator is one pure function (ADR-0006 #2/#5) — a hub call inside
   validation or dry run would break purity and determinism.

## Decision

1. **Additive target form on the existing `callSystem` step** (no new step
   kind, no new workflow engine). A `callSystem` step declares exactly one of
   two target forms:
   - **system-target (delivered, unchanged):** `system`, `operation`,
     `completionMode` (`sync|callback|poll`, `pollInterval` required for
     `poll`), optional `mappingId`, `parameters`;
   - **capability-target (new):** `capability` — a lowerCamelCase name matching
     `^[a-z][A-Za-z0-9]{0,63}$` — optional `mappingId`, `parameters`; **no**
     `system`, `operation`, `completionMode` or `pollInterval` (the call target
     and completion mode come from the resolved adapter's registered operation
     at plan-item creation).
   Common fields (`id`, `name`, `dependsOn`, `retryPolicy`, `timeout`,
   `jeopardyAfter`, `ponr`, `compensatedBy`) are unchanged and apply to
   capability steps and to their manual-task fallback exactly as to any call
   step. Declaring both forms, or neither, is a TMF-shaped 400 naming the step
   and the conflicting/missing fields; the exclusivity check runs in validation
   phase 3 (per-step completeness) so the delivered phase order is preserved.
2. **`dslVersion` stays `1.0`.** The extension is additive and backward
   compatible: every delivered and already-stored pattern document validates,
   canonicalizes and expands identically (no rewrite, no dual-version
   validator). A breaking DSL change still bumps `dslVersion` and needs its
   own change (ADR-0006).
3. **Save/publish validates syntax and exclusivity only.** Capability names are
   **not** checked against the capability registry when a pattern is saved,
   dry-run or published. Registry-membership validation happens at capability
   resolution during plan-item creation, where the hub's 404 is mapped to the
   TMF-shaped 400 naming the capability (orchestration delta). Rationale:
   scenario reachability (constraint 1), pattern authoring by service designers
   decoupled from registry state (capabilities may be registered after a
   pattern), and the pure/dependency-free validator and dry run (constraint 2).
   This is the interpretation of the proposal's "validate against the capability
   registry": the registry check is the resolution step, not the save step.
4. **Dry run previews a capability step unresolved.** The expander emits a plan
   item carrying the `capability` attribute (plus the existing common
   attributes); it does not call the hub and does not resolve routing, so the
   preview stays deterministic and side-effect-free (ADR-0006 #5). Routing is
   resolved only at plan-item creation.
5. **Shared implementation.** Update `packages/fulfillment-dsl` (models,
   validation, canonicalization, expander preview attributes) and the step
   schema in `contracts/openapi/service-catalog.yaml`; `service-catalog`
   (pattern save/dry run) and `orchestration` (plan build and execution pattern
   reads, via the same library) consume the same code so preview and real build
   cannot drift. Existing system-targeted handling is untouched; the plan-item
   execution falls back to the step's fields when an item has no pinned
   capability routing (delivered plans and fixed-system steps).
6. **A `fulfillment-patterns` ADDED spec delta is required in this change.**
   The observable behavior — capability-target call step form and exclusivity
   (400), backward compatibility of system-targeted steps, save-time syntax
   validation with registry validation at plan build, and dry-run preview
   without resolution — belongs to the `fulfillment-patterns` capability and is
   not described by the integration-hub or orchestration deltas. The delta must
   be authored by the product-analyst and validated by the spec-validator before
   archive; this design and the LLD carry the schema/validation/contract
   extension and its tests in the meantime. Recorded as a board decision and
   challenge for the director (m-2847 resolution).

## Consequences

### Positive

- One pattern language for system-targeted and capability-targeted calls; new
  vendors and new capabilities need configuration, not a new step kind or
  pattern rework.
- Existing patterns, in-flight plans and fixed-system steps keep their exact
  behavior; no data migration or pattern re-publication.
- Save-time validation stays a pure, fast function; dry run stays side-effect-free.
- One shared library is the single source of truth for save-time validation and
  plan build/execution, so preview and real build cannot drift.

### Negative / trade-offs

- A capability name typo or a pattern authored before its capability is
  registered surfaces at plan building (400 naming the capability), not at
  pattern save. Accepted: plan building stores no plan and publishes no event,
  and the ordering decouples catalog and integration configuration. A Studio
  pre-check could call the capability read API later (out of scope).
- A published pattern referencing an unregistered capability is unbuildable
  until the capability is registered or the pattern is corrected (permanent
  error; no automatic retry). Accepted.
- The change's delta set grows beyond roadmap row 6's two capabilities
  (`fulfillment-patterns` ADDED) — required for spec completeness and by
  AGENTS.md §3.1 (DSL changes need an OpenSpec change). The analyst owns the
  delta; the archive must not proceed without it.
- Capability steps do not choose per-vendor completion behavior; it comes from
  the resolved operation (intended: vendor-agnostic workflows). A capability
  operation that changes completion mode across adapters still works because
  the pinned resolved completion mode follows the resolved operation.

## Alternatives rejected

- **A new step kind `callCapability`** — duplicates the common fields
  (retry/timeout/jeopardy/PONR/dependencies) and their validation/policy
  handling, and contradicts the proposal's "no new step kind or workflow
  engine is introduced".
- **Bump `dslVersion` to 1.1** — would require dual-version validation and
  re-publishing of patterns for an additive form; ADR-0006 reserves version
  bumps for breaking changes.
- **Validate capability names against the hub at pattern save/publish** —
  makes the orchestration delta's published-pattern-with-unregistered-capability
  scenario unreachable, couples pattern authoring to registry state, and
  breaks the pure validator and side-effect-free dry run.
- **Encode a capability as a pseudo-system id (`system: "capability:activateService"`)** —
  confuses system-registry semantics, forces hub/registry changes, and defeats
  the delivered unknown-system validation.
- **A second pattern language or a `capability` wrapper step** — duplicate
  engine surface for no gain; two ways to express a system call.
