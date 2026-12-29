"""Repository tests (task 2.3): every work function against the in-memory
fake executor, the OCC retry path through :func:`galaxy_common.db.transaction`,
the conditional-start rowcount guard, and the TM-ORCH-09 parameter-binding
proof (every filter/``fields=``/paging/``{id}`` value is a bound parameter,
never interpolated into SQL text)."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import psycopg
import pytest

from galaxy_common.db import (
    Executor,
    OccExhaustedError,
    RetryPolicy,
    transaction,
)
from galaxy_common.outbox import OutboxBinding
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import audit, deps, events, repository

from . import fakedb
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
# outbox publish tail — shared OutboxBinding (design §D row 3)
# --------------------------------------------------------------------------


def test_publish_tail_uses_the_shared_outbox_binding() -> None:
    """Orchestration's publish tail is the shared ``OutboxBinding`` over
    ``orchestration_outbox`` (publisher factory ``deps.get_publisher``), and
    the duplicated repository mark copy is gone — the shared tail marks rows
    itself."""
    assert isinstance(events.OUTBOX, OutboxBinding)
    assert events.OUTBOX.table == events.OUTBOX_TABLE == "orchestration_outbox"
    assert events.OUTBOX.publisher is deps.get_publisher
    assert not hasattr(repository, "mark_outbox_published")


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


# --------------------------------------------------------------------------
# composed-statement goldens (design §E.3 — byte-identity proof)
# --------------------------------------------------------------------------
# Captured from the pre-migration f-string statements (2026-12-26). Every
# statement the repository composes through the validated helpers must render
# the exact same SQL text; values stay ``%s``-bound.

_PLAN_COL_LIST = (
    "id, service_order_id, product_order_id, state, generation, jeopardy, "
    "hold_reason, cancellation_ref, last_applied_revision_ref, "
    "created_at, updated_at, acceptance_date, lead_time_days, product_dependencies"
)
_ITEM_COL_LIST = (
    "id, plan_id, service_order_id, product_order_id, service_order_item_id, "
    "pattern_id, pattern_version, step_id, step_name, site_id, "
    "input_fingerprint, depends_on, "
    "state, ponr, past_ponr, attempt, execution_generation, "
    "started_execution_generation, started_attempt, execution_arn, "
    "execution_name, callback_id, external_refs, jeopardy, jeopardy_raised_at, "
    "due_date, resume_state, last_error, state_changed_at, created_at, "
    "updated_at, input_values, capability_name, adapter_kind, adapter_id, "
    "routing_rule_id, resolved_system_id, resolved_operation, "
    "resolved_completion_mode, resolved_at, manual_task_id, completion_data, "
    "product_order_item_id, requested_date, committed_date, forecast_date, "
    "actual_date, sla_basis_date, sla_basis_source, at_risk, overdue, "
    "derived_status, step_timer_jeopardy, slippage_jeopardy, hold_jeopardy, "
    "fallout_jeopardy, jeopardy_reason"
)
_FALLOUT_COL_LIST = (
    "id, plan_id, item_id, product_order_id, service_order_id, state, "
    "failure_reason, failure_code, attempts, payload, last_action, "
    "action_comment, resolved_at, created_at, updated_at"
)
_REVISION_COL_LIST = (
    "id, plan_id, generation, revision_ref, diff, outcome, rejection_report, created_at"
)
_STATUS_COL_LIST = (
    "product_order_id, service_order_id, plan_id, state, jeopardy, items_total, "
    "items_completed, items_running, items_pending, items_failed, last_signal, "
    "last_reported_at, updated_at"
)
_AUDIT_COL_LIST = (
    "id, entity_type, entity_id, order_id, action, actor_id, actor_type, "
    "correlation_id, old_values, new_values, context, recorded_at"
)


def test_migrated_select_statement_goldens() -> None:
    """The column-list SELECTs are byte-identical to the pre-migration text."""
    assert repository._SELECT_PLAN_BY_ID == (
        f"SELECT {_PLAN_COL_LIST} FROM orchestration_plan WHERE id = %s"
    )
    assert repository._SELECT_PLAN_BY_SERVICE_ORDER == (
        f"SELECT {_PLAN_COL_LIST} FROM orchestration_plan WHERE service_order_id = %s"
    )
    assert repository._SELECT_PLAN_BY_PRODUCT_ORDER == (
        f"SELECT {_PLAN_COL_LIST} FROM orchestration_plan WHERE product_order_id = %s"
    )
    assert repository._SELECT_ITEM_BY_ID == (
        f"SELECT {_ITEM_COL_LIST} FROM orchestration_plan_item WHERE id = %s"
    )
    assert repository._SELECT_ITEMS_FOR_PLAN == (
        f"SELECT {_ITEM_COL_LIST} FROM orchestration_plan_item "
        "WHERE plan_id = %s ORDER BY created_at"
    )
    assert repository._SELECT_FALLOUT_TASK_BY_ID == (
        f"SELECT {_FALLOUT_COL_LIST} FROM orchestration_fallout_task WHERE id = %s"
    )
    assert repository._SELECT_REVISIONS_FOR_PLAN == (
        f"SELECT {_REVISION_COL_LIST} FROM orchestration_plan_revision "
        "WHERE plan_id = %s ORDER BY created_at"
    )
    assert repository._SELECT_ORDER_STATUS_BY_PRODUCT_ORDER == (
        f"SELECT {_STATUS_COL_LIST} FROM orchestration_order_status "
        "WHERE product_order_id = %s"
    )
    assert repository._SELECT_INFLIGHT_ITEMS == (
        f"SELECT {_ITEM_COL_LIST} FROM orchestration_plan_item "
        "WHERE state = ANY(%s) ORDER BY created_at"
    )
    assert repository._SELECT_JEOPARDY_ITEMS == (
        f"SELECT {_ITEM_COL_LIST} FROM orchestration_plan_item "
        "WHERE jeopardy = %s ORDER BY created_at"
    )
    assert repository._SELECT_UNCONFIRMED_RUNNING == (
        f"SELECT {_ITEM_COL_LIST} FROM orchestration_plan_item "
        "WHERE state = %s AND execution_arn IS NULL ORDER BY created_at"
    )


def test_paged_collection_sql_goldens(conn: FakeDSQL) -> None:
    """The paging helper's count + page SQL (filtered and unfiltered) is
    byte-identical to the pre-migration concatenation."""
    repository.list_plans(conn, offset=0, limit=10)
    assert conn.executed[0][0] == "SELECT COUNT(*) FROM orchestration_plan"
    assert conn.executed[1][0] == (
        f"SELECT {_PLAN_COL_LIST} FROM orchestration_plan "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )
    assert conn.executed[1][1] == (10, 0)

    conn.executed.clear()
    repository.list_plans(
        conn, product_order_id="po-1", state="active", offset=5, limit=10
    )
    assert conn.executed[0] == (
        (
            "SELECT COUNT(*) FROM orchestration_plan "
            "WHERE product_order_id = %s AND state = %s"
        ),
        ("po-1", "active"),
    )
    assert conn.executed[1] == (
        (
            f"SELECT {_PLAN_COL_LIST} FROM orchestration_plan "
            "WHERE product_order_id = %s AND state = %s "
            "ORDER BY created_at DESC LIMIT %s OFFSET %s"
        ),
        ("po-1", "active", 10, 5),
    )

    conn.executed.clear()
    repository.list_items(conn, offset=0, limit=10)
    assert conn.executed[0][0] == "SELECT COUNT(*) FROM orchestration_plan_item"
    assert conn.executed[1][0] == (
        f"SELECT {_ITEM_COL_LIST} FROM orchestration_plan_item "
        "ORDER BY created_at LIMIT %s OFFSET %s"
    )

    conn.executed.clear()
    repository.list_items(conn, plan_id="p-1", site_id="s-1", offset=0, limit=10)
    assert conn.executed[0][0] == (
        "SELECT COUNT(*) FROM orchestration_plan_item "
        "WHERE plan_id = %s AND site_id = %s"
    )
    assert conn.executed[1][0] == (
        f"SELECT {_ITEM_COL_LIST} FROM orchestration_plan_item "
        "WHERE plan_id = %s AND site_id = %s "
        "ORDER BY created_at LIMIT %s OFFSET %s"
    )

    conn.executed.clear()
    repository.list_fallout_tasks(conn, offset=0, limit=10)
    assert conn.executed[0][0] == "SELECT COUNT(*) FROM orchestration_fallout_task"
    assert conn.executed[1][0] == (
        f"SELECT {_FALLOUT_COL_LIST} FROM orchestration_fallout_task "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )

    conn.executed.clear()
    repository.list_fallout_tasks(
        conn, product_order_id="po-1", state="open", offset=0, limit=10
    )
    assert conn.executed[0][0] == (
        "SELECT COUNT(*) FROM orchestration_fallout_task "
        "WHERE product_order_id = %s AND state = %s"
    )
    assert conn.executed[1][0] == (
        f"SELECT {_FALLOUT_COL_LIST} FROM orchestration_fallout_task "
        "WHERE product_order_id = %s AND state = %s "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )

    conn.executed.clear()
    repository.list_audit_records(
        conn,
        entity_id="e-1",
        entity_type="plan",
        action="x",
        actor_id="u-1",
        actor_type="user",
        order_id="o-1",
        offset=0,
        limit=10,
    )
    assert conn.executed[0][0] == (
        "SELECT COUNT(*) FROM orchestration_audit_record "
        "WHERE entity_id = %s AND entity_type = %s AND action = %s "
        "AND actor_id = %s AND actor_type = %s AND order_id = %s"
    )
    assert conn.executed[1][0] == (
        f"SELECT {_AUDIT_COL_LIST} FROM orchestration_audit_record "
        "WHERE entity_id = %s AND entity_type = %s AND action = %s "
        "AND actor_id = %s AND actor_type = %s AND order_id = %s "
        "ORDER BY recorded_at DESC LIMIT %s OFFSET %s"
    )


def test_list_page_composes_through_validated_helpers(conn: FakeDSQL) -> None:
    """The paging helper composes through ``count_from`` / ``select_from`` —
    a malformed identifier or clause fragment is rejected fail-closed with
    ``ValueError`` before any SQL text exists (design §E.1(b), §B)."""
    base: dict[str, object] = {
        "conditions": repository._PLAN_LIST_CONDITIONS,
        "condition_order": repository._PLAN_LIST_CONDITION_ORDER,
        "values": {
            "product_order_id": None,
            "service_order_id": None,
            "state": None,
        },
        "order_by": ("created_at DESC",),
        "offset": 0,
        "limit": 10,
        "row_mapper": repository._plan_from_row,
    }

    total, rows = repository._list_page(
        conn,
        table="orchestration_plan",
        columns=repository._PLAN_COLUMNS,
        **base,  # type: ignore[arg-type]
    )
    assert (total, rows) == (0, [])
    assert conn.executed[0][0] == "SELECT COUNT(*) FROM orchestration_plan"
    assert conn.executed[1][0] == (
        f"SELECT {_PLAN_COL_LIST} FROM orchestration_plan "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )

    with pytest.raises(ValueError):
        repository._list_page(
            conn,
            table="orchestration_plan; DROP TABLE x",
            columns=repository._PLAN_COLUMNS,
            **base,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        repository._list_page(
            conn,
            table="orchestration_plan",
            columns=("id", "1=1"),
            **base,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        repository._list_page(
            conn,
            table="orchestration_plan",
            columns=repository._PLAN_COLUMNS,
            **{**base, "order_by": ("created_at; DROP TABLE x",)},  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        repository._list_page(
            conn,
            table="orchestration_plan",
            columns=repository._PLAN_COLUMNS,
            **{
                **base,
                "conditions": {"state": "state = %s --"},
                "values": {"state": "active"},
            },  # type: ignore[arg-type]
        )


# ==========================================================================
# add-capability-registry (task 3.4) — pinned routing columns
# ==========================================================================

PINNED_CAPABILITY = "activateService"
PINNED_ADAPTER = "2b3c4d5e-0000-4000-8000-000000000002"
PINNED_RULE = "3c4d5e6f-0000-4000-8000-000000000003"
PINNED_SYSTEM = "acme-fulfillment"
PINNED_OPERATION = "activateService"
PINNED_RESOLVED_AT = datetime(2027, 1, 2, 0, 0, 0, tzinfo=UTC)
_PINNED_KEYS = (
    "capability_name",
    "adapter_kind",
    "adapter_id",
    "routing_rule_id",
    "resolved_system_id",
    "resolved_operation",
    "resolved_completion_mode",
    "resolved_at",
)


def _pinned_kwargs(**overrides: object) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "capability_name": PINNED_CAPABILITY,
        "adapter_kind": "automated",
        "adapter_id": PINNED_ADAPTER,
        "routing_rule_id": PINNED_RULE,
        "resolved_system_id": PINNED_SYSTEM,
        "resolved_operation": PINNED_OPERATION,
        "resolved_completion_mode": "callback",
        "resolved_at": PINNED_RESOLVED_AT,
    }
    kwargs.update(overrides)
    return kwargs


def test_insert_item_persists_the_pinned_routing_columns(conn: FakeDSQL) -> None:
    """``insert_item`` accepts and persists the eight pinned routing columns;
    ``manual_task_id`` and ``completion_data`` stay NULL at insert (written
    only by the manual-task/completion guarded updates)."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id, **_pinned_kwargs())
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["capability_name"] == PINNED_CAPABILITY
    assert loaded["adapter_kind"] == "automated"
    assert loaded["adapter_id"] == PINNED_ADAPTER
    assert loaded["routing_rule_id"] == PINNED_RULE
    assert loaded["resolved_system_id"] == PINNED_SYSTEM
    assert loaded["resolved_operation"] == PINNED_OPERATION
    assert loaded["resolved_completion_mode"] == "callback"
    assert loaded["resolved_at"] == PINNED_RESOLVED_AT.isoformat()
    assert loaded["manual_task_id"] is None
    assert loaded["completion_data"] is None


def test_insert_item_fixed_system_defaults_all_new_columns_null(
    conn: FakeDSQL,
) -> None:
    """Fixed-system items (no capability) keep the delivered behavior: every
    new column reads NULL; the explicit column list stays aligned."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    for key in (*_PINNED_KEYS, "manual_task_id", "completion_data"):
        assert loaded[key] is None


def test_insert_item_manual_item_pins_kind_with_null_ids(conn: FakeDSQL) -> None:
    plan_id = _insert_plan(conn)
    item_id = _insert_item(
        conn,
        plan_id,
        **_pinned_kwargs(
            capability_name="provisionDevice",
            adapter_kind="manual",
            adapter_id=None,
            routing_rule_id=None,
            resolved_system_id=None,
            resolved_operation=None,
            resolved_completion_mode=None,
        ),
    )
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["capability_name"] == "provisionDevice"
    assert loaded["adapter_kind"] == "manual"
    assert loaded["adapter_id"] is None
    assert loaded["routing_rule_id"] is None
    assert loaded["resolved_system_id"] is None
    assert loaded["resolved_operation"] is None
    assert loaded["resolved_completion_mode"] is None
    assert loaded["resolved_at"] == PINNED_RESOLVED_AT.isoformat()


# ==========================================================================
# add-capability-registry (task 3.4) — manual-task SQL
# ==========================================================================

MANUAL_TASK_ID = "c3d4e5f6-0000-4000-8000-00000000000d"
OTHER_TASK_ID = "c3d4e5f6-0000-4000-8000-0000000000ee"


@pytest.fixture
def manual_task_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    """Adapt the shared fake for the manual-task SQL vocabulary without
    editing ``fakedb.py`` (outside task 3.4's [files:] list): parse the two
    new jsonb columns the way the real DSQL connector does and accept the
    contract's two-key ordering ``ORDER BY created_at DESC, id DESC`` (the
    fake sorts by the first key; a dedicated test pins the full clause)."""
    monkeypatch.setattr(
        fakedb,
        "_JSONB_COLUMNS",
        fakedb._JSONB_COLUMNS | {"characteristics", "completion_data"},
    )
    monkeypatch.setattr(
        fakedb,
        "_SELECT_RE",
        re.compile(
            r"SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<table>\w+)"
            r"(?:\s+WHERE\s+(?P<where>.+?))?"
            r"(?:\s+ORDER\s+BY\s+(?P<order>\w+)(?:\s+(?P<dir>ASC|DESC))?"
            r"(?:\s*,\s*\w+(?:\s+(?:ASC|DESC))?)?)?"
            r"(?:\s+LIMIT\s+%s(?:\s+OFFSET\s+%s)?)?\s*$",
            re.IGNORECASE | re.DOTALL,
        ),
    )


def _manual_task_kwargs(
    plan_id: str, plan_item_id: str, **overrides: object
) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "plan_item_id": plan_item_id,
        "plan_id": plan_id,
        "product_order_id": "po-1",
        "service_order_id": "so-1",
        "service_order_item_id": "soi-1",
        "site_id": "site-a",
        "capability": "provisionDevice",
        "characteristics": [{"name": "model", "value": "X100"}],
    }
    kwargs.update(overrides)
    return kwargs


def _insert_task(
    conn: FakeDSQL, plan_id: str, plan_item_id: str, **overrides: object
) -> str:
    return repository.insert_manual_task(
        conn, **_manual_task_kwargs(plan_id, plan_item_id, **overrides)
    )  # type: ignore[arg-type]


def test_insert_and_load_manual_task(conn: FakeDSQL, manual_task_fake: None) -> None:
    """``insert_manual_task`` opens a task with its references and
    characteristics snapshot; ``load_manual_task`` reads it back and an
    unknown id is None (the entity-exists probe for the audit read)."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    task_id = _insert_task(conn, plan_id, item_id)
    assert task_id

    loaded = repository.load_manual_task(conn, task_id)
    assert loaded is not None
    assert loaded["id"] == task_id
    assert loaded["plan_item_id"] == item_id
    assert loaded["plan_id"] == plan_id
    assert loaded["product_order_id"] == "po-1"
    assert loaded["service_order_id"] == "so-1"
    assert loaded["service_order_item_id"] == "soi-1"
    assert loaded["site_id"] == "site-a"
    assert loaded["capability"] == "provisionDevice"
    assert loaded["state"] == "open"
    assert loaded["characteristics"] == [{"name": "model", "value": "X100"}]
    assert loaded["completed_at"] is None
    assert loaded["completed_by"] is None
    assert loaded["created_at"] is not None
    assert loaded["updated_at"] is not None
    # Completion data is confined to orchestration_plan_item — never a
    # manual-task row attribute.
    assert "completion_data" not in loaded

    assert repository.load_manual_task(conn, "unknown-task") is None


def test_insert_manual_task_can_take_a_pre_generated_task_id(
    conn: FakeDSQL, manual_task_fake: None
) -> None:
    """The create-manual-task transition writes ``manual_task_id`` first and
    inserts the task with the same id."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    task_id = repository.insert_manual_task(
        conn,
        task_id=MANUAL_TASK_ID,
        **_manual_task_kwargs(plan_id, item_id),
    )  # type: ignore[arg-type]
    assert task_id == MANUAL_TASK_ID
    loaded = repository.load_manual_task(conn, MANUAL_TASK_ID)
    assert loaded is not None and loaded["id"] == MANUAL_TASK_ID


def test_second_open_manual_task_for_the_same_item_hits_the_partial_unique(
    conn: FakeDSQL,
) -> None:
    """``orchestration_manual_task_open_uk`` (``WHERE state = 'open'``): a
    second OPEN task for the same plan item raises ``UniqueViolation``
    (non-retryable; the caller reuses the existing open task)."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    _insert_task(conn, plan_id, item_id)
    conn.violate_unique("INSERT INTO orchestration_manual_task")
    with pytest.raises(psycopg.errors.UniqueViolation):
        _insert_task(conn, plan_id, item_id)


def test_complete_manual_task_row_guards_on_open_state(
    conn: FakeDSQL, manual_task_fake: None
) -> None:
    """``complete_manual_task_row`` lands only while the task is open
    (rowcount 1 → True); a second completion is a guarded no-op (rowcount 0)
    and never overwrites the actor/timestamp."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    task_id = _insert_task(conn, plan_id, item_id)
    assert (
        repository.complete_manual_task_row(conn, task_id, completed_by="ops-1") is True
    )
    loaded = repository.load_manual_task(conn, task_id)
    assert loaded is not None
    assert loaded["state"] == "completed"
    assert loaded["completed_by"] == "ops-1"
    assert loaded["completed_at"] is not None

    assert (
        repository.complete_manual_task_row(conn, task_id, completed_by="ops-2")
        is False
    )
    loaded = repository.load_manual_task(conn, task_id)
    assert loaded is not None
    assert loaded["completed_by"] == "ops-1"
    assert loaded["state"] == "completed"


def test_cancel_open_manual_task_for_item_cancels_only_the_open_task(
    conn: FakeDSQL, manual_task_fake: None
) -> None:
    """``cancel_open_manual_task_for_item`` cancels the OPEN task for the
    plan item (rowcount 1 → True); a cancelled or completed task is untouched
    (rowcount 0) and a repeated cancel is a no-op."""
    plan_id = _insert_plan(conn)
    item_a = _insert_item(conn, plan_id, step_id="a")
    item_b = _insert_item(conn, plan_id, step_id="b")
    task_a = _insert_task(conn, plan_id, item_a)
    task_b = _insert_task(conn, plan_id, item_b)
    assert repository.complete_manual_task_row(conn, task_b, completed_by="ops-1")

    assert repository.cancel_open_manual_task_for_item(conn, item_a) is True
    loaded_a = repository.load_manual_task(conn, task_a)
    assert loaded_a is not None and loaded_a["state"] == "cancelled"
    assert repository.cancel_open_manual_task_for_item(conn, item_a) is False
    assert repository.cancel_open_manual_task_for_item(conn, item_b) is False
    loaded_b = repository.load_manual_task(conn, task_b)
    assert loaded_b is not None and loaded_b["state"] == "completed"
    # The task cancel does not touch the item row (the guarded item update is
    # a separate statement in the same transaction).
    item = repository.load_item(conn, item_a)
    assert item is not None and item["state"] == "pending"


def test_update_open_manual_task_characteristics_only_updates_the_open_task(
    conn: FakeDSQL, manual_task_fake: None
) -> None:
    """The amend re-entry refreshes the characteristics of the OPEN task; a
    completed task (no open task for the item) is a no-op (rowcount 0)."""
    plan_id = _insert_plan(conn)
    item_a = _insert_item(conn, plan_id, step_id="a")
    item_b = _insert_item(conn, plan_id, step_id="b")
    task_a = _insert_task(conn, plan_id, item_a)
    task_b = _insert_task(conn, plan_id, item_b)
    assert repository.complete_manual_task_row(conn, task_b, completed_by="ops-1")

    refreshed = [{"name": "model", "value": "X200"}]
    assert (
        repository.update_open_manual_task_characteristics(
            conn, item_a, characteristics=refreshed
        )
        is True
    )
    loaded_a = repository.load_manual_task(conn, task_a)
    assert loaded_a is not None and loaded_a["characteristics"] == refreshed

    assert (
        repository.update_open_manual_task_characteristics(
            conn, item_b, characteristics=[{"name": "model", "value": "X300"}]
        )
        is False
    )
    loaded_b = repository.load_manual_task(conn, task_b)
    assert loaded_b is not None
    assert loaded_b["characteristics"] == [{"name": "model", "value": "X100"}]


def test_transition_item_to_waiting_manual_guards_running_state(
    conn: FakeDSQL,
) -> None:
    """``transition_item_to_waiting_manual`` lands only from ``running``
    (rowcount 1 → True), sets the ``manual_task_id`` pointer and the state
    timestamp; a pending or already-waiting item is a no-op (rowcount 0) and
    the pointer is never overwritten."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    task_id = _insert_task(conn, plan_id, item_id)

    assert repository.transition_item_to_waiting_manual(conn, item_id, task_id) is False
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["state"] == "pending"
    assert loaded["manual_task_id"] is None

    assert repository.start_item(conn, item_id, execution_generation=1, attempt=1)
    assert repository.transition_item_to_waiting_manual(conn, item_id, task_id) is True
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["state"] == "waiting"
    assert loaded["manual_task_id"] == task_id
    assert loaded["state_changed_at"] is not None

    assert (
        repository.transition_item_to_waiting_manual(conn, item_id, OTHER_TASK_ID)
        is False
    )
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None and loaded["manual_task_id"] == task_id


def test_complete_item_from_manual_guards_waiting_state_and_stores_data(
    conn: FakeDSQL, manual_task_fake: None
) -> None:
    """``complete_item_from_manual`` lands only while the item is
    ``waiting`` (rowcount 1 → True), stores the completion data on the plan
    item only and crosses the PONR fact when the item's ``ponr`` is set
    (monotonic; a pre-PONR item stays ``past_ponr`` false). A second
    completion or a non-waiting item is rowcount 0 with nothing overwritten."""
    plan_id = _insert_plan(conn)
    item_ponr = _insert_item(conn, plan_id, step_id="a", ponr=True)
    repository.update_item_state(conn, item_ponr, state="waiting")
    assert (
        repository.complete_item_from_manual(
            conn, item_ponr, completion_data={"serialNumber": "SN-12345"}
        )
        is True
    )
    loaded = repository.load_item(conn, item_ponr)
    assert loaded is not None
    assert loaded["state"] == "completed"
    assert loaded["past_ponr"] is True
    assert loaded["completion_data"] == {"serialNumber": "SN-12345"}
    assert loaded["state_changed_at"] is not None

    # Wrong state (now completed): rowcount 0, the stored data is not replaced.
    assert (
        repository.complete_item_from_manual(
            conn, item_ponr, completion_data={"serialNumber": "SN-99999"}
        )
        is False
    )
    loaded = repository.load_item(conn, item_ponr)
    assert loaded is not None
    assert loaded["completion_data"] == {"serialNumber": "SN-12345"}

    # A pre-PONR item completed: past_ponr stays false.
    item_pre = _insert_item(conn, plan_id, step_id="b", ponr=False)
    repository.update_item_state(conn, item_pre, state="waiting")
    assert (
        repository.complete_item_from_manual(
            conn, item_pre, completion_data={"serialNumber": "SN-2"}
        )
        is True
    )
    loaded = repository.load_item(conn, item_pre)
    assert loaded is not None
    assert loaded["past_ponr"] is False
    assert loaded["completion_data"] == {"serialNumber": "SN-2"}

    # A pending item (not waiting): rowcount 0, no store.
    item_pending = _insert_item(conn, plan_id, step_id="c")
    assert (
        repository.complete_item_from_manual(
            conn, item_pending, completion_data={"serialNumber": "SN-3"}
        )
        is False
    )
    loaded = repository.load_item(conn, item_pending)
    assert loaded is not None
    assert loaded["state"] == "pending"
    assert loaded["completion_data"] is None


def test_guarded_rowcount_zero_rolls_back_the_whole_transaction(
    conn: FakeDSQL,
) -> None:
    """The command owns one transaction: when the item guard finds the item
    not ``waiting`` (rowcount 0 → 409) the already-completed task row rolls
    back with it — nothing changed, nothing to publish."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)  # pending, not waiting
    task_id = _insert_task(conn, plan_id, item_id)

    def work(c: Executor) -> None:
        if not repository.complete_manual_task_row(c, task_id, completed_by="ops-1"):
            raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="StateConflict")
        if not repository.complete_item_from_manual(
            c, item_id, completion_data={"serialNumber": "SN-1"}
        ):
            raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="StateConflict")

    with pytest.raises(TmfApiError):
        transaction(
            work,
            provider=FakeDSQLProvider(conn),
            retry=RetryPolicy(max_attempts=5, base_delay_s=0.0, max_delay_s=0.0),
            sleep=_no_sleep,
        )

    task = repository.load_manual_task(conn, task_id)
    assert task is not None
    assert task["state"] == "open"
    assert task["completed_at"] is None
    assert task["completed_by"] is None
    item = repository.load_item(conn, item_id)
    assert item is not None
    assert item["state"] == "pending"
    assert item["completion_data"] is None


def test_list_and_count_manual_tasks_filter_and_page(
    conn: FakeDSQL, manual_task_fake: None
) -> None:
    """``list_manual_tasks``/``count_manual_tasks``: typed filters (state,
    order id, capability), paging and the contract ordering
    ``created_at DESC, id DESC``."""
    plan_id = _insert_plan(conn)
    item_a = _insert_item(conn, plan_id, step_id="a")
    item_b = _insert_item(conn, plan_id, step_id="b")
    item_c = _insert_item(conn, plan_id, step_id="c")
    task_a = _insert_task(
        conn,
        plan_id,
        item_a,
        capability="provisionDevice",
        product_order_id="po-1",
    )
    task_b = _insert_task(
        conn,
        plan_id,
        item_b,
        capability="activateService",
        product_order_id="po-2",
    )
    task_c = _insert_task(
        conn,
        plan_id,
        item_c,
        capability="activateService",
        product_order_id="po-1",
    )
    assert repository.complete_manual_task_row(conn, task_a, completed_by="ops-1")
    rows = conn.tables["orchestration_manual_task"]
    by_id = {row["id"]: row for row in rows}
    by_id[task_a]["created_at"] = "2027-01-01T00:00:00+00:00"
    by_id[task_c]["created_at"] = "2027-01-02T00:00:00+00:00"
    by_id[task_b]["created_at"] = "2027-01-03T00:00:00+00:00"

    total, all_tasks = repository.list_manual_tasks(conn, offset=0, limit=50)
    assert total == 3
    assert [task["id"] for task in all_tasks] == [task_b, task_c, task_a]

    total, open_tasks = repository.list_manual_tasks(
        conn, state="open", offset=0, limit=50
    )
    assert total == 2
    assert [task["id"] for task in open_tasks] == [task_b, task_c]

    total, po1_tasks = repository.list_manual_tasks(
        conn, product_order_id="po-1", offset=0, limit=50
    )
    assert total == 2
    assert [task["id"] for task in po1_tasks] == [task_c, task_a]

    total, activate_tasks = repository.list_manual_tasks(
        conn, capability="activateService", offset=0, limit=50
    )
    assert total == 2
    assert [task["id"] for task in activate_tasks] == [task_b, task_c]

    total, combined = repository.list_manual_tasks(
        conn,
        state="open",
        product_order_id="po-1",
        capability="activateService",
        offset=0,
        limit=50,
    )
    assert total == 1
    assert [task["id"] for task in combined] == [task_c]

    total, page = repository.list_manual_tasks(conn, offset=1, limit=1)
    assert total == 3
    assert [task["id"] for task in page] == [task_c]

    assert repository.count_manual_tasks(conn) == 3
    assert repository.count_manual_tasks(conn, state="open") == 2
    assert repository.count_manual_tasks(conn, product_order_id="po-1") == 2
    assert repository.count_manual_tasks(conn, capability="activateService") == 2
    assert (
        repository.count_manual_tasks(
            conn,
            state="open",
            product_order_id="po-1",
            capability="activateService",
        )
        == 1
    )

    selects = [
        sql
        for sql, _ in conn.sql_for("FROM orchestration_manual_task")
        if sql.startswith("SELECT id,")
    ]
    assert any(
        "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s" in sql for sql in selects
    )


def test_manual_task_sql_is_parameterized_and_never_filters_jsonb(
    conn: FakeDSQL, manual_task_fake: None
) -> None:
    """Every value is a bound parameter (never interpolated) and jsonb
    columns (``characteristics``, ``completion_data``) never appear in a
    WHERE or ORDER BY predicate."""
    hostile = "'; DROP TABLE orchestration_manual_task; --"
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    _insert_task(
        conn,
        plan_id,
        item_id,
        site_id=hostile,
        capability=hostile,
        characteristics=[{"name": hostile, "value": hostile}],
    )
    repository.load_manual_task(conn, hostile)
    repository.list_manual_tasks(
        conn,
        state=hostile,
        product_order_id=hostile,
        capability=hostile,
        offset=0,
        limit=10,
    )
    repository.count_manual_tasks(
        conn, state=hostile, product_order_id=hostile, capability=hostile
    )
    repository.complete_manual_task_row(conn, hostile, completed_by=hostile)
    repository.cancel_open_manual_task_for_item(conn, hostile)
    repository.update_open_manual_task_characteristics(
        conn, hostile, characteristics=[{"name": hostile}]
    )
    repository.transition_item_to_waiting_manual(conn, hostile, hostile)
    repository.complete_item_from_manual(conn, hostile, completion_data={"k": hostile})

    for sql, _ in conn.executed:
        assert hostile not in sql, f"value interpolated into SQL text: {sql!r}"
        assert "DROP TABLE" not in sql
        upper = sql.upper()
        jsonb_columns = ("CHARACTERISTICS", "COMPLETION_DATA")
        predicates = ""
        if " WHERE " in upper:
            predicates += upper.split(" WHERE ", 1)[1]
        if "ORDER BY" in upper:
            predicates += upper.split("ORDER BY", 1)[1]
        for name in jsonb_columns:
            assert name not in predicates, f"jsonb predicate in SQL: {sql!r}"
    param_values = [
        str(value) for _, params in conn.executed if params for value in params
    ]
    assert hostile in param_values


def test_completion_data_exists_only_on_the_plan_item(
    conn: FakeDSQL, manual_task_fake: None
) -> None:
    """``completion_data`` is written on ``orchestration_plan_item`` only —
    no manual-task statement references it (it is never a manual-task row
    attribute, list filter or predicate)."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id, ponr=True)
    task_id = _insert_task(conn, plan_id, item_id)
    repository.update_item_state(conn, item_id, state="waiting")
    repository.load_manual_task(conn, task_id)
    repository.list_manual_tasks(conn, offset=0, limit=50)
    repository.complete_manual_task_row(conn, task_id, completed_by="ops-1")
    repository.cancel_open_manual_task_for_item(conn, item_id)
    repository.update_open_manual_task_characteristics(
        conn, item_id, characteristics=[{"name": "model", "value": "X200"}]
    )
    repository.complete_item_from_manual(
        conn, item_id, completion_data={"serialNumber": "SN-12345"}
    )

    for sql, _ in conn.sql_for("orchestration_manual_task"):
        assert "completion_data" not in sql.lower()
    item_statements = conn.sql_for("orchestration_plan_item")
    assert any("completion_data = %s" in sql for sql, _ in item_statements)
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["completion_data"] == {"serialNumber": "SN-12345"}


def test_manual_task_entity_type_audit_row_round_trips(conn: FakeDSQL) -> None:
    """The widened audit entity vocabulary accepts a ``manualTask`` entry and
    the audit read serves it; ``load_manual_task`` is the entity-exists probe
    the audit read consumes for such an ``entityId``."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(conn, plan_id)
    task_id = _insert_task(conn, plan_id, item_id)
    audit.write(
        conn,
        entity_type="manualTask",
        entity_id=task_id,
        action="stateChange",
        actor=audit.system_actor(),
        correlation_id="corr-1",
        order_id="po-1",
        old_values={},
        new_values={"state": "open"},
        context={"capability": "provisionDevice", "planItemId": item_id},
    )
    total, rows = repository.list_audit_records(
        conn, entity_id=task_id, entity_type="manualTask", offset=0, limit=50
    )
    assert total == 1
    assert rows[0]["entity_type"] == "manualTask"
    assert rows[0]["entity_id"] == task_id
    assert rows[0]["new_values"] == {"state": "open"}
    assert repository.load_manual_task(conn, task_id) is not None


# --------------------------------------------------------------------------
# add-four-date-model (task 3.3): typed snapshot / four-date / derived-status
# / jeopardy-source columns — round-trip, nullable legacy rows, the due_date
# requested-date alias and parameter binding
# --------------------------------------------------------------------------

_SNAPSHOT_ACCEPTANCE = datetime(2027, 1, 15, 0, 0, tzinfo=UTC)
_SNAPSHOT_ACCEPTANCE_LATER = datetime(2027, 1, 20, 0, 0, tzinfo=UTC)
_REQUESTED_DATE = datetime(2027, 3, 31, 0, 0, tzinfo=UTC)
_COMMITTED_DATE = datetime(2027, 2, 20, 0, 0, tzinfo=UTC)
_FORECAST_DATE = datetime(2027, 2, 25, 0, 0, tzinfo=UTC)
_ACTUAL_DATE = datetime(2027, 2, 10, 12, 0, tzinfo=UTC)
_BASIS_DATE = datetime(2027, 2, 20, 0, 0, tzinfo=UTC)
_LEGACY_TS = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
_PRODUCT_DEPENDENCIES = [
    {"itemId": "oi-b", "dependsOnItemId": "oi-a", "relationshipType": "reliesOn"}
]


def test_plan_snapshot_roundtrip_covers_new_columns_and_legacy_nulls(
    conn: FakeDSQL,
) -> None:
    """add-four-date-model task 3.3: the plan snapshot columns round-trip
    through insert/select/update and a legacy plan row reads NULL for each."""
    plan_id = repository.insert_plan(
        conn,
        service_order_id="so-1",
        product_order_id="po-1",
        acceptance_date=_SNAPSHOT_ACCEPTANCE,
        lead_time_days=14,
        product_dependencies=_PRODUCT_DEPENDENCIES,
    )
    loaded = repository.load_plan(conn, plan_id)
    assert loaded is not None
    assert loaded["acceptance_date"] == "2027-01-15T00:00:00+00:00"
    assert loaded["lead_time_days"] == 14
    assert loaded["product_dependencies"] == _PRODUCT_DEPENDENCIES

    repository.update_plan_snapshot(
        conn,
        plan_id,
        acceptance_date=_SNAPSHOT_ACCEPTANCE_LATER,
        lead_time_days=21,
        product_dependencies=[],
    )
    updated = repository.load_plan(conn, plan_id)
    assert updated is not None
    assert updated["acceptance_date"] == "2027-01-20T00:00:00+00:00"
    assert updated["lead_time_days"] == 21
    assert updated["product_dependencies"] == []

    # A legacy plan row (pre-migration) lacks the new keys entirely.
    conn.seed(
        "orchestration_plan",
        [
            {
                "id": "legacy-plan",
                "service_order_id": "so-legacy",
                "product_order_id": "po-legacy",
                "state": "active",
                "generation": 1,
                "jeopardy": False,
                "hold_reason": None,
                "cancellation_ref": None,
                "last_applied_revision_ref": None,
                "created_at": _LEGACY_TS,
                "updated_at": _LEGACY_TS,
            }
        ],
    )
    legacy = repository.load_plan(conn, "legacy-plan")
    assert legacy is not None
    assert legacy["acceptance_date"] is None
    assert legacy["lead_time_days"] is None
    assert legacy["product_dependencies"] is None


def test_item_four_date_and_jeopardy_columns_roundtrip_with_due_date_alias(
    conn: FakeDSQL,
) -> None:
    """add-four-date-model task 3.3: every new plan-item column round-trips,
    and ``due_date`` is written as the requested-date alias in lockstep."""
    plan_id = _insert_plan(conn)
    item_id = _insert_item(
        conn,
        plan_id,
        product_order_item_id="oi-1",
        requested_date=_REQUESTED_DATE,
        committed_date=_COMMITTED_DATE,
        forecast_date=_FORECAST_DATE,
        actual_date=_ACTUAL_DATE,
        sla_basis_date=_BASIS_DATE,
        sla_basis_source="committed",
        at_risk=True,
        overdue=False,
        derived_status="atRisk",
        step_timer_jeopardy=True,
        slippage_jeopardy=False,
        hold_jeopardy=True,
        fallout_jeopardy=False,
        jeopardy_reason="forecast-slippage",
    )
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["product_order_item_id"] == "oi-1"
    assert loaded["requested_date"] == "2027-03-31T00:00:00+00:00"
    # due_date is the requested-date alias — written in lockstep.
    assert loaded["due_date"] == loaded["requested_date"]
    assert loaded["committed_date"] == "2027-02-20T00:00:00+00:00"
    assert loaded["forecast_date"] == "2027-02-25T00:00:00+00:00"
    assert loaded["actual_date"] == "2027-02-10T12:00:00+00:00"
    assert loaded["sla_basis_date"] == "2027-02-20T00:00:00+00:00"
    assert loaded["sla_basis_source"] == "committed"
    assert loaded["at_risk"] is True
    assert loaded["overdue"] is False
    assert loaded["derived_status"] == "atRisk"
    assert loaded["step_timer_jeopardy"] is True
    assert loaded["slippage_jeopardy"] is False
    assert loaded["hold_jeopardy"] is True
    assert loaded["fallout_jeopardy"] is False
    assert loaded["jeopardy_reason"] == "forecast-slippage"
    # The collection reads share the same column set.
    items = repository.load_items_for_plan(conn, plan_id)
    assert len(items) == 1
    assert items[0]["derived_status"] == "atRisk"
    assert items[0]["product_order_item_id"] == "oi-1"
    assert items[0]["sla_basis_date"] == loaded["sla_basis_date"]


def test_item_legacy_row_reads_null_new_columns_and_false_booleans(
    conn: FakeDSQL,
) -> None:
    """A pre-four-date row (NULL new columns) reads None for dates/enums and
    False for every nullable boolean — never None."""
    conn.seed(
        "orchestration_plan_item",
        [
            {
                "id": "legacy-item",
                "plan_id": "plan-1",
                "service_order_id": "so-1",
                "product_order_id": "po-1",
                "service_order_item_id": "soi-1",
                "pattern_id": "sdwan-site-activation",
                "pattern_version": 3,
                "step_id": "design-connectivity",
                "step_name": "Design complete",
                "site_id": "site-a",
                "input_fingerprint": None,
                "depends_on": [],
                "state": "running",
                "ponr": False,
                "past_ponr": False,
                "attempt": 1,
                "execution_generation": 1,
                "started_execution_generation": None,
                "started_attempt": None,
                "execution_arn": None,
                "execution_name": None,
                "callback_id": None,
                "external_refs": {},
                "jeopardy": False,
                "jeopardy_raised_at": None,
                "due_date": "2027-01-15T00:00:00+00:00",
                "resume_state": None,
                "last_error": None,
                "state_changed_at": "2026-12-11T08:00:00+00:00",
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
                "input_values": None,
            }
        ],
    )
    legacy = repository.load_item(conn, "legacy-item")
    assert legacy is not None
    assert legacy["due_date"] == "2027-01-15T00:00:00+00:00"
    assert legacy["product_order_item_id"] is None
    assert legacy["requested_date"] is None
    assert legacy["committed_date"] is None
    assert legacy["forecast_date"] is None
    assert legacy["actual_date"] is None
    assert legacy["sla_basis_date"] is None
    assert legacy["sla_basis_source"] is None
    assert legacy["derived_status"] is None
    assert legacy["jeopardy_reason"] is None
    assert legacy["at_risk"] is False
    assert legacy["overdue"] is False
    assert legacy["step_timer_jeopardy"] is False
    assert legacy["slippage_jeopardy"] is False
    assert legacy["hold_jeopardy"] is False
    assert legacy["fallout_jeopardy"] is False


def test_update_item_helpers_are_keyed_by_item_id_and_keep_due_date_alias(
    conn: FakeDSQL,
) -> None:
    """The diff-friendly update helpers rewrite the full column set of one
    item (WHERE id = %s) and leave every other item untouched; the due_date
    alias stays in lockstep with requested_date, and a clear writes NULL/false."""
    plan_id = _insert_plan(conn)
    first = _insert_item(conn, plan_id, step_id="a")
    second = _insert_item(conn, plan_id, step_id="b", service_order_item_id="soi-2")

    repository.update_item_four_dates(
        conn,
        first,
        requested_date=_REQUESTED_DATE,
        committed_date=_COMMITTED_DATE,
        forecast_date=_FORECAST_DATE,
        actual_date=_ACTUAL_DATE,
        sla_basis_date=_BASIS_DATE,
        sla_basis_source="committed",
    )
    loaded = repository.load_item(conn, first)
    assert loaded is not None
    assert loaded["requested_date"] == "2027-03-31T00:00:00+00:00"
    assert loaded["due_date"] == loaded["requested_date"]
    assert loaded["committed_date"] == "2027-02-20T00:00:00+00:00"
    assert loaded["forecast_date"] == "2027-02-25T00:00:00+00:00"
    assert loaded["actual_date"] == "2027-02-10T12:00:00+00:00"
    assert loaded["sla_basis_date"] == "2027-02-20T00:00:00+00:00"
    assert loaded["sla_basis_source"] == "committed"
    untouched = repository.load_item(conn, second)
    assert untouched is not None
    # The delivered due_date-only caller fills the requested-date alias too.
    assert untouched["requested_date"] == untouched["due_date"]
    assert untouched["due_date"] == "2027-01-15T00:00:00+00:00"

    repository.update_item_derived_status(
        conn, first, at_risk=False, overdue=True, derived_status="overdue"
    )
    loaded = repository.load_item(conn, first)
    assert loaded is not None
    assert loaded["at_risk"] is False
    assert loaded["overdue"] is True
    assert loaded["derived_status"] == "overdue"
    assert loaded["committed_date"] == "2027-02-20T00:00:00+00:00"

    repository.update_item_jeopardy_sources(
        conn,
        first,
        step_timer_jeopardy=False,
        slippage_jeopardy=True,
        hold_jeopardy=False,
        fallout_jeopardy=True,
        jeopardy_reason="forecast-slippage",
    )
    loaded = repository.load_item(conn, first)
    assert loaded is not None
    assert loaded["step_timer_jeopardy"] is False
    assert loaded["slippage_jeopardy"] is True
    assert loaded["hold_jeopardy"] is False
    assert loaded["fallout_jeopardy"] is True
    assert loaded["jeopardy_reason"] == "forecast-slippage"
    # The effective flag stays owned by set_item_jeopardy (not this helper).
    assert loaded["jeopardy"] is False
    untouched = repository.load_item(conn, second)
    assert untouched is not None
    assert untouched["overdue"] is False
    assert untouched["derived_status"] is None
    assert untouched["slippage_jeopardy"] is False

    # A clear writes the full set back to NULL/false.
    repository.update_item_four_dates(
        conn,
        first,
        requested_date=None,
        committed_date=None,
        forecast_date=None,
        actual_date=None,
        sla_basis_date=None,
        sla_basis_source=None,
    )
    repository.update_item_derived_status(
        conn, first, at_risk=False, overdue=False, derived_status=None
    )
    repository.update_item_jeopardy_sources(
        conn,
        first,
        step_timer_jeopardy=False,
        slippage_jeopardy=False,
        hold_jeopardy=False,
        fallout_jeopardy=False,
        jeopardy_reason=None,
    )
    cleared = repository.load_item(conn, first)
    assert cleared is not None
    assert cleared["requested_date"] is None
    assert cleared["due_date"] is None
    assert cleared["sla_basis_source"] is None
    assert cleared["derived_status"] is None
    assert cleared["at_risk"] is False
    assert cleared["overdue"] is False
    assert cleared["slippage_jeopardy"] is False
    assert cleared["fallout_jeopardy"] is False
    assert cleared["jeopardy_reason"] is None


def test_new_four_date_sql_values_are_bound_parameters(conn: FakeDSQL) -> None:
    """add-four-date-model task 3.3 (TM-ORCH-09): every value written or used
    as a key by the new helpers travels as a bound parameter, never in the SQL
    text."""
    hostile = "'; DROP TABLE orchestration_plan_item; --"
    plan_id = _insert_plan(conn)
    item_id = _insert_item(
        conn,
        plan_id,
        product_order_item_id=hostile,
        jeopardy_reason=hostile,
    )
    repository.update_plan_snapshot(
        conn,
        plan_id,
        acceptance_date=_SNAPSHOT_ACCEPTANCE,
        lead_time_days=14,
        product_dependencies=[],
    )
    repository.update_item_four_dates(
        conn,
        hostile,
        requested_date=None,
        committed_date=None,
        forecast_date=None,
        actual_date=None,
        sla_basis_date=None,
        sla_basis_source=None,
    )
    repository.update_item_derived_status(
        conn, hostile, at_risk=False, overdue=False, derived_status="onTrack"
    )
    repository.update_item_jeopardy_sources(
        conn,
        hostile,
        step_timer_jeopardy=False,
        slippage_jeopardy=False,
        hold_jeopardy=False,
        fallout_jeopardy=False,
        jeopardy_reason=hostile,
    )
    # The inserted item still holds the hostile payload verbatim.
    loaded = repository.load_item(conn, item_id)
    assert loaded is not None
    assert loaded["product_order_item_id"] == hostile
    assert loaded["jeopardy_reason"] == hostile
    for sql, params in conn.executed:
        assert hostile not in sql, f"value interpolated into SQL text: {sql!r}"
        assert "DROP TABLE" not in sql
    param_values = [value for _, params in conn.executed if params for value in params]
    assert hostile in param_values
