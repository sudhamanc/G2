# Proposal

## Why

Every Galaxy component (AGENTS.md §2.1) repeats the same cross-cutting obligations: TMF630 resource and error shapes, correlation-id propagation, structured logging, optimistic-concurrency-safe data access, transactional outbox events in the CloudEvents/TMF688 envelope, and idempotent command handling (§2.4, §8.1–§8.5). Without one shared library, each of the ~15 components would re-implement — and drift from — these conventions, and the showcase's promise that "every component inherits the same behavior" would be unverifiable. Change 1 (`add-platform-baseline`) delivered the repo tooling and a stdlib-only health handler; this change builds the shared `galaxy_common` library in `packages/py-common` that every later change (identity-access, event-hub, and the whole order walking skeleton) is built on.

## What Changes

- New workspace package `packages/py-common` exposing the shared library (`galaxy_common`), consumed by all Python services; picked up automatically by the root tooling command with no configuration change.
- **Observability foundation:** structured JSON log records that always carry `correlation_id`; correlation id inherited from the inbound `X-Correlation-Id` header or generated, echoed on the response, and propagated through events and asynchronous invocations; tracing context and metrics emission available to every handler.
- **TMF base resource models:** shared resource serialization carrying `id`, `href`, `@type`, and `@baseType`/`@schemaLocation` (TMF630 conventions, §8.1).
- **TMF error model:** shared error shape (`code`, `reason`, `message`, `status`, `referenceError`, `@type`) with the standard status mapping (validation → 400, authentication → 401, authorization → 403, not-found → 404, state conflict → 409, downstream unavailability → 503), plus a catch-all that turns any unexpected exception into a TMF-shaped 500 with no internal detail leaked — this folds in carried-forward follow-up **RC-02** (the health handler's narrow `except`) as a library-level guarantee every future handler inherits.
- **Data-access helpers with optimistic-concurrency retry:** transactional access to the domain data store that retries serialization conflicts with jittered backoff up to a bounded attempt count, then surfaces a TMF-shaped error; parameterized statements only.
- **Transactional outbox and event envelope:** event rows written in the same transaction as the state change they describe (no event without its state change and vice versa), published as CloudEvents 1.0 envelopes with `type = galaxy.<component>.<TmfEventType>`, `source`, `subject` = resource id, and `correlationid`/`orderid` extensions (§2.4).
- **Idempotency helpers:** command handling keyed by `Idempotency-Key` or a natural key (e.g. CPQ `externalId`); duplicate submissions return the original result without repeating side effects, including under concurrent duplicates (§8.2).
- **Secret hygiene:** log records, error bodies and event payloads must never contain secret values.
- A **sample handler** built on the library that demonstrates the conventions end to end (structured logs with correlation id, TMF-shaped errors, idempotent duplicate returning the original result) with contract/unit tests proving duplicate submissions return the original result.
- No breaking changes: `services/health` stays stdlib-only for now (migration is explicitly not required); no existing spec's requirements change.

## Capabilities

### New Capabilities

- `py-common`: The observable contract of the shared Python library — correlation-aware structured logging, TMF base resource and error models, optimistic-concurrency data access, transactional outbox with the TMF688/CloudEvents envelope, idempotent command handling, and secret hygiene — as demonstrated by a sample handler and library contract tests. (Shared library, not a §2.1 component capability; per the roadmap it still carries proposal/spec artifacts describing observable behavior, mirroring how `platform-baseline` did.)

### Modified Capabilities

- None. `platform-baseline` requirements are unchanged; the baseline health handler is not migrated.

## Impact

- **Code:** new `packages/py-common` workspace (Python package `galaxy_common`) plus a sample-handler workspace under the standard services layout; root uv workspace and `npm run check` pick both up automatically (baseline tooling, no config change).
- **Contracts:** no new public OpenAPI/AsyncAPI contracts; the sample handler's behavior is exercised by library contract/unit tests. (The event envelope shape it produces is the contract `add-event-hub` will formalize as AsyncAPI channels.)
- **Events:** none published by this change itself; the outbox helper defines the envelope every later component's events will use (`galaxy.<component>.<TmfEventType>`, `correlationid`/`orderid` extensions).
- **Data:** no new tables; the data-access helper defines the OCC-retry convention later changes' tables build on.
- **UIs / agents / simulators:** none touched.
- **TMF APIs:** no API is owned or exposed by this change; the library implements the TMF630 conventions (§8.1) and TMF error model that all TMF-owning components (TMF620/622/633/641/646/672/688/…) will inherit.
- **Dependencies:** adds the platform's first Python runtime dependencies (observability, validation, data-store access, event-envelope libraries) to the workspace lock; dependency audits (§8.6) run on the new lock surface.

## Out of scope

- Migrating `services/health` to the library — it stays stdlib-only; the sample handler is the first consumer pattern (per handoff).
- The event bus, hub/listener registration, outbox sweeper and DLQ redrive — `add-event-hub` (change 4); this change only defines the envelope and the transactional outbox write.
- Authentication/authorization enforcement — `add-identity-access` (change 3); the library only shapes 401/403 errors when a caller reports them.
- Durable-execution helpers (steps, callbacks, sagas, rollover) — governed by the `galaxy-durable-functions` conventions and built by the orchestration changes.
- Concrete table design and per-component data models — each component's own change.
- Carried-forward follow-ups from change 1 that do not belong here, with pointers: **SR-01** (Lambda execution-role scoping — devops, when shared constructs mature), **SR-02** (pin uv in Docker bundling fallback — devops), **SR-03** (Python 3.13 deprecation horizon — roadmap note), **RC-01** (smoke-test env-var validation — devops), **RC-03** (root tooling runs contract/script suites — devops), **RC-04…RC-08** (tooling/script nits — devops), **TM-01** (version-string fingerprint — `add-identity-access`).

## Assumptions

- `py-common` is shared infrastructure, not a §2.1 capability folder; its spec folder `py-common` describes library contract behavior validated by tests, per the roadmap's assumptions.
- "Observable behavior" for a library means: what a handler built on it logs, returns, persists and publishes, and what its contract tests can assert — not internal class or module structure.
- The domain data store is the platform's single relational store (AGENTS.md §5); the spec says "domain data store" rather than naming it.
- Retry counts, backoff bounds and envelope field values are design-level decisions for the LLD; the spec fixes only the observable guarantees (bounded retries, jittered backoff, required envelope fields).
- The sample handler is test/demo scaffolding, not a deployed public endpoint; it needs no new infrastructure beyond what the baseline stack pattern provides.

## Demo story

A viewer runs the library's contract tests and watches a sample handler built on `galaxy_common`: one request arrives with a correlation id, its structured JSON log line carries that same id, and a deliberately failing branch answers with a TMF-shaped error body (`code`/`reason`) instead of a raw stack trace. The viewer then sends the same command twice with the same idempotency key — the second submission returns the original result, the side effect happened exactly once, and the persisted outbox row shows the state change and its event committed atomically in the CloudEvents envelope (`galaxy.<component>.<TmfEventType>`, `correlationid`/`orderid`). This is the proof that every later component inherits the platform's TMF, correlation, idempotency and event conventions for free.