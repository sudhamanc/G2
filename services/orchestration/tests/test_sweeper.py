"""Sweeper tests (task 6.8): the scheduled reconciliation — jeopardy raise /
clear (each with its outbox row) and the unconfirmed-start re-invoke (the D3
safety net)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from galaxy_common import db
from orchestration import deps, repository, sweeper

from .conftest import (
    ITEM_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    seed_plan,
)


def _seed_item_row(
    dsql: Any,
    *,
    item_id: str = ITEM_ID,
    state: str = "running",
    jeopardy: bool = False,
    due_date: datetime | None = None,
    created_at: datetime | None = None,
    execution_arn: str | None = None,
    execution_generation: int = 1,
    attempt: int = 1,
) -> None:
    dsql.seed(
        "orchestration_plan_item",
        [
            {
                "id": item_id,
                "plan_id": PLAN_ID,
                "service_order_id": SERVICE_ORDER_ID,
                "product_order_id": PRODUCT_ORDER_ID,
                "service_order_item_id": "soi-1",
                "pattern_id": "p-1",
                "pattern_version": 1,
                "step_id": "design-connectivity",
                "step_name": None,
                "site_id": None,
                "input_fingerprint": None,
                "depends_on": [],
                "state": state,
                "ponr": False,
                "past_ponr": False,
                "attempt": attempt,
                "execution_generation": execution_generation,
                "started_execution_generation": None,
                "started_attempt": None,
                "execution_arn": execution_arn,
                "execution_name": None,
                "callback_id": None,
                "external_refs": {},
                "jeopardy": jeopardy,
                "jeopardy_raised_at": None,
                "due_date": due_date.isoformat() if due_date else None,
                "resume_state": None,
                "last_error": None,
                "state_changed_at": "2026-12-11T08:00:00+00:00",
                "created_at": (created_at or datetime.now(UTC)).isoformat(),
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )


def test_scheduled_check_raises_jeopardy_for_items_without_timers(
    dsql: Any, publisher: Any
) -> None:
    """Spec scenario "Scheduled check raises jeopardy for items without
    timers": an in-flight item past the risk threshold (due date − 20% of the
    window) is raised into jeopardy with its outbox row."""
    seed_plan(dsql)
    now = datetime.now(UTC)
    _seed_item_row(
        dsql,
        state="running",
        jeopardy=False,
        due_date=now + timedelta(days=10),
        created_at=now - timedelta(days=200),  # window 210d → threshold ~42d before due
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID in result["raised"]

    item = next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    assert item["jeopardy"] is True
    raised = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanJeopardyRaisedEvent"
    ]
    assert len(raised) == 1
    assert raised[0]["payload"]["subject"] == ITEM_ID
    assert raised[0]["payload"]["orderid"] == PRODUCT_ORDER_ID
    assert raised[0]["payload"]["correlationid"]


def test_jeopardy_clears_on_recovery_sweeper_leg(dsql: Any, publisher: Any) -> None:
    """Spec scenario "Jeopardy clears on recovery" (sweeper leg): an item in
    jeopardy whose due date has passed (overdue is no longer "at risk") is
    cleared with its outbox row."""
    seed_plan(dsql)
    now = datetime.now(UTC)
    _seed_item_row(
        dsql,
        state="running",
        jeopardy=True,
        due_date=now - timedelta(days=1),  # overdue
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID in result["cleared"]

    item = next(
        row for row in dsql.tables["orchestration_plan_item"] if row["id"] == ITEM_ID
    )
    assert item["jeopardy"] is False
    cleared = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanJeopardyClearedEvent"
    ]
    assert len(cleared) == 1
    assert cleared[0]["payload"]["subject"] == ITEM_ID


def test_jeopardy_not_raised_for_item_already_in_jeopardy(dsql: Any) -> None:
    """The raise is idempotent: an item already in jeopardy is skipped (no
    second event)."""
    seed_plan(dsql)
    now = datetime.now(UTC)
    _seed_item_row(
        dsql,
        state="running",
        jeopardy=True,
        due_date=now + timedelta(days=10),
        created_at=now - timedelta(days=200),
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID not in result["raised"]
    raised = [
        row
        for row in dsql.tables.get("orchestration_outbox", [])
        if row["payload"]["type"] == "galaxy.orchestration.PlanJeopardyRaisedEvent"
    ]
    assert len(raised) == 0


def test_unconfirmed_start_is_reinvoked_confirmed_is_not(
    dsql: Any, lambda_client: Any
) -> None:
    """The unconfirmed-start re-invoke leg: a ``running`` item with no confirmed
    execution (``execution_arn`` null) is re-invoked; a confirmed one (ARN set)
    is not."""
    seed_plan(dsql)
    _seed_item_row(dsql, item_id=ITEM_ID, state="running", execution_arn=None)
    _seed_item_row(
        dsql,
        item_id="confirmed-1",
        state="running",
        execution_arn="arn:aws:lambda:us-east-2:123:function:x:live",
    )
    result = sweeper.handler({}, None)
    assert ITEM_ID in result["reinvoked"]
    assert "confirmed-1" not in result["reinvoked"]

    # The re-invoke used the execution name <planItemId>-g<gen>-a<attempt>.
    invokes = [
        inv
        for inv in lambda_client.invokes
        if inv["DurableExecutionName"] == f"{ITEM_ID}-g1-a1"
    ]
    assert len(invokes) == 1
    assert invokes[0]["InvocationType"] == "Event"


def test_fallout_retry_clears_execution_arn_so_the_sweeper_reconciles(
    dsql: Any, lambda_client: Any
) -> None:
    """LEG3 regression (the 10.2 deploy-smoke blocker): a fallout item the
    operator retries must be reconcilable by the sweeper's unconfirmed-start
    safety net.

    The retry (``repository.retry_item`` — the operator-retry core) clears the
    execution stamp (``execution_arn``/``execution_name``): the previous
    execution ended when the item fell into fallout, and the retry starts a
    fresh one. The item is then ``running`` with ``execution_arn IS NULL``, so
    the sweeper's unconfirmed-running query selects it and re-invokes it.

    Without the clear, the retried item kept the dead execution's ARN and was
    invisible to that query — and because the router's re-invoke degrades to a
    logged no-op (m-1244: no ``GALAXY_PLAN_ITEM_FUNCTION_ARN`` /
    ``InvokeFunction``), the sweeper is the ONLY reconciliation path, so the
    item bricked in ``running`` and never resumed."""
    seed_plan(dsql)
    _seed_item_row(
        dsql,
        state="fallout",
        execution_arn="arn:aws:lambda:us-east-2:123:function:stale:live",
        execution_generation=1,
        attempt=2,
    )
    # The operator retry: fallout → running, new attempt, execution stamp cleared.
    retried = db.transaction(
        lambda conn: repository.retry_item(conn, ITEM_ID, attempt=3),
        provider=deps.get_provider(),
    )
    assert retried is True
    item = db.transaction(
        lambda conn: repository.load_item(conn, ITEM_ID),
        provider=deps.get_provider(),
    )
    assert item is not None
    assert item["state"] == "running"
    assert item["attempt"] == 3
    # The execution stamp is cleared — the item is now an unconfirmed start.
    assert item["execution_arn"] is None
    assert item["execution_name"] is None
    # The sweeper's unconfirmed-start safety net re-invokes the retried item.
    result = sweeper.handler({}, None)
    assert ITEM_ID in result["reinvoked"]
