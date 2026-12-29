# `packages/fulfillment-dsl` — `galaxy_fulfillment_dsl`

The pure fulfillment-pattern DSL library (change `add-service-catalog`, design
D3): Pydantic v2 models for the pattern document, the six-phase structural
validator, the canonical-JSON content hash, the plan-preview expander and the
decomposition-rule evaluator. It is a **shared data contract**:
`services/service-catalog` uses all of it (save-time validation, dry run,
`/decompositionEvaluation`), and orchestration (change 6) imports the same
expander and evaluator so preview and real plan building cannot drift. Change
`add-capability-registry` adds the **additive capability-target `callSystem`
form** (ADR-0036) — see
[Capability-target call steps](#capability-target-call-steps-add-capability-registry)
below.

**Hard rules:** no AWS, no I/O, no network — the package depends only on
pydantic (an import-linter-style unit test asserts it imports no `boto3` or
`galaxy_common`). Everything is deterministic and pure: the same input always
produces the same output, the same hash and the same plan preview.

| Module | Purpose |
|---|---|
| `models` | Pydantic v2 `extra="forbid"` models: `FulfillmentPattern`, `Step` and the seven step kinds (incl. `CallSystemStep`'s two target forms), `RetryPolicy`; `DSL_VERSION = "1.0"` (closed enum) |
| `durations` | ISO-8601 `P[nD][T[nH][nM][nS]]` parse/normalize — `> 0`, ≤ `P365D`, no Y/M/W; normalization from total seconds (`PT90S → PT1M30S`, `PT24H → P1D`, `PT0S` rejected) |
| `canonical` | `canonical_document()` / `content_sha256()`: canonical JSON + SHA-256 over `{dslVersion, steps}` only |
| `validate` | `validate(document, known_systems) -> list[ValidationIssue]` — the six-phase validator |
| `expand` | `expand(document, sample) -> PlanPreview` — the plan-preview expander (fan-out per site, join items, `dependsOn` rewrite, compensation items; capability steps preview unresolved) |
| `conditions` / `evaluate` | decomposition-rule predicates (`eq`/`in`/`between`, AND) and `evaluate()` (ADR-0007) |

## The DSL 1.0 document

`{ "dslVersion": "1.0", "steps": [Step…] }` — ≤ 200 steps, ≤ 256 KB canonical.
The normative JSON Schema is the `Step`/`FulfillmentPattern` component set in
[`contracts/openapi/service-catalog.yaml`](../../contracts/openapi/service-catalog.yaml)
(a contract test asserts `model_json_schema()` covers the contract's
required/enum sets). New step kinds or predicate ops ⇒ a new `dslVersion`
value + an OpenSpec change; additive fields only.

**Common step fields:** `id` (`^[a-z][a-z0-9_-]{0,63}$`), `kind`, `name?`,
`dependsOn[]` (default `[]`), `retryPolicy` (`maxAttempts` 1–10,
`initialInterval`, `backoffCoefficient` 1–10, `maxInterval ≥ initialInterval`,
`nonRetryableErrors[]?`), `timeout`, `jeopardyAfter?` (must be < `timeout`),
`ponr` (default `false`, always emitted). Durations are ISO-8601, `> 0`,
≤ `P365D` (the 1-year durable limit is handled by orchestration's rollover,
not by the catalog).

### Step kinds

| `kind` | Required | Optional | Notes |
|---|---|---|---|
| `callSystem` | **exactly one target form**: system-target `system`, `operation`, `completionMode` (`sync`\|`callback`\|`poll`) **or** capability-target `capability` (`^[a-z][A-Za-z0-9]{0,63}$`) | `mappingId` (opaque), `parameters` (≤ 20 literals); `pollInterval` only on the system form (required iff `poll`) | `system` must be a known system id; `capability` is not checked against any registry here |
| `waitForEvent` | `eventType` | — | |
| `fanOut` | `repeats[]` (≥ 1 step ids) | — | group declaration + join barrier; members expand per site |
| `manualTask` | `assigneeRole`, `taskType` | — | |
| `approval` | `approverRole` | — | |
| `timer` | `duration` | — | `timeout` still required (use ≥ duration) |
| `compensation` | `compensates` | `system` + `operation` (both or neither), `mappingId` | role `compensate`; never a dependency of another step |

### Validation: six phases, first-failing-phase stop

`validate(document, known_systems)` runs the phases in order and **stops at
the first phase that yields errors**; within a phase, errors are ordered by
step position then field order; at most 20 are returned. Each `ValidationIssue`
carries `code`, `message`, and (where applicable) `stepId` and `field`. The
service-catalog maps them to `400 InvalidPattern` with `errors[]`.

| # | Phase | Error `code`s |
|---|---|---|
| 1 | envelope | `UnsupportedDslVersion`, `LimitExceeded` (> 200 steps, > 256 KB), `InvalidStep` (non-object, unknown `kind`, unknown property, bad id pattern, invalid `capability` name syntax) |
| 2 | uniqueness | `DuplicateStepId` |
| 3 | per-step completeness | `MissingRetryPolicy`, `MissingTimeout`, `MissingField` (kind fields and the neither-target-form `system`/`operation`/`completionMode`; `field` names it), `ConflictingTarget` (a `capability` alongside a system-target field — `system`, `operation`, `completionMode` or `pollInterval`), `InvalidDuration`, `InvalidRetryPolicy`, `JeopardyNotBeforeTimeout`, `SecretShapedValue` |
| 4 | references | `UnknownDependency`, `UnknownSystem` (via the `known_systems` callable, system-target steps only), `UnknownStep` (a `repeats`/`compensates` target that does not exist) |
| 5 | graph | `CyclicDependency` (names the cycle path `a -> b -> a`) over the **effective graph** |
| 6 | semantics | `InvalidFanOut`, `CompensationTargetNotAncestor`, `CompensationOnPonr` (incl. PONR ancestors), `DuplicateCompensation`, `DependsOnCompensation` |

**Secret-shaped values (TM-SC-1, best-effort — the real control is that auth
lives in the integration-hub registry and patterns only name systems):** the
validator scans **every string in the document**. A key name matching
`(?i)(secret|password|passwd|pwd|token|api[-_]?key|private[-_]?key|authorization|bearer|credential)`
is rejected, as is a value matching an AWS access-key id, a PEM header,
`Bearer …`, a JWT, or a high-entropy token (≥ 32 whitespace-free chars, Shannon
entropy ≥ 4.0 bits/char; UUIDs, ISO durations, known system ids and prose with
spaces are exempt by shape). The error names the step and field and **never
echoes the value**.

**Effective graph** (used by phases 5–6 and the expander): authored
`dependsOn` edges plus, for each `fanOut` F: every root member depends on each
of F's `dependsOn`, and F depends on every leaf member.

## Canonicalization and content hash

`content_sha256 = hex(SHA-256(canonical_json))` over the validated model of
`{dslVersion, steps}` **only** (`name`/`description` never affect
publishability). Canonical form: defaults materialized (`dependsOn=[]`,
`ponr=false`, empty `nonRetryableErrors`/absent `jeopardyAfter` omitted);
`steps` sorted by `id`, `dependsOn`/`repeats`/`nonRetryableErrors` sorted and
de-duplicated; durations normalized from total seconds; minimal decimal form
for `backoffCoefficient`; UTF-8, object keys sorted lexicographically, no
insignificant whitespace (JCS-style). Shuffling steps or keys never changes
the hash (Hypothesis property test); any semantic edit does. The stored
`content` is this canonical document.

## Plan-preview expander

`expand(document, sample) -> PlanPreview` is deterministic and pure — the
dry-run preview and (later) the real orchestration plan builder share it.
Sample validation (`InvalidSampleError`): unique site ids
(`^[A-Za-z0-9._-]{1,64}$`), ≤ 100 sites, a pattern with a `fanOut` needs a
non-empty site list, ≤ 500 expanded items.

- Item ids: a non-group step → `<id>`; a fan-out member → `<id>@<siteId>` per
  site in sample order; the `fanOut` step → one **join item** `<fanOutId>`
  (`siteId: null`) carrying its own retry/timeout/jeopardy/PONR (its timeout
  bounds the whole group).
- `dependsOn` rewrite: a same-group member reference → `d@x`; a reference from
  outside the group (or to another group's member) → **all** `d@site`; root
  members additionally get the fan-out's rewritten `dependsOn`; the join item
  depends on every leaf member instance.
- A `compensation` item has `role: compensate` and `compensates` = the item id
  it undoes (same site); it never gates anything.
- Every item carries `ponr`, `timeout`, `jeopardyAfter`, `retryPolicy` and the
  kind attributes; order is topological, ties by step id then site order.

Example (the Act-1 demo pattern, 3 sites) yields 12 items: `design`,
`cancel-design` (compensate), `activated`, `secure-site@A/B/C`,
`unsecure-site@A/B/C` (compensate), join `secure-sites`, `go-live` (PONR),
`notify`.

## Capability-target call steps (`add-capability-registry`)

Additive (ADR-0036): the delivered `callSystem` step gains a **capability
target form** — `capability` (lowerCamelCase, `^[a-z][A-Za-z0-9]{0,63}$`) with
optional `mappingId` and `parameters`, and **no** `system`, `operation`,
`completionMode` or `pollInterval` (the target system, operation and
completion mode come from the adapter resolved at plan-item creation). The
delivered system-target form is unchanged; `dslVersion` stays `1.0`; the
delivered system-targeted documents, their canonical shape and the golden
`fixtures/act1.json` content hash are unchanged.

- **Exactly one target form.** A `callSystem` step must declare either the
  system form or the capability form. Declaring a `capability` alongside any
  system-target field yields one `ConflictingTarget` issue per conflicting
  field (`stepId`, `field`, message naming the step and `capability`).
  Declaring neither form yields `MissingField` issues naming `system`,
  `operation` and `completionMode`; a system-target step missing a required
  field still reports `MissingField` for that field, and `poll` without
  `pollInterval` still reports `MissingField` for `pollInterval`. The
  capability form has no `pollInterval` requirement.
- **Syntax only at save/publish.** Validation checks the capability-name
  syntax (invalid names such as `ActivateService` or `activate_service` fail
  the field pattern in phase 1 → `InvalidStep`, `field: capability`) and the
  target exclusivity only. **Capability-registry membership is NOT checked at
  pattern save, dry run or publish** — a capability name is not passed to
  `known_systems`, and the capability form is accepted even when every system
  predicate returns false. Registry membership is validated at routing
  resolution at plan-item creation (an unregistered capability is rejected
  then, outside this library).
- **Dry-run preview stays unresolved.** `expand` adds `capability` to the
  previewed item's attributes and performs **no integration-hub call**: a
  capability-target preview item carries `capability` only — no adapter id,
  routing-rule id, system, operation, completion mode or `pollInterval`. The
  expander remains pure (no I/O, no clock), and system-target preview items
  keep the delivered shape without `capability`.
- **Secret scan** covers `capability` and `parameters` like every other step
  field (a secret-shaped value or key → `SecretShapedValue`, never echoed).

Example (validates with any `known_systems` predicate; `expand` with sample
site `site-a` previews `provision-device` carrying only
`{"capability": "provisionDevice"}` and `activate` carrying only
`{"capability": "activateService"}`, with `activate` depending on
`provision-device`):

```json
{
  "dslVersion": "1.0",
  "steps": [
    {
      "id": "provision-device",
      "kind": "callSystem",
      "capability": "provisionDevice",
      "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
      "timeout": "P1D",
      "jeopardyAfter": "PT12H",
      "ponr": false
    },
    {
      "id": "activate",
      "kind": "callSystem",
      "capability": "activateService",
      "mappingId": "acme-activate-req",
      "parameters": {"region": "US"},
      "dependsOn": ["provision-device"],
      "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT1S", "backoffCoefficient": 1, "maxInterval": "PT1S"},
      "timeout": "P1D",
      "ponr": true
    }
  ]
}
```

A capability step that also declares `system`/`operation`/`completionMode`
(or `pollInterval`) is rejected with `ConflictingTarget`; a `callSystem` step
with neither `capability` nor the three system-target fields is rejected with
`MissingField` for `system`, `operation` and `completionMode`. `services/service-catalog`
consumes this same validation for pattern save/publish/dry run (syntax and
exclusivity only — see `services/service-catalog/README.md`).

## Decomposition evaluation (ADR-0007)

`evaluate(rule, item)` applies the rule's condition — a list of
`{characteristic, op, value}` predicates (`eq`/`in`/`between`, AND, ≤ 20, one
per characteristic) — to an order item and returns the ordered targets:

- Type fit is validated at save time against declared characteristics
  (`InvalidConditionError`); comparison is **without coercion** (a string
  `"500"` never equals integer 500; booleans are not numbers; numerics use
  `Decimal`; `between` boundaries are inclusive).
- A predicate whose characteristic is **absent** from the item does not hold
  (no error).
- A `perItem` target yields one result with `siteId: null`; a `perSite` target
  yields one result per site **in sample order**. Each result carries the
  mapped characteristics (`{from, to}` pairs; an absent source is omitted, not
  an error).
- Outcomes: `MATCHED`, `NO_APPLICABLE_RULE` (active rule exists, condition
  false), `NO_ACTIVE_RULE` — the latter two with empty results.

Input bounds (TM-SC-2) are enforced by `validate_evaluation_input()`: ≤ 100
characteristics with names `^[A-Za-z][A-Za-z0-9._-]{0,63}$`, string values
≤ 256 chars, ≤ 100 sites with unique ids.

## Run and test locally

From this directory (the workspace is discovered automatically):

```bash
uv run pytest -q                          # unit tests (185 passing — pure, no AWS)
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

Tests include one fixture per validation code, golden-file expander tests
(1 and 3 sites), golden-table evaluator tests, and Hypothesis properties
(hash determinism under shuffling; evaluation determinism). For
`add-capability-registry` they also cover the capability-target form,
`ConflictingTarget`/`MissingField` cases, the unchanged delivered golden hash,
capability canonical shape/shuffle invariance, the unresolved capability
preview and dry-run purity.

## Links

- Contract (normative DSL schema): `contracts/openapi/service-catalog.yaml`
  (`Step` / `FulfillmentPattern` component schemas; 1.2.0 documents both
  `callSystem` target forms and the unresolved `PlanPreviewItem.capability`)
- ADRs: `docs/adr/0006-fulfillment-pattern-dsl-versioned-data-contract.md`,
  `docs/adr/0007-decomposition-rule-conditions-restricted-predicates.md`,
  `docs/adr/0036-capability-targeted-call-steps-additive-dsl-form.md`
- Change: `openspec/changes/archive/2026-12-06-add-service-catalog/` (design D3, › The
  fulfillment-pattern DSL 1.0),
  `openspec/changes/archive/2026-12-29-add-capability-registry/` (spec delta
  `specs/fulfillment-patterns/spec.md`)
- Consumers: `services/service-catalog` (validation, dry run, evaluation) and
  `services/orchestration` (plan build/execution expander)