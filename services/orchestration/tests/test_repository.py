"""Repository tests (task 2.3): every work function against the in-memory
fake executor, the OCC retry path through :func:`galaxy_common.db.transaction`,
the conditional-start rowcount guard, and the TM-ORCH-09 parameter-binding
proof (every filter/``fields=``/paging/``{id}`` value is a bound parameter,
never interpolated into SQL text)."""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest

from galaxy_common.db import (
    Executor,
    OccExhaustedError,
    RetryPolicy,
    transaction,
)
from orchestration import repository

from .fakedb import FakeDSQL, FakeDSQLProvider


@pytest.fixture
def conn() -> FakeDSQL:
    return FakeDSQL()


def _insert_plan(conn: FakeDSQL, service_order_id: str = "so-1") -> str:
    return repository.insert_plan(
        conn, service_order_id=service_order_id, product_order_id="po-1"
    )


def _insert_item(conn: FakeDSQL, plan_id: str, **overrides: object) -> str:
    kwargs: dict[str, object] = {
        "plan_id": plan_id,
        "service_order_id": "so-1",
        "product_order_id": "po-1",
        "service_order_item_id": "soi-1",
        "pattern_id": "sdwan-site-activation",
        "pattern_version": 3,
        "step_id": "design-connectivity",
        "step_name": "Design complete",
        "site_id": "site-a",
        "depends_on": [],
        "ponr": False,
        "due_date": datetime(2027, 1, 15, tzinfo=UTC),
    }
    kwargs.update(overrides)
    return repository.insert_item(conn, **kwargs)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# orchestration_plan
# --------------------------------------------------------------------------


def test_insert_and_load_plan(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    loaded = repository.load_plan(conn, plan_id)
    assert loaded is not None
    assert loaded["service_order_id"] == "so-1"
    assert loaded["product_order_id"] == "po-1"
    assert loaded["state"] == "active"
    assert loaded["generation"] == 1
    assert loaded["jeopardy"] is False
    by_so = repository.load_plan_by_service_order(conn, "so-1")
    assert by_so is not None and by_so["id"] == plan_id


def test_load_unknown_plan_is_none(conn: FakeDSQL) -> None:
    assert repository.load_plan(conn, "nope") is None
    assert repository.load_plan_by_service_order(conn, "nope") is None


def test_duplicate_plan_insert_surfaces_unique_violation_non_retryably(
    conn: FakeDSQL,
) -> None:
    """m-1119: ``UNIQUE (service_order_id)`` — the duplicate creation raises
    ``UniqueViolation`` (non-retryable); the caller loads the original plan."""
    _insert_plan(conn)
    conn.violate_unique("INSERT INTO orchestration_plan")
    with pytest.raises(psycopg.errors.UniqueViolation):
        _insert_plan(conn)


def test_plan_rollup_and_hold_and_cancellation_ref_updates(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    repository.update_plan_state(conn, plan_id, state="completed", jeopardy=True)
    loaded = repository.load_plan(conn, plan_id)
    assert loaded is not None
    assert loaded["state"] == "completed"
    assert loaded["jeopardy"] is True

    repository.set_plan_hold(conn, plan_id, state="hold", hold_reason="customer pause")
    loaded = repository.load_plan(conn, plan_id)
    assert loaded is not None and loaded["hold_reason"] == "customer pause"

    repository.set_plan_hold(conn, plan_id, state="active", hold_reason=None)
    loaded = repository.load_plan(conn, plan_id)
    assert loaded is not None and loaded["hold_reason"] is None

    repository.set_plan_cancellation_ref(conn, plan_id, cancellation_ref="cancel-1")
    loaded = repository.load_plan(conn, plan_id)
    assert loaded is not None and loaded["cancellation_ref"] == "cancel-1"


def test_compare_and_set_revision_ref_is_a_dedupe_guard(conn: FakeDSQL) -> None:
    """First application lands (True); a redelivered notification with the
    same ref is a no-op (False); a new ref lands again (True)."""
    plan_id = _insert_plan(conn)
    assert (
        repository.compare_and_set_revision_ref(conn, plan_id, revision_ref="rev-1")
        is True
    )
    assert (
        repository.compare_and_set_revision_ref(conn, plan_id, revision_ref="rev-1")
        is False
    )
    assert (
        repository.compare_and_set_revision_ref(conn, plan_id, revision_ref="rev-2")
        is True
    )
    loaded = repository.load_plan(conn, plan_id)
    assert loaded is not None and loaded["last_applied_revision_ref"] == "rev-2"


# --------------------------------------------------------------------------
# orchestration_plan_item
# --------------------------------------------------------------------------


def test_insert_and_load_item(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id, depends_on=[], ponr=True)
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["plan_id"] == plan_id
    assert loaded["state"] == "pending"
    assert loaded["ponr"] is True
    assert loaded["past_ponr"] is False
    assert loaded["attempt"] == 1
    assert loaded["execution_generation"] == 1
    assert loaded["depends_on"] == []
    assert loaded["step_name"] == "Design complete"
    assert loaded["site_id"] == "site-a"
    assert loaded["due_date"] == "2027-01-15T00:00:00+00:00"


def test_load_items_for_plan_returns_the_graph_edges_verbatim(conn: FakeDSQL) -> None:
    """The ready-item load selects ``WHERE plan_id = %s`` only — the edges
    travel as the opaque jsonb list, resolved in Python."""
    plan_id = _insert_plan(conn)
    first = _insert_item(conn, plan_id, step_id="a")
    second = _insert_item(
        conn, plan_id, step_id="b", service_order_item_id="soi-2", depends_on=[first]
    )
    items = repository.load_items_for_plan(conn, plan_id)
    assert [item["id"] for item in items] == [first, second]
    assert items[1]["depends_on"] == [first]
    sql, _ = conn.sql_for("FROM orchestration_plan_item")[0]
    assert "WHERE plan_id = %s" in sql


def test_start_item_rowcount_guard(conn: FakeDSQL) -> None:
    """The conditional start lands once (rowcount 1 → True); a second start
    finds the item no longer ``pending`` (rowcount 0 → False — someone else
    started it; the caller no-ops)."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    assert repository.start_item(conn, item_id, execution_generation=1, attempt=1)
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["state"] == "running"
    assert loaded["started_execution_generation"] == 1
    assert loaded["started_attempt"] == 1
    # A second (duplicate/redelivered) start is a no-op.
    assert not repository.start_item(conn, item_id, execution_generation=1, attempt=1)
    assert not repository.start_item(conn, item_id, execution_generation=2, attempt=2)
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None and loaded["started_execution_generation"] == 1


def test_insert_item_persists_input_fingerprint_column(conn: FakeDSQL) -> None:
    """m-1166: the build-time input fingerprint is a dedicated typed column
    (written once by the builder), read back verbatim — and it is NOT stored
    in the rollover-owned ``resume_state`` slot (which stays null)."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id, input_fingerprint="fp-build-time")
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["input_fingerprint"] == "fp-build-time"
    assert loaded["resume_state"] is None
    # The default (no fingerprint) is the defensive "not comparable" None.
    other = _insert_item(conn, plan_id)
    loaded_other = repository.load_item(conn, other)
    assert loaded_other is not None
    assert loaded_other["input_fingerprint"] is None


def test_update_item_state_past_ponr_is_monotonic_true_only(conn: FakeDSQL) -> None:
    """``past_ponr = past_ponr OR %s`` — once crossed, never cleared; a
    ``False`` update cannot regress the fact."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id, ponr=True)
    repository.update_item_state(conn, item_id, state="completed", past_ponr=True)
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None and loaded["past_ponr"] is True
    # A later non-PONR transition cannot clear the fact.
    repository.update_item_state(conn, item_id, state="completed", past_ponr=False)
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None and loaded["past_ponr"] is True
    # A plain transition without the flag leaves it untouched.
    repository.update_item_state(conn, item_id, state="waiting")
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None and loaded["past_ponr"] is True


def test_update_item_state_sets_and_clears_last_error(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    repository.update_item_state(
        conn, item_id, state="fallout", last_error="hub call failed (redacted)"
    )
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None and loaded["last_error"] == "hub call failed (redacted)"
    repository.update_item_state(conn, item_id, state="running")
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None and loaded["last_error"] is None


# --------------------------------------------------------------------------
# orchestration_fallout_task
# --------------------------------------------------------------------------


def test_fallout_task_lifecycle(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    task_id = repository.insert_fallout_task(
        conn,
        plan_id=plan_id,
        item_id=item_id,
        product_order_id="po-1",
        service_order_id="so-1",
        failure_reason="hub call failed after 5 attempts",
        failure_code="DOWNSTREAM_ERROR",
        attempts=5,
        payload={"stepId": "activate-security"},
    )
    loaded = repository.load_fallout_task(conn, task_id)
    assert loaded is not None
    assert loaded["state"] == "open"
    assert loaded["attempts"] == 5
    assert loaded["payload"] == {"stepId": "activate-security"}
    repository.resolve_fallout_task(
        conn,
        task_id,
        state="resolved",
        last_action="retry",
        action_comment="operator retried",
    )
    loaded = repository.load_fallout_task(conn, task_id)
    assert loaded is not None
    assert loaded["state"] == "resolved"
    assert loaded["last_action"] == "retry"
    assert loaded["resolved_at"] is not None


def test_second_open_task_for_the_same_item_hits_the_partial_unique(
    conn: FakeDSQL,
) -> None:
    """``orchestration_fallout_task_open_uk`` (``WHERE state = 'open'``): a
    second OPEN task for the same item raises ``UniqueViolation``
    (non-retryable; the caller resolves against the existing open task)."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    repository.insert_fallout_task(
        conn,
        plan_id=plan_id,
        item_id=item_id,
        product_order_id="po-1",
        service_order_id="so-1",
        failure_reason="boom",
        failure_code=None,
        attempts=1,
        payload={},
    )
    conn.violate_unique("INSERT INTO orchestration_fallout_task")
    with pytest.raises(psycopg.errors.UniqueViolation):
        repository.insert_fallout_task(
            conn,
            plan_id=plan_id,
            item_id=item_id,
            product_order_id="po-1",
            service_order_id="so-1",
            failure_reason="boom again",
            failure_code=None,
            attempts=1,
            payload={},
        )


def test_load_unknown_fallout_task_is_none(conn: FakeDSQL) -> None:
    assert repository.load_fallout_task(conn, "nope") is None


# --------------------------------------------------------------------------
# orchestration_plan_revision
# --------------------------------------------------------------------------


def test_revision_insert_and_history(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    revision_id = repository.insert_revision(
        conn,
        plan_id=plan_id,
        generation=2,
        revision_ref="rev-2",
        diff={"added": ["soi-9"], "changed": [], "removed": []},
        outcome="applied",
        rejection_report=None,
    )
    history = repository.load_revisions_for_plan(conn, plan_id)
    assert len(history) == 1
    assert history[0]["id"] == revision_id
    assert history[0]["generation"] == 2
    assert history[0]["diff"]["added"] == ["soi-9"]
    assert history[0]["outcome"] == "applied"
    assert history[0]["rejection_report"] is None


def test_duplicate_revision_ref_hits_the_unique_backstop(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    repository.insert_revision(
        conn,
        plan_id=plan_id,
        generation=2,
        revision_ref="rev-2",
        diff={},
        outcome="applied",
        rejection_report=None,
    )
    conn.violate_unique("INSERT INTO orchestration_plan_revision")
    with pytest.raises(psycopg.errors.UniqueViolation):
        repository.insert_revision(
            conn,
            plan_id=plan_id,
            generation=2,
            revision_ref="rev-2",
            diff={},
            outcome="applied",
            rejection_report=None,
        )


# --------------------------------------------------------------------------
# orchestration_order_status
# --------------------------------------------------------------------------


def test_order_status_upsert_insert_then_overwrite(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    repository.upsert_order_status(
        conn,
        product_order_id="po-1",
        service_order_id="so-1",
        plan_id=plan_id,
        state="active",
        jeopardy=False,
        items_total=3,
        items_completed=0,
        items_running=1,
        items_pending=2,
        items_failed=0,
    )
    loaded = repository.load_order_status(conn, "po-1")
    assert loaded is not None
    assert loaded["state"] == "active"
    assert loaded["items_running"] == 1
    # The roll-up is derived and overwritten, never accumulated.
    repository.upsert_order_status(
        conn,
        product_order_id="po-1",
        service_order_id="so-1",
        plan_id=plan_id,
        state="completed",
        jeopardy=False,
        items_total=3,
        items_completed=3,
        items_running=0,
        items_pending=0,
        items_failed=0,
        last_signal="workComplete",
        last_reported_at=datetime(2027, 1, 10, tzinfo=UTC),
    )
    rows = conn.tables["orchestration_order_status"]
    assert len(rows) == 1  # one row per product order — the ON CONFLICT path
    loaded = repository.load_order_status(conn, "po-1")
    assert loaded is not None
    assert loaded["state"] == "completed"
    assert loaded["items_completed"] == 3
    assert loaded["last_signal"] == "workComplete"


def test_load_unknown_order_status_is_none(conn: FakeDSQL) -> None:
    assert repository.load_order_status(conn, "nope") is None


# --------------------------------------------------------------------------
# outbox publish marking
# --------------------------------------------------------------------------


def test_mark_outbox_published_is_conditional(conn: FakeDSQL) -> None:
    repository.mark_outbox_published(conn, "row-1")
    sql, params = conn.executed[-1]
    assert "published_at = now()" in sql
    assert "published_at IS NULL" in sql  # the conditional guard
    assert params == ("row-1",)


# --------------------------------------------------------------------------
# OCC retry path (whole-transaction retry lives in galaxy_common.db)
# --------------------------------------------------------------------------


def _no_sleep(_s: float) -> None:
    """Injectable no-op sleep (the backoff is asserted via attempt counts)."""


def test_occ_retry_recovers_after_a_conflict() -> None:
    """A serialization conflict inside the work function is retried (the
    whole transaction) and the plan is inserted exactly once."""
    conn = FakeDSQL()
    conn.fail_with_conflict("INSERT INTO orchestration_plan", times=1)

    def work(c: Executor) -> str:
        return repository.insert_plan(
            c, service_order_id="so-1", product_order_id="po-1"
        )

    plan_id = transaction(
        work,
        provider=FakeDSQLProvider(conn),
        retry=RetryPolicy(max_attempts=5, base_delay_s=0.0, max_delay_s=0.0),
        sleep=_no_sleep,
    )
    assert plan_id
    inserts = conn.sql_for("INSERT INTO orchestration_plan")
    assert len(inserts) == 2  # one conflict + one success
    assert len(conn.tables["orchestration_plan"]) == 1


def test_occ_exhaustion_raises_after_the_bound() -> None:
    conn = FakeDSQL()
    conn.fail_with_conflict("INSERT INTO orchestration_plan")  # every time

    def work(c: Executor) -> str:
        return repository.insert_plan(
            c, service_order_id="so-1", product_order_id="po-1"
        )

    with pytest.raises(OccExhaustedError) as exc_info:
        transaction(
            work,
            provider=FakeDSQLProvider(conn),
            retry=RetryPolicy(max_attempts=5, base_delay_s=0.0, max_delay_s=0.0),
            sleep=_no_sleep,
        )
    assert exc_info.value.attempts == 5
    assert len(conn.sql_for("INSERT INTO orchestration_plan")) == 5


def test_unique_violation_is_never_retried() -> None:
    """``UniqueViolation`` is not retryable — it propagates unchanged (the
    caller resolves it against the original row)."""
    conn = FakeDSQL()
    conn.violate_unique("INSERT INTO orchestration_plan")

    def work(c: Executor) -> str:
        return repository.insert_plan(
            c, service_order_id="so-1", product_order_id="po-1"
        )

    with pytest.raises(psycopg.errors.UniqueViolation):
        transaction(
            work,
            provider=FakeDSQLProvider(conn),
            retry=RetryPolicy(max_attempts=5, base_delay_s=0.0, max_delay_s=0.0),
            sleep=_no_sleep,
        )
    assert len(conn.sql_for("INSERT INTO orchestration_plan")) == 1


# --------------------------------------------------------------------------
# TM-ORCH-09: values are bound parameters, never interpolated into SQL text
# --------------------------------------------------------------------------


def test_filter_and_path_values_are_bound_parameters(conn: FakeDSQL) -> None:
    """The ``{id}`` path values, the service-order keys and the revision refs
    are bound parameters — the SQL text carries only fixed literals."""
    hostile = "'; DROP TABLE orchestration_plan; --"
    plan_id = _insert_plan(conn, service_order_id=hostile)
    repository.load_plan(conn, hostile)
    repository.load_plan_by_service_order(conn, hostile)
    repository.load_item(conn, hostile)
    repository.load_fallout_task(conn, hostile)
    repository.load_order_status(conn, hostile)
    repository.mark_outbox_published(conn, hostile)
    repository.compare_and_set_revision_ref(conn, plan_id, revision_ref=hostile)
    for sql, params in conn.executed:
        assert hostile not in sql, f"value interpolated into SQL text: {sql!r}"
        assert "DROP TABLE" not in sql
    param_values = [value for _, params in conn.executed if params for value in params]
    assert hostile in param_values


def test_fields_selection_never_reaches_sql(conn: FakeDSQL) -> None:
    """``fields=`` is a post-query projection: the repository never sees it —
    the SQL text carries no caller-supplied attribute names (TM-ORCH-09)."""
    _insert_plan(conn)
    repository.load_plan_by_service_order(conn, "so-1")
    repository.load_items_for_plan(conn, conn.tables["orchestration_plan"][0]["id"])
    for sql, _ in conn.executed:
        assert "fields" not in sql.lower()
