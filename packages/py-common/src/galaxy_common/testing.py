"""TEST-ONLY fakes and helpers (TM-05). **Never import in service code.**

The fakes here (``FakeExecutor``, ``InMemoryPublisher``, ``make_api_event``,
log-capture helpers, and the idempotency-table fixture) exist so every consumer
can unit-test without a deployed environment. Wiring a fake into a production
path would silently lose events and store writes, so this module ships behind
three guards:

1. the ``[testing]`` optional-dependency extra in ``pyproject.toml``;
2. an import-time :class:`UserWarning` when imported outside a test context
   (no ``PYTEST_CURRENT_TEST`` and no ``GALAXY_ALLOW_TESTING_IMPORT=1``);
3. code review greps service code for ``galaxy_common.testing`` imports.

Set ``GALAXY_ALLOW_TESTING_IMPORT=1`` only in demo contexts that intentionally
use the fakes.
"""

from __future__ import annotations

import json
import os
import warnings
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from importlib import resources
from types import TracebackType
from typing import Any

# --- TM-05 guard: warn when imported outside a test context -----------------


def _check_test_context() -> None:
    """Emit a UserWarning when this module is imported outside a test context."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    if os.environ.get("GALAXY_ALLOW_TESTING_IMPORT") == "1":
        return
    warnings.warn(
        "galaxy_common.testing is TEST-ONLY (TM-05): its fakes must never be "
        "wired into a production path. Set GALAXY_ALLOW_TESTING_IMPORT=1 only "
        "in demo contexts that intentionally use them.",
        UserWarning,
        stacklevel=6,
    )


_check_test_context()

__all__ = [
    "FakeExecutor",
    "InMemoryPublisher",
    "create_idempotency_table",
    "make_api_event",
    "parse_log_lines",
    "scheduling_cases",
]


class FakeExecutor:
    """Scripted psycopg-Connection fake with real commit/rollback semantics.

    Records every ``execute()`` call and, inside a transaction, whether the
    statements were committed or rolled back. Understands just enough SQL for
    the migrate tests (``schema_migrations`` bookkeeping, ``CREATE INDEX
    ASYNC`` job ids, ``sys.wait_for_job``).
    """

    def __init__(
        self,
        *,
        migrations: set[str] | None = None,
        index_job_ids: list[str] | None = None,
    ) -> None:
        self.executed: list[tuple[str, Sequence[Any] | None]] = []
        self.committed: list[tuple[str, Sequence[Any] | None]] = []
        self.rolled_back: list[tuple[str, Sequence[Any] | None]] = []
        self.migrations: set[str] = set(migrations or ())
        self.waited_jobs: list[str] = []
        self._index_job_ids = list(index_job_ids or [])
        self._pending: list[tuple[str, Sequence[Any] | None]] = []
        self._in_transaction = False

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> FakeResult:
        self.executed.append((sql, params))
        # Record every statement made inside a transaction for commit/rollback
        # tracking (review-code-2) — including the migration bookkeeping and
        # async-index statements handled below, which are real committed
        # statements against a live connection.
        if self._in_transaction:
            self._pending.append((sql, params))
        if sql.startswith("SELECT version FROM schema_migrations"):
            return FakeResult([(version,) for version in sorted(self.migrations)])
        if sql.startswith("INSERT INTO schema_migrations"):
            assert params is not None
            self.migrations.add(str(params[0]))
            return FakeResult([])
        lowered = (
            "\n".join(
                line for line in sql.splitlines() if not line.strip().startswith("--")
            )
            .strip()
            .lower()
        )
        if lowered.startswith(("create index async", "create unique index async")):
            job_id = self._index_job_ids.pop(0) if self._index_job_ids else None
            return FakeResult([(job_id,)] if job_id is not None else [])
        if sql.startswith("SELECT sys.wait_for_job"):
            assert params is not None
            self.waited_jobs.append(str(params[0]))
            return FakeResult([(True,)])
        return FakeResult([])

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)


class FakeResult:
    """Stand-in for a psycopg cursor: only ``fetchall()`` is used."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = list(rows)

    def fetchall(self) -> list[Any]:
        return self._rows


class _FakeTransaction:
    def __init__(self, conn: FakeExecutor) -> None:
        self._conn = conn

    def __enter__(self) -> None:
        self._conn._in_transaction = True
        self._conn._pending = []

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        conn = self._conn
        conn._in_transaction = False
        if exc_type is None:
            conn.committed.extend(conn._pending)
        else:
            conn.rolled_back.extend(conn._pending)
        conn._pending = []


class InMemoryPublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


def make_api_event(
    *,
    method: str = "POST",
    path: str = "/",
    headers: dict[str, str] | None = None,
    body: Any = None,
    query_string: str = "",
    request_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an API Gateway HTTP API v2.0 Lambda event.

    ``request_context`` is merged over the default ``requestContext`` — pass
    ``{"authorizer": {"jwt": {"claims": {...}}}}`` to exercise principal
    resolution.
    """
    default_context: dict[str, Any] = {
        "http": {"method": method, "path": path, "protocol": "HTTP/1.1"},
        "domainName": "example.amazonaws.com",
        "requestTimeEpoch": 1700000000000,
    }
    if request_context:
        default_context.update(request_context)
    event: dict[str, Any] = {
        "version": "2.0",
        "routeKey": f"{method} {path}",
        "rawPath": path,
        "rawQueryString": query_string,
        "headers": {key.lower(): value for key, value in (headers or {}).items()},
        "requestContext": default_context,
        "isBase64Encoded": False,
    }
    if body is not None:
        event["body"] = body if isinstance(body, str) else json.dumps(body)
    return event


def parse_log_lines(output: str) -> list[dict[str, Any]]:
    """Parse emitted JSON log lines (Powertools writes one JSON object per line)."""
    records: list[dict[str, Any]] = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def create_idempotency_table(
    table_name: str = "galaxy-idempotency", region: str = "us-east-2"
) -> str:
    """Create the idempotency DynamoDB table (works under moto); return its name.

    The single source of the table-creation convention (PK ``id``, TTL
    ``expiration``); :func:`idempotency_table` delegates to it (review-code-5).
    """
    import boto3

    dynamodb = boto3.client("dynamodb", region_name=region)
    dynamodb.create_table(
        TableName=table_name,
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    return table_name


@contextmanager
def idempotency_table(
    table_name: str = "galaxy-idempotency", region: str = "us-east-2"
) -> Iterator[str]:
    """Context-manager form of :func:`create_idempotency_table`.

    Usage::

        with idempotency_table() as table:
            os.environ["IDEMPOTENCY_TABLE_NAME"] = table
            ...

    No ``delete_table`` on exit: under moto the table state is per-``mock_aws``
    context and is discarded automatically (review-code-5).
    """
    yield create_idempotency_table(table_name, region)


def scheduling_cases() -> dict[str, Any]:
    """Load the shared four-date derivation fixture set (ADR-0040).

    Reads ``galaxy_common/fixtures/scheduling_cases.json`` (packaged with the
    library) and returns the parsed document: ``formatVersion``, the default
    acceptance date, lead time and at-risk window, and ``cases`` mapping each
    group (``slaBasis``, ``planItemDerived``, ``productForecasts``,
    ``planItemForecasts``, ``siteLeadTime``, ``projectDerivedStatus``,
    ``siteForecast``, ``aggregateSiteStatus``) to its list of case objects.
    Each call returns a fresh copy parsed from the packaged JSON, so the
    orchestration and project-management suites iterate the same cases.
    """
    resource = resources.files("galaxy_common").joinpath(
        "fixtures/scheduling_cases.json"
    )
    raw = json.loads(resource.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError("scheduling_cases.json must contain a JSON object")
    return {str(key): value for key, value in raw.items()}
