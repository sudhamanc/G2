"""Unit tests for the outbox sweeper (task 3.6).

Covers the task verify clauses: unpublished-row recovery, quarantine after 5
attempts, exclusion of quarantined rows from the next sweep (starvation
closed), state cleared on success, and invalid table names rejected.
"""

from __future__ import annotations

import json
from types import TracebackType
from typing import Any

import pytest
from conftest import FakeEventBridge
from galaxy_common.testing import FakeResult

from event_hub import deps, sweeper

ROW_ID = "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c"


def _envelope() -> dict[str, Any]:
    return {
        "specversion": "1.0",
        "id": ROW_ID,
        "source": "urn:galaxy:demo",
        "type": "galaxy.demo.DemoOrderStateChangeEvent",
        "subject": "demo-1",
        "datacontenttype": "application/json",
        "correlationid": "corr-abc-123",
        "orderid": "demo-1",
        "data": {
            "eventId": ROW_ID,
            "eventTime": "2026-12-04T10:00:00Z",
            "eventType": "DemoOrderStateChangeEvent",
            "correlationId": "corr-abc-123",
            "event": {"demo": {"id": "demo-1"}},
        },
    }


class FakeSweeperConn:
    """In-memory connection for the sweeper's fixed SQL vocabulary."""

    def __init__(
        self,
        *,
        eligible_rows: list[tuple[Any, Any]] | None = None,
        state: dict[tuple[str, str], int] | None = None,
    ) -> None:
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        self.eligible_rows = eligible_rows or []
        self.state: dict[tuple[str, str], int] = dict(state or {})
        self.quarantined: set[tuple[str, str]] = set()
        self.published: list[Any] = []
        self.deleted_state: list[tuple[str, str]] = []
        #: Consumers with an ACTIVE event_subscription row (the
        #: reconciliation keeps rules whose consumer has one).
        self.active_consumers: set[str] = set()
        #: rc-4: when set, the NEXT sweep-state bookkeeping statement raises
        #: (the containment test); the flag clears after the first raise.
        self.fail_first_state_txn = False

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        self.executed.append((sql, params))
        params = tuple(params or ())
        if "SELECT id, payload FROM" in sql:
            return FakeResult(list(self.eligible_rows))
        if "FROM event_subscription WHERE consumer_id" in sql:
            consumer_id = str(params[0])
            if consumer_id in self.active_consumers:
                return FakeResult([("row-id",)])
            return FakeResult([])
        if "published_at = now()" in sql:
            self.published.append(params[0])
            return FakeResult([])
        if "SELECT attempts FROM event_sweep_state" in sql:
            key = (str(params[0]), str(params[1]))
            attempts = self.state.get(key)
            return FakeResult([(attempts,)] if attempts is not None else [])
        if "INSERT INTO event_sweep_state" in sql:
            if self.fail_first_state_txn:
                self.fail_first_state_txn = False
                raise RuntimeError("DSQL hiccup on bookkeeping")
            key = (str(params[0]), str(params[1]))
            self.state[key] = int(params[2])
            if bool(params[3]):
                self.quarantined.add(key)
            return FakeResult([])
        if "UPDATE event_sweep_state" in sql:
            if self.fail_first_state_txn:
                self.fail_first_state_txn = False
                raise RuntimeError("DSQL hiccup on bookkeeping")
            key = (str(params[3]), str(params[4]))
            self.state[key] = int(params[0])
            if bool(params[2]):
                self.quarantined.add(key)
            else:
                self.quarantined.discard(key)
            return FakeResult([])
        if "DELETE FROM event_sweep_state" in sql:
            if self.fail_first_state_txn:
                self.fail_first_state_txn = False
                raise RuntimeError("DSQL hiccup on bookkeeping")
            key = (str(params[0]), str(params[1]))
            self.deleted_state.append(key)
            self.state.pop(key, None)
            self.quarantined.discard(key)
            return FakeResult([])
        raise AssertionError(f"FakeSweeperConn: unrecognised SQL: {sql!r}")

    def sql_for(self, fragment: str) -> list[tuple[str, tuple[Any, ...] | None]]:
        return [entry for entry in self.executed if fragment in entry[0]]

    def transaction(self) -> _Txn:
        return _Txn(self)


class _Txn:
    def __init__(self, conn: FakeSweeperConn) -> None:
        self._conn = conn

    def __enter__(self) -> None:
        pass

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        pass


class FakeProvider:
    def __init__(self, conn: FakeSweeperConn) -> None:
        self.conn = conn

    def connect(self) -> FakeSweeperConn:
        return self.conn


class FakeMetrics:
    def __init__(self) -> None:
        self.records: list[tuple[str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, value))

    def count(self, name: str) -> float:
        return sum(value for metric, value in self.records if metric == name)


@pytest.fixture
def conn() -> FakeSweeperConn:
    return FakeSweeperConn()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_OUTBOX_TABLES", "demo_outbox")
    monkeypatch.setenv("GALAXY_OUTBOX_SWEEP_DELAY_SECONDS", "60")
    monkeypatch.setenv("GALAXY_EVENT_BUS_NAME", "galaxy-events")


@pytest.fixture(autouse=True)
def metrics(monkeypatch: pytest.MonkeyPatch) -> FakeMetrics:
    fake = FakeMetrics()
    monkeypatch.setattr(sweeper, "_metrics", fake)
    return fake


@pytest.fixture
def reconcile_metrics(monkeypatch: pytest.MonkeyPatch) -> FakeMetrics:
    """The reconciliation's own metric seam (reconcile_rules_once lives in
    provisioning and emits OrphanRulesDeleted there)."""
    from event_hub import provisioning

    fake = FakeMetrics()
    monkeypatch.setattr(provisioning, "_metrics", fake)
    return fake


# --------------------------------------------------------------------------
# Recovery + success path
# --------------------------------------------------------------------------


def test_unpublished_row_is_recovered(
    conn: FakeSweeperConn, events: FakeEventBridge, metrics: FakeMetrics
) -> None:
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, _envelope())]

    totals = sweeper.sweep_once()

    assert totals == {
        "swept": 1,
        "republished": 1,
        "failures": 0,
        "quarantined": 0,
        "rules_seen": 0,
        "orphans_deleted": 0,
    }
    # The envelope went to the bus through the shared publish path.
    assert len(events.put_events_calls) == 1
    entry = events.put_events_calls[0][0]
    assert json.loads(entry["Detail"])["id"] == ROW_ID
    # The conditional published_at update ran...
    assert conn.published == [ROW_ID]
    assert conn.sql_for("published_at IS NULL")
    # ...and any sweep state for the row is cleared (success clears the state).
    assert conn.deleted_state == [("demo_outbox", ROW_ID)]
    assert metrics.count("RepublishedRows") == 1
    assert metrics.count("SweptRows") == 1


def test_success_clears_existing_state(
    conn: FakeSweeperConn, events: FakeEventBridge
) -> None:
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, _envelope())]
    conn.state[("demo_outbox", ROW_ID)] = 2  # a previous failed attempt

    sweeper.sweep_once()

    assert conn.deleted_state == [("demo_outbox", ROW_ID)]
    assert ("demo_outbox", ROW_ID) not in conn.state


# --------------------------------------------------------------------------
# Failure path + quarantine (TM-06)
# --------------------------------------------------------------------------


def test_failure_keeps_row_unpublished_and_increments_attempts(
    conn: FakeSweeperConn, events: FakeEventBridge, metrics: FakeMetrics
) -> None:
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, _envelope())]
    events.put_events_error = RuntimeError("bus down")

    totals = sweeper.sweep_once()

    assert totals["failures"] == 1
    assert totals["republished"] == 0
    assert conn.published == []  # the row stays unpublished
    assert conn.state[("demo_outbox", ROW_ID)] == 1
    assert metrics.count("PublishFailures") == 1


def test_quarantine_after_5_attempts(
    conn: FakeSweeperConn, events: FakeEventBridge, metrics: FakeMetrics
) -> None:
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, _envelope())]
    conn.state[("demo_outbox", ROW_ID)] = 4  # four consecutive prior failures
    events.put_events_error = RuntimeError("bus down")

    totals = sweeper.sweep_once()

    assert totals["quarantined"] == 1
    assert conn.state[("demo_outbox", ROW_ID)] == 5
    assert ("demo_outbox", ROW_ID) in conn.quarantined
    assert metrics.count("QuarantinedRows") == 1


def test_quarantined_rows_are_excluded_from_the_next_sweep(
    conn: FakeSweeperConn, events: FakeEventBridge
) -> None:
    # Starvation closed (TM-06): the eligibility query carries the NOT EXISTS
    # quarantined exclusion, so a quarantined row stops consuming the LIMIT
    # window; with no eligible rows nothing is published.
    deps.set_provider(FakeProvider(conn))
    conn.quarantined.add(("demo_outbox", ROW_ID))

    totals = sweeper.sweep_once()

    assert totals["swept"] == 0
    assert events.put_events_calls == []
    eligibility = conn.sql_for("NOT EXISTS")
    assert eligibility, "the eligibility query must exclude quarantined rows"
    assert "LIMIT 100" in eligibility[0][0]
    assert "ORDER BY created_at" in eligibility[0][0]


# --------------------------------------------------------------------------
# Table registry (D9 / T-7)
# --------------------------------------------------------------------------


def test_invalid_table_names_are_rejected(
    conn: FakeSweeperConn,
    events: FakeEventBridge,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps.set_provider(FakeProvider(conn))
    monkeypatch.setenv("GALAXY_OUTBOX_TABLES", "demo_outbox, DROP TABLE x, bad-name")
    conn.eligible_rows = [(ROW_ID, _envelope())]

    totals = sweeper.sweep_once()

    # Only the valid table is swept; the invalid names never reach the SQL.
    assert totals["swept"] == 1
    assert not conn.sql_for("DROP TABLE")
    assert not conn.sql_for("bad-name")
    assert conn.sql_for("FROM demo_outbox")


def test_handler_returns_totals(conn: FakeSweeperConn, events: FakeEventBridge) -> None:
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, _envelope())]

    result = sweeper.handler({}, None)

    assert result["status"] == "ok"
    assert result["republished"] == 1


# --------------------------------------------------------------------------
# rc-4 / RS-02 / RS-03: per-row containment, parse inside the try, re-validation
# --------------------------------------------------------------------------


def test_bookkeeping_failure_does_not_abort_the_sweep(
    conn: FakeSweeperConn, events: FakeEventBridge, metrics: FakeMetrics
) -> None:
    """rc-4: a DSQL error on one row's sweep-state bookkeeping is contained
    per row — the remaining rows (and tables) of the run are still swept."""
    deps.set_provider(FakeProvider(conn))
    second = _envelope()
    second["id"] = "8b1c2d3e-4f5a-4b6c-7d8e-9f0a1b2c3d4e"
    second["data"]["eventId"] = "8b1c2d3e-4f5a-4b6c-7d8e-9f0a1b2c3d4e"
    conn.eligible_rows = [(ROW_ID, _envelope()), ("row-2", second)]
    events.put_events_error = RuntimeError("bus down")
    # The FIRST bookkeeping statement (row 1's failure record) fails.
    conn.fail_first_state_txn = True

    totals = sweeper.sweep_once()

    # Both rows failed to publish (contained), the sweep completed...
    assert totals["failures"] == 2
    # ...row 1's bookkeeping failure is metriced...
    assert metrics.count("SweepBookkeepingFailures") == 1
    # ...and row 2's bookkeeping still ran (the run was not aborted).
    assert ("demo_outbox", "row-2") in conn.state


def test_malformed_payload_row_is_quarantined_not_fatal(
    conn: FakeSweeperConn, events: FakeEventBridge
) -> None:
    """RS-02: a string payload that does not parse is INSIDE the per-row try
    — the row is recorded as a failure and quarantined like any other, never
    aborts the table sweep."""
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, "{not-json")]

    totals = sweeper.sweep_once()

    assert totals["failures"] == 1
    assert totals["republished"] == 0
    assert events.put_events_calls == []
    assert conn.state[("demo_outbox", ROW_ID)] == 1


def test_sweeper_revalidates_before_put(
    conn: FakeSweeperConn, events: FakeEventBridge
) -> None:
    """RS-03: the sweeper re-runs the boundary validation (rules 0–6 incl.
    the secrets guard) before the put — a malformed envelope is rejected and
    quarantined without ever reaching PutEvents."""
    deps.set_provider(FakeProvider(conn))
    bad = _envelope()
    del bad["correlationid"]  # rule 3 violation
    conn.eligible_rows = [(ROW_ID, bad)]

    totals = sweeper.sweep_once()

    assert totals["failures"] == 1
    assert events.put_events_calls == []  # never put
    assert conn.state[("demo_outbox", ROW_ID)] == 1


# --------------------------------------------------------------------------
# Orphaned-rule reconciliation (design › D3 / task 3.6)
# --------------------------------------------------------------------------


def _seed_hub_rule(events: FakeEventBridge, consumer_id: str) -> str:
    """Create a hub-owned bus rule (the deterministic per-consumer name)."""
    name = f"galaxy-eventhub-{consumer_id}"
    events.create_rule(
        name=name,
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[{"Id": "delivery", "Arn": "arn:aws:sqs:us-east-2:123456789012:q"}],
        tags={"owner": "event-hub", "project": "galaxy"},
    )
    return name


def test_reconciliation_runs_after_the_outbox_sweep(
    conn: FakeSweeperConn,
    events: FakeEventBridge,
    reconcile_metrics: FakeMetrics,
) -> None:
    """The reconciliation runs AFTER the outbox tables loop (the republish
    path is the critical path) and its totals ride the run record."""
    timeline: list[str] = []
    events._timeline = timeline  # type: ignore[attr-defined]
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, _envelope())]
    _seed_hub_rule(events, "orphan-consumer")

    totals = sweeper.sweep_once()

    # The outbox sweep ran first (put_events before list_rules)...
    assert timeline.index("put_events") < timeline.index("list_rules")
    # ...and the orphaned rule (no active row) was deleted.
    assert totals["republished"] == 1
    assert totals["rules_seen"] == 1
    assert totals["orphans_deleted"] == 1
    assert events.deleted_rules == ["galaxy-eventhub-orphan-consumer"]
    assert reconcile_metrics.count("OrphanRulesDeleted") == 1


def test_reconciliation_keeps_rules_with_an_active_row(
    conn: FakeSweeperConn, events: FakeEventBridge
) -> None:
    deps.set_provider(FakeProvider(conn))
    conn.active_consumers.add("demo-consumer")
    _seed_hub_rule(events, "demo-consumer")

    totals = sweeper.sweep_once()

    assert totals["rules_seen"] == 1
    assert totals["orphans_deleted"] == 0
    assert events.deleted_rules == []
    assert "galaxy-eventhub-demo-consumer" in events.rules


def test_reconciliation_keeps_untagged_and_foreign_rules(
    conn: FakeSweeperConn, events: FakeEventBridge
) -> None:
    # The owner=event-hub tag is required — a rule without it (or with a
    # foreign owner) is kept (T-17 ownership boundary).
    deps.set_provider(FakeProvider(conn))
    name = _seed_hub_rule(events, "foreign-consumer")
    events.untagged_rules.add(name)

    totals = sweeper.sweep_once()

    assert totals["rules_seen"] == 1
    assert totals["orphans_deleted"] == 0
    assert events.deleted_rules == []


def test_reconciliation_skips_invalid_consumer_ids(
    conn: FakeSweeperConn, events: FakeEventBridge
) -> None:
    # A rule name whose consumer suffix fails the grammar is skipped — the
    # hub never deletes what it cannot attribute to a consumer.
    deps.set_provider(FakeProvider(conn))
    events.create_rule(
        name="galaxy-eventhub-BAD_NAME",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[],
        tags={"owner": "event-hub"},
    )

    totals = sweeper.sweep_once()

    assert totals["rules_seen"] == 1
    assert totals["orphans_deleted"] == 0
    assert events.deleted_rules == []


def test_reconciliation_paginates_rules(
    conn: FakeSweeperConn, events: FakeEventBridge, reconcile_metrics: FakeMetrics
) -> None:
    # ListRules is paginated (NamePrefix + NextToken): every page is walked.
    deps.set_provider(FakeProvider(conn))
    events.list_rules_pages = [
        ["galaxy-eventhub-consumer-a", "galaxy-eventhub-consumer-b"],
        ["galaxy-eventhub-consumer-c"],
    ]
    for consumer_id in ("consumer-a", "consumer-b", "consumer-c"):
        _seed_hub_rule(events, consumer_id)

    totals = sweeper.sweep_once()

    assert totals["rules_seen"] == 3
    assert totals["orphans_deleted"] == 3
    assert sorted(events.deleted_rules) == [
        "galaxy-eventhub-consumer-a",
        "galaxy-eventhub-consumer-b",
        "galaxy-eventhub-consumer-c",
    ]
    tokens = [call["next_token"] for call in events.list_rules_calls]
    assert tokens == [None, "1"]  # first page, then the NextToken page


def test_reconciliation_failure_does_not_affect_republish_totals(
    conn: FakeSweeperConn, events: FakeEventBridge, metrics: FakeMetrics
) -> None:
    """A reconciliation failure logs + metrics ReconcileErrors and never
    affects the republish totals (its own try/except in sweep_once)."""
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, _envelope())]
    events.list_rules_error = RuntimeError("bus listing down")

    totals = sweeper.sweep_once()

    assert totals["republished"] == 1
    assert totals["rules_seen"] == 0
    assert totals["orphans_deleted"] == 0
    assert metrics.count("ReconcileErrors") == 1
