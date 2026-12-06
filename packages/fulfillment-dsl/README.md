# `packages/fulfillment-dsl` — `galaxy_fulfillment_dsl`

Pure (no AWS, no I/O, depends only on pydantic) fulfillment-pattern DSL library used by
`services/service-catalog` (validation, dry run, decomposition evaluation) and later by the
orchestration plan builder. Change: `add-service-catalog` (design D3).

| Module | Purpose |
|---|---|
| `models` | Pydantic v2 `extra="forbid"` pattern/step models |
| `durations` | ISO-8601 `P[nD][T[nH][nM][nS]]` parse/normalize |
| `canonical` | canonical JSON + SHA-256 content hash |
| `validate` | six-phase validator |
| `expand` | plan-preview expander |
| `conditions` / `evaluate` | decomposition rule conditions and evaluator (ADR-0007) |

Modules are skeletons until tasks 3.1–3.6 land.
