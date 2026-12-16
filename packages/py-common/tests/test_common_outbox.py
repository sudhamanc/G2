"""Canonical error-matrix suite for the shared outbox tail (design §C.1/§C.3).

Two halves, both landing in Phase A — **before any service switches**:

1. The 12-case error matrix pinning § A.2's hard properties: never raises,
   per-row isolation, no added idempotency layer, minimal log content, one
   mark transaction per row.
2. The twelve conditional-mark scenarios relocated **verbatim** from the ten
   services' repository test files (design §C.3 — the grep inventory of
   2026-12-16 re-confirmed the complete 12-site set across 10 services),
   retargeted at the shared ``mark_outbox_published(conn, row_id, table)``.
   The canonical scenario is parameterized over all ten registry table
   names; the two injection-style cases (service-catalog ``EVIL``,
   orchestration ``hostile``) and the combined-guard mark portion are
   preserved individually.

Fakes: ``FakeExecutor``/``InMemoryPublisher`` from ``galaxy_common.testing``,
a test-local recording provider, a monkeypatched ``_metrics`` recorder (the
seam the service tests use — Powertools Metrics is a no-op outside Lambda)
and ``caplog``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from galaxy_common import outbox as outbox_module
from galaxy_common.db import ConnectionProvider
from galaxy_common.events import (
    EventSpec,
    HubPublishError,
    OutboxRow,
    Publisher,
)
from galaxy_common.outbox import OutboxBinding, mark_outbox_published
from galaxy_common.secrets import SecretLeakError
from galaxy_common.testing import FakeExecutor, InMemoryPublisher

TABLE = "product_ordering_outbox"

#: The ten registry table names (the ``GALAXY_OUTBOX_TABLES`` registry).
REGISTRY_TABLES = (
    "billing_bridge_outbox",
    "inventory_sync_outbox",
    "model_registry_outbox",
    "orchestration_outbox",
    "party_account_outbox",
    "product_catalog_outbox",
    "product_ordering_outbox",
    "project_outbox",
    "service_catalog_outbox",
    "service_ordering_outbox",
)


# --------------------------------------------------------------------------
# Fakes and helpers
# --------------------------------------------------------------------------


class _RecordingMetrics:
    """The metric seam (mirrors the event-hub tests' FakeMetrics)."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, unit, value))

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.records if metric == name)


class _RecordingProvider:
    """ConnectionProvider returning one fixed connection; optionally raising
    on ``connect`` (drives the marking-failure case)."""

    def __init__(
        self, conn: FakeExecutor, *, fail_on_connect: Exception | None = None
    ) -> None:
        self.conn = conn
        self.fail_on_connect = fail_on_connect
        self.connect_count = 0

    def connect(self) -> FakeExecutor:
        self.connect_count += 1
        if self.fail_on_connect is not None:
            raise self.fail_on_connect
        return self.conn


class _HubErrorPublisher:
    """Raises ``HubPublishError(500)`` on the first publish, succeeds after."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)
        if len(self.published) == 1:
            raise HubPublishError(500, "hub down")


class _ExplodingPublisher:
    """Raises a bare ``RuntimeError`` on the first publish, succeeds after."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)
        if len(self.published) == 1:
            raise RuntimeError("boom")


class _MarkFake:
    """Minimal connection fake for the relocated conditional-mark scenarios.

    Records every statement and applies the shared conditional mark to
    seeded rows (``SET published_at = now() WHERE id = %s AND published_at
    IS NULL``) — the same semantics the services' FakeDSQL provides for this
    statement.
    """

    _MARK_RE = re.compile(
        r"^UPDATE (\w+) SET published_at = now\(\) "
        r"WHERE id = %s AND published_at IS NULL$"
    )

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        self.executed.append((sql, params))
        match = self._MARK_RE.match(sql)
        if match and params:
            table, row_id = match.group(1), str(params[0])
            for row in self.tables.get(table, []):
                if str(row.get("id")) == row_id and row.get("published_at") is None:
                    row["published_at"] = "2026-12-16T00:00:00+00:00"

    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.setdefault(table, []).extend(rows)

    def sql_for(self, fragment: str) -> list[tuple[str, tuple[Any, ...] | None]]:
        return [entry for entry in self.executed if fragment in entry[0]]


def _row(row_id: str, *, sentinel: str | None = None) -> OutboxRow:
    """An outbox row with a realistic (but minimal) envelope."""
    event_body: dict[str, Any] = {"productOrder": {"id": row_id, "state": "accepted"}}
    if sentinel is not None:
        event_body["productOrder"]["sentinelField"] = sentinel
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": row_id,
        "type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
        "source": "urn:galaxy:product-ordering",
        "subject": row_id,
        "datacontenttype": "application/json",
        "data": {"eventId": row_id, "event": event_body},
    }
    return OutboxRow(id=row_id, envelope=envelope)


def _spec(**overrides: Any) -> EventSpec:
    base: dict[str, Any] = {
        "component": "product-ordering",
        "event_type": "ProductOrderStateChangeEvent",
        "subject": "po-1",
        "event": {"productOrder": {"id": "po-1", "state": "accepted"}},
        "order_id": "ord-1",
    }
    base.update(overrides)
    return EventSpec(**base)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def metrics(monkeypatch: pytest.MonkeyPatch) -> Iterator[_RecordingMetrics]:
    """Monkeypatch the module's ``_metrics`` with a recording stub (the
    design §C.1 seam — Powertools Metrics is a no-op outside Lambda)."""
    recorder = _RecordingMetrics()
    monkeypatch.setattr(outbox_module, "_metrics", recorder)
    yield recorder


# --------------------------------------------------------------------------
# §C.1 — the canonical error matrix (12 cases)
# --------------------------------------------------------------------------


def test_publish_publishes_and_marks_rows_in_write_order() -> None:
    """Case 1: publish order == write order; one mark transaction per row;
    each mark is the conditional UPDATE against the binding's table with the
    row id bound."""
    publisher = InMemoryPublisher()
    conn = FakeExecutor()
    provider = _RecordingProvider(conn)
    binding = OutboxBinding(table=TABLE, publisher=lambda: publisher)

    binding.publish([_row("row-1"), _row("row-2")], provider=provider)

    assert [env["id"] for env in publisher.published] == ["row-1", "row-2"]
    marks = [
        (sql, params)
        for sql, params in conn.executed
        if sql.startswith(f"UPDATE {TABLE}")
    ]
    assert len(marks) == 2
    assert [params for _, params in marks] == [("row-1",), ("row-2",)]
    for sql, _params in marks:
        assert "published_at = now()" in sql
        assert "published_at IS NULL" in sql
    # One committed transaction per row (batching the marks would change the
    # OCC/race shape — behavior preservation wins).
    assert len(conn.committed) == 2
    assert provider.connect_count == 2


def test_hub_publish_error_is_absorbed_and_metriced(
    metrics: _RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    """Case 2: ``HubPublishError`` → warn log (eventId, status) +
    ``PublishFailures`` +1; later rows proceed; returns None."""
    caplog.set_level(logging.WARNING)
    publisher = _HubErrorPublisher()
    conn = FakeExecutor()
    provider = _RecordingProvider(conn)
    binding = OutboxBinding(table=TABLE, publisher=lambda: publisher)

    result = binding.publish([_row("row-1"), _row("row-2")], provider=provider)

    assert result is None
    failed = [r for r in caplog.records if getattr(r, "eventId", None) == "row-1"]
    assert len(failed) == 1
    assert getattr(failed[0], "status", None) == 500
    assert metrics.count("PublishFailures") == 1
    # Row 2 still publishes and marks.
    assert [env["id"] for env in publisher.published] == ["row-1", "row-2"]
    marks = [
        (sql, params)
        for sql, params in conn.executed
        if sql.startswith(f"UPDATE {TABLE}")
    ]
    assert [params for _, params in marks] == [("row-2",)]


def test_unexpected_publish_exception_is_absorbed_and_metriced(
    metrics: _RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    """Case 3: any other exception → warn log with ``error_type`` only (never
    the message), metric +1, loop continues."""
    caplog.set_level(logging.WARNING)
    publisher = _ExplodingPublisher()
    conn = FakeExecutor()
    provider = _RecordingProvider(conn)
    binding = OutboxBinding(table=TABLE, publisher=lambda: publisher)

    result = binding.publish([_row("row-1"), _row("row-2")], provider=provider)

    assert result is None
    errored = [r for r in caplog.records if getattr(r, "eventId", None) == "row-1"]
    assert len(errored) == 1
    assert getattr(errored[0], "error_type", None) == "RuntimeError"
    # The exception message never reaches the log.
    assert "boom" not in caplog.text
    assert metrics.count("PublishFailures") == 1
    # The loop continues: row-2 publishes and marks.
    assert [env["id"] for env in publisher.published] == ["row-1", "row-2"]
    marks = [
        (sql, params)
        for sql, params in conn.executed
        if sql.startswith(f"UPDATE {TABLE}")
    ]
    assert [params for _, params in marks] == [("row-2",)]


def test_none_publisher_skips_without_metric(
    metrics: _RecordingMetrics, caplog: pytest.LogCaptureFixture
) -> None:
    """Case 4: factory returns ``None`` → warn log, skip, **no** metric, no
    mark, no raise (service-catalog's canonical form, made uniform)."""
    caplog.set_level(logging.WARNING)
    conn = FakeExecutor()
    provider = _RecordingProvider(conn)
    binding = OutboxBinding(table=TABLE, publisher=lambda: None)

    result = binding.publish([_row("row-1")], provider=provider)

    assert result is None
    skipped = [r for r in caplog.records if getattr(r, "eventId", None) == "row-1"]
    assert len(skipped) == 1
    assert "no hub publisher configured" in skipped[0].getMessage()
    assert metrics.count("PublishFailures") == 0
    assert conn.executed == []


def test_marking_failure_is_absorbed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Case 5: the provider raises inside ``db.transaction`` → warn log, row
    stays unmarked, later rows still processed, never raises."""
    caplog.set_level(logging.WARNING)
    publisher = InMemoryPublisher()
    failing = _RecordingProvider(
        FakeExecutor(), fail_on_connect=RuntimeError("connection lost")
    )
    binding = OutboxBinding(table=TABLE, publisher=lambda: publisher)

    result = binding.publish([_row("row-1"), _row("row-2")], provider=failing)

    assert result is None
    # Both rows published; both marks failed and were absorbed.
    assert len(publisher.published) == 2
    assert failing.connect_count == 2
    marking_failures = [r for r in caplog.records if "marking failed" in r.getMessage()]
    assert len(marking_failures) == 2
    assert all(
        getattr(r, "error_type", None) == "RuntimeError" for r in marking_failures
    )


@pytest.mark.parametrize(
    "mode", ["hub_error", "unexpected", "none_publisher", "marking_failure"]
)
def test_publish_never_raises_full_matrix(mode: str) -> None:
    """Case 6: § A.2 property 1 — every failure mode is absorbed; publish
    returns ``None`` in all of them (the API response is unaffected)."""
    publisher: Publisher = InMemoryPublisher()
    if mode == "hub_error":
        publisher = _HubErrorPublisher()
    elif mode == "unexpected":
        publisher = _ExplodingPublisher()
    factory: Callable[[], Publisher | None] = (
        (lambda: None) if mode == "none_publisher" else (lambda: publisher)
    )
    provider: ConnectionProvider = (
        _RecordingProvider(
            FakeExecutor(), fail_on_connect=RuntimeError("connection lost")
        )
        if mode == "marking_failure"
        else _RecordingProvider(FakeExecutor())
    )
    binding = OutboxBinding(table=TABLE, publisher=factory)
    assert binding.publish([_row("row-1"), _row("row-2")], provider=provider) is None


def test_empty_rows_is_noop(caplog: pytest.LogCaptureFixture) -> None:
    """Case 7: no publisher call, no transaction, no log."""
    caplog.set_level(logging.WARNING)
    publisher = InMemoryPublisher()
    conn = FakeExecutor()
    provider = _RecordingProvider(conn)
    binding = OutboxBinding(table=TABLE, publisher=lambda: publisher)

    assert binding.publish([], provider=provider) is None

    assert publisher.published == []
    assert conn.executed == []
    assert not [r for r in caplog.records if "sweeper" in r.getMessage()]


def test_publisher_factory_resolved_per_call() -> None:
    """Case 8: the ``deps``-swap test seam — each publish call uses the
    factory's current result (services swap ``deps.set_publisher(...)``
    between calls)."""
    first = InMemoryPublisher()
    second = InMemoryPublisher()
    current: list[InMemoryPublisher] = [first]
    binding = OutboxBinding(table=TABLE, publisher=lambda: current[0])

    binding.publish([_row("row-1")], provider=_RecordingProvider(FakeExecutor()))
    current[0] = second
    binding.publish([_row("row-2")], provider=_RecordingProvider(FakeExecutor()))

    assert [env["id"] for env in first.published] == ["row-1"]
    assert [env["id"] for env in second.published] == ["row-2"]


def test_publisher_factory_resolved_per_row() -> None:
    """§ A.2 step 1: the factory is resolved **per row** inside publish."""
    first = InMemoryPublisher()
    second = InMemoryPublisher()
    calls = 0

    def factory() -> InMemoryPublisher:
        nonlocal calls
        calls += 1
        return first if calls == 1 else second

    binding = OutboxBinding(table=TABLE, publisher=factory)

    binding.publish(
        [_row("row-1"), _row("row-2")], provider=_RecordingProvider(FakeExecutor())
    )

    assert calls == 2
    assert [env["id"] for env in first.published] == ["row-1"]
    assert [env["id"] for env in second.published] == ["row-2"]


def test_provider_argument_wins_over_provider_default() -> None:
    """Case 9: an explicit ``provider=`` is the one used for the mark
    transaction; ``None`` falls back to ``provider_default``."""
    default_conn = FakeExecutor()
    explicit_conn = FakeExecutor()
    publisher = InMemoryPublisher()
    binding = OutboxBinding(
        table=TABLE,
        publisher=lambda: publisher,
        provider_default=_RecordingProvider(default_conn),
    )

    binding.publish([_row("row-1")], provider=_RecordingProvider(explicit_conn))
    assert explicit_conn.executed  # the explicit provider ran the mark
    assert default_conn.executed == []

    # None falls back to the default.
    binding.publish([_row("row-2")])
    assert default_conn.executed


def test_binding_rejects_invalid_table_at_construction() -> None:
    """Case 10: a bad registry key fails closed at construction (before any
    publish); the message does not echo the rejected value (threat model R-2)."""
    bad = "product_ordering_outbox; DROP TABLE x"
    with pytest.raises(ValueError) as exc_info:
        OutboxBinding(table=bad, publisher=lambda: None)
    assert bad not in str(exc_info.value)
    # A valid table constructs cleanly.
    OutboxBinding(table=TABLE, publisher=lambda: None)


def test_write_passes_through_to_owned_writer() -> None:
    """Case 11: ``write()`` delegates to the owned ``OutboxWriter`` — a
    secret-shaped envelope raises ``SecretLeakError`` and writes no row (the
    fail-closed ``assert_no_secrets`` ordering is preserved)."""
    conn = FakeExecutor()
    binding = OutboxBinding(table=TABLE, publisher=lambda: None)

    secret_spec = _spec(
        event={"productOrder": {"apiKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"}}
    )
    with pytest.raises(SecretLeakError):
        binding.write(conn, secret_spec, correlation_id="corr-abc-123")
    # No row was written (fail-closed, before any INSERT).
    assert not any(sql.startswith("INSERT INTO") for sql, _ in conn.executed)

    # The happy path passes through: row id == envelope eventId.
    row = binding.write(conn, _spec(), correlation_id="corr-abc-123")
    assert row.id == row.envelope["id"]
    assert any(sql.startswith(f"INSERT INTO {TABLE}") for sql, _ in conn.executed)


def test_tail_logs_carry_no_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Case 12: the envelope JSON, the event body and any secret-shaped value
    never appear in log output — only eventId/status/error_type extras."""
    caplog.set_level(logging.WARNING)
    sentinel = "SENTINEL-SECRET-VALUE"
    publisher = _HubErrorPublisher()
    conn = FakeExecutor()
    binding = OutboxBinding(table=TABLE, publisher=lambda: publisher)

    binding.publish(
        [_row("row-1", sentinel=sentinel), _row("row-2", sentinel=sentinel)],
        provider=_RecordingProvider(conn),
    )

    # The envelopes (with the sentinel inside) were published...
    assert publisher.published
    # ...but no log record carries them.
    assert sentinel not in caplog.text
    assert "productOrder" not in caplog.text
    assert "specversion" not in caplog.text


# --------------------------------------------------------------------------
# §C.3 — the relocated conditional-mark scenarios (verbatim from the ten
# services; retargeted at the shared mark_outbox_published(conn, row_id, table))
# --------------------------------------------------------------------------


@pytest.mark.parametrize("table", REGISTRY_TABLES)
def test_mark_outbox_published_is_conditional(table: str) -> None:
    """The canonical scenario (relocated from all ten services' repository
    tests), parameterized over all ten registry table names: the mark is
    conditional, idempotent for already-published rows, and the row id is a
    bound parameter."""
    conn = _MarkFake()
    conn.seed(
        table,
        [
            {"id": "row-1", "published_at": None},
            {"id": "row-2", "published_at": "2026-12-06T00:00:00+00:00"},
        ],
    )
    mark_outbox_published(conn, "row-1", table)
    mark_outbox_published(conn, "row-2", table)
    rows = {str(row["id"]): row for row in conn.tables[table]}
    assert rows["row-1"]["published_at"] is not None
    # row-2 was already published — the conditional update leaves it (idempotent).
    assert rows["row-2"]["published_at"] == "2026-12-06T00:00:00+00:00"
    sql = conn.sql_for(f"UPDATE {table}")[0][0]
    assert "published_at = now()" in sql
    assert "published_at IS NULL" in sql  # the conditional guard
    assert conn.executed[-1][1] == ("row-2",)


def test_mark_hostile_row_id_is_bound_parameter() -> None:
    """orchestration test_repository.py:513 — the ``hostile`` row id flows
    through the mark: bound as a param, SQL text unchanged."""
    hostile = "'; DROP TABLE orchestration_plan; --"
    conn = _MarkFake()
    conn.seed("orchestration_outbox", [{"id": "row-1", "published_at": None}])
    mark_outbox_published(conn, hostile, "orchestration_outbox")
    for sql, params in conn.executed:
        assert hostile not in sql, f"value interpolated into SQL text: {sql!r}"
        assert "DROP TABLE" not in sql
    assert conn.executed[-1][1] == (hostile,)


def test_mark_evil_row_id_is_bound_parameter() -> None:
    """service-catalog test_service_catalog_repository.py:197 — the ``EVIL``
    hostile id from the hostile-ids list: bound as a param, SQL text
    unchanged."""
    evil = "x'; DROP TABLE service_catalog_spec; --"
    conn = _MarkFake()
    mark_outbox_published(conn, evil, "service_catalog_outbox")
    sql, params = conn.executed[-1]
    assert evil not in sql
    assert "DROP TABLE" not in sql
    assert params == (evil,)


def test_mark_combined_guard_assertion() -> None:
    """service-catalog test_guards.py:421 — the **mark portion** of the
    combined ``test_find_active_rule_and_mark_published`` (the
    ``find_active_rule`` portion stays in service-catalog)."""
    conn = _MarkFake()
    mark_outbox_published(conn, "1", "service_catalog_outbox")
    assert "published_at IS NULL" in conn.executed[-1][0]


def test_mark_returns_none_on_second_call() -> None:
    """model-registry test_repository.py:350 — canonical, incl. the
    return-value line: the shared function returns ``None`` like the copies."""
    conn = _MarkFake()
    conn.seed("model_registry_outbox", [{"id": "row-1", "published_at": None}])
    mark_outbox_published(conn, "row-1", "model_registry_outbox")
    assert conn.tables["model_registry_outbox"][0]["published_at"] is not None
    sql = conn.sql_for("model_registry_outbox")[-1][0]
    assert "published_at IS NULL" in sql
    # A second mark on an already-published row matches nothing.
    result = mark_outbox_published(conn, "row-1", "model_registry_outbox")
    assert result is None
    second = conn.sql_for("model_registry_outbox")[-1][0]
    assert "published_at IS NULL" in second


def test_mark_second_call_is_noop_for_published_row() -> None:
    """inventory-sync test_repository.py:544 — canonical, incl. the
    second-call no-op assertion (row-2 already published)."""
    conn = _MarkFake()
    conn.seed(
        "inventory_sync_outbox",
        [
            {"id": "row-1", "published_at": None},
            {"id": "row-2", "published_at": "2026-12-06T00:00:00+00:00"},
        ],
    )
    mark_outbox_published(conn, "row-1", "inventory_sync_outbox")
    mark_outbox_published(
        conn, "row-2", "inventory_sync_outbox"
    )  # no-op: already published
    rows = conn.tables["inventory_sync_outbox"]
    assert rows[0]["published_at"] is not None
    assert rows[1]["published_at"] == "2026-12-06T00:00:00+00:00"


def test_mark_double_call_is_effect_free() -> None:
    """billing-bridge test_repository.py:544 — canonical, double-call shape."""
    conn = _MarkFake()
    row_id = "row-1"
    conn.seed(
        "billing_bridge_outbox",
        [{"id": row_id, "published_at": None, "payload": {}}],
    )
    mark_outbox_published(conn, row_id, "billing_bridge_outbox")
    rows = conn.tables["billing_bridge_outbox"]
    assert rows[0]["published_at"] is not None
    # A second marking is effect-free (the conditional update matches nothing).
    mark_outbox_published(conn, row_id, "billing_bridge_outbox")
    assert rows[0]["published_at"] is not None


def test_mark_where_clause_is_parameterized() -> None:
    """party-account test_repository.py:490 — the conditional UPDATE only
    touches unpublished rows; the statement carries the guard and the row id
    is bound."""
    conn = _MarkFake()
    conn.seed(
        "party_account_outbox",
        [
            {"id": "row-1", "published_at": None},
            {"id": "row-2", "published_at": "2026-12-16T00:00:00+00:00"},
        ],
    )
    mark_outbox_published(conn, "row-1", "party_account_outbox")
    by_id = {row["id"]: row for row in conn.tables["party_account_outbox"]}
    assert by_id["row-1"]["published_at"] is not None
    # The conditional UPDATE only touches unpublished rows: the statement is
    # parameterized and carries the published_at IS NULL guard.
    marks = conn.sql_for("UPDATE party_account_outbox")
    assert marks
    sql, params = marks[-1]
    assert "WHERE id = %s AND published_at IS NULL" in sql
    assert params == ("row-1",)


def test_mark_leaves_other_rows_untouched() -> None:
    """project-management test_repository.py:527 — marking one row leaves the
    other unpublished; re-marking is effect-free."""
    conn = _MarkFake()
    conn.seed(
        "project_outbox",
        [
            {"id": "row-1", "published_at": None},
            {"id": "row-2", "published_at": None},
        ],
    )
    mark_outbox_published(conn, "row-1", "project_outbox")
    rows = {row["id"]: row for row in conn.tables["project_outbox"]}
    assert rows["row-1"]["published_at"] is not None
    assert rows["row-2"]["published_at"] is None
    # Marking an already-published row matches no row (effect-free).
    mark_outbox_published(conn, "row-1", "project_outbox")
    assert rows["row-1"]["published_at"] is not None


def test_mark_product_catalog_shape() -> None:
    """product-catalog test_product_catalog_repository.py:361 — canonical
    assertions (no seeding)."""
    conn = _MarkFake()
    mark_outbox_published(conn, "row-1", "product_catalog_outbox")
    sql, params = conn.executed[-1]
    assert "published_at IS NULL" in sql
    assert params == ("row-1",)
