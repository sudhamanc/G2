# Design

## Context

See `proposal.md` — Why. Change 1 (`add-platform-baseline`, archived) delivered the repo tooling (uv workspace with `packages/py-common` already in the members glob, glob-driven root scripts, `scripts/workspace-tasks.mjs`) and a stdlib-only health handler. This change builds the shared `galaxy_common` library that changes 3–4 and the whole order walking skeleton are built on.

Constraints that shape this design:

- AGENTS.md §2.4 (event envelope, outbox, layered retry ownership), §5 (stack: Python 3.13, Powertools, Pydantic v2, Aurora DSQL, DynamoDB, EventBridge), §8.2 (sync/async idempotency), §8.4 (DSQL rules: OCC retry, parameterized SQL only, jsonb not indexable), §8.5 (typed code, secrets only in Secrets Manager, correlation propagation) are decided and binding.
- The `galaxy-dsql` skill fixes the OCC convention: retry the whole transaction on serialization conflicts (`SQLSTATE 40001` / DSQL code `OC000`) with jittered exponential backoff, at most 5 attempts, and puts it in `galaxy_common.db.transaction()`. This change is where that convention becomes real code.
- The library must be **fully testable without a deployed environment** (handoff note): unit tests use in-memory fakes and moto; DSQL helpers must be testable without a live cluster.
- No new infrastructure: the sample handler is test/demo scaffolding, not a deployed public endpoint (proposal assumption). The EventBridge bus, hub/listener, outbox sweeper and DLQ redrive belong to `add-event-hub` (change 4); this change only defines the envelope and the transactional outbox write.
- Root tooling must pick up the new workspaces with zero configuration change (baseline decision 7: glob-driven discovery, marker-file skip rule).

## Goals / Non-Goals

**Goals:**

- One `galaxy_common` package whose six areas (observability/correlation, TMF base models, TMF error model, DSQL access with OCC retry, outbox/events, idempotency) plus secret hygiene are the single implementation every component inherits.
- A handler-factory convention so a component handler is a thin function, and the library guarantees: correlation id on every log record and response, TMF-shaped errors with the standard status mapping, contained unexpected failures (TMF-shaped 500, no internal detail), at-most-once side effects per idempotency key.
- An outbox convention: state change and event row commit in one DSQL transaction; events published as CloudEvents 1.0 envelopes with `type = galaxy.<component>.<TmfEventType>` and `correlationid`/`orderid` extensions.
- A minimal sample handler under `services/` that is executable documentation of all of the above, proven by contract/unit tests (duplicate submission returns the original result).

**Non-Goals (design-level boundaries beyond the proposal's scope list):**

- No deployed artifact in this change: no new CDK stacks, no new AWS services, no public endpoint. The sample handler runs in tests only.
- No event bus, hub/listener registration, outbox sweeper, DLQ redrive (change 4); the library provides the envelope, the transactional write and a publisher *abstraction* — not the bus.
- No durable-execution helpers (steps, callbacks, sagas, rollover) — orchestration changes own those; the library only provides the correlation-carrying async-invocation helper they will use.
- No authn/authz enforcement (change 3); the library only shapes 401/403 errors when a caller reports them.
- No migration of `services/health` (stays stdlib-only), no concrete per-component tables, no AsyncAPI/OpenAPI contracts (the sample handler is not a public API).

## Decisions

1. **One package, six submodules, src layout.** `packages/py-common/` is a uv workspace member (already in the root members glob) exposing `galaxy_common` with submodules `observability`, `tmf`, `db`, `events`, `idempotency`, `secrets` and a top-level `handler` factory. *Alternative considered:* separate packages per area — rejected; one distribution keeps versioning, locking and consumption trivial for ~15 services, and the areas are tightly coupled (the handler factory wires all of them).
2. **Handler-factory pattern: one decorator wires everything.** `galaxy_common.handler` exposes a factory (e.g. `tmf_handler`) that wraps a thin business function and guarantees: Powertools logger/tracer/metrics setup with `correlation_id` injected on every record (inherited from `X-Correlation-Id`, else generated, echoed on the response), mapped-error → TMF error response, catch-all → TMF-shaped 500 with no internal detail (logged with the correlation id), and optional idempotency wrapping. This is how RC-02 (change 1's narrow `except`) becomes a library-level guarantee instead of a per-handler discipline. *Alternative considered:* middleware-style composition left to each service — rejected; it re-opens exactly the drift this change exists to prevent.
3. **OCC retry lives in `galaxy_common.db.transaction()`, bounded at 5 attempts.** Whole-transaction retry on `40001`/`OC000` with jittered exponential backoff; exhaustion surfaces a TMF-shaped 503. The transaction helper takes an injectable connection/executor so unit tests drive it with a fake that raises simulated serialization conflicts — no live cluster needed (handoff note). Parameterized statements only; the helper never builds SQL from strings.
4. **Outbox: library owns the envelope, the transactional write and a `Publisher` protocol; the bus arrives in change 4.** The library provides the outbox row convention (`outbox(id uuid, aggregate_id, event_type, payload jsonb, created_at, published_at null)` — per the `galaxy-dsql` skill), an `OutboxWriter` that inserts rows *inside the caller's transaction* (same connection), a CloudEvents 1.0 envelope builder, and a `Publisher` protocol with an EventBridge implementation for later. Tests use an in-memory publisher, so the sample handler proves atomicity and envelope shape with no bus. *Alternative considered:* publishing directly to EventBridge inside the transaction — rejected; it breaks the atomicity guarantee and violates §2.4's outbox rule.
5. **Idempotency: Powertools idempotency (DynamoDB) for `Idempotency-Key`, unique constraints for natural keys.** The library resolves the key (header first, then a caller-declared natural key such as CPQ `externalId`), stores the original status+body, and returns it on duplicates — including concurrent duplicates, which the conditional-write `IN_PROGRESS` record settles. Natural-key duplicates are additionally protected by unique indexes (e.g. `product_order(external_id)`); the library maps the unique-violation to "already processed" semantics. DynamoDB access is moto-testable. *Alternative considered:* natural-key-only idempotency — rejected; §8.2 requires both entry points and the header path must work for commands with no natural key.
6. **Secret hygiene by construction: redaction filter + containment rules.** A logging filter masks values of known sensitive keys (authorization headers, token/secret/key fields) on every record; the error model never includes exception text in responses; the outbox payload builder rejects (raises) payloads containing configured secret patterns rather than silently publishing them. Contract tests assert credential values never appear in logs, error bodies or event payloads (spec requirement). Secrets themselves are only ever referenced by Secrets Manager ARN — the library never reads or stores secret values.
7. **Correlation crosses async boundaries via explicit helpers.** Events carry `correlationid` (envelope extension); the library provides an async-invocation helper that stamps the current correlation id into the invocation payload/client context and an extraction helper for the receiving side (event consumers and async invocations both restore it into the logger context). Durable executions will adopt the same convention in the orchestration changes.
8. **Sample handler = executable documentation, not a feature.** A minimal `services/` workspace depending on `galaxy_common` (uv workspace source), exposing one idempotent command that changes state and writes an outbox row in one transaction, with deliberately failing branches. All external edges (DSQL, DynamoDB, publisher) are faked/moto'd, so its tests run anywhere. It is not deployed and has no public contract.
9. **No ADRs.** Every decision above sits inside AGENTS.md §2/§5/§7/§8 — no new service, no new pattern that deviates from a decided default, no infrastructure. Per the handoff instruction, ADRs are only for deviations; there are none.

## Risks / Trade-offs

- [Library API churn while ~15 services consume it] → The library is versioned in the workspace lock; every consumer change goes through OpenSpec, so contract changes are reviewable. Contract tests on the six areas are the stability gate.
- [Local Postgres accepts things DSQL rejects] → Unit tests use fakes (no SQL dialect assumptions); any integration test against local Postgres is restricted to the DSQL-supported subset, and a dev DSQL run remains the source of truth (galaxy-dsql skill rule).
- [Powertools idempotency stores the response in DynamoDB (size-limited)] → The library stores status + serialized body with a size guard; large results are a known limit to handle per-component later (documented, not solved here).
- [Over-fitting the sample handler] → It demonstrates conventions only; no business logic, no deployment. If it grows, it has drifted from its purpose.
- [Correlation loss across durable executions] → Out of scope here; the helper convention is set now, orchestration changes adopt it. Flagged for the technical designer.
- [Redaction by pattern can miss novel secret shapes] → Accepted for a showcase; the filter covers the platform's known sensitive keys plus AWS access-key ids **and secret access keys** (40-char base64, TM-03), and the stronger guarantee (secrets never enter code paths that log) is enforced by §8.5 rules and the security review. The limitation remains: pattern-based detection is not exhaustive.

## Migration Plan

Greenfield — no data, no deployed state, no consumers to migrate.

1. Create `packages/py-common` (uv member, already in the root glob) and the sample-handler workspace under `services/`; both are auto-discovered by `scripts/workspace-tasks.mjs` (marker-file rule), so no tooling change.
2. `uv lock` refreshes the workspace lock with the platform's first runtime dependencies; run dependency audits (`pip-audit`, §8.6) on the new lock surface.
3. Root `npm run check` must pass with zero configuration change (spec requirement); a deliberately failing library test must fail it (spec scenario).
4. No deploy step, no rollback needed — nothing is deployed by this change.

## Open Questions

- Exact retry parameter defaults (initial interval, backoff coefficient, max interval) — design-level, tunable without spec impact (spec fixes only "bounded, jittered, TMF 503 on exhaustion").
- Whether the sample handler lives at `services/sample-handler` or `services/py-common-sample` — naming only.
- Whether the EventBridge `Publisher` implementation is written now (against a bus that does not exist until change 4) or deferred to `add-event-hub` — deferrable; the protocol and in-memory publisher satisfy every spec scenario here.

## High-level design

### Component view

```mermaid
flowchart TB
  subgraph repo["Repository"]
    subgraph pkg["packages/py-common — galaxy_common  [NEW]"]
      OBS["observability\nPowertools setup,\ncorrelation context"]
      TMF["tmf\nbase resource models,\nerror model + status map"]
      DB["db\nDSQL access,\ntx() OCC retry"]
      EVT["events\noutbox writer,\nCloudEvents envelope,\nPublisher protocol"]
      IDP["idempotency\nkey resolution,\nDynamoDB store"]
      SEC["secrets\nredaction filter,\npayload guard"]
      HOF["handler\nfactory: wires all six"]
    end
    subgraph sample["services/sample-handler  [NEW]"]
      SH["sample command handler\n(state change + outbox row,\nidempotent, failing branches)"]
      FAKES["test fakes:\nin-memory DSQL executor,\nmoto DynamoDB,\nin-memory Publisher"]
    end
    TOOLING["root tooling\nnpm run check\n(glob discovery — unchanged)"]
    FUTURE["future services\n(identity-access, event-hub,\norder walking skeleton)  [FUTURE]"]
  end

  subgraph aws["AWS us-east-2 — nothing new in this change"]
    EB["EventBridge custom bus\n(add-event-hub, change 4)"]
    DSQL["Aurora DSQL\n(later changes)"]
    DDB["DynamoDB\n(idempotency, later changes)"]
  end

  HOF --> OBS & TMF & DB & EVT & IDP & SEC
  SH --> HOF
  SH --> FAKES
  TOOLING -. auto-discovers .-> pkg & sample
  FUTURE -. depends on via uv workspace .-> pkg
  EVT -. publishes to, later .-> EB
  DB -. connects, later .-> DSQL
  IDP -. stores in, later .-> DDB
```

Solid = created by this change; dashed = reserved shape for later changes. No AWS resource is created or modified by this change.

### Responsibilities and TMF mapping

This change creates no TMF resources and touches no §2.1 component; the table records what the library implements so later changes validate against it.

| Component | Responsibility in this change | TMF API / resource | Capability |
|---|---|---|---|
| `galaxy_common.observability` | Structured JSON logs with `correlation_id` on every record; header inherit/generate/echo; tracing + metrics setup; correlation across async boundaries | — (implements §8.1/§8.5 conventions) | `py-common` (non-§2.1) |
| `galaxy_common.tmf` (resources) | Base resource serialization: `id`, `href`, `@type`, `@baseType`/`@schemaLocation` | TMF630 resource conventions (all TMF6xx resources) | `py-common` |
| `galaxy_common.tmf` (errors) | TMF `Error` shape (`code`, `reason` required; `message`, `status`, `referenceError`, `@type`); status mapping 400/401/403/404/409/503; contained 500 | TMF `Error` schema (§8.1) | `py-common` |
| `galaxy_common.db` | Transactional DSQL access; bounded jittered OCC retry; parameterized SQL only; migration runner convention | — | `py-common` |
| `galaxy_common.events` | Transactional outbox write; CloudEvents 1.0 envelope (`galaxy.<component>.<TmfEventType>`, `correlationid`/`orderid`); Publisher protocol | TMF688 event payload conventions | `py-common` |
| `galaxy_common.idempotency` | `Idempotency-Key` / natural-key resolution; at-most-once side effects; original result on duplicates | §8.2 `Idempotency-Key` header convention | `py-common` |
| `galaxy_common.secrets` | Redaction filter; secret-pattern guard on event payloads | — | `py-common` |
| Sample handler (`services/`) | Executable documentation of all of the above; proves duplicate → original result in tests | — (not a public API) | `py-common` |

### Key flows

**Sync path — a command handled through the library (the sample handler's path):**

```mermaid
sequenceDiagram
  participant C as Caller (test client)
  participant H as Handler factory (galaxy_common.handler)
  participant L as Powertools logger
  participant D as db.transaction()
  participant O as OutboxWriter
  participant P as Publisher (in-memory in tests)

  C->>H: POST command, X-Correlation-Id: corr-abc-123
  H->>L: set correlation_id=corr-abc-123 (or generate)
  H->>H: resolve idempotency key (header / natural key)
  alt duplicate key, already processed
    H-->>C: stored original status + body (no side effect)
  else first submission
    H->>D: begin transaction
    D->>D: state change (parameterized SQL)
    D->>O: insert outbox row (same transaction)
    alt serialization conflict (40001/OC000)
      D->>D: retry whole tx, jittered backoff, <= 5 attempts
    end
    D-->>H: commit (both rows atomic)
    H->>P: publish envelope (type=galaxy.<component>.<TmfEventType>, subject=resource id, correlationid=corr-abc-123, orderid=...)
    H->>L: structured log records (all carry correlation_id)
    H-->>C: 201 + X-Correlation-Id: corr-abc-123
  end
```

**Async path — correlation across boundaries:**

```mermaid
sequenceDiagram
  participant H as Originating handler (corr-abc-123)
  participant A as Async invoke helper
  participant W as Invoked handler
  participant P as Publisher / bus (change 4)
  participant K as Event consumer (change 4)

  H->>A: async work, correlation stamped into payload/client context
  A->>W: invocation
  W->>W: extract correlation, restore into logger context
  Note over W: log records carry corr-abc-123
  H->>P: outbox publish (envelope extension correlationid=corr-abc-123)
  P->>K: delivery (change 4; consumer dedupes on eventId)
  K->>K: restore correlationid from envelope into logger context
```

**Failure paths:**

```mermaid
sequenceDiagram
  participant C as Caller
  participant H as Handler factory
  participant D as db.transaction()
  participant L as Powertools logger

  rect rgb(255, 235, 235)
    Note over C,D: OCC retry exhaustion
    C->>H: command
    H->>D: transaction
    D-->>D: conflict on every attempt (<= 5, jittered backoff)
    D-->>H: TMF-shaped 503 (code/reason non-empty)
    H-->>C: 503 + TMF Error body
  end

  rect rgb(255, 235, 235)
    Note over C,L: Unexpected exception (RC-02 containment)
    C->>H: command
    H->>H: unmapped exception raised
    H->>L: log full detail WITH correlation_id
    H-->>C: 500 + TMF Error body, generic message, no stack trace
  end

  rect rgb(255, 235, 235)
    Note over C,D: Transaction failure leaves no orphan event
    C->>H: command (state change + outbox row)
    H->>D: transaction fails before commit
    D-->>H: rollback — neither state change nor outbox row exists
    H-->>C: mapped error (or contained 500)
  end
```

**Idempotency flow (concurrent duplicates):**

```mermaid
sequenceDiagram
  participant C1 as Submission 1 (key-1)
  participant C2 as Submission 2 (key-1, concurrent)
  participant I as Idempotency store (DynamoDB)
  participant B as Business logic + transaction

  C1->>I: conditional write key-1 -> IN_PROGRESS
  C2->>I: conditional write key-1 -> rejected (already IN_PROGRESS)
  I-->>C2: wait/poll for completion
  C1->>B: execute side effect exactly once
  B-->>C1: result (status + body)
  C1->>I: store result for key-1
  I-->>C2: original result — same status and body
```

### Events

This change publishes **no events on a real bus** (the bus is change 4). What it defines is the envelope every later component's events will use:

| Direction | CloudEvents `type` | Producer | Consumers | Purpose |
|---|---|---|---|---|
| Defined here, emitted later | `galaxy.<component>.<TmfEventType>` (e.g. `galaxy.product-ordering.ProductOrderStateChangeEvent`) | every component via `galaxy_common.events` | per-consumer SQS queues (change 4) | TMF688 event delivery |

Envelope contract (fixed by the spec): CloudEvents 1.0; `source` identifies the publishing component; `subject` = affected resource id; extensions `correlationid` and `orderid`; payload carries `eventId`, `eventTime`, `eventType`, `correlationId`. The sample handler produces this envelope through an in-memory publisher in tests — the shape is the contract `add-event-hub` formalizes as AsyncAPI channels.

### Data ownership

The library owns **conventions, not tables**:

| Data | Owner | Note |
|---|---|---|
| Domain tables | each component (its own change) | `<component>_` prefix or schema per component; never read another component's tables |
| `outbox` rows | the component writing the state change | one outbox table per component database scope; row convention fixed by the library (`id, aggregate_id, event_type, payload jsonb, created_at, published_at`) |
| Idempotency records | `galaxy_common.idempotency` (DynamoDB store) | key → status/result; TTL-managed |
| Read models / projections | fed by events (change 4 onward) | never from querying executions |

No new tables are created by this change (proposal Impact).

### Integration

No external systems are touched: no connectors, no simulators, no callbacks, no live onboarding. The library's only outbound edges (DSQL, DynamoDB, EventBridge) are exercised through fakes/moto in tests and arrive as real resources in later changes.

### Agents and MCP

None. No MCP tools, no ADK agents, no model profiles in this change.

### Security

- **Trust boundaries:** the library runs inside each component's Lambda execution environment; it adds no network edge. The sample handler has no deployed edge at all.
- **Authn/AuthZ:** not enforced here (change 3); the error model shapes 401/403 when a caller reports them.
- **Error containment:** unexpected exceptions never leak stack traces, exception text or configuration into responses (TMF-shaped 500, generic message) — this closes RC-02 as a library guarantee.
- **Secrets:** values are never read, stored or logged by the library; only Secrets Manager ARNs are referenced. The redaction filter masks known sensitive keys on every log record; the outbox payload guard rejects payloads matching secret patterns rather than publishing them. Contract tests assert credential values appear in no log record, error body or event payload (spec requirement).
- **SQL safety:** parameterized statements only; the db helper provides no string-building path (§8.4).
- **Data classification:** no PII is introduced by the library; event payloads carry TMF resource fields, which later components classify.
- Flagged for the security reviewer: the redaction approach is pattern/allowlist-based (known sensitive keys), not exhaustive — accepted limitation recorded in Risks.

### NFRs

| NFR | Target |
|---|---|
| Library overhead per request | negligible (< ~5 ms added: logging setup, correlation, error mapping); no I/O added beyond the component's own |
| OCC retry bound | ≤ 5 attempts, jittered exponential backoff; exhaustion → TMF 503, never an infinite retry storm |
| Showcase volumes | test-suite scale only; no deployed load in this change |
| Testability | full unit-test coverage with fakes/moto; no deployed environment required (handoff requirement) |
| Availability | n/a (library); consumers inherit their own |
| **Idle cost** | **$0 — no new AWS service, no deployed resource.** The change adds code and tests only. No hourly-charged service is introduced; even the later-deployed sample handler would ride existing Free-plan services (Lambda, DynamoDB, EventBridge — all per-request/per-use) |

### AWS fit

Services used: **none new**. The library targets services already in the stack (Aurora DSQL, DynamoDB, EventBridge custom bus, CloudWatch Logs, Lambda) but creates no infrastructure; the sample handler is not deployed.

- Region: nothing deployed; when later changes deploy the sample handler it lands in `us-east-2` via the existing baseline constructs.
- No banned services: no Lambda@Edge, StackSets, MSK, Kinesis, MQ, ElastiCache, NAT/VPC, cross-Region features.
- Dependencies added to the workspace lock are audited (`pip-audit`, §8.6) as part of this change.
- Confirmed compliant with AGENTS.md §2/§5/§7. **No deviation requiring an ADR.**

### For detailed design

Questions the technical designer must answer (left deliberately open here):

1. Exact module layout and public API surface of `galaxy_common` (function/class signatures per area; `__init__` exports; Pydantic v2 model definitions for the TMF base resource and `Error` shapes, including `@type`/`@baseType` alias handling).
2. Handler factory signature and wiring order (logger vs tracer vs idempotency wrapping; how a handler declares its idempotency key source and natural-key extractor; response serialization for stored idempotency results and the size guard).
3. DSQL connection management: connector choice (psycopg connector vs SQLAlchemy dialect), IAM auth-token acquisition and caching, connection reuse across warm invocations, and the injectable executor interface that makes `transaction()` unit-testable without a cluster.
4. Outbox: exact DDL for the outbox table (respecting DSQL limits — jsonb payload, uuid PK, `published_at` index for the future sweeper), the `OutboxWriter` API inside a caller transaction, the envelope builder's field mapping, and the `Publisher` protocol shape (EventBridge implementation deferred or stubbed — see Open Questions).
5. Idempotency store schema (DynamoDB key schema, TTL, status/result encoding), duplicate-wait behavior for concurrent submissions, and the natural-key unique-violation mapping.
6. Redaction filter implementation (which keys/patterns, Powertools logger integration point) and the outbox payload guard's pattern set.
7. Async-invocation helper: payload/client-context shape for carrying the correlation id, and the extraction helper shared by event consumers and async handlers.
8. Sample handler specifics: endpoint shape, fake wiring (in-memory DSQL executor, moto DynamoDB, in-memory publisher), and the test matrix proving each spec scenario (duplicate → original result, atomic commit, contained 500, redaction).
9. Packaging: `pyproject.toml` (hatchling, src layout), mypy --strict configuration, dependency list for the lock, and how the sample handler declares its `galaxy_common` workspace source.

## Detailed design

*Technical designer, 2026-12-04. Answers the nine "For detailed design" questions from the HLD (mapping table at the end) and the three HLD Open Questions. Dependency shapes verified against current docs/registries before designing: Powertools for AWS Lambda (Python) **3.41.0** (`Logger`/`Metrics`/`Tracer` top-level exports; idempotency module exports `idempotent`, `idempotent_function`, `IdempotencyConfig`, `DynamoDBPersistenceLayer`, `BasePersistenceLayer`), **aurora-dsql-python-connector 0.2.7** (`aurora_dsql_psycopg.connect(...)`, IAM token auto-generated, psycopg 3.3.x underneath), **cloudevents 2.2.0**, **psycopg 3.3.9**.*

### Contracts

**This change adds or changes no files under `contracts/`.** The proposal's Impact section states this explicitly ("no new public OpenAPI/AsyncAPI contracts"), and the design holds that line:

- The sample handler is not deployed and is not a public API — it has no OpenAPI contract; its behavior is proven by library contract/unit tests (proposal Impact, HLD non-goals).
- The event envelope the library produces **is** a contract in the making: CloudEvents 1.0 with `type = galaxy.<component>.<TmfEventType>`, `source = urn:galaxy:<component>`, `subject` = resource id, extensions `correlationid`/`orderid`, and the TMF payload fields `eventId`/`eventTime`/`eventType`/`correlationId` (galaxy-tmf-apis skill). Its exact field mapping is fixed here (Events subsection below) and is the contract `add-event-hub` (change 4) formalizes as AsyncAPI channels. The library's envelope-builder unit tests are the interim contract tests.
- No Redocly lint applies (no contract files). The existing `contracts/openapi/health.yaml` is untouched.

### Module layout and public API (HLD question 1)

One distribution, src layout, six submodules plus `handler` and `testing`:

```text
packages/py-common/
  pyproject.toml
  README.md
  src/galaxy_common/
    __init__.py        # curated re-exports (the public surface below)
    observability.py   # correlation context, logging/tracing/metrics setup, async-boundary helpers
    tmf.py             # TmfResource / polymorphic base models, TmfError, TmfApiError, status mapping
    db.py              # Executor protocol, DsqlConnectionProvider, transaction() with OCC retry, migrate()
    events.py          # OutboxWriter, envelope builder, TMF payload builder, Publisher protocol
    idempotency.py     # IdempotencySpec, key resolution, idempotent command wrapper (Powertools-backed)
    secrets.py         # RedactionFilter, secret-pattern guard (assert_no_secrets)
    handler.py         # tmf_handler factory, TmfRequest, TmfResponse
    testing.py         # TEST-ONLY fakes: FakeExecutor, InMemoryPublisher, make_api_event,
                       # log-capture helpers (see TM-05 guard below)
  tests/
    test_observability.py  test_tmf.py  test_db.py  test_events.py
    test_idempotency.py    test_secrets.py  test_handler.py
```

**`testing` is test-only (TM-05).** The fakes must never be wired into a production path (a component using `FakeExecutor`/`InMemoryPublisher` in a real handler would silently lose events and store writes). Three layers of guard, all cheap:

1. **Packaging:** the fakes ship behind an optional extra — `[project.optional-dependencies] testing = [...]` in `packages/py-common/pyproject.toml` — and the module docstring + package README state plainly: *test-only, never import in service code*.
2. **Import-time warning:** importing `galaxy_common.testing` outside a test context (no `PYTEST_CURRENT_TEST` env var and no `GALAXY_ALLOW_TESTING_IMPORT=1` override for demos) emits a `UserWarning` naming the module and the rule.
3. **Code review:** reviewers grep service code for `galaxy_common.testing` imports (recorded in the security-review checklist).

`galaxy_common/__init__.py` re-exports exactly:

```python
# observability
CORRELATION_HEADER, new_correlation_id, use_correlation, get_correlation,
stamp_async_invocation, invoke_async, restore_correlation,
# tmf
TmfResource, TmfError, TmfApiError, TmfErrorKind, tmf_error_response,
# db
transaction, DbConfig, DsqlConnectionProvider, Executor, OccExhaustedError, is_retryable, migrate,
# events
OutboxWriter, EventSpec, OutboxRow, build_envelope, tmf_event_payload, Publisher, OUTBOX_DDL,
# idempotency
IdempotencySpec, resolve_idempotency_key,
# secrets
RedactionFilter, assert_no_secrets, SecretLeakError,
# handler
tmf_handler, TmfRequest, TmfResponse,
```

Design rules for the whole surface: every public name is typed for `mypy --strict`; nothing imports boto3/psycopg at module import time in a way that requires AWS (imports are lazy inside the functions that need them, so unit tests import `galaxy_common` with no AWS environment); Pydantic v2 models at every boundary (§8.5).

#### `observability` (HLD questions 1 and 7)

```python
CORRELATION_HEADER = "X-Correlation-Id"

def new_correlation_id() -> str: ...
    # str(uuid4()); generated inside the request path (never at import time)

@dataclass(frozen=True)
class CorrelationContext:
    correlation_id: str
    order_id: str | None = None

def get_correlation() -> CorrelationContext | None: ...
    # reads a contextvars.ContextVar set by use_correlation

@contextmanager
def use_correlation(correlation_id: str, order_id: str | None = None) -> Iterator[CorrelationContext]: ...
    # sets the ContextVar; every log record emitted inside gets this id

CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")   # TM-02

def resolve_correlation_id(headers: Mapping[str, str]) -> str | None: ...
    # case-insensitive lookup of CORRELATION_HEADER; None when absent.
    # TM-02: the inbound value is UNTRUSTED input — validated against
    # CORRELATION_ID_RE (<= 64 chars, [A-Za-z0-9._-]+ only, no control chars).
    # On mismatch (or when present but invalid) the value is discarded and
    # new_correlation_id() is used instead; the rejection is logged at debug
    # with the rejected value REDACTED (never echoed into logs, the response
    # header or the envelope). Only validated ids are ever echoed or stored.
```

- **Every record carries `correlation_id` by construction.** `setup_observability()` builds the Powertools `Logger` (service from `POWERTOOLS_SERVICE_NAME`, JSON format) and attaches a `CorrelationFilter` to its handler. The filter sets `record.correlation_id` from the ContextVar; when no context is active (import-time records, background tasks) it generates one, so the spec's "every record" guarantee never depends on call discipline. Powertools' JSON formatter serializes non-reserved record attributes, so `correlation_id` appears in every JSON line alongside `level` and `message`.
- `setup_observability()` also constructs `Tracer` and `Metrics` (both top-level Powertools exports; `Tracer` needs the `tracer` extra). Outside Lambda they are safe no-ops/EMF-to-stdout, so tests run unchanged.
- **Async-boundary helpers (question 7).** The stamped payload shape is fixed:

```python
GALAXY_CONTEXT_KEY = "galaxy"   # payload key carrying {"correlationId": str, "orderId": str | None}

def stamp_async_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    # shallow copy + payload["galaxy"] = {"correlationId": <current>, "orderId": <current>}
    # raises ValueError when no correlation context is active (fail fast, never silently drop)

def invoke_async(client: Any, function_name: str, payload: dict[str, Any], *,
                 invocation_type: str = "Event") -> dict[str, Any]:
    # boto3 lambda.invoke with InvocationType=invocation_type and the stamped payload.
    # boto3 client is passed in (injectable); no module-level client.
    # TM-06 (design rule, enforced at code review): function_name MUST be a
    # compile-time constant per call site (module-level constant or literal).
    # It must NEVER be derived from request input, event data, database rows or
    # any other runtime-influenced value — a request-derived target would be an
    # invocation-injection vector (arbitrary Lambda invocation). The security
    # review verifies this at code stage.

@contextmanager
def restore_correlation(event: dict[str, Any]) -> Iterator[CorrelationContext | None]:
    # receiving side, shared by async-invocation handlers and (change 4) event consumers:
    # 1. event["galaxy"]["correlationId"]            (async invocation shape)
    # 2. event["correlationid"]                      (CloudEvents envelope extension shape)
    # TM-02: both sources are untrusted at the boundary — the id must pass
    # CORRELATION_ID_RE before entering the logger context; an invalid id is
    # discarded and a fresh one generated (debug log, rejected value redacted).
    # enters use_correlation(...) when found; yields None otherwise.
```

Durable executions will adopt the same `galaxy` payload convention in the orchestration changes (HLD risk note) — the extraction helper already accepts both shapes.

#### `tmf`

Pydantic v2 models with alias handling for the `@`-prefixed TMF fields (`populate_by_name=True`, serialization `by_alias=True, exclude_none=True`):

```python
class TmfResource(BaseModel):
    id: str                      # required, non-empty
    href: str                    # required, non-empty
    type: str = Field(alias="@type")            # required, non-empty
    base_type: str | None = Field(default=None, alias="@baseType")
    schema_location: str | None = Field(default=None, alias="@schemaLocation")

    def to_tmf_dict(self) -> dict[str, Any]: ...  # model_dump(by_alias=True, exclude_none=True)

class TmfPolymorphicResource(TmfResource):
    # @baseType and @schemaLocation required (non-empty) — the polymorphic case of the spec
```

Validation: `id`, `href`, `@type` are `min_length=1` — a resource that cannot carry them fails validation at construction (400 path), matching the spec scenario "resource serialization includes identity fields".

```python
class TmfErrorKind(Enum):
    VALIDATION = 400
    AUTHENTICATION = 401
    AUTHORIZATION = 403
    NOT_FOUND = 404
    STATE_CONFLICT = 409
    DOWNSTREAM_UNAVAILABLE = 503

class TmfError(BaseModel):
    code: str                    # required, non-empty
    reason: str                  # required, non-empty
    message: str | None = None
    status: str | None = None
    referenceError: str | None = None
    type: str | None = Field(default=None, alias="@type")

class TmfApiError(Exception):
    def __init__(self, kind: TmfErrorKind, *, code: str | None = None,
                 reason: str | None = None, message: str | None = None,
                 reference_error: str | None = None) -> None: ...
    # code defaults to str(kind.value); reason defaults to the kind's standard reason (table below)

def tmf_error_response(exc: TmfApiError) -> tuple[int, dict[str, Any]]: ...
    # (status, TmfError dict) — the single place the TMF Error body is built
```

Standard reasons: 400 `InvalidInput`, 401 `Unauthorized`, 403 `Forbidden`, 404 `NotFound`, 409 `StateConflict`, 503 `ServiceUnavailable`, contained 500 `InternalServerError`. Components may override `code`/`reason` for domain errors (e.g. `MissingIdempotencyKey`), but never the status mapping.

**Contained 500 (RC-02 as a library guarantee):** `handler.py` catches every exception that is not a `TmfApiError`, logs it **with full detail and the request's `correlation_id`**, and answers `500` with `TmfError(code="500", reason="InternalServerError", message="Internal service error")` — no exception text, no stack trace, no configuration values. `TmfError` has no field that could carry internal detail by accident.

**Downstream error mapping** (`tmf.map_exception(exc) -> TmfApiError`, used by the factory):

| Downstream failure | Mapped kind → status |
|---|---|
| `pydantic.ValidationError` | VALIDATION → 400 |
| `db.OccExhaustedError` (OCC retries exhausted) | DOWNSTREAM_UNAVAILABLE → 503, reason `ServiceUnavailable` |
| psycopg `OperationalError` / connection loss / query timeout | DOWNSTREAM_UNAVAILABLE → 503 |
| psycopg `UniqueViolation` (SQLSTATE 23505) | STATE_CONFLICT → 409, reason `AlreadyProcessed` (the natural-key backstop; see Idempotency) |
| boto3 `ClientError` with timeout/throttling codes | DOWNSTREAM_UNAVAILABLE → 503 |
| anything else | not mapped → contained 500 |

#### `db` (HLD question 3)

**Connector choice: `aurora-dsql-python-connector` (psycopg 3 flavour), not the SQLAlchemy dialect.** Rationale: the skill fixes parameterized-SQL-only access and puts OCC retry in `galaxy_common.db.transaction()`; a raw psycopg connection gives direct control of both with the fewest dependencies (no ORM, no dialect layer). The connector auto-generates and refreshes the IAM auth token — the library never handles passwords or tokens itself (galaxy-dsql rule 1). The connector's own built-in OCC retry is **not relied on**: our transaction-level retry is the bounded convention (galaxy-dsql rule 2), and the connector's parameters are not controllable per call.

```python
class Executor(Protocol):
    """Minimal psycopg-Connection surface the library uses. Everything else is a fake's job."""
    def execute(self, sql: str, params: Sequence[Any] | None = None) -> Any: ...
    def transaction(self) -> ContextManager[None]: ...   # psycopg3 transaction() context manager

@dataclass(frozen=True)
class DbConfig:
    host: str
    region: str = "us-east-2"
    user: str = "galaxy"          # DSQL IAM database user
    application_name: str | None = None

class ConnectionProvider(Protocol):
    def connect(self) -> Executor: ...

class DsqlConnectionProvider:
    def __init__(self, config: DbConfig) -> None: ...
    # module-level cache keyed by (host, region, user) — TM-07: region is part
    # of the key, so two configs differing only by region never share a
    # connection: one psycopg connection per warm environment,
    # reused across invocations (galaxy-dsql rule 1). On OperationalError the cached connection
    # is discarded and a fresh aurora_dsql_psycopg.connect(host=..., region=..., user=...) made.

@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5          # galaxy-dsql rule 2 bound
    base_delay_s: float = 0.05
    max_delay_s: float = 2.0
    jitter: str = "full"           # delay = random.uniform(0, min(max_delay, base * 2**(attempt-1)))

def transaction(work: Callable[[Executor], T], *,
                provider: ConnectionProvider | None = None,
                retry: RetryPolicy | None = None,
                sleep: Callable[[float], None] = time.sleep) -> T:
    """Runs work(conn) inside conn.transaction(); retries the WHOLE transaction on OCC conflicts.

    - provider defaults to a lazily built DsqlConnectionProvider from GALAXY_DSQL_* env vars
      (injectable for tests — the fake never needs a cluster).
    - retryable detection: is_retryable(exc) — SQLSTATE 40001 (psycopg SerializationFailure)
      or DSQL OCC code OC000 (checked on the error's sqlstate/diag attributes; the detection
      function is unit-tested with fabricated errors carrying both shapes).
    - sleep is injectable so tests assert the jittered backoff without waiting.
    - on exhaustion: raise OccExhaustedError (mapped to TMF 503 by tmf.map_exception).
    - non-retryable exceptions propagate unchanged (rollback happens via the transaction ctx).
    """
```

`is_retryable(exc) -> bool` is a pure function over the exception's `sqlstate` attribute (and DSQL diag code when present) — no string matching on messages. Parameterized statements only: `transaction()` and every helper pass `(sql, params)` tuples; the library exposes no string-building path (§8.4).

**Migration runner (`galaxy_common.db.migrate`)** — thin convention per the galaxy-dsql skill, exercised by unit tests with fakes here and by the first component change that adds real tables: `migrate(conn, migrations_dir)` applies versioned `NNNN_<name>.sql` files (one DDL statement per file, per DSQL rule 9), records versions in a `schema_migrations(version text PRIMARY KEY, applied_at timestamptz)` table, and waits for `CREATE INDEX ASYNC` jobs to finish before returning. No tables are created by this change (proposal Impact).

#### `events` (HLD question 4)

**Outbox DDL** (DSQL-conformant: uuid PK with `gen_random_uuid()`, typed columns for everything the future sweeper filters on, `jsonb` payload never indexed, `text`+`CHECK` instead of `CREATE TYPE`, `CREATE INDEX ASYNC`, one DDL statement per migration file):

```sql
-- migrations: one statement per file; applied by galaxy_common.db.migrate
CREATE TABLE IF NOT EXISTS outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);

CREATE INDEX ASYNC outbox_published_at_idx ON outbox (published_at);
```

The table is per-component scope (components may prefix it, e.g. `product_ordering_outbox`, per the ownership rule); the writer takes the table name, validated against `^[a-z_][a-z0-9_]*$` (never user input). `published_at` stays NULL until the change-4 sweeper/publisher marks it — this change does not implement marking.

**Envelope and payload builders** (field mapping fixed here; this is the shape change 4 formalizes):

```python
@dataclass(frozen=True)
class EventSpec:
    component: str        # e.g. "product-ordering"
    event_type: str       # TMF event name, e.g. "ProductOrderStateChangeEvent"
    subject: str          # affected resource id
    event: dict[str, Any] # TMF event payload body: {"<resourceName>": {...resource/changed fields}}
    order_id: str | None = None

def tmf_event_payload(spec: EventSpec, *, correlation_id: str) -> dict[str, Any]:
    # {"eventId": str(uuid4()), "eventTime": <now, ISO-8601 UTC>, "eventType": spec.event_type,
    #  "correlationId": correlation_id, "event": spec.event}
    # envelope id == payload eventId (one id, so consumers dedupe on it)

def build_envelope(spec: EventSpec, *, correlation_id: str) -> dict[str, Any]:
    # CloudEvents 1.0 JSON, built with the cloudevents SDK (spec-compliant serialization):
    #   specversion: "1.0"
    #   id:           <eventId from tmf_event_payload>
    #   source:       f"urn:galaxy:{spec.component}"
    #   type:         f"galaxy.{spec.component}.{spec.event_type}"
    #   subject:      spec.subject
    #   datacontenttype: "application/json"
    #   correlationid:   correlation_id          (extension)
    #   orderid:      spec.order_id              (extension; omitted when None)
    #   data:         <tmf_event_payload>
```

**OutboxWriter** — inserts inside the caller's transaction (same connection, so state change + event row commit atomically or not at all):

```python
@dataclass(frozen=True)
class OutboxRow:
    id: str               # uuid of the written row
    envelope: dict[str, Any]   # the built CloudEvents envelope, ready to publish

class OutboxWriter:
    def __init__(self, table: str = "outbox") -> None: ...
    def write(self, conn: Executor, spec: EventSpec, *, correlation_id: str) -> OutboxRow:
        # 1. assert_no_secrets(payload)  — raises SecretLeakError BEFORE any row is written
        # 2. build tmf payload + envelope (uuid4 + now() generated here, inside the request path)
        # 3. INSERT INTO <table> (aggregate_id, event_type, payload) VALUES (%s, %s, %s)
        #    with payload = json.dumps(envelope)  — publisher replays the stored envelope verbatim
        # 4. return OutboxRow(id, envelope)
```

Storing the full envelope in `payload` makes the future sweeper trivial (read row → put to bus) and keeps one source of truth for the id.

**Publisher protocol** — the bus itself is change 4:

```python
class Publisher(Protocol):
    def publish(self, envelope: dict[str, Any]) -> None: ...

class InMemoryPublisher:            # shipped in galaxy_common.testing, also usable in demos
    published: list[dict[str, Any]]
```

**EventBridge implementation: deferred to `add-event-hub`** (resolves HLD Open Question 3 — writing it now would target a bus that does not exist; the protocol + in-memory publisher satisfy every spec scenario, and change 4 owns bus, hub/listener, sweeper and DLQ redrive). The boto3 `events.put_events` binding is noted for change 4.

#### `idempotency` (HLD question 5)

Built on Powertools idempotency 3.x (verified API: `idempotent` decorator, `IdempotencyConfig(event_key_jmespath=..., raise_on_no_idempotency_key=..., expires_after_seconds=...)`, `DynamoDBPersistenceLayer`, `BasePersistenceLayer.get_record`). Key facts verified from the current source: the first submission wins via a **conditional PutItem** (IN_PROGRESS lock); a sequential duplicate gets the stored response; a **concurrent** duplicate raises `IdempotencyAlreadyInProgressError` — Powertools does *not* wait, so the library adds the bounded wait that the spec's concurrent-duplicates scenario requires.

```python
@dataclass(frozen=True)
class IdempotencySpec:
    natural_key: Callable[[TmfRequest], str | None] | None = None  # e.g. lambda r: r.json.get("externalId")
    required: bool = True   # §8.2: commands require Idempotency-Key or a natural key

def resolve_idempotency_key(request: TmfRequest) -> str | None:
    # 1. request.headers["idempotency-key"] (case-insensitive)
    # 2. spec.natural_key(request) when set
    # None + required -> TmfApiError(VALIDATION, reason="MissingIdempotencyKey")  [400]
```

**DynamoDB store schema** (Powertools `DynamoDBPersistenceLayer` defaults; one table shared by all functions):

| Property | Value |
|---|---|
| Table name | env `IDEMPOTENCY_TABLE_NAME` (e.g. `galaxy-idempotency`) |
| Partition key | `id` (S) — Powertools key `{key_prefix}#{principal}#{hash(resolved_key)}`, prefix = handler name and **principal = authenticated caller identity** (TM-01, below), so keys never collide across components *or across callers* |
| TTL attribute | `expiration` (epoch seconds) |
| Item attributes | `id`, `expiration`, `in_progress_expiration`, `status` (`IN_PROGRESS`/`COMPLETE`), `data` (serialized original response), `validation` |
| Billing | PAY_PER_REQUEST (later changes' CDK; nothing deployed here) |
| Retention | `expires_after_seconds = 86400` (24 h default — covers same-day retries/amendments; spec does not fix it) |

**Key stamping.** The factory resolves the key, stamps it into a copy of the event under `_galaxy_idempotency_key`, and delegates to `@idempotent` with `IdempotencyConfig(event_key_jmespath="_galaxy_idempotency_key", raise_on_no_idempotency_key=True, expires_after_seconds=86400)`. This gives one uniform mechanism for both entry points (header and natural key) and makes "different keys are independent" fall out of the hash.

**Principal scoping (TM-01 — closes the cross-caller replay gap).** The stamped key is **not** the raw caller-supplied value: the factory resolves the authenticated principal from the request and prefixes it, so the effective key is `{handler}#{principal}#{hash(resolved_key)}`. Without this, caller B presenting the same `Idempotency-Key` value as caller A on the same handler would receive A's stored response body — a cross-tenant leak every component would inherit.

- **Principal resolution:** the factory extracts the principal id from the API Gateway v2 request context's JWT claims — `sub` for user-pool tokens, `client_id` for M2M client-credentials tokens (the claim names API Gateway's `$context.authorizer.jwt.claims` carries). The claim is read from the *verified* authorizer context, never from a caller-writable header.
- **Until `add-identity-access` (change 3) lands** there is no deployed authorizer, so the principal is the literal `"anonymous"`; in that window the design carries a **documented requirement**: `Idempotency-Key` values MUST be unguessable per-caller UUIDs (never sequential, never shared across callers), because the hash alone does not hide the stored body from a caller who guesses another's key.
- **Binding follow-up (recorded for change 3):** when `add-identity-access` wires the Cognito JWT authorizer, the principal dimension becomes live automatically (the factory already reads the verified claims); change 3 must verify the claim extraction against its authorizer configuration and must not regress the prefix. Recorded in the change's factory notes as a binding follow-up issue owned by the `add-identity-access` technical designer.
- **Contract test:** two different principals presenting the *same* key value get independent results (each sees only their own stored response) — added to the test matrix below.

**Concurrent-duplicate wait.** The wrapper catches `IdempotencyAlreadyInProgressError` and polls the persistence layer's `get_record` every 0.5 s (jittered, `time.sleep` — plain Lambda, not a durable execution) until: record `COMPLETE` → return the stored original response; record gone (first execution failed and cleared its lock) → re-invoke the handler once; budget `GALAXY_IDEMPOTENCY_WAIT_SECONDS` (default 30 s) exceeded → `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="CommandInProgress")` [503]. Side effects therefore execute exactly once per key, and both concurrent submissions receive the original result (spec scenario).

**Natural-key unique-violation mapping.** The DynamoDB store is the primary dedupe (it returns the original result). The DSQL unique index on the natural key (e.g. `sample_order(external_id)`) is the backstop that guarantees "side effect exists exactly once" even if an idempotency record expired between submissions. When that race hits, `tmf.map_exception` maps SQLSTATE 23505 → **409 `AlreadyProcessed`** — the "already processed" semantics of HLD decision 5, without fabricating a body the library cannot know. The spec's natural-key scenario (same natural key, no header, sequential) is served by the DynamoDB path, which returns the original result.

**Size guard.** The stored response is the full API Gateway proxy dict; DynamoDB caps items at 400 KB. The wrapper checks the serialized length before the store write; over `GALAXY_IDEMPOTENCY_MAX_RESPONSE_BYTES` (default 256 KB) it logs an error + metric `IdempotencyResponseTooLarge` and lets Powertools' failure path run (record kept, duplicates wait for in-progress expiry then re-execute). Documented known limit (HLD Risks), not solved here.

**Secret guard on stored bodies (TM-04).** The serialized response body is passed through `assert_no_secrets` **before** the idempotency store write — fail-closed, consistent with the outbox guard. Implementation: the guard runs *inside* the function that Powertools' `@idempotent` decorator wraps — the factory's inner function executes the business logic, serializes the response, runs `assert_no_secrets` on it, and only then returns it, so Powertools only ever persists a guarded body. A handler that returns a secret-shaped value raises `SecretLeakError` before any record is written; the exception propagates through the decorator, which deletes the IN_PROGRESS record (the key is not consumed, consistent with T-7), and the factory maps it to the contained 500 with full detail logged under the correlation id. The handler-author rule stands independently: handlers must never return secrets in bodies (§8.5) — the guard is the backstop, not the permission.

#### `secrets` (HLD question 6)

```python
SENSITIVE_KEY_RE = re.compile(
    r"(authorization|proxy-authorization|cookie|set-cookie|x-api-key|api[-_]?key|"
    r"token|access[-_]?token|refresh[-_]?token|secret|client[-_]?secret|password|"
    r"private[-_]?key|credential)", re.IGNORECASE)
REDACTED = "***REDACTED***"

class RedactionFilter(logging.Filter):
    """Attached to the Powertools logger handler by setup_observability().
    Masks (a) record extra attributes whose key matches SENSITIVE_KEY_RE and
    (b) sensitive key=value / "key": "value" shapes inside record.msg strings.
    Never raises; masking is best-effort on strings, exact on structured extras."""

SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}"),            # AWS access key id
    # TM-03: AWS secret access key — 40-char base64 alphabet as a standalone
    # token (word-boundary anchored). Deliberately broad: the guard is
    # fail-closed, so a false positive blocks the write (safe direction) rather
    # than leaking. The accepted-limitation note in Risks stays: pattern-based
    # detection is not exhaustive.
    re.compile(r"(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"),
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]{16,}={0,2}"),            # bearer tokens
    re.compile(r"\"?(?:password|secret|token|api[_-]?key)\"?\s*[:=]\s*\"?[^\s\",}]{6,}", re.I),
)

class SecretLeakError(Exception): ...

def assert_no_secrets(payload: dict[str, Any]) -> None:
    """Raises SecretLeakError if any string in the (nested) payload matches a pattern.
    Called by OutboxWriter.write BEFORE the row is written — a payload that looks like it
    carries a secret is never published, never stored."""
```

Layering (HLD decision 6): the factory never logs raw events/headers (only method/path); the filter masks known sensitive keys on every record; the error model has no field that carries exception text; the payload guard rejects rather than publishes. The library never reads or stores secret values — only Secrets Manager ARNs are referenced (§8.5). Accepted limitation (HLD Risks): pattern-based redaction is not exhaustive; flagged for the security reviewer.

### Handler factory (HLD question 2)

```python
@dataclass(frozen=True)
class TmfRequest:
    method: str
    path: str
    headers: dict[str, str]        # lower-cased keys
    query: dict[str, str]
    json: dict[str, Any] | None    # parsed body; None when absent
    raw_body: str | None

@dataclass(frozen=True)
class TmfResponse:
    status: int = 200
    body: Any = None               # dict / TmfResource — serialized by the factory
    headers: dict[str, str] = field(default_factory=dict)

def tmf_handler(fn: Callable[[TmfRequest], TmfResponse], *,
                idempotency: IdempotencySpec | None = None,
                ) -> Callable[[dict[str, Any], LambdaContext], dict[str, Any]]:
    """Wraps a thin business function into an API Gateway (HTTP API v2) Lambda handler."""
```

**Wiring order** (outermost first — this is the answer to question 2):

1. **Parse** the HTTP API v2.0 event into `TmfRequest` (parse failure → 400 `InvalidInput`).
2. **Correlation**: `resolve_correlation_id(headers)` else `new_correlation_id()`; enter `use_correlation(...)`; log `request received` (method + path only — never body or headers).
3. **Idempotency** (when a spec is given): resolve the key (missing + required → 400); resolve the authenticated principal from the verified JWT claims and prefix the stamped key `{handler}#{principal}#{hash(key)}` (TM-01); stamp it into the event copy; invoke the Powertools-decorated inner function (built once at factory time with `DynamoDBPersistenceLayer(table_name=os.environ["IDEMPOTENCY_TABLE_NAME"])`). The decorated inner function returns the final proxy-response dict, so the **stored** result is status + body (+ headers) — duplicates replay exactly that.
4. **Business call**: `fn(request)` inside try/except:
   - `TmfResponse` → serialize (`TmfResource.to_tmf_dict()` when the body is a resource);
   - `TmfApiError` → `tmf_error_response` (mapped status + TMF Error body);
   - any other `Exception` → log with `exc_info` **and the correlation id**, then contained 500 (no internal detail).
   Note the ordering consequence: an unmapped exception propagates *through* the Powertools decorator, which deletes the IN_PROGRESS record — a failed command does not consume its idempotency key.
5. **Response shaping**: always set/overwrite `X-Correlation-Id` on the response (so even a replayed stored response carries the *current* request's id); return the proxy dict with `content-type: application/json`.

Tracing/metrics: `Tracer`/`Metrics` are set up once per environment by `setup_observability()`; the factory adds `metrics.add_metric("HandlerInvocation")` and cold-start metadata. Logger vs tracer vs idempotency ordering is as above: logging/correlation outermost (replays are logged with the current correlation id), idempotency next, error mapping innermost.

### Data model

**DSQL (Aurora DSQL, us-east-2)** — no tables created by this change (proposal Impact); the DDL below is the library's convention, shipped as documentation and exercised by fakes in tests:

- `outbox` — DDL above. OCC hot spots: none introduced (the outbox is append-only inside each component's own transaction; the plan-row hot spot is an orchestration-change concern, noted there).
- Sample-handler domain table (documentation + future migration, not deployed):

```sql
CREATE TABLE IF NOT EXISTS sample_order (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    external_id text NOT NULL,
    name        text NOT NULL,
    state       text NOT NULL CHECK (state IN ('accepted', 'processing', 'completed', 'failed')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX ASYNC sample_order_external_id_idx ON sample_order (external_id);
```

`external_id` is the natural idempotency key (typed column, unique index — galaxy-dsql rules 4/6); `state` is a typed enum column via `text` + `CHECK` (no `CREATE TYPE`); nothing is filtered on `payload` (jsonb is not indexable).

**DynamoDB** — one idempotency table (schema above: PK `id` (S), TTL `expiration`, PAY_PER_REQUEST). No callback-correlation table in this change (that is integration-hub territory, a later change).

**S3** — none. **Sequences** — none used (uuid PKs only).

### Workflows (durable functions)

**None in this change.** No durable execution is created; the library deliberately provides no durable helpers (proposal out-of-scope; orchestration changes own steps/callbacks/sagas/rollover). The only time-related design points are the injectable `sleep` in `db.transaction()` (testable backoff) and the idempotency wait loop (plain `time.sleep`, bounded, in a regular Lambda).

### Handlers

The only handler is the **sample handler** (`services/sample-handler`, package `galaxy_sample_handler` — resolves HLD Open Question 2's naming):

| Aspect | Design |
|---|---|
| Trigger | **None — test-only.** Not deployed, no CDK, no API Gateway (proposal assumption). Its "endpoint shape" is the `tmf_handler`-wrapped function called directly in tests with HTTP API v2 events. |
| Command | `POST /sample-orders` — body `{"externalId": "...", "name": "..."}` |
| Input model | `TmfRequest` (factory-parsed); body validated by the handler's own Pydantic model → invalid body = 400 |
| Domain work | one `db.transaction()`: `INSERT INTO sample_order (...)` (state `accepted`) + `OutboxWriter.write(conn, EventSpec(component="sample", event_type="SampleOrderCreateEvent", subject=<new id>, order_id=<externalId>), correlation_id=...)`; after commit, `InMemoryPublisher.publish(row.envelope)` |
| Output model | `TmfResponse(201, TmfResource(id, href, @type="SampleOrder", ...))` |
| Idempotency key | `IdempotencySpec(natural_key=lambda r: r.json.get("externalId"))` — header `Idempotency-Key` takes precedence |
| Events emitted | `galaxy.sample.SampleOrderCreateEvent` (envelope per the Events mapping) — written to the outbox in the same transaction; published via the in-memory publisher in tests |
| Failing branches | (a) invalid body → 400; (b) duplicate `externalId` under a *different* key → 409 `AlreadyProcessed` (unique-index backstop); (c) `SAMPLE_FORCE_BOOM=true` env or a boom-flag in the body → unmapped exception → contained 500; (d) scripted OCC conflict via `FakeExecutor` |
| Fakes | `FakeExecutor` (scripted outcomes, committed/rolled-back statement records), moto DynamoDB for the idempotency table, `InMemoryPublisher` |

### Integration, MCP/agents, UI

**None.** No connectors, simulators, mappings, callbacks or live onboarding (HLD Integration). No MCP tools, no ADK agents, no model profiles (HLD Agents and MCP). No routes, screens or components (HLD has no UI in this change).

### Security and IAM

- **Nothing is deployed by this change**, so there are no new IAM roles, no new permissions and no callback endpoints. Recorded for later changes (not created here): component Lambdas will need `dynamodb:GetItem/PutItem/UpdateItem/DeleteItem` on the idempotency table (Powertools' documented set) and `dsql:DbConnect` on the cluster for IAM-auth connections; `add-identity-access` (change 3) owns Cognito/Cedar.
- **Error containment** closes RC-02 as a library guarantee (contained TMF-shaped 500, full detail only in logs with the correlation id).
- **Secrets**: values never read/stored/logged; redaction filter + payload guard as designed above; contract tests assert credential values appear in no log record, error body or event payload.
- **SQL safety**: parameterized statements only; table names validated against an identifier regex; no string-built SQL anywhere in the library.
- **Input validation**: all inbound event parsing, idempotency keys and callback-free surfaces validated at the boundary (Pydantic); no agent tool inputs exist here. Inbound `X-Correlation-Id` is validated (≤ 64 chars, `[A-Za-z0-9._-]+`) before it enters logs, the response header or the envelope — invalid values are replaced with a fresh generated id (TM-02).
- **Cross-caller idempotency replay (TM-01):** idempotency keys are scoped to the authenticated principal (`{handler}#{principal}#{hash(key)}`, principal from verified JWT claims); until change 3 lands, `Idempotency-Key` values must be unguessable per-caller UUIDs. **Binding follow-up for `add-identity-access` (change 3):** verify the factory's principal-claim extraction against its authorizer configuration and do not regress the principal prefix.
- **Test fakes (TM-05):** `galaxy_common.testing` is test-only — `[testing]` extra, import-time warning outside test contexts, code-review grep for service imports.
- **Async invocation target (TM-06):** `invoke_async`'s `function_name` must be a compile-time constant per call site, never request-derived; verified at code review.

### Configuration

Environment variables (no SSM parameters, no feature flags in this change — nothing is deployed):

| Variable | Used by | Default / notes |
|---|---|---|
| `POWERTOOLS_SERVICE_NAME` | observability | required in real deployments; `galaxy-<component>` |
| `POWERTOOLS_LOG_LEVEL` | observability | `INFO` |
| `POWERTOOLS_METRICS_NAMESPACE` | observability | `Galaxy` |
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | db | region defaults `us-east-2`; user defaults `galaxy` |
| `IDEMPOTENCY_TABLE_NAME` | idempotency | required when any handler uses idempotency |
| `GALAXY_OCC_MAX_ATTEMPTS` / `GALAXY_OCC_BASE_DELAY_MS` / `GALAXY_OCC_MAX_DELAY_MS` | db retry | `5` / `50` / `2000` (resolves HLD Open Question 1) |
| `GALAXY_IDEMPOTENCY_TTL_SECONDS` | idempotency | `86400` |
| `GALAXY_IDEMPOTENCY_WAIT_SECONDS` | idempotency concurrent wait | `30` |
| `GALAXY_IDEMPOTENCY_MAX_RESPONSE_BYTES` | idempotency size guard | `262144` |
| `GALAXY_ALLOW_TESTING_IMPORT` | `galaxy_common.testing` import-time warning (TM-05) | unset; set to `1` only in demo contexts that intentionally use the fakes |

### Error model

Consolidated (statuses per the spec's fixed mapping):

| Failure | HTTP | `code` | `reason` |
|---|---|---|---|
| Input validation (incl. missing idempotency key) | 400 | `400` | `InvalidInput` / `MissingIdempotencyKey` |
| Authentication failure (caller-reported; change 3 enforces) | 401 | `401` | `Unauthorized` |
| Authorization failure (caller-reported) | 403 | `403` | `Forbidden` |
| Missing resource | 404 | `404` | `NotFound` |
| State conflict (incl. natural-key unique violation) | 409 | `409` | `StateConflict` / `AlreadyProcessed` |
| Downstream unavailability/timeout; OCC exhaustion; command in progress | 503 | `503` | `ServiceUnavailable` / `CommandInProgress` |
| Unexpected exception (contained) | 500 | `500` | `InternalServerError` |

All bodies are the TMF `Error` shape (`code`/`reason` required, non-empty; `message`/`status`/`referenceError`/`@type` optional). Downstream errors map per the `tmf.map_exception` table in `tmf` above.

### Test design hooks

Shipped in `galaxy_common.testing` (opt-in `[testing]` extra, test-only per TM-05) so every consumer reuses them (no AWS needed anywhere):

- `FakeExecutor(outcomes=..., fail_on_commit=None)` — scripted per-`execute()` outcomes (raise a fabricated `SerializationFailure`-shaped error, succeed, ...); records `committed` and `rolled_back` statement lists `(sql, params)`; implements the `transaction()` context manager with real commit/rollback semantics.
- `InMemoryPublisher` — collects published envelopes.
- `make_api_event(method=..., path=..., headers=..., body=...)` — builds an HTTP API v2.0 Lambda event.
- Log-capture helpers — parse emitted JSON lines and assert fields (`correlation_id`, `level`, `message`).
- moto fixtures for the idempotency DynamoDB table (PK `id`, TTL `expiration`).

**Test matrix** (spec scenario → test; every scenario maps to at least one):

| Spec requirement / scenario | Test |
|---|---|
| Correlation inherited & echoed / generated when missing / records machine-parseable | `test_observability.py::test_inherited_echoed`, `::test_generated_when_missing`, `::test_records_parse_with_required_fields` |
| TM-02: invalid inbound correlation id (too long / control chars / bad charset) → fresh id generated, rejected value never echoed or logged | `test_observability.py::test_invalid_header_replaced_with_fresh_id` (parameterized over length, control chars, charset violations; asserts response header and log records carry only the generated id) |
| TM-02: invalid id in async payload / envelope extension → discarded, fresh id restored | `test_observability.py::test_restore_correlation_rejects_invalid_id` |
| Event carries originating correlation id | `test_events.py::test_envelope_carries_correlationid` |
| Async invocation carries correlation id | `test_observability.py::test_stamp_restore_roundtrip` |
| Resource identity fields / polymorphic base-type fields | `test_tmf.py::test_resource_identity_fields`, `::test_polymorphic_base_type_fields` |
| Validation → 400 / downstream timeout → 503 / state conflict → 409 | `test_tmf.py::test_status_mapping` (parameterized over all six kinds) |
| Unexpected exception → contained 500; declared response set intact | `test_handler.py::test_unmapped_exception_contained_500`, `::test_500_matches_tmf_error_shape` |
| Transient conflict retried & succeeds / persistent → TMF 503 / bounded attempts | `test_db.py::test_transient_conflict_retried`, `::test_persistent_conflict_503_after_bound`, `::test_attempts_never_exceed_bound` (fake sleep asserts jittered, non-storm delays) |
| Committed tx leaves state + outbox row / failed tx leaves neither | `test_events.py::test_atomic_commit_both_rows`, `::test_rollback_no_orphan_event` (FakeExecutor committed/rolled_back records) |
| Envelope required fields & extensions / payload TMF fields | `test_events.py::test_envelope_fields`, `::test_payload_fields` |
| Sequential duplicate → original result / concurrent duplicates execute once / natural key / different keys independent | `test_idempotency.py::test_sequential_duplicate_returns_original`, `::test_concurrent_duplicates_execute_once` (two threads, moto), `::test_natural_key_dedupe`, `::test_different_keys_independent` |
| TM-01: two different principals presenting the **same** key value get independent results (no cross-caller replay) | `test_idempotency.py::test_same_key_different_principals_independent` (two JWT-claim fixtures — distinct `sub`/`client_id` — same `Idempotency-Key`; each receives only its own stored body; store keys differ by principal prefix) |
| Secrets absent from logs/errors/events | `test_secrets.py::test_credential_absent_everywhere` (fixture set includes an AWS access-key **id** and a 40-char base64 **secret access key** — TM-03), `test_handler.py::test_credential_absent_from_error_body` |
| TM-03: 40-char base64 secret access key is caught by the payload guard and redaction | `test_secrets.py::test_secret_access_key_pattern` (fixture: realistic 40-char base64 value in an event payload → `SecretLeakError`; in a log record → masked) |
| TM-04: handler returning a secret-shaped body → `SecretLeakError` before the idempotency store write; nothing persisted, key not consumed | `test_idempotency.py::test_secret_in_response_body_not_persisted` (asserts the DynamoDB record was never written and a retry with the same key re-executes) |
| Root tooling covers library with zero config; failing test fails root command | build-time verification: `npm run check` passes on a clean checkout; a deliberately failing test is verified to fail it (documented in the PR, not a pytest case) |
| Sample handler demonstrates conventions end to end | `services/sample-handler/tests/test_handler.py` — correlation in logs + header echo, 400 mapped error, contained 500, duplicate → original result + one side effect + exactly one outbox row |

Coverage target: ≥ 80 % line coverage on changed packages (§8.7) — the library's own tests plus the sample handler's.

### Packaging (HLD question 9)

`packages/py-common/pyproject.toml`:

```toml
[project]
name = "galaxy-common"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = [
    "aws-lambda-powertools[tracer]>=3.41,<4",   # Logger/Tracer/Metrics + idempotency
    "pydantic>=2.9,<3",
    "aurora-dsql-python-connector>=0.2.7,<0.3", # IAM-auth DSQL connections (psycopg flavour)
    "psycopg[binary,pool]>=3.3,<4",
    "cloudevents>=2.2,<3",
    "boto3>=1.35,<2",
]

[project.optional-dependencies]
testing = []   # TM-05: marks galaxy_common.testing as an opt-in, test-only surface

[dependency-groups]
dev = ["moto>=5,<6"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/galaxy_common"]
```

- `packages/py-common` is already in the root uv workspace members glob (`pyproject.toml` line 11) and in the root script's directory-scan discovery (`scripts/workspace-tasks.mjs` scans `packages/` for `pyproject.toml` markers) — **zero tooling configuration change**, satisfying the spec's tooling requirement. `uv lock` refresh adds the platform's first runtime dependencies; `pip-audit` runs on the new lock surface (§8.6).
- `mypy --strict src` runs per workspace (root script): the library is fully typed; per-module overrides in `packages/py-common/pyproject.toml` (`[[tool.mypy.overrides]]`) silence `import-untyped` for `aurora_dsql_psycopg`/`cloudevents` if they ship no `py.typed` — psycopg 3 and Pydantic are typed.
- Sample handler `services/sample-handler/pyproject.toml`:

```toml
[project]
name = "galaxy-sample-handler"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = ["galaxy-common"]

[tool.uv.sources]
galaxy-common = { workspace = true }
```

(hatchling, `src/galaxy_sample_handler`, same build config as `services/health`.)

### Answers to the HLD's open questions

**The nine "For detailed design" questions:**

| # | Question | Answered in |
|---|---|---|
| 1 | Module layout, public API surface, Pydantic models incl. `@`-alias handling | Module layout and public API; `tmf` (alias via `Field(alias="@type")` + `populate_by_name`/`by_alias`) |
| 2 | Handler factory signature, wiring order, idempotency key source, size guard | Handler factory (wiring order 1–5); `idempotency` (stamp + wait + size guard) |
| 3 | DSQL connector choice, IAM token handling, connection reuse, injectable executor | `db` (aurora-dsql-python-connector/psycopg3; connector auto-tokens; module-level cached connection; `Executor` protocol + injectable `ConnectionProvider`) |
| 4 | Outbox DDL, OutboxWriter API, envelope field mapping, Publisher shape | `events` (DDL, writer, mapping table, protocol; EventBridge impl deferred) |
| 5 | Idempotency store schema, duplicate-wait, natural-key mapping | `idempotency` (DynamoDB table table, bounded wait loop, 23505 → 409 `AlreadyProcessed`) |
| 6 | Redaction filter implementation, payload-guard pattern set | `secrets` (filter on Powertools handler; four pattern families incl. AWS secret access keys — TM-03) |
| 7 | Async-invocation payload/client-context shape, extraction helper | `observability` (`galaxy` payload key; `stamp_async_invocation`/`invoke_async`/`restore_correlation`) |
| 8 | Sample handler specifics, fake wiring, test matrix | Handlers; Test design hooks (matrix maps every spec scenario) |
| 9 | Packaging, mypy --strict, dependency list, workspace source | Packaging |

**The three HLD Open Questions:**

1. *Exact retry parameter defaults* → **resolved**: 5 attempts, base 50 ms, factor 2, cap 2 s, full jitter (`uniform(0, cap)`), injectable `sleep` (Configuration table).
2. *Sample handler location* → **resolved**: `services/sample-handler`, package `galaxy_sample_handler`.
3. *EventBridge Publisher now or later* → **resolved**: deferred to `add-event-hub`; protocol + `InMemoryPublisher` now (Events subsection).

### Not applicable for this change (recorded explicitly)

- **Contracts**: no files added/changed under `contracts/` (stated above).
- **Durable-execution step design** (steps/callbacks/timeouts/compensation/PONR/jeopardy/rollover): none — no durable execution exists here.
- **MCP tool exposure / agent design (model profiles, evals)**: none.
- **UI screens/routes/states**: none.
- **IAM permissions per deployed function**: none deployed; future permissions recorded under Security and IAM.
- **Simulator scenarios**: none.

### Threat-model closure (2026-12-04 revision)

How each finding from `factory/threat-model.md` is closed in this revision:

| Finding | Closure in this design |
|---|---|
| **TM-01** (major) | `idempotency` → new "Principal scoping" subsection: effective key `{handler}#{principal}#{hash(key)}`, principal from verified JWT claims (`sub`/`client_id`); unguessable-UUID requirement documented for the pre-change-3 window; binding follow-up recorded for `add-identity-access`; contract test `test_same_key_different_principals_independent` added to the test matrix; handler wiring order step 3 and Security section updated |
| **TM-02** (major) | `observability` → `CORRELATION_ID_RE` (≤ 64 chars, `[A-Za-z0-9._-]+`); `resolve_correlation_id` and `restore_correlation` validate and replace invalid ids with fresh ones, rejection logged at debug with the rejected value redacted; two contract tests added |
| TM-03 | `secrets` → 40-char base64 AWS secret access key pattern added to `SECRET_VALUE_PATTERNS` (fail-closed breadth noted); Risks limitation note kept; test fixture added (`test_secret_access_key_pattern`, credential fixture extended) |
| TM-04 | `idempotency` → new "Secret guard on stored bodies" subsection: `assert_no_secrets` runs inside the decorated function before Powertools persists the body; `SecretLeakError` → contained 500, key not consumed; test `test_secret_in_response_body_not_persisted` added |
| TM-05 | Module layout → `testing` marked test-only with three guards: `[testing]` extra (packaging section), import-time `UserWarning` outside test contexts, code-review grep; Test design hooks intro updated |
| TM-06 | `observability` → `invoke_async` docstring rule: `function_name` must be a compile-time constant per call site, never request-derived; recorded in Security section for code-stage verification |
| TM-07 | `db` → `DsqlConnectionProvider` module-level cache key is now `(host, region, user)` |