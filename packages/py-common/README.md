# galaxy_common — the shared Galaxy library

`galaxy_common` is the single implementation of the platform's cross-cutting
conventions (AGENTS.md §2.4, §8.1–§8.6) that every Galaxy component inherits:
correlation-aware structured logging, TMF base resource and error models,
optimistic-concurrency-safe data access, validated SQL composition,
transactional outbox events in the CloudEvents/TMF688 envelope and the shared
post-commit outbox publish tail, idempotent command handling, handler-side JWT
authentication, fail-closed policy-service authorization, secret hygiene, the
immutable entity audit trail, the shared reference-data validation
(no catch-all values, OM-CAT-19), and the shared four-date derivation rules
and scheduling-defaults reader (`add-four-date-model`). One distribution, src
layout, consumed by every Python service through the uv workspace — zero
tooling configuration required.

Design rule: nothing imports boto3/psycopg in a way that requires an AWS
environment at import time, so unit tests import `galaxy_common` anywhere.

## Public API surface

`galaxy_common/__init__.py` re-exports the curated public surface:

| Area | Re-exports |
|---|---|
| observability | `CORRELATION_HEADER`, `new_correlation_id`, `use_correlation`, `get_correlation`, `stamp_async_invocation`, `invoke_async`, `restore_correlation` |
| tmf | `TmfResource`, `TmfError`, `TmfApiError`, `TmfErrorKind`, `tmf_error_response` |
| db | `transaction`, `DbConfig`, `DsqlConnectionProvider`, `Executor`, `OccExhaustedError`, `is_retryable`, `migrate`, `column_list`, `count_from`, `delete_from`, `insert_into`, `insert_select_if_absent`, `order_by_clause`, `safe_identifier`, `select_from`, `update_from` |
| events | `OutboxWriter`, `EventSpec`, `OutboxRow`, `build_envelope`, `tmf_event_payload`, `Publisher`, `HubPublisher`, `HubPublishError`, `envelope_identifier_values`, `OUTBOX_DDL` |
| outbox | `OutboxBinding`, `mark_outbox_published` |
| idempotency | `IdempotencySpec`, `IdempotencyGateway`, `resolve_idempotency_key`, `build_effective_key`, `resolve_principal` |
| auth | `AuthConfig`, `Caller`, `authenticate`, `current_caller`, `use_caller` |
| policy | `authorize`, `PolicyClient`, `IsAuthorizedResult` |
| secrets | `RedactionFilter`, `assert_no_secrets`, `SecretLeakError` |
| audit | `AuditEntry`, `AuditWriter`, `resolve_actor`, `redact_values`, `REDACTION_FIELD_PATTERNS`, `REDACTED_VALUE`, `PatternRedactionClassifier`, `RedactionClassifier`, `ActorType`, `ACTOR_TYPES`, the six per-component vocabulary constants |
| handler | `tmf_handler`, `TmfRequest`, `TmfResponse` |

`SQL_IDENTIFIER_RE` is exported from `galaxy_common.db` (not re-exported at
the package root). 
`galaxy_common.testing` is a separate, **test-only** surface (see below).
`galaxy_common.scheduling`, `galaxy_common.scheduling_config` and
`galaxy_common.reference_data` are direct modules (`from
galaxy_common.scheduling import …`) — **not** part of the curated `__init__`
re-export surface.

## The areas

### observability — correlation-aware logging

Every log record carries a `correlation_id` by construction: the inbound
`X-Correlation-Id` header is inherited when valid (≤ 64 chars,
`[A-Za-z0-9._-]` only — invalid values are discarded and replaced with a fresh
id, never echoed), otherwise generated. `setup_observability()` builds the
Powertools Logger (JSON), Tracer and Metrics with a `CorrelationFilter` that
injects the id on every record. Correlation crosses asynchronous boundaries
via `stamp_async_invocation` / `invoke_async` (sending side) and
`restore_correlation` (receiving side — accepts both the async-payload shape
and the CloudEvents `correlationid` extension).

```python
from galaxy_common import use_correlation, get_correlation, CORRELATION_HEADER

with use_correlation("corr-example"):
    assert get_correlation().correlation_id == "corr-example"
```

### tmf — base resource and error models

`TmfResource` carries the TMF630 identity fields (`id`, `href`, `@type`
required and non-empty; `@baseType`/`@schemaLocation` optional) with Pydantic
v2 alias handling (`to_tmf_dict()` serializes `by_alias=True, exclude_none=True`).
`TmfApiError` + `TmfErrorKind` give the standard status mapping
(400 `InvalidInput`, 401 `Unauthorized`, 403 `Forbidden`, 404 `NotFound`,
409 `StateConflict`, 503 `ServiceUnavailable`); `tmf.map_exception` maps
downstream failures (validation → 400, OCC exhaustion / connection loss /
throttling → 503, SQLSTATE 23505 → 409 `AlreadyProcessed`).

```python
from galaxy_common import TmfApiError, TmfErrorKind, TmfResource, tmf_error_response

resource = TmfResource.model_validate(
    {
        "id": "po-1",
        "href": "/productOrdering/productOrder/po-1",
        "@type": "ProductOrder",
    }
)
assert resource.to_tmf_dict()["@type"] == "ProductOrder"
status, body = tmf_error_response(TmfApiError(TmfErrorKind.VALIDATION))
assert (status, body["reason"]) == (400, "InvalidInput")
```

### db — DSQL access with bounded OCC retry

`transaction(work, *, provider, retry, sleep)` runs `work(conn)` inside
`conn.transaction()` and retries the **whole transaction** on serialization
conflicts (SQLSTATE `40001` / DSQL `OC000`, detected on error attributes —
never message strings) with full-jitter exponential backoff, bounded at 5
attempts by default; exhaustion raises `OccExhaustedError` (mapped to a TMF
503). Values are always bound parameters, and every statement that interpolates
an identifier is composed through the validated helpers below (AGENTS.md §8.4)
— the library exposes no raw string-building path. `DsqlConnectionProvider`
caches one IAM-auth connection per `(host, region, user)`; `migrate(conn,
migrations_dir)` applies versioned `NNNN_<name>.sql` files with
`schema_migrations` bookkeeping and waits for `CREATE INDEX ASYNC` jobs.

```python
from contextlib import contextmanager
from galaxy_common import transaction


class DemoConn:
    def __init__(self):
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))

    @contextmanager
    def transaction(self):
        yield


class DemoProvider:
    def __init__(self):
        self.conn = DemoConn()

    def connect(self):
        return self.conn


provider = DemoProvider()


def work(conn):
    conn.execute("INSERT INTO demo (id) VALUES (%s)", ("1",))


transaction(work, provider=provider)  # injectable provider — no cluster needed
```

#### SQL composition — validated identifiers (ADR-0033)

AGENTS.md §8.4 forbids f-string or concatenation-built SQL. Identifiers (table
names, column lists, ORDER BY terms) cannot be parameterized, so every
statement that interpolates one is composed by these helpers, which validate
each identifier before any SQL text exists and **fail closed**:

- **Identifier family:** `SQL_IDENTIFIER_RE = [a-z_][a-z0-9_]*`, matched with
  `re.Pattern.fullmatch` — never `$`-anchored (Python's `$` also matches before
  a trailing newline, so `"product_ordering_outbox\n"` is rejected; SEC-TM-1).
  Uppercase, leading digits, spaces, dots, quotes, `;`, `--`, `/*`, the empty
  string and any non-identifier character raise `ValueError`. The message names
  the helper and the rule and **never echoes the rejected value** (no log
  injection).
- **ORDER BY terms:** `order_by_clause` accepts a bare identifier or an
  identifier plus optional `ASC`/`DESC` (direction matched case-insensitively,
  the term emitted as passed), joined with `", "`. `"1=1"`,
  `"created_at; DROP TABLE x"` and a comma inside a term are rejected.
- **Clause fragments** (`where`, `set_fragments`, `fold_sql`) are fixed literals
  joined **inside** the composers with `" AND "` / `", "` (there is no
  standalone fragment helper). Any fragment containing `;`, `--` or `/*` raises
  `ValueError` (defense in depth; the structural guarantee is the repository
  guard below). Values stay `%s`-bound everywhere.
- **Byte identity:** every migrated statement composes to the exact text it
  produced before the migration (golden assertions in each repository test).

| Helper | Composes |
|---|---|
| `safe_identifier(name)` | validated pass-through of one identifier |
| `column_list(*columns)` | `col1, col2` |
| `order_by_clause(*terms)` | `term1, term2 DESC` |
| `select_from(columns, table, *, where=None, order_by=None, limit_offset=False)` | `SELECT <columns> FROM <table> [WHERE …] [ORDER BY …]`; `limit_offset=True` appends `" LIMIT %s OFFSET %s"` |
| `count_from(table, *, where=None)` | `SELECT COUNT(*) FROM <table> [WHERE …]` |
| `insert_into(table, columns)` | `INSERT INTO <table> (<columns>) VALUES (%s, …)` — one placeholder per column |
| `update_from(table, *, set_fragments, where=None)` | `UPDATE <table> SET <fragments> [WHERE …]` |
| `delete_from(table, *, where=None)` | `DELETE FROM <table> [WHERE …]` (an omitted or empty `where` emits the unbounded form) |
| `insert_select_if_absent(table, columns, *, fold_sql)` | `INSERT INTO <table> (<columns>) SELECT %s, … WHERE NOT EXISTS (<fold_sql>)` |

```python
from galaxy_common.db import (
    column_list,
    count_from,
    delete_from,
    insert_into,
    insert_select_if_absent,
    order_by_clause,
    safe_identifier,
    select_from,
    update_from,
)

assert safe_identifier("product_ordering_outbox") == "product_ordering_outbox"
assert column_list("id", "state") == "id, state"
assert (
    order_by_clause("generated_at DESC", "created_at")
    == "generated_at DESC, created_at"
)
assert (
    select_from(("id", "state"), "sample_order", where=("state = %s",))
    == "SELECT id, state FROM sample_order WHERE state = %s"
)
assert (
    select_from(
        ("id",), "sample_order", order_by=("created_at DESC",), limit_offset=True
    )
    == "SELECT id FROM sample_order ORDER BY created_at DESC LIMIT %s OFFSET %s"
)
assert (
    count_from("sample_order", where=("state = %s",))
    == "SELECT COUNT(*) FROM sample_order WHERE state = %s"
)
assert (
    insert_into("sample_order", ("id", "state"))
    == "INSERT INTO sample_order (id, state) VALUES (%s, %s)"
)
assert (
    update_from(
        "sample_outbox",
        set_fragments=("published_at = now()",),
        where=("id = %s", "published_at IS NULL"),
    )
    == "UPDATE sample_outbox SET published_at = now() "
    "WHERE id = %s AND published_at IS NULL"
)
assert (
    delete_from("sample_outbox", where=("created_at < %s",))
    == "DELETE FROM sample_outbox WHERE created_at < %s"
)
assert (
    insert_select_if_absent(
        "sample_audit", ("id",), fold_sql="SELECT 1 FROM sample_audit WHERE id = %s"
    )
    == "INSERT INTO sample_audit (id) SELECT %s "
    "WHERE NOT EXISTS (SELECT 1 FROM sample_audit WHERE id = %s)"
)

try:
    order_by_clause("created_at; DROP TABLE x")
except ValueError as exc:
    assert "created_at" not in str(exc)  # the rejected value is never echoed
```

**The repository guard — `tests/repo/test_no_fstring_sql.py` (ADR-0033).**
The rule is enforced by a pytest AST check delivered by the test stage (tasks
4.1–4.3): 8 tests — the pure-detector self-tests plus the production-tree
test. It scans every `*.py` under
`services/*/src`, `packages/*/src` and `simulators/*/src` (`tests/` is excluded
everywhere — hostile SQL fixtures live there) and fails on SQL-shaped
construction outside an explicit allow-list. Flagged kinds: f-strings
(`JoinedStr`), `.format()` calls, `%`-formatting, `+` chains carrying a
runtime-determined operand, and dynamic-operand `.join` calls (the SEC-TM-2
refinement). The SQL-shape heuristic is case-sensitive —
`SELECT\b`, `INSERT\s+INTO`, `DELETE\s+FROM`, `UPDATE\s+\S+\s+SET`,
`ORDER\s+BY`, `WHERE` — and statically-constant concatenation
(`_SELECT_X + " WHERE id = %s"`) is **not** migrated and **not** flagged. It is
collected by the bare root `uv run pytest` and by `npm run check` (no separate
CI). The **allow-list has exactly two commented entries**, and widening it is a
review-visible diff:

- `packages/py-common/src/galaxy_common/db.py` — the sanctioned interpolation
  point (every identifier it interpolates is regex-validated, fail closed);
- `services/event-hub/src/event_hub/sweeper.py` — its two `{table}`
  interpolations are regex-validated per call and the sweeper is the recovery
  owner, out of scope for this change (migrating them to the helper is a
  recorded follow-up that would shrink the list to the helper alone).

**Stated boundary (SEC-TM-2).** The guard is regression prevention, not a
sandbox. Three construction shapes are accepted residuals outside its stated
contract: lowercase SQL in f-strings (the heuristic is case-sensitive), a bare
dynamic `.join` whose literal fragments individually look non-SQL, and indirect
(getattr-style) construction. The helper's fail-closed runtime validation is
the backstop for all three; code review owns the residual.

### events — transactional outbox and the CloudEvents envelope

`OutboxWriter.write(conn, spec, correlation_id)` inserts the event row
**inside the caller's transaction** (same connection), so the state change and
its event commit atomically or not at all. `assert_no_secrets` runs before any
row is written (fail-closed). `build_envelope` produces the CloudEvents 1.0
envelope every later component's events will use:
`type = galaxy.<component>.<TmfEventType>`, `source = urn:galaxy:<component>`,
`subject` = resource id, extensions `correlationid` and `orderid`, payload
carrying `eventId`/`eventTime`/`eventType`/`correlationId` (envelope `id` ==
payload `eventId`). The `Publisher` protocol abstracts the bus; the
EventBridge-backed implementation is `HubPublisher` (below, added by
`add-event-hub`). `OUTBOX_DDL` is the DSQL-conformant table convention.

**The outbox → publish → sweep contract** (delivered by `add-event-hub`; the
worked example is `services/event-hub`'s demo publisher):

1. **Write** — the component calls `OutboxWriter.write(conn, spec, …)` inside
   its state-change transaction (the row and the state change commit atomically
   or not at all). The row `id` **is** the envelope `eventId` — one source of
   truth the sweeper and consumers dedupe on.
2. **Publish** — right after commit, the component publishes through the
   shared tail `OutboxBinding.publish(rows, provider=…)` (below): per row, in
   write order, it calls the publisher's `HubPublisher.publish(envelope)` (the
   hub-boundary publish API, ADR-0001) and marks the row published only on
   success. On failure the tail **logs and moves on** — the outbox row stays
   unpublished and the sweeper recovers it. A `400 InvalidEnvelope` raises
   `HubPublishError` carrying the hub's message (it names the
   missing/inconsistent field), which the tail absorbs; a permanently
   malformed row is quarantined by the sweeper after 5 attempts, not retried
   forever. (The event-hub demo publisher still calls `HubPublisher` directly
   for its `demo_outbox` row; the integration-hub appointment-notification
   ingress publishes outside the shared tail and keeps its retryable 503 —
   see `outbox` below.)
3. **Sweep** — the hub's scheduled sweeper republishes rows still unpublished
   past a bounded delay (60 s) and marks them published. A rare double-publish
   is effect-free: consumers dedupe on `eventId` (at-least-once delivery +
   consumer dedupe = exactly-once effect).

`HubPublisher` implements the existing `Publisher` protocol — additive only,
no change to `build_envelope`, `OutboxWriter` or the envelope contract. It
`POST`s the envelope to `GALAXY_HUB_PUBLISH_URL` with a bearer token from an
**injected token provider** (the component supplies whatever token source it
uses — the demo publisher fetches the M2M client-credentials token from
Secrets Manager); the HTTP transport is injectable for tests (default:
`urllib`, no new dependency). Failures raise `HubPublishError(status,
hub_message)` — the hub's TMF `Error` message, never exception text.

```python
from galaxy_common import HubPublisher, OutboxWriter

publisher = HubPublisher(token_provider=lambda: m2m_access_token())
# after the state-change transaction committed:
publisher.publish(envelope)  # raises HubPublishError on hub rejection
```

```python
from galaxy_common import EventSpec, build_envelope, tmf_event_payload

spec = EventSpec(
    component="sample",
    event_type="SampleOrderCreateEvent",
    subject="po-1",
    order_id="ext-1",
    event={"sampleOrder": {"id": "po-1", "state": "accepted"}},
)
envelope = build_envelope(spec, correlation_id="corr-example")
assert envelope["type"] == "galaxy.sample.SampleOrderCreateEvent"
assert envelope["correlationid"] == "corr-example"
assert envelope["orderid"] == "ext-1"
```

### outbox — the shared post-commit publish tail (ADR-0032)

`galaxy_common.outbox` owns the **post-commit** phase of the transactional
outbox; `events.py` keeps the in-transaction phase (envelope, the fail-closed
`assert_no_secrets` guard, the atomic INSERT). One implementation serves every
shared-tail emitter, so the recovery contract is structurally identical
everywhere and cannot drift. Added by `refactor-shared-outbox-sweeper`;
`events.py` never imports `outbox.py` (no cycle).

**`OutboxBinding(table, publisher, provider_default=None)`** — frozen dataclass
holding the three irreducible per-component values and nothing else:

- `table` — the registry key, e.g. `"product_ordering_outbox"` (the
  `GALAXY_OUTBOX_TABLES` name the hub sweeper iterates). Validated fail-closed
  at construction with `safe_identifier` and handed to the owned
  `OutboxWriter`, so a bad registry key fails at import time.
- `publisher` — a **factory** `() -> Publisher | None`, resolved **per row**
  inside `publish` (services swap their `deps.get_publisher` seam between
  calls; `None` is the canonical no-publisher case).
- `provider_default` — optional default `ConnectionProvider` for the marking
  transaction; `None` → `db.transaction` builds the env-default provider.

Methods:

- `write(conn, spec, *, correlation_id) -> OutboxRow` — pass-through to the
  owned writer; identical fail-closed `assert_no_secrets` ordering (runs before
  any row is written) and identical envelope/row-id behavior.
- `publish(rows, *, provider=None) -> None` — the canonical tail (below).
  **Never raises.**

Like every service logger, the module logs through `setup_observability()`, so
`CorrelationFilter` stamps `correlation_id` on every record (AGENTS.md §8.5)
and `RedactionFilter` applies (§8.6). Metric: `PublishFailures` (`Count` 1)
in `POWERTOOLS_METRICS_NAMESPACE` (`Galaxy` in Lambda) — the namespace the
existing hub alarm watches.

**Per-row algorithm, in write order:**

| Case | Warning log (extras) | Metric | Row outcome |
|---|---|---|---|
| Publisher factory returns `None` | `"no hub publisher configured; the sweeper will publish"` `{eventId}` | none | skip; row stays unpublished for the sweep |
| `HubPublishError` from `publish` | `"hub publish failed; the outbox sweeper will recover the row"` `{eventId, status}` | `PublishFailures` +1 | continue to next row |
| Any other exception from `publish` | `"hub publish errored; the outbox sweeper will recover the row"` `{eventId, error_type}` | `PublishFailures` +1 | continue to next row |
| Publish succeeded | — | — | conditional mark in **its own** `db.transaction` per row (OCC retry unchanged) |
| Marking fails (any exception, incl. `OccExhaustedError`, connection loss) | `"outbox publish marking failed; the sweeper will republish (consumers dedupe on eventId)"` `{eventId, error_type}` | — | absorbed; row stays unpublished; sweeper republishes |
| `rows` empty | — | — | no-op |

Hard properties: the function never raises (the state change already
committed and the response is unaffected); one failing row never blocks later
rows; **no idempotency layer is added** — delivery stays at-least-once with
consumer dedupe on `eventId` and the conditional mark makes publisher/sweeper
races effect-free; tail logs carry `eventId` / `status` / `error_type` only,
never the envelope or payload.

**The shared conditional mark — `mark_outbox_published(conn, row_id, table)`.**
Composed through `update_from` (dogfooded), with the table validated on every
call and `row_id` always a bound parameter. The SQL text is byte-identical to
the ten repository copies it replaced:

```sql
UPDATE <table> SET published_at = now() WHERE id = %s AND published_at IS NULL
```

The two injection-style scenarios (service-catalog `EVIL`, orchestration
`hostile` row id) now guard this shared statement. The event-hub sweeper keeps
its own copy of the mark (it is the recovery owner, out of scope); the texts
are identical.

**Per-component wiring — the two-line shim.** Each of the ten shared-tail
emitters keeps its `OUTBOX_TABLE` constant and a module-level binding, and its
existing `publish_rows` / `publish_state_change` keeps its exact signature as a
shim (so the ~25 production call sites and their tests are untouched):

```python
# services/<component>/src/<pkg>/events.py — the delivered shape (a service's
# publisher factory is its deps.get_publisher; None is the canonical
# no-publisher case)
from collections.abc import Sequence

from galaxy_common.db import ConnectionProvider
from galaxy_common.events import OutboxRow
from galaxy_common.outbox import OutboxBinding

OUTBOX_TABLE = "sample_outbox"  # the component's GALAXY_OUTBOX_TABLES name


def get_publisher():  # in a service: deps.get_publisher
    return None


OUTBOX = OutboxBinding(table=OUTBOX_TABLE, publisher=get_publisher)


def publish_rows(
    rows: Sequence[OutboxRow], *, provider: ConnectionProvider | None
) -> None:
    OUTBOX.publish(rows, provider=provider)


publish_rows([], provider=None)  # empty rows: no-op
```

Deviant shapes preserved: product-catalog's single-row `publish_state_change`
delegates `OUTBOX.publish([row], provider=provider)`; model-registry resolves
`OUTBOX_TABLE` from `GALAXY_OUTBOX_TABLE` at import time (`outbox_table()`) and
binds the resolved constant; service-catalog has no module-level binding — its
`OutboxSink` builds `OutboxBinding(table=OUTBOX_TABLE, publisher=publisher,
provider_default=provider)` from constructor-injected seams, and its two
module-level single-row publishers build a per-call binding from the live
`deps` seams. The notifications service also publishes and recovers through
the same tail.

```python
from contextlib import contextmanager

from galaxy_common import EventSpec, OutboxBinding, OutboxRow, transaction


class DemoConn:
    def __init__(self):
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))

    @contextmanager
    def transaction(self):
        yield


class DemoProvider:
    def __init__(self):
        self.conn = DemoConn()

    def connect(self):
        return self.conn


class DemoPublisher:
    def __init__(self):
        self.published = []

    def publish(self, envelope):
        self.published.append(envelope)


provider = DemoProvider()
publisher = DemoPublisher()
binding = OutboxBinding(table="sample_outbox", publisher=lambda: publisher)


def work(conn):
    return binding.write(
        conn,
        EventSpec(
            component="sample",
            event_type="SampleOrderStateChangeEvent",
            subject="po-1",
            event={"sampleOrder": {"id": "po-1", "state": "accepted"}},
        ),
        correlation_id="corr-example",
    )


row = transaction(work, provider=provider)  # state change + outbox row, one tx
binding.publish([row], provider=provider)  # post-commit tail: publish, then mark

assert isinstance(row, OutboxRow)
assert row.envelope["id"] == row.id == publisher.published[0]["id"]
assert provider.conn.statements[-1][0] == (
    "UPDATE sample_outbox SET published_at = now() "
    "WHERE id = %s AND published_at IS NULL"
)
```

**The publish-tail contract** (recorded by the `py-common` spec delta of
`refactor-shared-outbox-sweeper` — 5 requirements, 16 scenarios):

- A committed event is published **after** the transaction commits, in the
  order the outbox records were written; one id is shared by the outbox record,
  the envelope `id` and the payload `eventId`.
- The record is marked published **only after** the publish succeeds, and the
  mark is conditional on the record still being unpublished (re-marking an
  already-published row is a no-op).
- A publish or marking failure never raises to the caller, never alters the
  command response and never rolls back the committed state change; a publish
  failure logs a warning (event id plus error status or type — never the
  payload) and increments the publish-failure count metric; the record stays
  unpublished. A missing publisher skips the row with a warning and **no**
  metric.
- The scheduled recovery sweep (event-hub's unchanged sweeper) republishes
  unpublished records with the same event id and envelope and marks them
  published; it never republishes an already-marked record. Delivery is
  at-least-once; the tail adds no duplicate-suppression layer.
- Every consumer deduplicates on the event id, so a republished event is
  applied at most once; a publisher/sweeper race leaves a single published
  marker.
- The ten shared-tail emitters — product-catalog, service-catalog,
  product-ordering, service-ordering, orchestration, inventory-sync,
  party-account, billing-bridge, project-management and model-registry —
  exhibit the same observable tail behavior, including the
  `PublishFailures` metric. **Integration-hub's appointment-notification ingress
  is excluded**: it publishes outside the shared tail, answers a retryable 503
  on publish failure (acceptance stands; the sweep recovers the row) and emits
  no `PublishFailures` metric; it uses the shared `mark_outbox_published` for
  the conditional mark.

**Deliberate additive-observability convergences** (design §G): through the
shared tail, orchestration now emits the `PublishFailures` metric like the
other nine emitters (closing a hub-alarm blind spot — the existing alarm is
unchanged), and the tail's warning-log wording is unified across the ten
emitters (log content rules unchanged: event id and error status or type only,
never the payload; no test asserts exact tail log text).

### idempotency — at-most-once commands

`resolve_idempotency_key` resolves the key: case-insensitive `Idempotency-Key`
header first, then the caller-declared natural key (e.g. CPQ `externalId`);
missing + required → 400 `MissingIdempotencyKey`. The handler factory wraps the
command in Powertools idempotency (DynamoDB store): duplicates return the
original status + body without repeating side effects — including concurrent
duplicates, settled by a bounded wait loop. Keys are principal-scoped
(`{handler}#{principal}#{hash(key)}`, principal from the **verified caller's
claims** — `galaxy_common.auth.current_caller()` first, then a
gateway-authorizer fallback, then `"anonymous"`), so two callers presenting
the same key value never see each other's stored response. A failed command
does not consume its key (the IN_PROGRESS record is deleted).

```python
from galaxy_common import IdempotencySpec, TmfRequest, resolve_idempotency_key

request = TmfRequest(
    method="POST",
    path="/sample-orders",
    headers={"idempotency-key": "key-1"},
    query={},
    json={"externalId": "ext-1"},
    raw_body=None,
)
spec = IdempotencySpec(natural_key=lambda r: (r.json or {}).get("externalId"))
assert resolve_idempotency_key(request, spec) == "key-1"  # header wins
no_header = TmfRequest("POST", "/sample-orders", {}, {}, {"externalId": "ext-1"}, None)
assert resolve_idempotency_key(no_header, spec) == "ext-1"  # natural key fallback
```

### auth — handler-side JWT authentication (add-identity-access)

`authenticate(event, config)` verifies the `Authorization: Bearer` token
inside the handler — not at the gateway — so rejections keep the TMF `Error`
body (HTTP API gateways cannot produce custom gateway responses). It pins the
signature algorithm to `["RS256"]` (never a default admitting `none`/HS256),
verifies against a cached JWKS (one cached client per `jwks_url`; an unknown
`kid` triggers at most one refetch per URL per 60 s), checks
`iss`/`exp`/`nbf`/`iat`, requires `token_use == "access"` (ID tokens are
rejected), and checks the audience with API Gateway semantics (`aud` when
present, else `client_id` — this admits M2M tokens, which carry no `aud`).
Failures raise `TmfApiError` with the TMF 401 reasons `MissingToken`,
`InvalidToken`, `ExpiredToken`, `InvalidTokenType`, `InvalidAudience`.

The verified `Caller` (`kind`, `subject`, `roles`, `email`) is stored in a
contextvar (`current_caller()` / `use_caller()`) and reaches the idempotency
gateway and the policy helper. The principal kind is **deterministic**:
`kind = "client"` iff `sub == client_id` (Cognito sets this only for
client-credentials tokens), else `"user"` — never keyed on the absence of
`cognito:groups`, so a group-less user stays a `User` and can never pick up a
machine grant.

```python
from galaxy_common import AuthConfig, authenticate

issuer = "https://cognito-idp.us-east-2.amazonaws.com/<userPoolId>"
config = AuthConfig(
    issuer=issuer,
    audience=("<pkce-client-id>", "<m2m-client-id>"),
    jwks_url=f"{issuer}/.well-known/jwks.json",
)
caller = authenticate(event, config)  # raises TmfApiError(401) on any failure
assert caller.kind in ("user", "client")
```

The only new dependency is `pyjwt[crypto]>=2.9,<3`.

### policy — fail-closed authorization decisions (add-identity-access)

`authorize(...)` is the **single decision path** — components never
hand-assemble Cedar requests. It reads the verified caller (must be
authenticated first), builds the Cedar principal (`User` or `Client`) plus an
inline principal entity carrying the caller's roles (user only), fetches the
caller's PM-to-customer assignments from DSQL (`identity_customer_assignment`,
user principals only), and calls Verified Permissions `IsAuthorized` **once**
(~3 s timeout, lazy boto3, **no retry** — a retry would only delay the
fail-closed denial). Mapping:

- **Allowed** → return (the handler proceeds).
- **Deny** (explicit or implicit) → write a `denied` audit entry, then raise
  `TmfApiError(AUTHORIZATION)` → TMF 403.
- **VP error/timeout** → write a `failed` audit entry, then raise
  `TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")` →
  TMF 503. **Fail closed: never allow when no decision was produced.**
- **Audit-write failure** → propagates as a contained 500; the request stays
  denied (never a silent allow).

`PolicyClient` is a protocol, so tests inject a fake; the production client is
the lazy boto3 `verifiedpermissions` client. The policy store id comes from
`GALAXY_VP_POLICY_STORE_ID`. The test-only toggle `GALAXY_POLICY_FORCE_FAIL`
(forces the VP call to fail) is never set by the stack.

```python
from galaxy_common import authorize  # behind tmf_handler(auth=AuthConfig(...))

authorize(
    action="readDemoRecord",
    resource="DemoRecord",
    resource_id=record_id,
    target_customer="customer-a",  # → context.assignedCustomers membership check
)  # returns only on allow; raises TmfApiError (403/503) otherwise
```

### secrets — hygiene by construction

`RedactionFilter` (attached to the logger by `setup_observability()`) masks
sensitive-keyed extras and secret-shaped tokens in messages.
`assert_no_secrets(payload)` raises `SecretLeakError` **before** any store or
publish — called by `OutboxWriter.write` and by the idempotency store before
the response body is persisted. Patterns cover AWS access-key ids, 40-char
base64 secret access keys, bearer tokens and `password/secret/token/api_key`
shapes. The library never reads or stores secret values — only Secrets Manager
ARNs are referenced.

**Identifier exemption (`skip_bare_token_for`, board ruling m-0030/m-0031).**
`assert_no_secrets` accepts a `skip_bare_token_for` set of **controlled
catalog identifier values** — exact strings whose bare-token shape is a known
false positive (e.g. a 40-character TMF event name such as
`ProductSpecificationLifecycleChangeEvent`). The bare-40-char token pattern is
skipped **only** for those exact values; every other pattern (prefixed AWS key
ids, Bearer tokens, `key=value` secret shapes) still applies everywhere, and
the default (empty skip set) keeps the behaviour for all other callers
unchanged. `OutboxWriter.write` passes `envelope_identifier_values(envelope)`
(the envelope's controlled `type`/`source`/`subject`/`eventType` values) as
the skip set; the hub boundary re-runs the guard on the full envelope before
`PutEvents` (add-event-hub, ADR-0001).

```python
from galaxy_common import SecretLeakError, assert_no_secrets

assert_no_secrets({"name": "order", "state": "accepted"})  # clean payload passes
try:
    assert_no_secrets({"key": "AKIA1234567890ABCDEF"})
except SecretLeakError:
    pass  # secret-shaped value: never published, never stored
```

### audit — the immutable entity audit trail (add-entity-audit-trail)

`galaxy_common.audit` fixes the audit-record shape for every component that
owns business entities (product-ordering, project-management, orchestration),
mirroring how `galaxy_common.events` owns the outbox write. Entries are
**append-only**: no update or delete path exists anywhere, entries never enter
the outbox and are never published (the trail is not an event).

- **`AuditEntry`** (frozen dataclass) — one immutable record: `entity_type`,
  `entity_id` (the entity's caller-facing business handle), `action`,
  `actor_id` + `actor_type` (`human | system | agent`), `correlation_id`,
  `order_id | None` (the join key where applicable; NULL for project-management
  entities and for reject-only orders that were never stored), and the
  `old_values` / `new_values` / `context` maps (`context` carries stable
  domain reason codes — never exception text or payloads).
- **`AuditWriter(table, *, entity_types, actions, actor_types=ACTOR_TYPES,
  classifier=None)`** — constructor-validated code constants (the table name
  passes the same identifier regex as `OutboxWriter`, pinned to `re.fullmatch`;
  a misconfiguration cannot point a writer at another table or accept an
  out-of-vocabulary entry). Two write methods, both running the **same
  fail-closed pipeline in the same order — redact → `assert_no_secrets` →
  parameterized INSERT** — on the caller's connection, i.e. inside the same
  DSQL transaction as the state change they describe:
  - `write(conn, entry)` — the plain insert. A `SecretLeakError` (a
    secret-shaped value in the built row) **aborts the whole state-change
    transaction**: the audit write can never be silently skipped and a secret
    can never be persisted.
  - `write_if_absent(conn, entry, *, fold_sql, fold_params)` — a conditional
    `INSERT … SELECT … WHERE NOT EXISTS (fold_sql)` in one statement, for the
    one entry whose once-only guarantee cannot ride the idempotency store:
    the product-ordering intake `reject` entry (a rejected order is never
    stored and the idempotency record is deleted on exception, so a
    same-key replay re-enters the handler; the fold on
    `(entity_id, action='reject', reasonCode)` keeps the trail once-only —
    RC-AUD-1 ruling m-2139). `fold_sql` is a caller-provided `SELECT 1 FROM
    <this table> WHERE …` subquery — caller code, never user input.
- **`resolve_actor(caller, *, component, fallback=None)`** — actor
  attribution from the **verified** caller only (never a caller-writable
  header or message attribute): `Caller.kind == "user"` → `(sub, "human")`;
  `kind == "client"` → `(client_id, "system")`; no caller (coordinator,
  sweeper, consumer, timer steps) → `(component, "system")`; `fallback`
  covers the one JWT-less path — the product-ordering async consumer
  attributes the submitting system from its configured identity
  (`GALAXY_ASYNC_INTAKE_SYSTEM_ID`). **Never anonymous** (an empty component
  and empty fallback raise). The `agent` actor type stays in the vocabulary
  with a documented resolver extension point; today agent tool calls carry
  the caller's own token, so agent-mediated actions attribute to the human.
  Components wrap this in a `system_actor()` helper for their internal
  (no-JWT) paths — the delivered pattern in all three services.
- **Redaction (fail-closed over-redaction)** — `REDACTION_FIELD_PATTERNS` v1:
  field-**name** patterns applied to **every key at any depth** of
  `old_values` / `new_values` / `context`, matched by **case-insensitive
  substring search** of the key name (not exact match — `contactEmail`
  matches the `email` pattern, `phoneExtension` matches `phone`; threat-model
  TM-1 / m-1659). A matching key's value is replaced with `[redacted]`
  (`REDACTED_VALUE`) on **both** sides before the row is built; the real
  value appears nowhere in the entry. v1 patterns: telephone/phone/mobile/fax,
  `email`, `contactName`/`contact_name`, identity-document fields (`idNumber`,
  `passport`, `ssn`, `taxId`, `identityDocument`, `nameOnDocument`).
  **Addresses are deliberately NOT redacted** (the demo requires the site
  address change auditable with values). The classifier is an injectable
  protocol (`RedactionClassifier`); when change #9 (party enrichment)
  delivers field classifications, a data-driven classifier replaces the
  built-in `PatternRedactionClassifier` with no spec change.

```python
from galaxy_common import AuditEntry, AuditWriter, resolve_actor
from galaxy_common.audit import PRODUCT_ORDERING_ACTIONS, PRODUCT_ORDERING_ENTITY_TYPES

writer = AuditWriter(
    "audit_record",
    entity_types=PRODUCT_ORDERING_ENTITY_TYPES,
    actions=PRODUCT_ORDERING_ACTIONS,
)

actor_id, actor_type = resolve_actor(caller, component="product-ordering")
writer.write(
    conn,  # the caller's transaction — same connection as the state change
    AuditEntry(
        entity_type="productOrder",
        entity_id="po-1001",
        action="create",
        actor_id=actor_id,
        actor_type=actor_type,
        correlation_id=correlation_id,
        order_id=order_uuid,
        new_values={"state": "acknowledged"},
    ),
)
```

Per-component vocabulary constants (`PRODUCT_ORDERING_ENTITY_TYPES` /
`_ACTIONS`, `PROJECT_MANAGEMENT_*`, `ORCHESTRATION_*`) mirror the three DDL
`CHECK` enums and the contract enums exactly (contract tests cross-check all
three). The writer validates every entry against the vocabularies the
component passes to it, before any SQL.

### reference_data — the shared catch-all validator and status state machine (add-reference-data-management)

`galaxy_common.reference_data` is **one module, two catalog components**: the
operational reference-data registries (`product_catalog_reference_data` —
types `vendor`/`accessProvider`/`reasonCode`; `service_catalog_reference_data`
— types `milestoneCode`/`jeopardyCode`) enforce OM-CAT-19 (no catch-all
values) and their tiny status state machine through the functions here, so
the rule is literally one implementation in two places. It is a direct module
(`from galaxy_common.reference_data import …`), **not** part of the curated
`__init__` re-export surface.

- **`RESERVED_CATCHALL_TOKENS`** — the frozen default reserved list
  (casefolded): `generic, unknown, n/a, none, other, misc, tbd, various,
  multiple, all, default`.
- **`reserved_tokens()`** — the tokens in force **right now**: reads the env
  override `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` (comma-separated) on
  **every call** (low-volume admin path — no module reload needed), each
  entry normalized exactly like a compared value; entries empty after
  normalization are ignored (never fatal); unset/empty/all-malformed falls
  back to the constant. Tuning the list is a **config change, never a code
  release** — and deliberately **not** API-maintainable (operations editing
  the rule through the registry the rule governs would be circular; ADR-0021
  decision 3).
- **`assert_entry_values_ok(code, name)`** / **`assert_value_ok(field,
  value)`** — reject a reserved catch-all value with
  `TmfApiError(VALIDATION, reason="InvalidInput")` naming the offending
  value. The comparison is the **F-1 normalization** (threat-model): NFKC
  normalize → strip every Cc/Cf character (zero-width space, bidi controls,
  soft hyphen) → whitespace trim → casefold. So `GENERIC`, `Ｕｎｋｎｏｗｎ`
  (fullwidth), ``Gen\u200beric`` (zero-width space) and `" Generic "` (padded)
  are all caught — and the normalization is **comparison-only**: stored values
  are never rewritten, so the case-sensitive `UNIQUE (type, code)` rule is
  unaffected. The patch path uses `assert_value_ok` for the new `name` alone
  (`code` is immutable and was validated at create).
- **`REFERENCE_STATUS_TRANSITIONS`** + **`next_status(current, requested)`** —
  the state machine as a pure function (unit-testable without a DB):
  `active → retired` is the only transition (retirement is final);
  `requested == current` is an idempotent **no-op** (200, no event);
  `retired → active` **raises** `TmfApiError(STATE_CONFLICT, reason=
  "StateConflict")` — reactivation is refused, state unchanged, no event.

```python
from galaxy_common.reference_data import (
    assert_entry_values_ok,
    next_status,
    reserved_tokens,
)

assert "generic" in reserved_tokens()
assert_entry_values_ok("SITE_ACCESS_DENIED", "Site access denied")  # ok
try:
    assert_entry_values_ok("ACME", "Generic")
except Exception as exc:  # TmfApiError → TMF 400 InvalidInput
    assert "Generic" in str(exc)
assert next_status("active", "retired") == "retired"
assert next_status("retired", "retired") == "retired"  # no-op
# next_status("retired", "active") raises TmfApiError (409 StateConflict)
```

Consumers: `services/product-catalog` and `services/service-catalog`
(`reference_data.py` route modules — create validates `code` then `name`;
patch validates the new `name`). Operations runbook:
`docs/runbooks/reference-data-operations.md`.

### scheduling — the shared four-date derivation rules (add-four-date-model, ADR-0040)

`galaxy_common.scheduling` is **one implementation** of the four-date rules
used by both `orchestration` (plan items, derived date status, At-Risk,
Overdue, forecasts) and `project-management` (site services, sites and
milestones, derived status, site lead time, forecasts) so the two components
can never disagree. It is **pure**: no I/O, no ambient clock — every function
takes `now` (a tz-aware UTC `datetime`), the at-risk window and plain frozen
dataclasses. All arithmetic is on tz-aware UTC instants; the acceptance anchor
is the UTC calendar date of the order's `creationDate` at `00:00:00Z`; a lead
time adds `timedelta(days=N)`; comparisons are strict (`>`).

- **Enums:** `DateSource` (`committed` | `leadTimeFallback`), `PlanDateStatus`
  (`onTrack`, `atRisk`, `overdue`, `complete`, `notApplicable`),
  `ProjectDerivedStatus` (`complete`, `cancelled`, `rejected`, `jeopardyHeld`,
  `overdue`, `atRisk`, `onTrack`).
- **State sets:** `CLASSIFIED_FINAL_PLAN_ITEM_STATES` (`completed`, `failed`,
  `skipped`, `cancelled`, `compensated` — excluded from At-Risk and Overdue;
  `rolled_over` continues as in-flight), `COMPLETED_STATES`, and
  `NOT_APPLICABLE_STATES` (final non-completed states → `notApplicable`).
- **Inputs / outputs:** `Basis`, `PlanItemFacts` → `PlanItemDerived`,
  `ProductFacts`, `ItemFacts`, `ServiceFacts`, `ProjectFacts`.
- **Functions:**
  - `sla_basis(acceptance_date=, lead_time_days=, committed_date=)` — the
    committed date when set (source `committed`), else the acceptance date +
    lead time (`leadTimeFallback`).
  - `effective_completion(actual_date=, effective_forecast_date=)` — the actual
    date when present, else the effective forecast.
  - `derive_plan_item(facts=, now=, at_risk_window_days=)` — precedence
    `complete`, `notApplicable`, `overdue` (`now > basis`, never At-Risk),
    `atRisk` (not complete/final/overdue and forecast strictly past the basis,
    or past `basis − window` when the window is positive), else `onTrack`.
  - `product_forecasts(...)` and `plan_item_forecasts(...)` —
    dependency-driven forecasts: product forecast = max(acceptance,
    prerequisite products' effective completion) + lead time; item forecast =
    max(product forecast, `depends_on` items' effective completion); a
    completed item's forecast equals its actual date; cycles are broken safely.
  - `site_lead_time_days(products=)` — longest-path sum of product lead times
    over `reliesOn`/`dependsOn` (independent products counted once).
  - `derive_project_status(facts=, now=, at_risk_window_days=)` and
    `aggregate_site_status(service_statuses=)` — the seven-value project
    precedence; cancelled/rejected/held items never derive overdue or at-risk;
    a site aggregates its services (`complete` when all complete, `cancelled`
    when all cancelled, then `rejected`, `jeopardyHeld`, `overdue`, `atRisk`,
    else `onTrack`).
  - `site_and_milestone_forecast(services=)` — latest effective completion
    across services (override when set, else computed; actual when complete).

```python
from datetime import UTC, datetime
from galaxy_common.scheduling import DateSource, PlanItemFacts, derive_plan_item

derived = derive_plan_item(
    facts=PlanItemFacts(
        state="running",
        acceptance_date=datetime(2027, 1, 15, tzinfo=UTC),
        lead_time_days=14,
        committed_date=datetime(2027, 2, 20, tzinfo=UTC),
        forecast_date=datetime(2027, 2, 25, tzinfo=UTC),
    ),
    now=datetime(2027, 2, 1, tzinfo=UTC),
    at_risk_window_days=0,
)
assert derived.sla_basis_source is DateSource.committed
assert derived.derived_status.value == "atRisk"
```

The shared fixture set `fixtures/scheduling_cases.json` (loaded by
`galaxy_common.testing.scheduling_cases()`) lets both services' suites iterate
the same cases. Consumers: `services/orchestration` (`plan_builder.py`,
`coordinator.py`, `reads.py`, `sweeper.py`, `item_execution.py`) and
`services/project-management` (`projection.py`, `consumer.py`, `evaluator.py`,
`overrides.py`, `reads.py`).

### scheduling_config — the shared scheduling-defaults reader (add-four-date-model, ADR-0039)

`galaxy_common.scheduling_config` reads the platform **scheduling defaults**
from one SSM JSON parameter — `/galaxy/<env>/platform/scheduling-defaults` —
so orchestration and project-management always see the same values and
operations can change them with no deploy. The parameter (seeded create-once by
a custom resource in the orchestration stack) holds
`{"defaultLeadTimeDays": 14, "atRiskWindowDays": 0}`:

- `defaultLeadTimeDays` — the platform default lead time, integer **1..365**,
  shipped at **14**; snapshotted by the owning component
  (`orchestration_plan` / `project_order` `lead_time_days`) so a change never
  alters an in-flight order.
- `atRiskWindowDays` — the at-risk window, integer **0..365**, shipped at **0**
  (disabled; strict `forecast > SLA basis`), read live at every evaluation and
  read.

The closed Pydantic model `SchedulingDefaults` sets `extra="forbid"` and
`strict=True` (unknown keys, booleans, strings, floats and out-of-range values
are rejected — a typo can never widen the rules).
`resolve_scheduling_defaults(raw, *, fallback=SHIPPED_DEFAULTS)` and
`parse_scheduling_defaults(raw)` are pure (no clock, no I/O);
`SchedulingDefaultsReader` is the cached SSM adapter with a **monotonic
in-memory TTL of at most 30 s** (`SCHEDULING_DEFAULTS_TTL_SECONDS`, default 30,
capped at 30). On a read or parse failure it serves the **last-known-good**
cached value if any, else the shipped defaults (14, 0), and always logs a
warning and increments the **`SchedulingConfigFallbacks`** metric; the fallback
outcome is cached for the TTL too.

```python
from galaxy_common.scheduling_config import (
    SHIPPED_DEFAULTS,
    resolve_scheduling_defaults,
)

defaults, used_fallback = resolve_scheduling_defaults(
    '{"defaultLeadTimeDays": 21, "atRiskWindowDays": 10}'
)
assert (defaults.default_lead_time_days, defaults.at_risk_window_days) == (21, 10)
assert resolve_scheduling_defaults(None) == (SHIPPED_DEFAULTS, True)
assert SHIPPED_DEFAULTS.default_lead_time_days == 14
assert SHIPPED_DEFAULTS.at_risk_window_days == 0
```

In a service: `get_scheduling_defaults()` returns the current
`SchedulingDefaults` from the module-level reader (lazily built with the
default SSM client in `us-east-2` and the environment-configured parameter
name/TTL — never raises). Tests inject a fake provider with
`set_scheduling_defaults_reader(...)` and clear it with
`reset_scheduling_defaults_reader()`; `get_scheduling_defaults_reader()` /
`scheduling_defaults_parameter_name()` / `scheduling_defaults_ttl_seconds()`
expose the wiring. Consumers: `services/orchestration` (coordinator, sweeper)
and `services/project-management` (API function, consumer, evaluator).

## Handler factory — `tmf_handler`

`tmf_handler(fn, *, idempotency=None, handler_name=None, auth=None,
exempt=False)` wraps a thin business function (`TmfRequest → TmfResponse`)
into an API Gateway (HTTP API v2) Lambda handler and guarantees, in this
wiring order:

1. **Correlation**: resolve/generate the id first (defensively, so every
   response — including a parse failure — carries it), enter the logging and
   caller contexts.
2. **Parse** the event into `TmfRequest` (failure → generic 400 `InvalidInput`).
3. **Authentication (required-by-default, TM-02)**: supply exactly one
   explicit auth decision — `auth=AuthConfig(...)` for a protected handler or
   `exempt=True` for a deliberately public one (code-reviewed against §8.6;
   the health probe never uses `tmf_handler` and needs no marker). Supplying
   neither — or both — raises `ValueError` **at handler construction**, so a
   handler can never silently become an anonymous endpoint. With `auth` set,
   the bearer token is verified after parsing and before the core, so a 401
   log carries the request's correlation id and the verified principal reaches
   the idempotency gateway; the token value is never logged.
4. **Idempotency** (when a spec is given): resolve the key, stamp the
   principal-scoped effective key (principal from the verified caller),
   delegate to the Powertools-decorated core. Error responses are **not**
   persisted as idempotent results (ICA-03) — a failed command does not
   consume its key. GET/HEAD/OPTIONS skip idempotency handling (ICA-13).
5. **Business call**: `TmfApiError` → TMF error response; recognized downstream
   failures → mapped status; any other exception → logged with full detail and
   the correlation id, then a **contained 500** (`code="500"`,
   `reason="InternalServerError"`, generic message — no stack trace or internal
   detail; this closes RC-02 as a library guarantee).
6. **Response shaping**: always overwrite `X-Correlation-Id` (replays carry the
   current request's id), `content-type: application/json`, `HandlerInvocation`
   metric; every response header key is lower-cased (ICA-14).

```python
from galaxy_common import AuthConfig, TmfRequest, TmfResponse, tmf_handler
from galaxy_common.testing import make_api_event  # test-only helper


def business(request: TmfRequest) -> TmfResponse:
    return TmfResponse(201, {"ok": True})


# Deliberately public handler — the runnable form (services/sample-handler
# uses this; code-reviewed against §8.6):
handler = tmf_handler(business, handler_name="demo", exempt=True)

# Protected handler — the standard wiring (identity-access and every later
# component):
#   handler = tmf_handler(
#       business,
#       handler_name="demo",
#       auth=AuthConfig(issuer=..., audience=(...), jwks_url=...),
#   )
# tmf_handler(business)  # ValueError at construction: no auth decision (TM-02)

response = handler(make_api_event(method="POST", path="/demo", body={"a": 1}), None)
assert response["statusCode"] == 201
assert response["headers"]["x-correlation-id"]  # always echoed
```

See `services/sample-handler/` for the full pattern in a working component.

## `galaxy_common.testing` — TEST-ONLY (TM-05)

`galaxy_common.testing` ships the fakes every consumer reuses so tests need no
deployed environment: `FakeExecutor` (scripted per-`execute()` outcomes with
real commit/rollback semantics and committed/rolled-back statement records),
`InMemoryPublisher`, `make_api_event` (HTTP API v2 event builder),
`parse_log_lines` (log-capture helper), the idempotency-table fixtures
(`create_idempotency_table`, `idempotency_table`) and `scheduling_cases()` —
the loader for the shared four-date derivation fixture set
(`galaxy_common/fixtures/scheduling_cases.json`, groups `slaBasis`,
`planItemDerived`, `productForecasts`, `planItemForecasts`, `siteLeadTime`,
`projectDerivedStatus`, `siteForecast`, `aggregateSiteStatus`; `add-four-date-model`).

**Never import this module in service code** — a fake wired into a production
path would silently lose events and store writes. Three guards:

1. it ships behind the `[testing]` optional-dependency extra;
2. importing it outside a test context (no `PYTEST_CURRENT_TEST`, no
   `GALAXY_ALLOW_TESTING_IMPORT=1`) emits a `UserWarning`;
3. code review greps service code for `galaxy_common.testing` imports.

Set `GALAXY_ALLOW_TESTING_IMPORT=1` only in demo contexts that intentionally
use the fakes.

## Configuration

Environment variables (no SSM parameters, no secrets — the library never reads
secret values):

| Variable | Used by | Default / notes |
|---|---|---|
| `POWERTOOLS_SERVICE_NAME` | observability | required in real deployments; `galaxy-<component>` (Powertools reads it) |
| `POWERTOOLS_LOG_LEVEL` | observability | `INFO` (Powertools reads it) |
| `POWERTOOLS_METRICS_NAMESPACE` | observability | `Galaxy` (Powertools reads it) |
| `GALAXY_DSQL_HOST` / `GALAXY_DSQL_REGION` / `GALAXY_DSQL_USER` | db | host required for default DSQL access; region defaults `us-east-2`, user defaults `galaxy` |
| `IDEMPOTENCY_TABLE_NAME` | idempotency | required when any handler uses idempotency |
| `GALAXY_OCC_MAX_ATTEMPTS` / `GALAXY_OCC_BASE_DELAY_MS` / `GALAXY_OCC_MAX_DELAY_MS` | db retry | `5` / `50` / `2000` |
| `GALAXY_IDEMPOTENCY_WAIT_SECONDS` | idempotency concurrent wait | `30` |
| `GALAXY_IDEMPOTENCY_MAX_RESPONSE_BYTES` | idempotency size guard | `262144` (256 KB) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | auth | user-pool issuer, JWKS endpoint (derived from the issuer when unset), allowed `aud`/`client_id` values (comma-separated) |
| `GALAXY_VP_POLICY_STORE_ID` | policy | Cedar policy store for `authorize()` |
| `GALAXY_POLICY_FORCE_FAIL` | policy | **test-only** fail-closed toggle — never set by any stack |
| `GALAXY_REFERENCE_DATA_RESERVED_TOKENS` | reference_data | **optional** comma-separated override of the reserved catch-all list; read on every validation call; unset/empty → the `RESERVED_CATCHALL_TOKENS` constant |
| `SCHEDULING_DEFAULTS_PARAMETER` | scheduling_config | **optional** override of the SSM parameter name; default `/galaxy/dev/platform/scheduling-defaults` |
| `SCHEDULING_DEFAULTS_TTL_SECONDS` | scheduling_config | **optional** in-memory cache TTL in seconds; default `30`, clamped to at most 30 s |
| `GALAXY_ALLOW_TESTING_IMPORT` | `galaxy_common.testing` import guard | unset; set to `1` only in demo contexts |

Idempotency record retention is fixed at 24 h (`expires_after_seconds=86400`).

## Run and test locally

```bash
uv sync                                          # repo root — workspace install
cd packages/py-common && uv run pytest -q        # library tests (475 passing)

# publish-tail error matrix + SQL-composition suites only (151 tests):
uv run pytest packages/py-common/tests/test_common_outbox.py \
  packages/py-common/tests/test_sql_composition.py -q
```

The repository SQL-safety guard (`tests/repo/test_no_fstring_sql.py`) and the
cross-component integration suite
(`tests/integration/test_shared_outbox_tail_contract.py`) are collected by the
bare root `uv run pytest`:

```bash
uv run pytest tests/repo -q                                          # 8 passed — zero violations
uv run pytest tests/integration/test_shared_outbox_tail_contract.py -q   # 7 passed
```

Both workspaces are auto-discovered by the root tooling — no configuration:

```bash
npm run check   # lint + typecheck + tests for every workspace, including this one
```

## Accepted limitation

Pattern-based redaction is **not exhaustive**: the filter and payload guard
cover the platform's known sensitive keys and secret shapes (including AWS
access-key ids and 40-char base64 secret access keys), but a novel secret shape
could pass. The stronger guarantee — secrets never enter code paths that log,
store or publish — is enforced by AGENTS.md §8.5 rules and the security review.
The guard is deliberately fail-closed: a false positive blocks the write (safe
direction) rather than leaking.

## Links

- Spec: `openspec/changes/archive/2026-12-04-add-py-common-library/specs/py-common/spec.md`
  (12 requirements / 28 scenarios; archived into `openspec/specs/py-common/`)
- Design: `openspec/changes/archive/2026-12-04-add-py-common-library/design.md` (HLD + LLD)
- Test report: `openspec/changes/archive/2026-12-04-add-py-common-library/factory/test-report.md`
- Reference consumer: `services/sample-handler/` (executable documentation)
- The `auth`/`policy` areas and the required-by-default `tmf_handler` auth
  contract were added by `add-identity-access`
  (`openspec/changes/archive/2026-12-04-add-identity-access/design.md` › Authentication and
  authorization architecture); reference consumer:
  `services/identity-access/`.
- `HubPublisher` and the outbox → publish → sweep contract were added by
  `add-event-hub` (`openspec/changes/archive/2026-12-05-add-event-hub/design.md` › Contracts);
  reference consumer: `services/event-hub/` (demo publisher).
- The `audit` area was added by `add-entity-audit-trail`
  (`openspec/changes/archive/2026-12-23-add-entity-audit-trail/design.md` › Shared library;
  ADR-0021 per-component transactional audit trail); reference consumers:
  `services/{product-ordering,project-management,orchestration}/src/*/audit.py`.
- The `reference_data` module was added by `add-reference-data-management`
  (`openspec/changes/archive/2026-12-28-add-reference-data-management/design.md` › Handlers ›
  "Shared py-common module"; ADR-0021
  `docs/adr/0021-reference-data-registry-per-component-tmf630.md`); reference
  consumers: `services/{product-catalog,service-catalog}/src/*/reference_data.py`.
- The shared post-commit publish tail (`galaxy_common.outbox`) and the validated
  SQL composition helpers (`galaxy_common.db`) were added by
  `refactor-shared-outbox-sweeper` (roadmap #25): ADR-0032
  `docs/adr/0032-shared-outbox-publish-tail-galaxy-common.md`, ADR-0033
  `docs/adr/0033-validated-sql-composition-and-fstring-sql-guard.md`;
  proposal `openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/proposal.md`;
  design `openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/design.md` (§A shared
  tail, §B SQL composition, §G convergences, §F guard); spec delta
  `openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/specs/py-common/spec.md`
  (5 requirements / 16 scenarios); threat model
  `openspec/changes/archive/2026-12-28-refactor-shared-outbox-sweeper/factory/threat-model.md`;
  release notes and demo
  `docs/demo/refactor-shared-outbox-sweeper.md`. The repository SQL-safety guard
  is `tests/repo/test_no_fstring_sql.py` (test-stage tasks 4.1–4.3); the
  cross-component tail suite is
  `tests/integration/test_shared_outbox_tail_contract.py` (test task 5.3).
- `galaxy_common.scheduling` (ADR-0040) and `galaxy_common.scheduling_config`
  (ADR-0039), plus the shared fixture set and `scheduling_cases()`, were added
  by `add-four-date-model`
  (`openspec/changes/archive/2026-12-28-add-four-date-model/design.md` › Workflows and
  Configuration; ADRs
  `docs/adr/0039-shared-scheduling-defaults-ssm-parameter.md`,
  `docs/adr/0040-shared-four-date-derivation-rules.md`,
  `docs/adr/0041-dedicated-cedar-action-for-committed-date.md`,
  `docs/adr/0042-per-component-scheduled-derived-date-evaluation.md`,
  `docs/adr/0043-jeopardy-as-or-of-reason-sources.md`). Reference consumers:
  `services/orchestration` and `services/project-management`. The change's six
  contracts: `contracts/openapi/product-ordering.yaml` (1.4.0),
  `contracts/asyncapi/product-ordering.yaml` (1.1.0),
  `contracts/openapi/orchestration.yaml` (1.2.0),
  `contracts/asyncapi/orchestration.yaml` (1.1.0),
  `contracts/openapi/project-management.yaml` (1.5.0),
  `contracts/asyncapi/project-management.yaml` (1.3.0).
