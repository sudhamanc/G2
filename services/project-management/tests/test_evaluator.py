"""Unit tests for the scheduled project-management derived-date evaluator
(add-four-date-model, task 4.6).

Covers the project-management spec scenarios "Past the SLA basis an incomplete
milestone is Overdue, not At-Risk", "Completing clears Overdue", "A forecast
on or before the basis is not At-Risk at the 0-day default", "A configured
at-risk window marks a forecast within it At-Risk", "Setting the at-risk
window to 0 restores the strict rule" and the evaluator rules of design ›
Workflows:

- the scheduler payload is ignored and the pass runs with a fixed UTC clock;
- a legacy order with a NULL snapshot lazily backfills ``acceptance_date``
  from ``created_at`` and ``lead_time_days`` from the current default;
- complete, failed, partial, cancelled and rejected orders are skipped
  (SV-ADV-2 — they never transition further);
- a failing order is absorbed (logged and counted) and the pass continues;
- active orders are walked with keyset pagination on ``id``;
- evaluation is a pure diff: a repeated pass publishes nothing.

Deterministic seams: the shared fixed UTC clock (``evaluator._now`` and
``projection._now``), the scheduling-defaults reader provider and a recording
metric sink. No sleeps and no AWS.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import make_order
from galaxy_common import db
from galaxy_common.observability import use_correlation
from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)

from project_management import deps, evaluator, projection, repository

ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000461"
SECOND_ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000462"
THIRD_ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000463"
FOURTH_ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000464"

#: The committed SLA basis date of the overdue scenarios.
BASIS = datetime(2027, 2, 20, tzinfo=UTC)
#: The evaluation instant strictly past the basis (now > basis → overdue).
OVERDUE_AT = datetime(2027, 2, 21, tzinfo=UTC)
#: The instant before the basis (not yet overdue).
BEFORE_BASIS = datetime(2027, 2, 19, tzinfo=UTC)

SITE_STATE_CHANGE = "galaxy.project-management.SiteStateChangeEvent"
MILESTONE_STATE_CHANGE = "galaxy.project-management.MilestoneStateChangeEvent"


# --------------------------------------------------------------------------
# Deterministic seams (fixed UTC clock + scheduling-defaults provider)
# --------------------------------------------------------------------------


class _FakeDefaults:
    """Mutable scheduling-defaults provider (the shared reader seam)."""

    def __init__(self) -> None:
        self.lead = 14
        self.window = 0

    def get(self) -> SchedulingDefaults:
        return parse_scheduling_defaults(
            json.dumps(
                {
                    "defaultLeadTimeDays": self.lead,
                    "atRiskWindowDays": self.window,
                }
            )
        )


@pytest.fixture(autouse=True)
def defaults() -> Iterator[_FakeDefaults]:
    provider = _FakeDefaults()
    set_scheduling_defaults_reader(provider)
    yield provider
    reset_scheduling_defaults_reader()


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2027, 1, 16, tzinfo=UTC)

    def set(self, value: datetime) -> None:
        self.now = value


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fixed = _Clock()
    monkeypatch.setattr(projection, "_now", lambda: fixed.now, raising=False)
    monkeypatch.setattr(evaluator, "_now", lambda: fixed.now, raising=False)
    return fixed


class _RecordingMetrics:
    """The metric sink (PowerTools Metrics is a no-op outside Lambda)."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, unit, value))

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.records if metric == name)


@pytest.fixture(autouse=True)
def metrics(monkeypatch: pytest.MonkeyPatch) -> Iterator[_RecordingMetrics]:
    recorder = _RecordingMetrics()
    monkeypatch.setattr(evaluator, "_metrics", recorder, raising=False)
    yield recorder


@pytest.fixture
def string_keyset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the in-memory DSQL fake order/compare the UUID text primary key.

    The fake's ``<``/``>`` comparison handles dates only; keyset pagination
    compares ``id > after_id`` on the ``uuid``/text primary key. This test-only
    patch extends the comparison to lexicographic order for non-date strings.
    """
    import fakedb

    original = fakedb._compare

    def compare(row_value: Any, op: str, param: Any) -> bool:
        if (
            op in ("<", "<=", ">", ">=", "<>")
            and isinstance(row_value, str)
            and isinstance(param, str)
        ):
            try:
                datetime.fromisoformat(row_value)
                datetime.fromisoformat(param)
            except ValueError:
                if op == "<":
                    return row_value < param
                if op == "<=":
                    return row_value <= param
                if op == ">":
                    return row_value > param
                if op == ">=":
                    return row_value >= param
                return row_value != param
        return bool(original(row_value, op, param))

    monkeypatch.setattr(fakedb, "_compare", compare)


# --------------------------------------------------------------------------
# Helpers — order resource builder and repository reads over the fake DSQL
# --------------------------------------------------------------------------


def _product_item(
    item_id: str, relationships: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": item_id}
    if relationships:
        entry["productOrderItemRelationship"] = relationships
    return entry


def _order(
    order_id: str = ORDER_ID,
    *,
    state: str = "acknowledged",
    creation: str | None = "2027-01-15T00:00:00Z",
    requested: str = "2027-03-31T00:00:00Z",
    expected: str | None = None,
    sites: tuple[tuple[str, str], ...] = (("site-a", "Site A"),),
    items: tuple[tuple[str, list[dict[str, str]]], ...] = (("A", []),),
) -> dict[str, Any]:
    order = make_order(
        order_id,
        state=state,
        places=[{"code": code, "name": name} for code, name in sites],
        items=[_product_item(item_id, rels) for item_id, rels in items],
        requested_completion_date=requested,
    )
    if creation is not None:
        order["creationDate"] = creation
    if expected is not None:
        order["expectedCompletionDate"] = expected
    return order


def _committed_order(
    order_id: str = ORDER_ID,
    *,
    sites: tuple[tuple[str, str], ...] = (("site-a", "Site A"),),
) -> dict[str, Any]:
    """An order accepted 2027-01-15 whose committed date is the SLA basis
    2027-02-20 (source ``committed``)."""
    return _order(order_id, expected="2027-02-20T00:00:00Z", sites=sites)


def _fetch_order(order_id: str = ORDER_ID) -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_order_by_order_id(conn, order_id)

    order = db.transaction(work, provider=deps.get_provider())
    assert order is not None
    return order


def _fetch_items(order_row_id: str) -> dict[str, dict[str, Any]]:
    def work(conn: Any) -> list[dict[str, Any]]:
        return repository.get_order_items(conn, order_row_id)

    rows = db.transaction(work, provider=deps.get_provider())
    return {str(item["order_item_id"]): item for item in rows}


def _fetch_milestone(order_row_id: str) -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_milestone_by_order(conn, order_row_id)

    milestone = db.transaction(work, provider=deps.get_provider())
    assert milestone is not None
    return milestone


def _fetch_site(project_id: str, site_code: str) -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_site_by_code(
            conn, customer_project_id=project_id, site_code=site_code
        )

    site = db.transaction(work, provider=deps.get_provider())
    assert site is not None
    return site


def _by_type(published: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [envelope for envelope in published if envelope["type"] == event_type]


# --------------------------------------------------------------------------
# Overdue / completing: time-driven transitions persisted and announced once
# --------------------------------------------------------------------------


def test_evaluator__past_basis_incomplete_milestone_is_persisted_overdue_and_announced(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
    metrics: _RecordingMetrics,
) -> None:
    """Spec scenario "Past the SLA basis an incomplete milestone is Overdue,
    not At-Risk": at 2027-02-21 00:00:00Z an incomplete milestone with basis
    2027-02-20 is persisted ``overdue`` and one ``MilestoneStateChangeEvent``
    is written; its site service is also ``overdue``."""
    clock.set(BEFORE_BASIS)
    order_client.orders[ORDER_ID] = _committed_order()
    with use_correlation("corr-eval-1"):
        projection.ensure_project(ORDER_ID)

    order = _fetch_order()
    order_row_id = str(order["id"])
    assert _fetch_items(order_row_id)["A"]["derived_status"] == "onTrack"
    assert _fetch_milestone(order_row_id)["derived_status"] == "onTrack"
    publisher.published.clear()
    metrics.records.clear()

    clock.set(OVERDUE_AT)
    result = evaluator.handler({}, None)

    assert result["ordersEvaluated"] == 1
    item = _fetch_items(order_row_id)["A"]
    assert item["sla_basis_date"] == BASIS
    assert item["derived_status"] == "overdue"
    milestone = _fetch_milestone(order_row_id)
    assert milestone["sla_basis_date"] == BASIS
    assert milestone["derived_status"] == "overdue"
    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["derived_status"] == "overdue"

    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(milestone_events) == 1
    event = milestone_events[0]
    assert event["subject"] == str(milestone["id"])
    assert event["orderid"] == ORDER_ID
    assert event["correlationid"]
    assert event["data"]["event"]["milestone"]["derivedStatus"] == "overdue"
    # Every event of the pass carries the same generated correlation id.
    assert len({envelope["correlationid"] for envelope in publisher.published}) == 1

    assert metrics.count("ProjectEvaluatorOrders") == 1
    assert metrics.count("ProjectEvaluatorTransitions") == len(publisher.published)
    # The site service, the site and the milestone all flipped to overdue.
    assert metrics.count("ProjectDerivedStatusTransitions") == 3

    # A repeated evaluation is a pure diff: nothing changes, nothing published.
    publisher.published.clear()
    metrics.records.clear()
    result_again = evaluator.handler({}, None)
    assert result_again["ordersEvaluated"] == 1
    assert result_again["transitions"] == 0
    assert result_again["derivedStatusTransitions"] == 0
    assert publisher.published == []
    assert metrics.count("ProjectEvaluatorTransitions") == 0


def test_evaluator__completing_clears_overdue(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
) -> None:
    """Spec scenario "Completing clears Overdue": once the underlying work
    completes and the milestone is achieved, the next evaluation persists
    ``complete`` with the actual date."""
    clock.set(BEFORE_BASIS)
    order_client.orders[ORDER_ID] = _committed_order()
    with use_correlation("corr-eval-2a"):
        projection.ensure_project(ORDER_ID)
    order = _fetch_order()
    order_row_id = str(order["id"])
    milestone_id = str(_fetch_milestone(order_row_id)["id"])

    clock.set(OVERDUE_AT)
    evaluator.handler({}, None)
    assert _fetch_items(order_row_id)["A"]["derived_status"] == "overdue"
    assert _fetch_milestone(order_row_id)["derived_status"] == "overdue"
    publisher.published.clear()

    # The underlying work completes at 2027-02-22T00:00:00Z and the milestone
    # is achieved.
    completion = datetime(2027, 2, 22, tzinfo=UTC)

    def complete(conn: Any) -> None:
        repository.update_order_item_states(
            conn, order_project_id=order_row_id, state="completed"
        )
        repository.update_milestone_achieved(
            conn, milestone_id=milestone_id, achieved_at=completion
        )

    db.transaction(complete, provider=deps.get_provider())

    clock.set(completion)
    evaluator.handler({}, None)

    item = _fetch_items(order_row_id)["A"]
    assert item["derived_status"] == "complete"
    assert item["actual_date"] == completion
    milestone = _fetch_milestone(order_row_id)
    assert milestone["state"] == "achieved"
    assert milestone["derived_status"] == "complete"
    assert milestone["actual_date"] == completion

    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(milestone_events) == 1
    assert (
        milestone_events[0]["data"]["event"]["milestone"]["derivedStatus"] == "complete"
    )
    assert not any(
        envelope["data"]["event"]["milestone"]["derivedStatus"] == "overdue"
        for envelope in milestone_events
    )


# --------------------------------------------------------------------------
# Live at-risk window: 0-day strict rule, 10-day window, reset to 0
# --------------------------------------------------------------------------


def test_evaluator__at_risk_window_change_drives_derived_status(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
    defaults: _FakeDefaults,
) -> None:
    """Spec scenarios "A forecast on or before the basis is not At-Risk at the
    0-day default", "A configured at-risk window marks a forecast within it
    At-Risk" and "Setting the at-risk window to 0 restores the strict rule":
    basis 2027-02-20 and forecast 2027-02-18 stay ``onTrack`` at window 0,
    become ``atRisk`` at a 10-day window and return to ``onTrack`` at 0."""
    clock.set(datetime(2027, 2, 12, tzinfo=UTC))
    # Accepted 2027-02-04 + 14-day lead time = forecast 2027-02-18;
    # committed 2027-02-20 is the SLA basis.
    order_client.orders[ORDER_ID] = _order(
        creation="2027-02-04T00:00:00Z",
        requested="2027-03-31T00:00:00Z",
        expected="2027-02-20T00:00:00Z",
    )
    with use_correlation("corr-eval-3"):
        projection.ensure_project(ORDER_ID)
    order = _fetch_order()
    order_row_id = str(order["id"])
    forecast = datetime(2027, 2, 18, tzinfo=UTC)
    assert _fetch_items(order_row_id)["A"]["computed_forecast_date"] == forecast
    assert _fetch_items(order_row_id)["A"]["derived_status"] == "onTrack"
    assert _fetch_milestone(order_row_id)["derived_status"] == "onTrack"
    publisher.published.clear()

    # Window 0 keeps the forecast onTrack and publishes nothing (pure diff).
    evaluator.handler({}, None)
    assert _fetch_items(order_row_id)["A"]["derived_status"] == "onTrack"
    assert _fetch_milestone(order_row_id)["derived_status"] == "onTrack"
    assert publisher.published == []

    # A 10-day window marks the forecast within it At-Risk.
    defaults.window = 10
    evaluator.handler({}, None)
    assert _fetch_items(order_row_id)["A"]["derived_status"] == "atRisk"
    milestone = _fetch_milestone(order_row_id)
    assert milestone["derived_status"] == "atRisk"
    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(milestone_events) == 1
    assert milestone_events[0]["subject"] == str(milestone["id"])
    assert (
        milestone_events[0]["data"]["event"]["milestone"]["derivedStatus"] == "atRisk"
    )

    # Resetting the window to 0 restores the strict rule.
    publisher.published.clear()
    defaults.window = 0
    evaluator.handler({}, None)
    assert _fetch_items(order_row_id)["A"]["derived_status"] == "onTrack"
    assert _fetch_milestone(order_row_id)["derived_status"] == "onTrack"
    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(milestone_events) == 1
    assert (
        milestone_events[0]["data"]["event"]["milestone"]["derivedStatus"] == "onTrack"
    )


# --------------------------------------------------------------------------
# Lazy backfill of a legacy order with a NULL snapshot
# --------------------------------------------------------------------------


def test_evaluator__legacy_order_with_null_snapshot_backfills_from_created_at(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
) -> None:
    """Design › Outbox, DynamoDB and consistency: a legacy (pre-migration)
    order with NULL snapshot columns is backfilled by the evaluator —
    ``acceptance_date`` from ``created_at``, ``lead_time_days`` from the
    current default, ``product_dependencies`` ``[]`` — then evaluated."""
    project_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000461"))
    site_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000462"))
    order_row_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000463"))
    item_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000464"))
    milestone_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000465"))
    created_at = datetime(2027, 1, 15, 10, 0, tzinfo=UTC)
    requested = datetime(2027, 3, 31, tzinfo=UTC)
    fallback_basis = datetime(2027, 1, 29, tzinfo=UTC)
    clock.set(datetime(2027, 1, 16, tzinfo=UTC))

    # A legacy row: no snapshot / four-date columns, created_at populated.
    dsql.seed(
        "project_customer_project",
        [
            {
                "id": project_id,
                "customer_external_id": "c-1",
                "name": "Acme",
                "description": None,
                "state": "active",
                "source": "orderFeed",
                "created_at": created_at,
                "updated_at": created_at,
            }
        ],
    )
    dsql.seed(
        "project_site",
        [
            {
                "id": site_id,
                "customer_project_id": project_id,
                "site_code": "site-a",
                "site_name": "Site A",
                "place_ref": {"code": "site-a"},
                "rolled_up_status": "pending",
                "created_at": created_at,
                "updated_at": created_at,
            }
        ],
    )
    dsql.seed(
        "project_order",
        [
            {
                "id": order_row_id,
                "customer_project_id": project_id,
                "order_id": ORDER_ID,
                "order_state": "inProgress",
                "requested_completion_date": requested,
                "created_at": created_at,
                "updated_at": created_at,
            }
        ],
    )
    dsql.seed(
        "project_order_site",
        [{"order_project_id": order_row_id, "site_id": site_id}],
    )
    dsql.seed(
        "project_order_item",
        [
            {
                "id": item_id,
                "order_project_id": order_row_id,
                "order_item_id": "A",
                "state": "inProgress",
                "jeopardy": False,
                "jeopardy_reason": None,
                "created_at": created_at,
                "updated_at": created_at,
            }
        ],
    )
    dsql.seed(
        "project_milestone",
        [
            {
                "id": milestone_id,
                "customer_project_id": project_id,
                "order_project_id": order_row_id,
                "name": "Order completion",
                "due_date": requested,
                "state": "pending",
                "jeopardy": False,
                "jeopardy_reason": None,
                "achieved_at": None,
                "requested_date": requested,
                "created_at": created_at,
                "updated_at": created_at,
            }
        ],
    )
    # No product-order read: the evaluator uses the stored projection rows.
    order_client.fail_with = RuntimeError("the evaluator must not read orders")

    evaluator.handler({}, None)

    order = _fetch_order()
    assert order["acceptance_date"] == created_at
    assert order["lead_time_days"] == 14
    assert order["product_dependencies"] == []
    assert order["expected_completion_date"] is None

    item = _fetch_items(order_row_id)["A"]
    assert item["requested_date"] == requested
    assert item["computed_forecast_date"] == fallback_basis
    assert item["sla_basis_date"] == fallback_basis
    assert item["sla_basis_source"] == "leadTimeFallback"
    assert item["derived_status"] == "onTrack"

    milestone = _fetch_milestone(order_row_id)
    assert milestone["computed_forecast_date"] == fallback_basis
    assert milestone["sla_basis_date"] == fallback_basis
    assert milestone["sla_basis_source"] == "leadTimeFallback"
    assert milestone["derived_status"] == "onTrack"

    site = _fetch_site(project_id, "site-a")
    assert site["site_lead_time_days"] == 14
    assert site["computed_forecast_date"] == fallback_basis
    assert site["sla_basis_date"] == fallback_basis
    assert site["sla_basis_source"] == "leadTimeFallback"
    assert site["derived_status"] == "onTrack"

    # The backfill run converges: a second pass publishes nothing.
    publisher.published.clear()
    evaluator.handler({}, None)
    assert publisher.published == []


# --------------------------------------------------------------------------
# Final-state orders are skipped; a failing order is absorbed
# --------------------------------------------------------------------------


def _mark_order_state(order_id: str, state: str) -> None:
    def work(conn: Any) -> None:
        order = repository.get_order_by_order_id(conn, order_id)
        assert order is not None
        repository.update_order_state(
            conn,
            order_project_id=str(order["id"]),
            order_state=state,
            requested_completion_date=order.get("requested_completion_date"),
        )

    db.transaction(work, provider=deps.get_provider())


def _set_item_jeopardy(
    order_row_id: str, order_item_id: str, *, jeopardy: bool
) -> None:
    def work(conn: Any) -> None:
        updated = repository.set_order_item_jeopardy(
            conn,
            order_project_id=order_row_id,
            order_item_id=order_item_id,
            jeopardy=jeopardy,
            reason="order item A in jeopardy" if jeopardy else None,
        )
        assert updated

    db.transaction(work, provider=deps.get_provider())


def test_evaluator__complete_cancelled_rejected_orders_are_skipped(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
    metrics: _RecordingMetrics,
) -> None:
    """SV-ADV-2 / design › Workflows: complete, failed, partial, cancelled and
    rejected orders are never evaluated (they never transition further)."""
    clock.set(BEFORE_BASIS)
    order_client.orders[ORDER_ID] = _committed_order(
        ORDER_ID, sites=(("site-a", "Site A"),)
    )
    order_client.orders[SECOND_ORDER_ID] = _committed_order(
        SECOND_ORDER_ID, sites=(("site-b", "Site B"),)
    )
    order_client.orders[THIRD_ORDER_ID] = _committed_order(
        THIRD_ORDER_ID, sites=(("site-c", "Site C"),)
    )
    order_client.orders[FOURTH_ORDER_ID] = _committed_order(
        FOURTH_ORDER_ID, sites=(("site-d", "Site D"),)
    )
    with use_correlation("corr-eval-5"):
        projection.ensure_project(ORDER_ID)
        projection.ensure_project(SECOND_ORDER_ID)
        projection.ensure_project(THIRD_ORDER_ID)
        projection.ensure_project(FOURTH_ORDER_ID)

    _mark_order_state(SECOND_ORDER_ID, "completed")
    _mark_order_state(THIRD_ORDER_ID, "cancelled")
    _mark_order_state(FOURTH_ORDER_ID, "rejected")
    publisher.published.clear()
    metrics.records.clear()

    clock.set(OVERDUE_AT)
    result = evaluator.handler({}, None)

    assert result["ordersEvaluated"] == 1
    assert metrics.count("ProjectEvaluatorOrders") == 1

    active = _fetch_order(ORDER_ID)
    assert _fetch_items(str(active["id"]))["A"]["derived_status"] == "overdue"
    assert _fetch_milestone(str(active["id"]))["derived_status"] == "overdue"

    # The final-state orders were not touched (still their ensure-time onTrack).
    for skipped_id in (SECOND_ORDER_ID, THIRD_ORDER_ID, FOURTH_ORDER_ID):
        skipped = _fetch_order(skipped_id)
        row_id = str(skipped["id"])
        assert _fetch_items(row_id)["A"]["derived_status"] == "onTrack"
        assert _fetch_milestone(row_id)["derived_status"] == "onTrack"
        assert skipped["acceptance_date"] is not None

    assert all(envelope.get("orderid") == ORDER_ID for envelope in publisher.published)


def test_evaluator__failing_order_is_absorbed_and_the_pass_continues(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
    metrics: _RecordingMetrics,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Design › Workflows: an evaluation error for one order is absorbed; the
    other orders are still evaluated and the next pass converges."""
    clock.set(BEFORE_BASIS)
    order_client.orders[ORDER_ID] = _committed_order(
        ORDER_ID, sites=(("site-a", "Site A"),)
    )
    order_client.orders[SECOND_ORDER_ID] = _committed_order(
        SECOND_ORDER_ID, sites=(("site-b", "Site B"),)
    )
    with use_correlation("corr-eval-6"):
        projection.ensure_project(ORDER_ID)
        projection.ensure_project(SECOND_ORDER_ID)
    publisher.published.clear()
    metrics.records.clear()

    original = projection.recompute_order

    def fail_for_second(conn: Any, order: dict[str, Any], **kwargs: Any) -> list[Any]:
        if order["order_id"] == SECOND_ORDER_ID:
            raise RuntimeError("DSQL unavailable")
        return original(conn, order, **kwargs)

    monkeypatch.setattr(projection, "recompute_order", fail_for_second)

    clock.set(OVERDUE_AT)
    result = evaluator.handler({}, None)

    assert result["ordersEvaluated"] == 1
    assert result["failedOrders"] == 1
    assert metrics.count("ProjectEvaluatorOrders") == 1

    first = _fetch_order(ORDER_ID)
    second = _fetch_order(SECOND_ORDER_ID)
    assert _fetch_items(str(first["id"]))["A"]["derived_status"] == "overdue"
    assert _fetch_milestone(str(first["id"]))["derived_status"] == "overdue"
    # The failing order rolled back: it is unchanged and announced nothing.
    assert _fetch_items(str(second["id"]))["A"]["derived_status"] == "onTrack"
    assert _fetch_milestone(str(second["id"]))["derived_status"] == "onTrack"
    assert all(envelope.get("orderid") == ORDER_ID for envelope in publisher.published)


def test_evaluator__milestone_jeopardy_rolls_up_from_items(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
) -> None:
    """Design › Workflows: the evaluator rolls the milestone jeopardy up from
    its order items' rows; a jeopardy-only change writes one milestone event."""
    clock.set(BEFORE_BASIS)
    order_client.orders[ORDER_ID] = _committed_order()
    with use_correlation("corr-eval-j1"):
        projection.ensure_project(ORDER_ID)
    order = _fetch_order()
    order_row_id = str(order["id"])
    assert _fetch_milestone(order_row_id)["jeopardy"] is False
    publisher.published.clear()

    _set_item_jeopardy(order_row_id, "A", jeopardy=True)
    evaluator.handler({}, None)

    milestone = _fetch_milestone(order_row_id)
    assert milestone["jeopardy"] is True
    assert milestone["jeopardy_reason"] == "order item A in jeopardy"
    # Dates and derived status are unchanged, so the roll-up is the only
    # transition event of this pass (exactly one per transition).
    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(milestone_events) == 1
    assert milestone_events[0]["subject"] == str(milestone["id"])
    body = milestone_events[0]["data"]["event"]["milestone"]
    assert body["jeopardy"] is True
    assert body["derivedStatus"] == "onTrack"

    # A repeated pass changes nothing and publishes nothing.
    publisher.published.clear()
    evaluator.handler({}, None)
    assert publisher.published == []


def test_evaluator__jeopardy_flip_with_status_transition_emits_one_milestone_event(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
) -> None:
    """One milestone event per transition even when the jeopardy roll-up and
    the derived status flip in the same pass (no duplicate announcement)."""
    clock.set(BEFORE_BASIS)
    order_client.orders[ORDER_ID] = _committed_order()
    with use_correlation("corr-eval-j2"):
        projection.ensure_project(ORDER_ID)
    order = _fetch_order()
    order_row_id = str(order["id"])
    assert _fetch_milestone(order_row_id)["jeopardy"] is False
    _set_item_jeopardy(order_row_id, "A", jeopardy=True)
    publisher.published.clear()

    clock.set(OVERDUE_AT)
    evaluator.handler({}, None)

    milestone = _fetch_milestone(order_row_id)
    assert milestone["jeopardy"] is True
    assert milestone["derived_status"] == "overdue"
    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(milestone_events) == 1
    body = milestone_events[0]["data"]["event"]["milestone"]
    assert body["jeopardy"] is True
    assert body["derivedStatus"] == "overdue"


def test_evaluate_order_skips_a_missing_or_final_state_order(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
) -> None:
    """Design › Workflows: an order missing from the projection or already in
    a final state evaluates to nothing (no writes, no events)."""
    clock.set(BEFORE_BASIS)
    order_client.orders[THIRD_ORDER_ID] = _committed_order(
        THIRD_ORDER_ID, sites=(("site-c", "Site C"),)
    )
    with use_correlation("corr-eval-skip"):
        projection.ensure_project(THIRD_ORDER_ID)
    _mark_order_state(THIRD_ORDER_ID, "cancelled")
    publisher.published.clear()

    missing = evaluator.evaluate_order(
        "a1b2c3d4-0000-4000-8000-000000000499",
        now=OVERDUE_AT,
        at_risk_window_days=0,
        default_lead_time_days=14,
    )
    assert missing.rows == ()
    assert missing.derived_status_transitions == 0

    final = evaluator.evaluate_order(
        THIRD_ORDER_ID,
        now=OVERDUE_AT,
        at_risk_window_days=0,
        default_lead_time_days=14,
    )
    assert final.rows == ()
    assert final.derived_status_transitions == 0
    assert publisher.published == []


# --------------------------------------------------------------------------
# Keyset pagination over the active orders (page size, id cursor)
# --------------------------------------------------------------------------


def test_evaluator__active_orders_are_walked_with_keyset_pagination(
    order_client: Any,
    dsql: Any,
    publisher: Any,
    clock: _Clock,
    metrics: _RecordingMetrics,
    monkeypatch: pytest.MonkeyPatch,
    string_keyset: None,
) -> None:
    """Design › Workflows: the evaluator iterates non-final orders ordered by
    ``id`` with keyset pagination (page 100 in production; 2 here)."""
    monkeypatch.setattr(evaluator, "EVALUATOR_PAGE_SIZE", 2)
    clock.set(BEFORE_BASIS)
    order_client.orders[ORDER_ID] = _committed_order(
        ORDER_ID, sites=(("site-a", "Site A"),)
    )
    order_client.orders[SECOND_ORDER_ID] = _committed_order(
        SECOND_ORDER_ID, sites=(("site-b", "Site B"),)
    )
    order_client.orders[THIRD_ORDER_ID] = _committed_order(
        THIRD_ORDER_ID, sites=(("site-c", "Site C"),)
    )
    with use_correlation("corr-eval-7"):
        projection.ensure_project(ORDER_ID)
        projection.ensure_project(SECOND_ORDER_ID)
        projection.ensure_project(THIRD_ORDER_ID)
    publisher.published.clear()
    metrics.records.clear()

    clock.set(OVERDUE_AT)
    result = evaluator.handler({}, None)

    assert result["ordersEvaluated"] == 3
    assert metrics.count("ProjectEvaluatorOrders") == 3
    for order_id in (ORDER_ID, SECOND_ORDER_ID, THIRD_ORDER_ID):
        order = _fetch_order(order_id)
        row_id = str(order["id"])
        assert _fetch_items(row_id)["A"]["derived_status"] == "overdue"
        assert _fetch_milestone(row_id)["derived_status"] == "overdue"

    listing_queries = [
        sql
        for sql, _params in dsql.executed
        if sql.startswith("SELECT id, order_id FROM project_order ")
    ]
    assert len(listing_queries) == 2
    assert "id > %s" in listing_queries[1]
