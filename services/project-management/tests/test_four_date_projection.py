"""Unit tests for the four-date/dependency-driven projection changes
(add-four-date-model, task 4.4).

Covers the project-management spec scenarios "An accepted order populates the
four dates on the site service and milestone", "Independent products use the
platform default lead time", "A dependent product extends the site lead time",
"A committed date replaces the fallback basis for the site", "A late completion
recomputes downstream forecasts", "An unrelated product's forecast is unchanged
by another's slippage", "An early completion recomputes downstream forecasts
earlier", "A cancelled order shows Cancelled and never derives Overdue or
At-Risk", and the unchanged-recomputation event rule.

Deterministic clock and scheduling defaults are injected through the seams the
delivered code exposes (``projection._now`` and the shared
``scheduling_config`` reader); no sleeps and no AWS.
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

from project_management import deps, projection, repository

ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000441"
SECOND_ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000442"

ACCEPTED = datetime(2027, 1, 15, tzinfo=UTC)
REQUESTED = datetime(2027, 3, 31, tzinfo=UTC)
FALLBACK_BASIS = datetime(2027, 1, 29, tzinfo=UTC)
DEPENDENT_BASIS = datetime(2027, 2, 12, tzinfo=UTC)
COMMITTED = datetime(2027, 2, 20, tzinfo=UTC)
EARLY_ACTUAL = datetime(2027, 1, 20, tzinfo=UTC)
EARLY_DEPENDENT_FORECAST = datetime(2027, 2, 3, tzinfo=UTC)
LATE_DEPENDENT_FORECAST = datetime(2027, 3, 6, tzinfo=UTC)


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
    return fixed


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


SITE_STATE_CHANGE = "galaxy.project-management.SiteStateChangeEvent"
MILESTONE_STATE_CHANGE = "galaxy.project-management.MilestoneStateChangeEvent"


# --------------------------------------------------------------------------
# Accepted order: four dates, SLA basis, forecast and derived status
# --------------------------------------------------------------------------


def test_accepted_order_populates_four_dates_on_site_service_and_milestone(
    order_client: Any, dsql: Any, publisher: Any
) -> None:
    order_client.orders[ORDER_ID] = _order()
    with use_correlation("corr-4-1"):
        projection.ensure_project(ORDER_ID)

    order = _fetch_order()
    assert order["acceptance_date"] == ACCEPTED
    assert order["lead_time_days"] == 14
    assert order["expected_completion_date"] is None
    assert order["product_dependencies"] == []
    order_row_id = str(order["id"])

    item = _fetch_items(order_row_id)["A"]
    assert item["requested_date"] == REQUESTED
    assert item["committed_date"] is None
    assert item["computed_forecast_date"] == FALLBACK_BASIS
    assert item["actual_date"] is None
    assert item["sla_basis_date"] == FALLBACK_BASIS
    assert item["sla_basis_source"] == "leadTimeFallback"
    assert item["derived_status"] == "onTrack"

    milestone = _fetch_milestone(order_row_id)
    assert milestone["due_date"] == REQUESTED
    assert milestone["requested_date"] == REQUESTED
    assert milestone["committed_date"] is None
    assert milestone["computed_forecast_date"] == FALLBACK_BASIS
    assert milestone["actual_date"] is None
    assert milestone["sla_basis_date"] == FALLBACK_BASIS
    assert milestone["sla_basis_source"] == "leadTimeFallback"
    assert milestone["derived_status"] == "onTrack"

    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["requested_date"] == REQUESTED
    assert site["computed_forecast_date"] == FALLBACK_BASIS
    assert site["sla_basis_date"] == FALLBACK_BASIS
    assert site["sla_basis_source"] == "leadTimeFallback"
    assert site["site_lead_time_days"] == 14
    assert site["derived_status"] == "onTrack"

    # The accepted order announces the created project and the new milestone
    # only — the new site's initial population is not a transition.
    types = sorted(envelope["type"] for envelope in publisher.published)
    assert types == [
        "galaxy.project-management.CustomerProjectCreateEvent",
        MILESTONE_STATE_CHANGE,
    ]


def test_independent_products_use_default_site_lead_time(
    order_client: Any, dsql: Any, publisher: Any
) -> None:
    order_client.orders[ORDER_ID] = _order(items=(("A", []), ("B", [])))
    with use_correlation("corr-4-2"):
        projection.ensure_project(ORDER_ID)

    order = _fetch_order()
    order_row_id = str(order["id"])
    items = _fetch_items(order_row_id)
    assert items["A"]["computed_forecast_date"] == FALLBACK_BASIS
    assert items["B"]["computed_forecast_date"] == FALLBACK_BASIS

    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["site_lead_time_days"] == 14
    assert site["sla_basis_date"] == FALLBACK_BASIS
    assert site["sla_basis_source"] == "leadTimeFallback"
    assert site["computed_forecast_date"] == FALLBACK_BASIS

    milestone = _fetch_milestone(order_row_id)
    assert milestone["sla_basis_date"] == FALLBACK_BASIS
    assert milestone["sla_basis_source"] == "leadTimeFallback"


def test_dependent_product_extends_site_lead_time(
    order_client: Any, dsql: Any, publisher: Any
) -> None:
    order_client.orders[ORDER_ID] = _order(
        items=(("A", []), ("B", [{"id": "A", "relationshipType": "reliesOn"}]))
    )
    with use_correlation("corr-4-3"):
        projection.ensure_project(ORDER_ID)

    order = _fetch_order()
    order_row_id = str(order["id"])
    assert order["product_dependencies"] == [
        {
            "itemId": "B",
            "dependsOnItemId": "A",
            "relationshipType": "reliesOn",
        }
    ]
    items = _fetch_items(order_row_id)
    assert items["A"]["computed_forecast_date"] == FALLBACK_BASIS
    assert items["A"]["derived_status"] == "onTrack"
    # The dependent product forecasts after its prerequisite (2027-01-29 + 14).
    assert items["B"]["computed_forecast_date"] == DEPENDENT_BASIS
    # A site service's fallback basis is the product's resolved lead time (the
    # platform default 14) — the SLA fallback carries no dependency chain.
    assert items["B"]["sla_basis_date"] == FALLBACK_BASIS
    assert items["B"]["sla_basis_source"] == "leadTimeFallback"
    assert items["B"]["derived_status"] == "atRisk"

    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["site_lead_time_days"] == 28
    assert site["sla_basis_date"] == DEPENDENT_BASIS
    assert site["sla_basis_source"] == "leadTimeFallback"
    assert site["computed_forecast_date"] == DEPENDENT_BASIS
    assert site["derived_status"] == "atRisk"

    milestone = _fetch_milestone(order_row_id)
    assert milestone["sla_basis_date"] == DEPENDENT_BASIS
    assert milestone["sla_basis_source"] == "leadTimeFallback"
    assert milestone["computed_forecast_date"] == DEPENDENT_BASIS
    assert milestone["derived_status"] == "onTrack"


# --------------------------------------------------------------------------
# Committed date / requested refresh / snapshot refresh
# --------------------------------------------------------------------------


def test_committed_date_replaces_fallback_basis(
    order_client: Any, dsql: Any, publisher: Any, clock: _Clock
) -> None:
    clock.set(datetime(2027, 1, 30, tzinfo=UTC))
    order_client.orders[ORDER_ID] = _order()
    with use_correlation("corr-4-4"):
        projection.ensure_project(ORDER_ID)
    # Before the committed date the fallback basis (2027-01-29) has passed.
    order_row_id = str(_fetch_order()["id"])
    assert _fetch_items(order_row_id)["A"]["sla_basis_source"] == "leadTimeFallback"
    assert _fetch_items(order_row_id)["A"]["derived_status"] == "overdue"
    publisher.published.clear()

    order_client.orders[ORDER_ID] = _order(expected="2027-02-20T00:00:00Z")
    with use_correlation("corr-committed"):
        rows = projection.refresh_order_dates(ORDER_ID)
    assert len(rows) == 2

    order = _fetch_order()
    order_row_id = str(order["id"])
    assert order["requested_completion_date"] == REQUESTED
    assert order["expected_completion_date"] == COMMITTED

    item = _fetch_items(order_row_id)["A"]
    assert item["committed_date"] == COMMITTED
    assert item["sla_basis_date"] == COMMITTED
    assert item["sla_basis_source"] == "committed"
    assert item["computed_forecast_date"] == FALLBACK_BASIS
    assert item["derived_status"] == "onTrack"

    milestone = _fetch_milestone(order_row_id)
    assert milestone["committed_date"] == COMMITTED
    assert milestone["sla_basis_date"] == COMMITTED
    assert milestone["sla_basis_source"] == "committed"
    assert milestone["computed_forecast_date"] == FALLBACK_BASIS
    assert milestone["derived_status"] == "onTrack"

    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["committed_date"] == COMMITTED
    assert site["sla_basis_date"] == COMMITTED
    assert site["sla_basis_source"] == "committed"
    assert site["derived_status"] == "onTrack"

    site_events = _by_type(publisher.published, SITE_STATE_CHANGE)
    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(site_events) == 1
    assert len(milestone_events) == 1

    site_event = site_events[0]
    assert site_event["subject"] == str(site["id"])
    assert site_event["orderid"] == ORDER_ID
    assert site_event["correlationid"] == "corr-committed"
    site_body = site_event["data"]["event"]["site"]
    assert site_body["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert site_body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert site_body["slaBasisSource"] == "committed"
    assert site_body["derivedStatus"] == "onTrack"

    milestone_event = milestone_events[0]
    assert milestone_event["subject"] == str(milestone["id"])
    assert milestone_event["orderid"] == ORDER_ID
    assert milestone_event["correlationid"] == "corr-committed"
    milestone_body = milestone_event["data"]["event"]["milestone"]
    assert milestone_body["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert milestone_body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert milestone_body["slaBasisSource"] == "committed"


def test_refresh_order_dates_refreshes_requested_committed_and_snapshot(
    order_client: Any, dsql: Any, publisher: Any, clock: _Clock
) -> None:
    clock.set(datetime(2027, 1, 30, tzinfo=UTC))
    order_client.orders[ORDER_ID] = _order(items=(("A", []), ("B", [])))
    with use_correlation("corr-4-5"):
        projection.ensure_project(ORDER_ID)
    publisher.published.clear()

    order_client.orders[ORDER_ID] = _order(
        requested="2027-04-30T00:00:00Z",
        expected="2027-02-20T00:00:00Z",
        items=(("A", []), ("B", [{"id": "A", "relationshipType": "reliesOn"}])),
    )
    with use_correlation("corr-refresh"):
        rows = projection.refresh_order_dates(ORDER_ID)
    assert rows

    order = _fetch_order()
    order_row_id = str(order["id"])
    assert order["requested_completion_date"] == datetime(2027, 4, 30, tzinfo=UTC)
    assert order["expected_completion_date"] == COMMITTED
    assert order["product_dependencies"] == [
        {
            "itemId": "B",
            "dependsOnItemId": "A",
            "relationshipType": "reliesOn",
        }
    ]

    items = _fetch_items(order_row_id)
    for item in items.values():
        assert item["requested_date"] == datetime(2027, 4, 30, tzinfo=UTC)
        assert item["committed_date"] == COMMITTED
        assert item["sla_basis_date"] == COMMITTED
        assert item["sla_basis_source"] == "committed"
    assert items["A"]["computed_forecast_date"] == FALLBACK_BASIS
    # The refreshed dependency snapshot recomputes the dependent forecast.
    assert items["B"]["computed_forecast_date"] == DEPENDENT_BASIS

    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["requested_date"] == datetime(2027, 4, 30, tzinfo=UTC)
    assert site["committed_date"] == COMMITTED
    assert site["site_lead_time_days"] == 28
    assert site["sla_basis_date"] == COMMITTED
    assert site["sla_basis_source"] == "committed"
    assert site["computed_forecast_date"] == DEPENDENT_BASIS

    milestone = _fetch_milestone(order_row_id)
    assert milestone["requested_date"] == datetime(2027, 4, 30, tzinfo=UTC)
    assert milestone["committed_date"] == COMMITTED
    assert milestone["computed_forecast_date"] == DEPENDENT_BASIS
    assert milestone["sla_basis_date"] == COMMITTED
    assert milestone["sla_basis_source"] == "committed"

    assert len(_by_type(publisher.published, SITE_STATE_CHANGE)) == 1
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1


# --------------------------------------------------------------------------
# Completion recomputation (late / early / unrelated product)
# --------------------------------------------------------------------------


def _dependent_order() -> dict[str, Any]:
    return _order(
        items=(
            ("A", []),
            ("B", [{"id": "A", "relationshipType": "reliesOn"}]),
            ("C", []),
        )
    )


def test_late_completion_records_actual_date_and_recomputes_downstream_forecast(
    order_client: Any, dsql: Any, publisher: Any, clock: _Clock
) -> None:
    order_client.orders[ORDER_ID] = _dependent_order()
    with use_correlation("corr-4-6"):
        projection.ensure_project(ORDER_ID)
    order_row_id = str(_fetch_order()["id"])
    assert _fetch_items(order_row_id)["C"]["computed_forecast_date"] == FALLBACK_BASIS
    publisher.published.clear()

    clock.set(datetime(2027, 2, 21, tzinfo=UTC))
    with use_correlation("corr-late"):
        rows = projection.record_actual_date(ORDER_ID, "A", COMMITTED)
    assert rows

    items = _fetch_items(order_row_id)
    assert items["A"]["actual_date"] == COMMITTED
    assert items["A"]["computed_forecast_date"] == COMMITTED
    assert items["A"]["derived_status"] == "complete"
    assert items["B"]["computed_forecast_date"] == LATE_DEPENDENT_FORECAST
    # The independent product's forecast is unchanged by A's slippage.
    assert items["C"]["computed_forecast_date"] == FALLBACK_BASIS

    order = _fetch_order()
    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["computed_forecast_date"] == LATE_DEPENDENT_FORECAST
    milestone = _fetch_milestone(order_row_id)
    assert milestone["computed_forecast_date"] == LATE_DEPENDENT_FORECAST

    site_events = _by_type(publisher.published, SITE_STATE_CHANGE)
    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(site_events) == 1
    assert len(milestone_events) == 1
    assert site_events[0]["subject"] == str(site["id"])
    assert site_events[0]["correlationid"] == "corr-late"
    assert (
        site_events[0]["data"]["event"]["site"]["forecastDate"]
        == "2027-03-06T00:00:00+00:00"
    )
    assert milestone_events[0]["subject"] == str(milestone["id"])
    assert milestone_events[0]["correlationid"] == "corr-late"
    assert (
        milestone_events[0]["data"]["event"]["milestone"]["forecastDate"]
        == "2027-03-06T00:00:00+00:00"
    )


def test_early_completion_recomputes_downstream_forecast_earlier(
    order_client: Any, dsql: Any, publisher: Any, clock: _Clock
) -> None:
    order_client.orders[ORDER_ID] = _dependent_order()
    with use_correlation("corr-4-7"):
        projection.ensure_project(ORDER_ID)
    order_row_id = str(_fetch_order()["id"])
    publisher.published.clear()

    clock.set(datetime(2027, 1, 21, tzinfo=UTC))
    with use_correlation("corr-early"):
        rows = projection.record_actual_date(ORDER_ID, "A", EARLY_ACTUAL)
    assert rows

    items = _fetch_items(order_row_id)
    assert items["A"]["actual_date"] == EARLY_ACTUAL
    assert items["A"]["computed_forecast_date"] == EARLY_ACTUAL
    assert items["A"]["derived_status"] == "complete"
    assert items["B"]["computed_forecast_date"] == EARLY_DEPENDENT_FORECAST
    assert items["C"]["computed_forecast_date"] == FALLBACK_BASIS

    order = _fetch_order()
    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["computed_forecast_date"] == EARLY_DEPENDENT_FORECAST
    milestone = _fetch_milestone(order_row_id)
    assert milestone["computed_forecast_date"] == EARLY_DEPENDENT_FORECAST
    assert milestone["derived_status"] == "onTrack"

    assert len(_by_type(publisher.published, SITE_STATE_CHANGE)) == 1
    assert len(_by_type(publisher.published, MILESTONE_STATE_CHANGE)) == 1


def test_redelivered_completion_and_earlier_actual_do_not_change_or_publish(
    order_client: Any, dsql: Any, publisher: Any, clock: _Clock
) -> None:
    order_client.orders[ORDER_ID] = _dependent_order()
    with use_correlation("corr-4-8"):
        projection.ensure_project(ORDER_ID)
    order_row_id = str(_fetch_order()["id"])
    clock.set(datetime(2027, 2, 21, tzinfo=UTC))
    with use_correlation("corr-complete"):
        projection.record_actual_date(ORDER_ID, "A", COMMITTED)
    publisher.published.clear()

    # The same completion delivered again changes nothing and publishes nothing.
    with use_correlation("corr-replay"):
        rows = projection.record_actual_date(ORDER_ID, "A", COMMITTED)
    assert rows == []
    assert publisher.published == []

    # An earlier actual date never moves the recorded completion backwards.
    with use_correlation("corr-earlier"):
        rows = projection.record_actual_date(ORDER_ID, "A", EARLY_ACTUAL)
    assert rows == []
    assert publisher.published == []
    assert _fetch_items(order_row_id)["A"]["actual_date"] == COMMITTED


def test_record_actual_date_unknown_item_is_permanent_and_unlinked_order_transient(
    order_client: Any, dsql: Any, publisher: Any
) -> None:
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    order_client.orders[ORDER_ID] = _order()
    with use_correlation("corr-4-8b"):
        projection.ensure_project(ORDER_ID)
    publisher.published.clear()

    with pytest.raises(TmfApiError) as unknown_item:
        projection.record_actual_date(ORDER_ID, "oi-unknown", COMMITTED)
    assert unknown_item.value.kind is TmfErrorKind.NOT_FOUND

    missing_order = "a1b2c3d4-0000-4000-8000-000000000499"
    order_client.orders[missing_order] = _order(missing_order)
    with pytest.raises(TmfApiError) as unlinked:
        projection.record_actual_date(missing_order, "A", COMMITTED)
    assert unlinked.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert unlinked.value.reason == "OrderNotLinkedYet"
    assert publisher.published == []


# --------------------------------------------------------------------------
# Unchanged inputs publish nothing / lazy backfill / lead-time snapshot
# --------------------------------------------------------------------------


def test_unchanged_inputs_publish_nothing(
    order_client: Any, dsql: Any, publisher: Any
) -> None:
    order_client.orders[ORDER_ID] = _order()
    with use_correlation("corr-4-8"):
        projection.ensure_project(ORDER_ID)
    publisher.published.clear()

    with use_correlation("corr-unchanged-1"):
        rows = projection.refresh_order_dates(ORDER_ID)
    assert rows == []
    assert publisher.published == []

    with use_correlation("corr-unchanged-2"):
        rows = projection.refresh_order_dates(ORDER_ID)
    assert rows == []
    assert publisher.published == []


def test_lazy_backfill_acceptance_date_from_created_at_and_lead_time_default(
    order_client: Any, dsql: Any, publisher: Any
) -> None:
    project_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000441"))
    site_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000442"))
    order_row_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000443"))
    item_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000444"))
    milestone_id = str(uuid.UUID("b1b2c3d4-0000-4000-8000-000000000445"))
    created_at = datetime(2027, 1, 15, 10, 0, tzinfo=UTC)

    # A legacy (pre-migration) row: no snapshot columns, created_at populated.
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
                "requested_completion_date": REQUESTED,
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
                "due_date": REQUESTED,
                "state": "pending",
                "jeopardy": False,
                "jeopardy_reason": None,
                "achieved_at": None,
                "requested_date": REQUESTED,
                "created_at": created_at,
                "updated_at": created_at,
            }
        ],
    )
    order_client.orders[ORDER_ID] = make_order(
        ORDER_ID,
        places=[{"code": "site-a", "name": "Site A"}],
        items=[{"id": "A"}],
        requested_completion_date="2027-03-31T00:00:00+00:00",
    )

    with use_correlation("corr-legacy"):
        rows = projection.refresh_order_dates(ORDER_ID)
    assert rows

    order = _fetch_order()
    assert order["acceptance_date"] == created_at
    assert order["lead_time_days"] == 14
    assert order["product_dependencies"] == []
    assert order["expected_completion_date"] is None

    item = _fetch_items(order_row_id)["A"]
    assert item["requested_date"] == REQUESTED
    assert item["computed_forecast_date"] == FALLBACK_BASIS
    assert item["sla_basis_date"] == FALLBACK_BASIS
    assert item["sla_basis_source"] == "leadTimeFallback"
    assert item["derived_status"] == "onTrack"

    milestone = _fetch_milestone(order_row_id)
    assert milestone["computed_forecast_date"] == FALLBACK_BASIS
    assert milestone["sla_basis_date"] == FALLBACK_BASIS
    assert milestone["sla_basis_source"] == "leadTimeFallback"
    assert milestone["derived_status"] == "onTrack"

    site = _fetch_site(project_id, "site-a")
    assert site["site_lead_time_days"] == 14
    assert site["computed_forecast_date"] == FALLBACK_BASIS
    assert site["sla_basis_date"] == FALLBACK_BASIS
    assert site["sla_basis_source"] == "leadTimeFallback"
    assert site["derived_status"] == "onTrack"


def test_lead_time_configuration_change_does_not_alter_existing_order_and_applies_to_new_order(
    order_client: Any, dsql: Any, publisher: Any, defaults: _FakeDefaults
) -> None:
    order_client.orders[ORDER_ID] = _order()
    with use_correlation("corr-4-9"):
        projection.ensure_project(ORDER_ID)
    order_row_id = str(_fetch_order()["id"])
    assert _fetch_items(order_row_id)["A"]["computed_forecast_date"] == FALLBACK_BASIS

    # Operations changes the default lead time to 21 days with no deploy.
    defaults.lead = 21
    with use_correlation("corr-config-change"):
        projection.refresh_order_dates(ORDER_ID)
    order = _fetch_order()
    assert order["lead_time_days"] == 14  # snapshotted at ensure
    assert _fetch_items(order_row_id)["A"]["computed_forecast_date"] == FALLBACK_BASIS
    site = _fetch_site(str(order["customer_project_id"]), "site-a")
    assert site["sla_basis_date"] == FALLBACK_BASIS

    # A new order accepted on 2027-01-20 at a fresh site uses the new default:
    # 2027-01-20 + 21 days = 2027-02-10.
    order_client.orders[SECOND_ORDER_ID] = _order(
        SECOND_ORDER_ID,
        creation="2027-01-20T00:00:00Z",
        sites=(("site-b", "Site B"),),
    )
    with use_correlation("corr-4-10"):
        projection.ensure_project(SECOND_ORDER_ID)

    second_order = _fetch_order(SECOND_ORDER_ID)
    second_row_id = str(second_order["id"])
    assert second_order["lead_time_days"] == 21
    new_basis = datetime(2027, 2, 10, tzinfo=UTC)
    assert _fetch_items(second_row_id)["A"]["computed_forecast_date"] == new_basis
    assert _fetch_items(second_row_id)["A"]["sla_basis_date"] == new_basis
    site_b = _fetch_site(str(second_order["customer_project_id"]), "site-b")
    assert site_b["site_lead_time_days"] == 21
    assert site_b["sla_basis_date"] == new_basis
    assert site_b["sla_basis_source"] == "leadTimeFallback"


# --------------------------------------------------------------------------
# Cancellation: cancels once, then never derives Overdue/At-Risk or announces
# --------------------------------------------------------------------------


def test_cancelled_order_derives_cancelled_and_announces_once_then_never(
    order_client: Any, dsql: Any, publisher: Any, clock: _Clock
) -> None:
    order_client.orders[ORDER_ID] = _order(
        items=(("A", []), ("B", [{"id": "A", "relationshipType": "reliesOn"}])),
        sites=(("site-a", "Site A"), ("site-b", "Site B")),
        expected="2027-02-20T00:00:00Z",
    )
    with use_correlation("corr-4-11"):
        projection.ensure_project(ORDER_ID)
    order = _fetch_order()
    order_row_id = str(order["id"])
    publisher.published.clear()

    # Past the committed SLA basis (2027-02-20): a cancellation still derives
    # cancelled, never overdue or atRisk.
    clock.set(datetime(2027, 3, 1, tzinfo=UTC))
    order_client.orders[ORDER_ID] = _order(
        state="cancelled",
        items=(("A", []), ("B", [{"id": "A", "relationshipType": "reliesOn"}])),
        sites=(("site-a", "Site A"), ("site-b", "Site B")),
        expected="2027-02-20T00:00:00Z",
    )
    with use_correlation("corr-cancel"):
        rows = projection.refresh_rollup(ORDER_ID)
    assert rows

    cancelled_order = _fetch_order()
    assert cancelled_order["order_state"] == "cancelled"
    items = _fetch_items(order_row_id)
    assert all(item["state"] == "cancelled" for item in items.values())
    assert all(item["derived_status"] == "cancelled" for item in items.values())

    sites = {
        site_code: _fetch_site(str(order["customer_project_id"]), site_code)
        for site_code in ("site-a", "site-b")
    }
    for site in sites.values():
        assert site["derived_status"] == "cancelled"
        assert site["rolled_up_status"] == "cancelled"
    milestone = _fetch_milestone(order_row_id)
    assert milestone["state"] == "pending"
    assert milestone["derived_status"] == "cancelled"

    site_events = _by_type(publisher.published, SITE_STATE_CHANGE)
    milestone_events = _by_type(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(site_events) == 2  # one per affected site
    assert {event["subject"] for event in site_events} == {
        str(site["id"]) for site in sites.values()
    }
    assert all(event["correlationid"] == "corr-cancel" for event in site_events)
    assert all(
        event["data"]["event"]["site"]["derivedStatus"] == "cancelled"
        for event in site_events
    )
    assert len(milestone_events) == 1
    assert milestone_events[0]["subject"] == str(milestone["id"])
    assert (
        milestone_events[0]["data"]["event"]["milestone"]["derivedStatus"]
        == "cancelled"
    )

    # A later evaluation (past the basis date) changes nothing and publishes
    # nothing: cancellation is announced once and then never again.
    publisher.published.clear()
    clock.set(datetime(2027, 4, 1, tzinfo=UTC))
    with use_correlation("corr-cancel-again"):
        rows_again = projection.refresh_rollup(ORDER_ID)
    assert rows_again == []
    assert publisher.published == []
    assert all(
        item["derived_status"] == "cancelled"
        for item in _fetch_items(order_row_id).values()
    )
    assert _fetch_milestone(order_row_id)["derived_status"] == "cancelled"
    for site in (
        _fetch_site(str(order["customer_project_id"]), code)
        for code in ("site-a", "site-b")
    ):
        assert site["derived_status"] == "cancelled"
