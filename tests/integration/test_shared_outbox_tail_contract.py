"""Local integration suite: the shared outbox publish-tail contract across
components (refactor-shared-outbox-sweeper, task 5.3).

The real production modules run in-process over deterministic fakes — there
are no cloud calls and no sleeps (the ``test_entity_audit_trail_local.py`` /
``test_project_documents_local.py`` local-harness pattern):

- **Two shared-tail emitters** — ``product_ordering.events`` and
  ``orchestration.events`` write their outbox rows through the real
  ``OutboxWriter`` and publish through the real ``OutboxBinding.publish``
  tail (``galaxy_common.outbox``). Both publishes fail with downstream
  status ``503``: both warn with ``eventId``/``status``/``correlation_id``,
  both increment ``PublishFailures`` by 1 through the shared metric seam,
  and both rows stay unpublished;
- **Tail → sweep chain** — the event-hub recovery sweeper
  (``event_hub.sweeper.sweep_once``, unchanged production code) republishes
  a row left unpublished by a failed publish with the same event id and the
  same envelope, then conditionally marks it published; a row already marked
  published is not republished and its ``published_at`` is unchanged; the
  publisher/sweeper race leaves a single published marker;
- **Consumer dedupe** — the sweep republish of an already-applied event
  carries the original event id (equal to the outbox record id) and the
  platform demo consumer (``event_hub.demo.consumer``, the reference
  consumer that dedupes on ``data.eventId`` via the conditional
  ``galaxy-event-dedupe`` claim) skips the redelivered copy with no second
  effect.

Scenarios covered (linked from ``factory/test-report.md``):

- py-common › The ten shared-tail emitters use the same publish-tail contract
  › Publish failures in two shared-tail emitters produce the same observable
  outcome;
- py-common › The ten shared-tail emitters use the same publish-tail contract
  › Publish failure in orchestration emits the publish-failure count metric;
- py-common › Unpublished records are recovered by the scheduled sweep ›
  Sweep republishes a record left unpublished by a failed publish;
- py-common › Unpublished records are recovered by the scheduled sweep ›
  Sweep ignores records already marked published;
- py-common › Unpublished records are recovered by the scheduled sweep ›
  Publisher and sweep race keeps a single published marker;
- py-common › Consumers apply a republished event at most once › Republished
  event carries the original event id;
- py-common › Consumers apply a republished event at most once › Sweep
  republish of an already-applied event has no double effect.

Run (from the repository root)::

    uv run pytest tests/integration/test_shared_outbox_tail_contract.py -q
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any

import pytest
from botocore.exceptions import ClientError

# Defaults the modules read at import time (harness convention).
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault("GALAXY_EVENT_BUS_NAME", "galaxy-events")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-shared-outbox-local")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-shared-outbox-local")

from event_hub import deps as event_hub_deps
from event_hub import sweeper
from event_hub.demo import consumer as demo_consumer
from galaxy_common import outbox as outbox_module
from galaxy_common.events import HubPublishError, OutboxRow
from galaxy_common.observability import use_correlation
from orchestration import deps as orchestration_deps
from orchestration import events as orchestration_events
from product_ordering import deps as product_ordering_deps
from product_ordering import events as product_ordering_events

ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
PLAN_ID = "f1e2d3c4-0000-4000-8000-000000000001"
CORRELATION_ID = "corr-shared-tail-1"

#: Frozen clock for the sweeper (deterministic; no sleeps). The outbox row's
#: ``created_at`` is older than the sweep delay, so it is eligible.
FIXED_NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
ROW_CREATED_AT = FIXED_NOW - timedelta(minutes=5)
MARK_MARKER = "2026-12-27T12:00:00+00:00"

_ELIGIBLE_FROM_RE = re.compile(r"^SELECT id, payload FROM (\w+)\s")


class _FrozenDateTime:
    """Stand-in for ``datetime`` inside the sweeper: frozen ``now()``."""

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return FIXED_NOW


class _Result:
    """psycopg-cursor stand-in (only ``fetchall()`` is consumed)."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = list(rows)

    def fetchall(self) -> list[Any]:
        return self._rows


class _FakeOutboxDB:
    """In-memory DSQL connection for the outbox tail and the recovery sweeper.

    Understands exactly the fixed SQL vocabulary those production modules
    issue: the ``OutboxWriter`` INSERT, the shared/sweeper conditional mark
    UPDATE, the sweeper's eligibility SELECT and its ``event_sweep_state``
    bookkeeping, plus the queue-reclaim candidate SELECT (always empty here).
    """

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "product_ordering_outbox": [],
            "orchestration_outbox": [],
        }
        self.sweep_state: dict[tuple[str, str], int] = {}
        self.quarantined: set[tuple[str, str]] = set()
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self._mark_count = 0
        self.fail_next_mark = False

    def transaction(self) -> _Txn:
        return _Txn(self)

    def _insert_row(self, sql: str, params: tuple[Any, ...]) -> None:
        table = sql.split()[2]
        columns = [
            c.strip() for c in sql[sql.index("(") + 1 : sql.index(")")].split(",")
        ]
        row: dict[str, Any] = {"created_at": ROW_CREATED_AT, "published_at": None}
        for column, value in zip(columns, params, strict=True):
            if column == "payload":
                row[column] = json.loads(value) if isinstance(value, str) else value
            else:
                row[column] = value
        self.tables.setdefault(table, []).append(row)

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        params = tuple(params) if params is not None else ()
        self.executed.append((sql, params))
        if sql.startswith("INSERT INTO ") and " VALUES " in sql:
            self._insert_row(sql, params)
            return _Result([])
        if "SET published_at = now() WHERE id = %s AND published_at IS NULL" in sql:
            if self.fail_next_mark:
                self.fail_next_mark = False
                raise RuntimeError("connection dropped while marking")
            table = sql.split()[1]
            row_id = str(params[0])
            for row in self.tables.get(table, []):
                if str(row["id"]) == row_id and row.get("published_at") is None:
                    self._mark_count += 1
                    row["published_at"] = f"{MARK_MARKER}#{self._mark_count}"
            return _Result([])
        if sql.startswith("SELECT id, payload FROM "):
            match = _ELIGIBLE_FROM_RE.match(sql)
            assert match is not None, f"unexpected eligibility SQL: {sql!r}"
            table = match.group(1)
            cutoff = params[0]
            eligible = [
                (row["id"], row["payload"])
                for row in self.tables.get(table, [])
                if row.get("published_at") is None
                and row["created_at"] < cutoff
                and (table, str(row["id"])) not in self.quarantined
            ]
            return _Result(eligible[:100])
        if sql.startswith("SELECT attempts FROM event_sweep_state"):
            key = (str(params[0]), str(params[1]))
            attempts = self.sweep_state.get(key)
            return _Result([(attempts,)] if attempts is not None else [])
        if sql.startswith("INSERT INTO event_sweep_state"):
            key = (str(params[0]), str(params[1]))
            self.sweep_state[key] = int(params[2])
            if bool(params[3]):
                self.quarantined.add(key)
            return _Result([])
        if sql.startswith("UPDATE event_sweep_state"):
            key = (str(params[3]), str(params[4]))
            self.sweep_state[key] = int(params[0])
            if bool(params[2]):
                self.quarantined.add(key)
            else:
                self.quarantined.discard(key)
            return _Result([])
        if sql.startswith("DELETE FROM event_sweep_state"):
            key = (str(params[0]), str(params[1]))
            self.sweep_state.pop(key, None)
            self.quarantined.discard(key)
            return _Result([])
        if "FROM event_subscription s" in sql:
            return _Result([])
        raise AssertionError(f"unrecognised SQL in the local fake: {sql!r}")


class _Txn:
    def __init__(self, conn: _FakeOutboxDB) -> None:
        self._conn = conn

    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


class _Provider:
    """ConnectionProvider returning the one fixed fake connection."""

    def __init__(self, conn: _FakeOutboxDB) -> None:
        self.conn = conn

    def connect(self) -> _FakeOutboxDB:
        return self.conn


class _FakeEventBus:
    """EventBridge client fake: records PutEvents, serves no rules."""

    def __init__(self) -> None:
        self.put_events_calls: list[list[dict[str, Any]]] = []

    def put_events(self, *, entries: list[dict[str, Any]]) -> dict[str, Any]:
        self.put_events_calls.append(entries)
        return {"FailedEntryCount": 0, "Entries": []}

    def list_rules(
        self,
        *,
        name_prefix: str,
        event_bus_name: str,
        next_token: str | None = None,
    ) -> dict[str, Any]:
        return {"Rules": [], "NextToken": None}


class _RecordingMetrics:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, unit, value))

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.records if metric == name)


class _RecordingPublisher:
    """Collects published envelopes; optionally raises instead."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class _FailingPublisher:
    """A hub publish that fails with a downstream error status."""

    def __init__(self, status: int = 503) -> None:
        self.status = status
        self.attempts: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.attempts.append(envelope)
        raise HubPublishError(self.status, "hub unavailable")


class _LogCapture(logging.Handler):
    """Captures records from a Powertools logger (after its CorrelationFilter)."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _FakeDdb:
    """In-memory DynamoDB for the demo consumer's dedupe claim."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.put_calls: list[dict[str, Any]] = []

    def put_item(
        self,
        *,
        TableName: str,
        Item: dict[str, Any],
        ConditionExpression: str | None = None,
    ) -> dict[str, Any]:
        self.put_calls.append({"table": TableName, "item": Item})
        key = str(Item["consumer_event_id"])
        if (
            ConditionExpression == "attribute_not_exists(consumer_event_id)"
            and key in self.items
        ):
            raise ClientError(
                {
                    "Error": {
                        "Code": "ConditionalCheckFailedException",
                        "Message": "The conditional request failed",
                    }
                },
                "PutItem",
            )
        self.items[key] = Item
        return {}

    def get_item(self, *, TableName: str, Key: dict[str, Any]) -> dict[str, Any]:
        return {}

    def delete_item(self, *, TableName: str, Key: dict[str, Any]) -> dict[str, Any]:
        return {}


def _commit_product_ordering_row(conn: _FakeOutboxDB) -> OutboxRow:
    """Commit one product-ordering outbox row through the real writer."""
    return product_ordering_events.write_state_change_event(
        conn,
        order_id=ORDER_ID,
        state="inProgress",
        correlation_id=CORRELATION_ID,
    )


def _commit_orchestration_row(conn: _FakeOutboxDB) -> OutboxRow:
    """Commit one orchestration outbox row through the real writer."""
    plan = {
        "id": PLAN_ID,
        "state": "active",
        "product_order_id": ORDER_ID,
        "generation": 1,
    }
    spec = orchestration_events.plan_state_change_spec(plan, previous_state="building")
    return orchestration_events.write_outbox(conn, spec, correlation_id=CORRELATION_ID)


def _configure_sweeper(
    monkeypatch: pytest.MonkeyPatch,
    conn: _FakeOutboxDB,
    bus: _FakeEventBus,
    tables: str,
) -> None:
    """Point the real sweeper at the local fake connection + bus."""
    monkeypatch.setenv("GALAXY_OUTBOX_TABLES", tables)
    monkeypatch.setenv("GALAXY_OUTBOX_SWEEP_DELAY_SECONDS", "60")
    event_hub_deps.set_provider(_Provider(conn))
    event_hub_deps.set_events(bus)


# --------------------------------------------------------------------------
# Fixtures (each test sets up and cleans its own data)
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_dependency_seams() -> Iterator[None]:
    yield
    product_ordering_deps.reset()
    orchestration_deps.reset()
    event_hub_deps.reset()


@pytest.fixture(autouse=True)
def _frozen_sweeper_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweeper, "datetime", _FrozenDateTime)


@pytest.fixture(autouse=True)
def outbox_metrics(monkeypatch: pytest.MonkeyPatch) -> _RecordingMetrics:
    recorder = _RecordingMetrics()
    monkeypatch.setattr(outbox_module, "_metrics", recorder)
    return recorder


@pytest.fixture(autouse=True)
def sweeper_metrics(monkeypatch: pytest.MonkeyPatch) -> _RecordingMetrics:
    recorder = _RecordingMetrics()
    monkeypatch.setattr(sweeper, "_metrics", recorder)
    return recorder


@pytest.fixture
def db() -> _FakeOutboxDB:
    return _FakeOutboxDB()


@pytest.fixture
def provider(db: _FakeOutboxDB) -> _Provider:
    return _Provider(db)


@pytest.fixture
def outbox_logs() -> Iterator[_LogCapture]:
    capture = _LogCapture()
    outbox_module._logger.addHandler(capture)
    yield capture
    outbox_module._logger.removeHandler(capture)


@pytest.fixture
def consumer_logs() -> Iterator[_LogCapture]:
    capture = _LogCapture()
    demo_consumer._logger.addHandler(capture)
    yield capture
    demo_consumer._logger.removeHandler(capture)


# --------------------------------------------------------------------------
# Task 5.3(a) — two shared-tail emitters, same observable failure outcome
# --------------------------------------------------------------------------


def test_shared_tail_contract__publish_failures_in_two_emitters_produce_the_same_observable_outcome(
    db: _FakeOutboxDB,
    provider: _Provider,
    outbox_metrics: _RecordingMetrics,
    outbox_logs: _LogCapture,
) -> None:
    """Two shared-tail emitters (product-ordering and orchestration) each
    commit one outbox row and both publishes fail with status 503: both log
    a warning carrying ``eventId`` and ``status`` 503 (with the request's
    ``correlation_id``), both increment ``PublishFailures`` by 1, and both
    rows remain unpublished."""
    po_row = _commit_product_ordering_row(db)
    orch_row = _commit_orchestration_row(db)
    assert po_row.id == po_row.envelope["id"] == po_row.envelope["data"]["eventId"]
    assert (
        orch_row.id == orch_row.envelope["id"] == orch_row.envelope["data"]["eventId"]
    )

    product_ordering_deps.set_publisher(_FailingPublisher(status=503))
    orchestration_deps.set_publisher(_FailingPublisher(status=503))

    with use_correlation(CORRELATION_ID):
        product_ordering_events.publish_rows([po_row], provider=provider)
        orchestration_events.publish_rows([orch_row], provider=provider)
    # Both publishes are absorbed — the tail never raises.

    assert db.tables["product_ordering_outbox"][0]["published_at"] is None
    assert db.tables["orchestration_outbox"][0]["published_at"] is None
    assert outbox_metrics.records == [
        ("PublishFailures", "Count", 1),
        ("PublishFailures", "Count", 1),
    ]
    warning_event_ids = {getattr(r, "eventId", None) for r in outbox_logs.records}
    assert warning_event_ids == {po_row.id, orch_row.id}
    failed = [
        r
        for r in outbox_logs.records
        if getattr(r, "eventId", None) in (po_row.id, orch_row.id)
    ]
    assert len(failed) == 2
    for record in failed:
        assert record.levelno == logging.WARNING
        assert getattr(record, "status", None) == 503
        assert getattr(record, "correlation_id", None) == CORRELATION_ID
    # Same observable outcome: the same warning shape for both emitters.
    assert {r.getMessage() for r in failed} == {
        "hub publish failed; the outbox sweeper will recover the row"
    }


def test_shared_tail_contract__publish_failure_in_orchestration_emits_the_publish_failure_count_metric(
    db: _FakeOutboxDB,
    provider: _Provider,
    outbox_metrics: _RecordingMetrics,
) -> None:
    """Orchestration commits outbox record and its publish fails: the
    publish-failure count metric increases by 1 and the row remains
    unpublished for the recovery sweep."""
    row = _commit_orchestration_row(db)
    orchestration_deps.set_publisher(_FailingPublisher(status=503))

    orchestration_events.publish_rows([row], provider=provider)

    assert outbox_metrics.count("PublishFailures") == 1
    assert db.tables["orchestration_outbox"][0]["published_at"] is None


# --------------------------------------------------------------------------
# Task 5.3(b) — tail to sweep recovery chain
# --------------------------------------------------------------------------


def test_unpublished_records_are_recovered_by_the_scheduled_sweep__sweep_republishes_a_record_left_unpublished_by_a_failed_publish(
    db: _FakeOutboxDB,
    provider: _Provider,
    monkeypatch: pytest.MonkeyPatch,
    sweeper_metrics: _RecordingMetrics,
) -> None:
    """A row left unpublished by the failed immediate publish is republished
    by the scheduled sweep with the same event id and envelope, and marked
    published after the sweep's publish succeeds."""
    row = _commit_product_ordering_row(db)
    product_ordering_deps.set_publisher(_FailingPublisher(status=503))
    product_ordering_events.publish_rows([row], provider=provider)
    assert db.tables["product_ordering_outbox"][0]["published_at"] is None

    bus = _FakeEventBus()
    _configure_sweeper(monkeypatch, db, bus, "product_ordering_outbox")

    totals = sweeper.sweep_once()

    assert totals["swept"] == 1
    assert totals["republished"] == 1
    assert totals["failures"] == 0
    assert len(bus.put_events_calls) == 1
    entry = bus.put_events_calls[0][0]
    delivered = json.loads(entry["Detail"])
    assert delivered["id"] == row.id
    assert delivered["data"]["eventId"] == row.id
    assert delivered == row.envelope  # the same envelope as the committed record
    assert entry["DetailType"] == row.envelope["type"]
    assert db.tables["product_ordering_outbox"][0]["published_at"] is not None


def test_unpublished_records_are_recovered_by_the_scheduled_sweep__sweep_ignores_records_already_marked_published(
    db: _FakeOutboxDB,
    provider: _Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record published and marked by the post-commit publish is not
    republished by the sweep and its ``published_at`` value is unchanged."""
    row = _commit_product_ordering_row(db)
    publisher = _RecordingPublisher()
    product_ordering_deps.set_publisher(publisher)
    product_ordering_events.publish_rows([row], provider=provider)
    published_at = db.tables["product_ordering_outbox"][0]["published_at"]
    assert published_at is not None
    assert len(publisher.published) == 1

    bus = _FakeEventBus()
    _configure_sweeper(monkeypatch, db, bus, "product_ordering_outbox")

    totals = sweeper.sweep_once()

    assert totals["swept"] == 0
    assert totals["republished"] == 0
    assert bus.put_events_calls == []
    assert db.tables["product_ordering_outbox"][0]["published_at"] == published_at


def test_unpublished_records_are_recovered_by_the_scheduled_sweep__publisher_and_sweep_race_keeps_a_single_published_marker(
    db: _FakeOutboxDB,
    provider: _Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The post-commit publish and the recovery sweep both deliver the same
    event id; both conditional marks execute, leaving a single
    ``published_at`` marker and no error."""
    row = _commit_product_ordering_row(db)
    bus = _FakeEventBus()
    _configure_sweeper(monkeypatch, db, bus, "product_ordering_outbox")

    # The sweep publishes and conditionally marks the still-unpublished row.
    totals = sweeper.sweep_once()
    assert totals["republished"] == 1
    marked_by_sweep = db.tables["product_ordering_outbox"][0]["published_at"]
    assert marked_by_sweep is not None

    # The post-commit publish runs too: it delivers the same event, then its
    # conditional mark is a no-op because the row is already published.
    publisher = _RecordingPublisher()
    product_ordering_deps.set_publisher(publisher)
    product_ordering_events.publish_rows([row], provider=provider)

    first = publisher.published[0]
    second = json.loads(bus.put_events_calls[0][0]["Detail"])
    assert first["id"] == second["id"] == row.id
    assert first["data"]["eventId"] == second["data"]["eventId"] == row.id
    assert first == second
    assert db.tables["product_ordering_outbox"][0]["published_at"] == marked_by_sweep
    assert db._mark_count == 1  # exactly one mark transition, no error


def test_consumers_apply_a_republished_event_at_most_once__republished_event_carries_the_original_event_id(
    db: _FakeOutboxDB,
    provider: _Provider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publish that succeeds but whose mark is lost is republished by the
    sweep; both deliveries carry the original event id (equal to the outbox
    record id) and the same envelope."""
    row = _commit_product_ordering_row(db)
    publisher = _RecordingPublisher()
    product_ordering_deps.set_publisher(publisher)
    db.fail_next_mark = True  # publish succeeds, the conditional mark drops
    product_ordering_events.publish_rows([row], provider=provider)
    assert len(publisher.published) == 1
    assert db.tables["product_ordering_outbox"][0]["published_at"] is None

    bus = _FakeEventBus()
    _configure_sweeper(monkeypatch, db, bus, "product_ordering_outbox")
    totals = sweeper.sweep_once()
    assert totals["republished"] == 1

    first = publisher.published[0]
    second = json.loads(bus.put_events_calls[0][0]["Detail"])
    assert first["id"] == second["id"] == row.id == row.envelope["id"]
    assert first["data"]["eventId"] == second["data"]["eventId"] == row.id
    assert first == second


def test_consumers_apply_a_republished_event_at_most_once__sweep_republish_of_an_already_applied_event_has_no_double_effect(
    db: _FakeOutboxDB,
    provider: _Provider,
    monkeypatch: pytest.MonkeyPatch,
    consumer_logs: _LogCapture,
) -> None:
    """Consumer C applied event ``evt-1`` and updated its effect once; the
    sweep republishes the same event id, C recognizes it (the conditional
    dedupe claim fails), skips reprocessing, and C's effect is unchanged."""
    row = _commit_product_ordering_row(db)
    publisher = _RecordingPublisher()
    product_ordering_deps.set_publisher(publisher)
    db.fail_next_mark = True  # published once; marking lost so the sweep republishes
    product_ordering_events.publish_rows([row], provider=provider)
    first_delivery = publisher.published[0]

    ddb = _FakeDdb()
    event_hub_deps.set_ddb(ddb)
    demo_consumer.handler(
        {"Records": [{"body": json.dumps({"detail": first_delivery})}]}, None
    )
    applied_before = [
        r for r in consumer_logs.records if "demo event processed" in r.getMessage()
    ]
    assert len(applied_before) == 1
    assert ddb.items[f"demo-consumer#{row.id}"]["consumer_event_id"] == (
        f"demo-consumer#{row.id}"
    )

    bus = _FakeEventBus()
    _configure_sweeper(monkeypatch, db, bus, "product_ordering_outbox")
    totals = sweeper.sweep_once()
    assert totals["republished"] == 1
    republished = json.loads(bus.put_events_calls[0][0]["Detail"])
    assert republished["id"] == first_delivery["id"] == row.id
    assert republished["data"]["eventId"] == row.id

    # The redelivered copy carries the same event id: the consumer's claim
    # exists, so it skips reprocessing — no second effect (projection unchanged).
    demo_consumer.handler(
        {"Records": [{"body": json.dumps({"detail": republished})}]}, None
    )
    applied_after = [
        r for r in consumer_logs.records if "demo event processed" in r.getMessage()
    ]
    assert len(applied_after) == len(applied_before) == 1
    skipped = [
        r for r in consumer_logs.records if "duplicate event skipped" in r.getMessage()
    ]
    assert len(skipped) == 1
    assert getattr(skipped[0], "eventId", None) == row.id
    assert list(ddb.items) == [f"demo-consumer#{row.id}"]  # one claim, not overwritten
