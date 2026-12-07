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
from botocore.exceptions import ClientError
from conftest import FakeEventBridge, FakeSqs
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
        #: DEF-6.2-1: the queue-reclaim candidate rows
        #: (``(id, queue_name, dlq_name)``) the reclaim SELECT returns, the
        #: rows the reclaim claim UPDATE cleared, and a flag that makes the
        #: reclaim SELECT raise (the containment test).
        self.reclaim_candidates: list[tuple[Any, Any, Any]] = []
        self.claimed: list[Any] = []
        self.fail_reclaim_select = False

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        self.executed.append((sql, params))
        params = tuple(params or ())
        if "SELECT id, payload FROM" in sql:
            return FakeResult(list(self.eligible_rows))
        if "SELECT s.id, s.queue_name, s.dlq_name FROM event_subscription s" in sql:
            # DEF-6.2-1: the queue-reclaim candidate SELECT.
            if self.fail_reclaim_select:
                raise RuntimeError("DSQL hiccup on the reclaim select")
            return FakeResult(list(self.reclaim_candidates))
        if "UPDATE event_subscription SET queue_name = NULL" in sql:
            # DEF-6.2-1: the reclaim claim (queue names cleared).
            self.claimed.append(params[0])
            return FakeResult([])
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
        "queues_reclaimed": 0,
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


class _Boto3Recorder:
    """Records the boto3 kwargs the adapter sends (DEF-6.2-4: pins the
    EventBridge parameter spelling on the D3 reconciliation path)."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._responses = responses

    def __getattr__(self, name: str) -> Any:
        def call(**kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            return self._responses.get(name, {})

        return call

    def last(self, name: str) -> dict[str, Any]:
        matching = [kwargs for op, kwargs in self.calls if op == name]
        assert matching, f"no call to {name}"
        return matching[-1]


def test_reconciliation_tag_call_uses_the_boto3_resource_arn_spelling(
    conn: FakeSweeperConn, reconcile_metrics: FakeMetrics
) -> None:
    """DEF-6.2-4 (m-0443): the D3 reconciliation's ListTagsForResource call
    goes through the boto3 adapter, and the EventBridge parameter is
    ``ResourceARN`` (all caps) — the old ``ResourceArn`` raised a botocore
    ParamValidationError on real AWS every sweep while the in-memory fakes
    (snake_case protocol) stayed green. Drive ``reconcile_rules_once`` over
    the REAL adapter on a recording boto3 stub and pin the spelling on the
    path that failed."""
    from event_hub import provisioning

    rule_name = "galaxy-eventhub-orphan-consumer"
    rule_arn = "arn:aws:events:us-east-2:123456789012:rule/galaxy-events/" + rule_name
    recorder = _Boto3Recorder(
        {
            "list_rules": {"Rules": [{"Name": rule_name, "Arn": rule_arn}]},
            "list_tags_for_resource": {
                "Tags": [{"Key": "owner", "Value": "event-hub"}],
            },
        }
    )
    deps.set_events(deps.Boto3EventBusClient(recorder))
    deps.set_provider(FakeProvider(conn))

    result = provisioning.reconcile_rules_once()

    assert result == {"rules_seen": 1, "orphans_deleted": 1, "errors": 0}
    tag_call = recorder.last("list_tags_for_resource")
    assert tag_call == {"ResourceARN": rule_arn}
    assert "ResourceArn" not in tag_call
    # The orphan was deleted through the adapter (targets removed first).
    assert recorder.last("delete_rule") == {
        "Name": rule_name,
        "EventBusName": "galaxy-events",
    }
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


# --------------------------------------------------------------------------
# DEF-6.2-2: per-TABLE containment — one missing table never aborts the sweep
# --------------------------------------------------------------------------


def test_one_missing_table_does_not_abort_the_sweep(
    conn: FakeSweeperConn,
    events: FakeEventBridge,
    metrics: FakeMetrics,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEF-6.2-2: an ``UndefinedTable`` for a registered table that is not
    (yet) deployed is contained per table — the remaining tables are still
    swept AND the D3 reconciliation still runs (it sits after the loop)."""
    deps.set_provider(FakeProvider(conn))
    # The missing table is registered FIRST — the failure must not skip the
    # valid table that follows it.
    monkeypatch.setenv("GALAXY_OUTBOX_TABLES", "missing_outbox,demo_outbox")
    conn.eligible_rows = [(ROW_ID, _envelope())]
    original_execute = conn.execute

    def flaky_execute(sql: str, params: tuple[Any, ...] | None = None) -> Any:
        if "FROM missing_outbox" in sql:
            raise RuntimeError(
                'UndefinedTable: relation "missing_outbox" does not exist'
            )
        return original_execute(sql, params)

    conn.execute = flaky_execute  # type: ignore[method-assign]
    _seed_hub_rule(events, "orphan-consumer")

    totals = sweeper.sweep_once()

    # The valid table was still swept...
    assert totals["republished"] == 1
    # ...the failure is metriced...
    assert metrics.count("TableSweepFailures") == 1
    # ...and the reconciliation after the loop still ran (the orphan rule
    # was deleted — the crash that DEF-6.2-2 describes used to skip it).
    assert totals["orphans_deleted"] == 1
    assert events.deleted_rules == ["galaxy-eventhub-orphan-consumer"]


# --------------------------------------------------------------------------
# DEF-6.2-1: queue reclaim for retired registrations
# --------------------------------------------------------------------------


def test_retired_queues_are_reclaimed_after_the_grace_period(
    conn: FakeSweeperConn, events: FakeEventBridge, sqs: FakeSqs
) -> None:
    """A retired registration's hub-owned queues are deleted by the sweeper
    (after the grace period) and the row is claimed (queue names cleared)."""
    deps.set_provider(FakeProvider(conn))
    conn.reclaim_candidates = [
        (
            "sub-1",
            "galaxy-eventhub-demo-consumer",
            "galaxy-eventhub-demo-consumer-dlq",
        )
    ]
    sqs.seed_queue("galaxy-eventhub-demo-consumer")
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")

    totals = sweeper.sweep_once()

    assert totals["queues_reclaimed"] == 1
    # Delivery queue first, then the DLQ (delete_hub_queues' ordering).
    assert sqs.deleted == [
        "galaxy-eventhub-demo-consumer",
        "galaxy-eventhub-demo-consumer-dlq",
    ]
    assert conn.claimed == ["sub-1"]
    # The candidate query only looks at retired, hub-owned rows retired
    # before the grace-period cutoff, and never at a consumer with an
    # active registration (its queue is in use).
    candidates = conn.sql_for("SELECT s.id, s.queue_name, s.dlq_name")
    assert candidates, "the reclaim candidate SELECT must run"
    assert "state = 'retired'" in candidates[0][0]
    assert "queue_hub_owned" in candidates[0][0]
    assert "retired_at <" in candidates[0][0]
    assert "NOT EXISTS" in candidates[0][0]


def test_reclaim_failure_is_contained_per_row(
    conn: FakeSweeperConn,
    events: FakeEventBridge,
    sqs: FakeSqs,
    metrics: FakeMetrics,
) -> None:
    """One row's queue deletion failing is contained per row — the other
    row is still reclaimed and the failed row is NOT claimed (it is retried
    on the next sweep)."""
    deps.set_provider(FakeProvider(conn))
    conn.reclaim_candidates = [
        ("sub-1", "q-one", "q-one-dlq"),
        ("sub-2", "q-two", "q-two-dlq"),
    ]
    original_delete = sqs.delete_queue

    def flaky_delete(*, queue_url: str) -> dict[str, Any]:
        if queue_url.endswith("q-one"):
            raise ClientError(
                {"Error": {"Code": "InternalError", "Message": "boom"}}, "DeleteQueue"
            )
        return original_delete(queue_url=queue_url)

    sqs.delete_queue = flaky_delete  # type: ignore[method-assign]
    sqs.seed_queue("q-one")
    sqs.seed_queue("q-one-dlq")
    sqs.seed_queue("q-two")
    sqs.seed_queue("q-two-dlq")

    totals = sweeper.sweep_once()

    assert totals["queues_reclaimed"] == 1
    assert conn.claimed == ["sub-2"]  # sub-1 stays unclaimed — retried next sweep
    assert metrics.count("QueueReclaimFailures") == 1


def test_reclaim_select_failure_does_not_affect_the_sweep(
    conn: FakeSweeperConn,
    events: FakeEventBridge,
    sqs: FakeSqs,
    metrics: FakeMetrics,
) -> None:
    """The reclaim pass has its own try/except in sweep_once: a failure
    logs + metrics and never affects the republish totals — and the
    reconciliation after it still runs."""
    deps.set_provider(FakeProvider(conn))
    conn.eligible_rows = [(ROW_ID, _envelope())]
    conn.fail_reclaim_select = True
    _seed_hub_rule(events, "orphan-consumer")

    totals = sweeper.sweep_once()

    assert totals["republished"] == 1
    assert totals["queues_reclaimed"] == 0
    assert metrics.count("QueueReclaimFailures") == 1
    assert totals["orphans_deleted"] == 1  # reconciliation still ran


def test_queue_reclaim_grace_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The grace period defaults, parses and is clamped ABOVE SQS's 60 s
    queue-name cooldown (a grace inside the cooldown would re-create the
    very problem the deferral fixes — DEF-6.2-1)."""
    monkeypatch.delenv("GALAXY_EVENTHUB_QUEUE_RECLAIM_GRACE_SECONDS", raising=False)
    assert sweeper._queue_reclaim_grace_seconds() == (
        sweeper.DEFAULT_QUEUE_RECLAIM_GRACE_S
    )
    monkeypatch.setenv("GALAXY_EVENTHUB_QUEUE_RECLAIM_GRACE_SECONDS", "600")
    assert sweeper._queue_reclaim_grace_seconds() == 600
    monkeypatch.setenv("GALAXY_EVENTHUB_QUEUE_RECLAIM_GRACE_SECONDS", "10")
    assert sweeper._queue_reclaim_grace_seconds() == 61
    monkeypatch.setenv("GALAXY_EVENTHUB_QUEUE_RECLAIM_GRACE_SECONDS", "not-an-int")
    assert sweeper._queue_reclaim_grace_seconds() == (
        sweeper.DEFAULT_QUEUE_RECLAIM_GRACE_S
    )
