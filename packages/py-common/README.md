# galaxy_common — the shared Galaxy library

`galaxy_common` is the single implementation of the platform's cross-cutting
conventions (AGENTS.md §2.4, §8.1–§8.5) that every Galaxy component inherits:
correlation-aware structured logging, TMF base resource and error models,
optimistic-concurrency-safe data access, transactional outbox events in the
CloudEvents/TMF688 envelope, idempotent command handling, and secret hygiene.
One distribution, src layout, consumed by every Python service through the uv
workspace — zero tooling configuration required.

Design rule: nothing imports boto3/psycopg in a way that requires an AWS
environment at import time, so unit tests import `galaxy_common` anywhere.

## Public API surface

`galaxy_common/__init__.py` re-exports exactly these names (the curated
public surface):

| Area | Re-exports |
|---|---|
| observability | `CORRELATION_HEADER`, `new_correlation_id`, `use_correlation`, `get_correlation`, `stamp_async_invocation`, `invoke_async`, `restore_correlation` |
| tmf | `TmfResource`, `TmfError`, `TmfApiError`, `TmfErrorKind`, `tmf_error_response` |
| db | `transaction`, `DbConfig`, `DsqlConnectionProvider`, `Executor`, `OccExhaustedError`, `is_retryable`, `migrate` |
| events | `OutboxWriter`, `EventSpec`, `OutboxRow`, `build_envelope`, `tmf_event_payload`, `Publisher`, `OUTBOX_DDL` |
| idempotency | `IdempotencySpec`, `IdempotencyGateway`, `resolve_idempotency_key`, `build_effective_key`, `resolve_principal` |
| secrets | `RedactionFilter`, `assert_no_secrets`, `SecretLeakError` |
| handler | `tmf_handler`, `TmfRequest`, `TmfResponse` |

`galaxy_common.testing` is a separate, **test-only** surface (see below).

## The six areas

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
503). Parameterized statements only — the library exposes no string-building
path. `DsqlConnectionProvider` caches one IAM-auth connection per
`(host, region, user)`; `migrate(conn, migrations_dir)` applies versioned
`NNNN_<name>.sql` files with `schema_migrations` bookkeeping and waits for
`CREATE INDEX ASYNC` jobs.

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

### events — transactional outbox and the CloudEvents envelope

`OutboxWriter.write(conn, spec, correlation_id)` inserts the event row
**inside the caller's transaction** (same connection), so the state change and
its event commit atomically or not at all. `assert_no_secrets` runs before any
row is written (fail-closed). `build_envelope` produces the CloudEvents 1.0
envelope every later component's events will use:
`type = galaxy.<component>.<TmfEventType>`, `source = urn:galaxy:<component>`,
`subject` = resource id, extensions `correlationid` and `orderid`, payload
carrying `eventId`/`eventTime`/`eventType`/`correlationId` (envelope `id` ==
payload `eventId`). The `Publisher` protocol abstracts the bus (the EventBridge
implementation arrives with `add-event-hub`); `OUTBOX_DDL` is the DSQL-conformant
table convention.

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

### idempotency — at-most-once commands

`resolve_idempotency_key` resolves the key: case-insensitive `Idempotency-Key`
header first, then the caller-declared natural key (e.g. CPQ `externalId`);
missing + required → 400 `MissingIdempotencyKey`. The handler factory wraps the
command in Powertools idempotency (DynamoDB store): duplicates return the
original status + body without repeating side effects — including concurrent
duplicates, settled by a bounded wait loop. Keys are principal-scoped
(`{handler}#{principal}#{hash(key)}`, principal from verified JWT claims), so
two callers presenting the same key value never see each other's stored
response. A failed command does not consume its key (the IN_PROGRESS record is
deleted).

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

### secrets — hygiene by construction

`RedactionFilter` (attached to the logger by `setup_observability()`) masks
sensitive-keyed extras and secret-shaped tokens in messages.
`assert_no_secrets(payload)` raises `SecretLeakError` **before** any store or
publish — called by `OutboxWriter.write` and by the idempotency store before
the response body is persisted. Patterns cover AWS access-key ids, 40-char
base64 secret access keys, bearer tokens and `password/secret/token/api_key`
shapes. The library never reads or stores secret values — only Secrets Manager
ARNs are referenced.

```python
from galaxy_common import SecretLeakError, assert_no_secrets

assert_no_secrets({"name": "order", "state": "accepted"})  # clean payload passes
try:
    assert_no_secrets({"key": "AKIA1234567890ABCDEF"})
except SecretLeakError:
    pass  # secret-shaped value: never published, never stored
```

## Handler factory — `tmf_handler`

`tmf_handler(fn, *, idempotency=None, handler_name=None)` wraps a thin business
function (`TmfRequest → TmfResponse`) into an API Gateway (HTTP API v2) Lambda
handler and guarantees, in this wiring order:

1. **Parse** the event into `TmfRequest` (failure → generic 400 `InvalidInput`).
2. **Correlation**: resolve/generate the id, enter the logging context, log
   method + path only (never body or headers).
3. **Idempotency** (when a spec is given): resolve the key, stamp the
   principal-scoped effective key, delegate to the Powertools-decorated core.
4. **Business call**: `TmfApiError` → TMF error response; recognized downstream
   failures → mapped status; any other exception → logged with full detail and
   the correlation id, then a **contained 500** (`code="500"`,
   `reason="InternalServerError"`, generic message — no stack trace or internal
   detail; this closes RC-02 as a library guarantee).
5. **Response shaping**: always overwrite `X-Correlation-Id` (replays carry the
   current request's id), `content-type: application/json`, `HandlerInvocation`
   metric.

```python
from galaxy_common import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.testing import make_api_event  # test-only helper


def business(request: TmfRequest) -> TmfResponse:
    return TmfResponse(201, {"ok": True})


handler = tmf_handler(business, handler_name="demo")
response = handler(make_api_event(method="POST", path="/demo", body={"a": 1}), None)
assert response["statusCode"] == 201
assert response["headers"]["X-Correlation-Id"]  # always echoed
```

See `services/sample-handler/` for the full pattern in a working component.

## `galaxy_common.testing` — TEST-ONLY (TM-05)

`galaxy_common.testing` ships the fakes every consumer reuses so tests need no
deployed environment: `FakeExecutor` (scripted per-`execute()` outcomes with
real commit/rollback semantics and committed/rolled-back statement records),
`InMemoryPublisher`, `make_api_event` (HTTP API v2 event builder),
`parse_log_lines` (log-capture helper) and the idempotency-table fixtures
(`create_idempotency_table`, `idempotency_table`).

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
| `GALAXY_ALLOW_TESTING_IMPORT` | `galaxy_common.testing` import guard | unset; set to `1` only in demo contexts |

Idempotency record retention is fixed at 24 h (`expires_after_seconds=86400`).

## Run and test locally

```bash
uv sync                                          # repo root — workspace install
uv run --project packages/py-common pytest -q    # library tests (98 passing)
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

- Spec: `openspec/changes/add-py-common-library/specs/py-common/spec.md`
  (12 requirements / 28 scenarios; archived into `openspec/specs/py-common/`)
- Design: `openspec/changes/add-py-common-library/design.md` (HLD + LLD)
- Test report: `openspec/changes/add-py-common-library/factory/test-report.md`
- Reference consumer: `services/sample-handler/` (executable documentation)