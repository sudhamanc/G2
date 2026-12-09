# model-registry

The Galaxy model-registry component (change `add-model-registry`): the
platform's single place to hold, validate and hand out bring-your-own-model
configuration (AGENTS.md §2.5).

**Status: scaffolding (build groups 1–5 in progress).** The full README
(API surface, resolution contract, R2/R3 handling, env vars, M2M seam, hub
events) is task 8.1 (tech-writer, deferred to post-build).

## Layout

- `src/model_registry/` — the component (design §9 module layout).
- `migrations/` + `outbox/` — DSQL migrations (one DDL statement per file;
  the outbox files are derived from py-common's `OUTBOX_DDL`).
- `tests/` — unit tests (no AWS; fakes + moto).

## Contracts

- `contracts/openapi/model-registry.yaml` — the 16-operation API
  (TMF630-styled, no TMF number).
- `contracts/asyncapi/model-registry.yaml` — the two hub events.
