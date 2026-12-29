"""Unit tests for the event-fed projection (tasks 6.1/6.3) against fake order
clients and the in-memory fake executor — the spec scenarios "Accepted order
creates project with sites and milestone", "Second order joins the existing
project and site", "Redelivered event does not duplicate project data",
"A new order joins the project", "Cancellation is reflected in the roll-up",
"Milestone is achieved when all items complete", "Downstream unavailability
does not affect order acceptance", "Jeopardy propagates to the milestone",
"Jeopardy clears on recovery" and the malformed-payload rejection."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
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
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import deps, domain, projection, repository

ORDER_ID = str(uuid.uuid4())
SECOND_ORDER_ID = str(uuid.uuid4())


class _ShippedDefaults:
    """The shipped scheduling defaults (14 days, window 0) via the reader seam."""

    def get(self) -> SchedulingDefaults:
        return parse_scheduling_defaults(
            json.dumps({"defaultLeadTimeDays": 14, "atRiskWindowDays": 0})
        )


@pytest.fixture(autouse=True)
def _scheduling_defaults() -> Iterator[None]:
    # Inject the shipped defaults so ensure_project never reaches real SSM.
    set_scheduling_defaults_reader(_ShippedDefaults())
    yield
    reset_scheduling_defaults_reader()


def _order_resource(order_id: str = ORDER_ID, **kwargs: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "places": [
            {"@type": "GeographicSite", "code": "site-a", "name": "Site A"},
            {"@type": "GeographicSite", "code": "site-b", "name": "Site B"},
        ],
        "items": [{"id": "oi-1"}, {"id": "oi-2"}],
    }
    defaults.update(kwargs)
    return make_order(order_id, **defaults)


@pytest.fixture
def orders(order_client: Any) -> Any:
    order_client.orders[ORDER_ID] = _order_resource()
    return order_client


def _tables(dsql: Any) -> dict[str, list[dict[str, Any]]]:
    return dsql.tables


# --------------------------------------------------------------------------
# Flow 1 — ensure_project
# --------------------------------------------------------------------------


def test_accepted_order_creates_project_with_sites_and_milestone(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: the accepted order creates the project with both
    sites, the order link and one milestone with the requested completion
    date."""
    with use_correlation("corr-1"):
        projection.ensure_project(ORDER_ID)

    projects = _tables(dsql)["project_customer_project"]
    assert len(projects) == 1
    assert projects[0]["customer_external_id"] == "c-1"
    assert projects[0]["source"] == "orderFeed"

    sites = _tables(dsql)["project_site"]
    assert {site["site_code"] for site in sites} == {"site-a", "site-b"}

    order_rows = _tables(dsql)["project_order"]
    assert len(order_rows) == 1
    assert order_rows[0]["order_id"] == ORDER_ID
    assert order_rows[0]["order_state"] == "acknowledged"

    items = _tables(dsql)["project_order_item"]
    assert {item["order_item_id"] for item in items} == {"oi-1", "oi-2"}
    assert all(item["state"] == "acknowledged" for item in items)

    milestones = _tables(dsql)["project_milestone"]
    assert len(milestones) == 1
    assert milestones[0]["state"] == "pending"
    assert str(milestones[0]["due_date"]).startswith("2027-03-31")

    # The order↔site mappings cover both sites.
    links = _tables(dsql)["project_order_site"]
    assert len(links) == 2

    # Exactly the two order-fed events, published post-commit.
    assert len(publisher.published) == 2
    types = {envelope["type"] for envelope in publisher.published}
    assert types == {
        "galaxy.project-management.CustomerProjectCreateEvent",
        "galaxy.project-management.MilestoneStateChangeEvent",
    }
    create_event = next(
        e
        for e in publisher.published
        if e["type"] == "galaxy.project-management.CustomerProjectCreateEvent"
    )
    assert create_event["orderid"] == ORDER_ID
    assert create_event["subject"] == projects[0]["id"]
    # The outbox rows are marked published.
    assert all(row["published_at"] is not None for row in dsql.tables["project_outbox"])


def test_second_order_joins_the_existing_project_and_site(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: a second order for the same customer naming the
    same site joins — no duplicate project or site."""
    orders.orders[SECOND_ORDER_ID] = _order_resource(
        SECOND_ORDER_ID,
        places=[{"@type": "GeographicSite", "code": "site-a", "name": "Site A"}],
        items=[{"id": "oi-3"}],
    )
    with use_correlation("corr-2"):
        projection.ensure_project(ORDER_ID)
        publisher.published.clear()
        projection.ensure_project(SECOND_ORDER_ID)

    assert len(_tables(dsql)["project_customer_project"]) == 1
    assert len(_tables(dsql)["project_site"]) == 2  # site-a + site-b, no duplicate
    assert len(_tables(dsql)["project_order"]) == 2
    # The second order's event: no project-create event (the project exists).
    types = {envelope["type"] for envelope in publisher.published}
    assert types == {"galaxy.project-management.MilestoneStateChangeEvent"}


def test_redelivered_event_does_not_duplicate_project_data(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: the same event delivered again changes nothing."""
    with use_correlation("corr-3"):
        projection.ensure_project(ORDER_ID)
    before = {
        table: [dict(row) for row in rows]
        for table, rows in _tables(dsql).items()
        if table != "project_outbox"
    }
    publisher.published.clear()

    with use_correlation("corr-4"):
        rows = projection.ensure_project(ORDER_ID)

    after = {
        table: [dict(row) for row in rows_]
        for table, rows_ in _tables(dsql).items()
        if table != "project_outbox"
    }
    # No new project/site/order/item/milestone rows; no new events (the
    # find-or-create observed the committed state).
    assert rows == []
    assert publisher.published == []
    for table, before_rows in before.items():
        assert len(after[table]) == len(before_rows)


def test_downstream_unavailability_raises_transient(
    order_client: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: a downstream outage raises (→ redelivery → DLQ);
    order acceptance is unaffected because feeding is asynchronous."""
    order_client.fail_with = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
    )
    with pytest.raises(TmfApiError) as excinfo:
        projection.ensure_project(ORDER_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(excinfo.value)
    # Nothing was written.
    assert "project_customer_project" not in dsql.tables


def test_unresolvable_customer_is_transient(order_client: Any, dsql: Any) -> None:
    """An order with no customer relatedParty is a transient failure."""
    order_client.orders[ORDER_ID] = {
        "id": ORDER_ID,
        "state": "acknowledged",
        "relatedParty": [],
    }
    with pytest.raises(TmfApiError) as excinfo:
        projection.ensure_project(ORDER_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(excinfo.value)


def test_customer_is_resolved_through_party_account(
    orders: Any, dsql: Any, party_client: Any
) -> None:
    """D12: the project's customer is the resolved Customer's canonical
    externalId + name — never the order's raw relatedParty reference (an
    unvalidated external id)."""
    party_client.resolved["party-acme"] = ("customer-a", "Acme Enterprises")
    orders.orders[ORDER_ID] = _order_resource(ORDER_ID, customer="party-acme")
    with use_correlation("corr-party-1"):
        projection.ensure_project(ORDER_ID)
    # The order's reference is what gets resolved...
    assert party_client.requested == ["party-acme"]
    # ...and the resolved canonical id + name attribute the project.
    projects = _tables(dsql)["project_customer_project"]
    assert projects[0]["customer_external_id"] == "customer-a"
    assert projects[0]["name"] == "Acme Enterprises"


def test_unregistered_customer_is_transient_never_a_phantom_project(
    order_client: Any, dsql: Any, party_client: Any
) -> None:
    """D12: a resolution failure (the client maps 404/409/5xx/timeout to a
    transient 503) is transient (→ redelivery → DLQ); no project is ever
    written — never a phantom customer no PM is assigned to."""
    order_client.orders[ORDER_ID] = _order_resource(ORDER_ID)
    party_client.fail_with = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
    )
    with pytest.raises(TmfApiError) as excinfo:
        projection.ensure_project(ORDER_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(excinfo.value)
    assert "project_customer_project" not in dsql.tables


def test_unknown_order_is_permanent(order_client: Any, dsql: Any) -> None:
    """An order that no longer exists (404) is permanent."""
    with pytest.raises(TmfApiError) as excinfo:
        projection.ensure_project(str(uuid.uuid4()))
    assert excinfo.value.kind is TmfErrorKind.NOT_FOUND
    assert domain.is_permanent(excinfo.value)


def test_order_without_requested_completion_date_derives_no_milestone(
    order_client: Any, dsql: Any, publisher: Any
) -> None:
    """D7: the milestone's due date is the requested completion date — an
    order without one derives no milestone (nothing is invented)."""
    order_client.orders[ORDER_ID] = _order_resource(
        ORDER_ID, requested_completion_date=None
    )
    with use_correlation("corr-5"):
        projection.ensure_project(ORDER_ID)
    assert "project_milestone" not in dsql.tables
    types = {envelope["type"] for envelope in publisher.published}
    assert types == {"galaxy.project-management.CustomerProjectCreateEvent"}


def test_lost_race_joins_the_committed_winner(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """The concurrent-create race: the INSERT raises UniqueViolation, the
    transaction aborts, the bounded retry joins the committed winner."""
    winner_id = str(uuid.uuid4())
    dsql.arm_race_once(
        "INSERT INTO project_customer_project",
        winner_table="project_customer_project",
        winner_rows=[
            {
                "id": winner_id,
                "customer_external_id": "c-1",
                "name": "Winner",
                "description": None,
                "state": "active",
                "source": "orderFeed",
                "created_at": None,
                "updated_at": None,
            }
        ],
    )
    with use_correlation("corr-6"):
        projection.ensure_project(ORDER_ID)
    projects = _tables(dsql)["project_customer_project"]
    assert len(projects) == 1
    assert projects[0]["id"] == winner_id


# --------------------------------------------------------------------------
# Flow 2 — refresh_rollup
# --------------------------------------------------------------------------


def test_cancellation_is_reflected_in_the_rollup(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: cancelling po-1 shows its items as cancelled and
    excludes them from the active roll-up."""
    with use_correlation("corr-7"):
        projection.ensure_project(ORDER_ID)
    publisher.published.clear()

    orders.orders[ORDER_ID] = _order_resource(ORDER_ID, state="cancelled")
    with use_correlation("corr-8"):
        projection.refresh_rollup(ORDER_ID)

    items = _tables(dsql)["project_order_item"]
    assert all(item["state"] == "cancelled" for item in items)
    order_rows = _tables(dsql)["project_order"]
    assert order_rows[0]["order_state"] == "cancelled"
    # Both sites roll up to cancelled (every item cancelled → excluded).
    sites = _tables(dsql)["project_site"]
    assert all(site["rolled_up_status"] == "cancelled" for site in sites)
    # The milestone stays pending (a cancelled order's items do not
    # contribute to achievement — D7).
    milestones = _tables(dsql)["project_milestone"]
    assert milestones[0]["state"] == "pending"


def test_a_new_order_joins_the_project_with_its_items(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: a new order's items appear under their site."""
    orders.orders[SECOND_ORDER_ID] = _order_resource(
        SECOND_ORDER_ID,
        places=[{"@type": "GeographicSite", "code": "site-a", "name": "Site A"}],
        items=[{"id": "oi-3"}],
        state="inProgress",
    )
    with use_correlation("corr-9"):
        projection.ensure_project(ORDER_ID)
        projection.ensure_project(SECOND_ORDER_ID)

    # site-a now covers two orders; its roll-up reflects both (acknowledged
    # + inProgress → inProgress).
    site_a = next(
        site for site in _tables(dsql)["project_site"] if site["site_code"] == "site-a"
    )
    assert site_a["rolled_up_status"] == "inProgress"
    links = _tables(dsql)["project_order_site"]
    site_a_orders = {
        link["order_project_id"] for link in links if link["site_id"] == site_a["id"]
    }
    assert len(site_a_orders) == 2


def test_milestone_is_achieved_when_all_items_complete(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: the completion of the last item marks the milestone
    achieved with a timestamp."""
    with use_correlation("corr-10"):
        projection.ensure_project(ORDER_ID)
    publisher.published.clear()

    orders.orders[ORDER_ID] = _order_resource(ORDER_ID, state="completed")
    with use_correlation("corr-11"):
        projection.refresh_rollup(ORDER_ID)

    milestones = _tables(dsql)["project_milestone"]
    assert milestones[0]["state"] == "achieved"
    assert milestones[0]["achieved_at"] is not None
    assert milestones[0]["derived_status"] == "complete"
    sites = _tables(dsql)["project_site"]
    assert all(site["rolled_up_status"] == "completed" for site in sites)
    assert all(site["derived_status"] == "complete" for site in sites)
    # Exactly one MilestoneStateChangeEvent (the state changed) and one
    # SiteStateChangeEvent per site whose derived status transitioned.
    milestone_events = [
        e
        for e in publisher.published
        if e["type"] == "galaxy.project-management.MilestoneStateChangeEvent"
    ]
    site_events = [
        e
        for e in publisher.published
        if e["type"] == "galaxy.project-management.SiteStateChangeEvent"
    ]
    assert len(milestone_events) == 1
    assert len(site_events) == 2
    assert len(publisher.published) == 3
    assert milestone_events[0]["data"]["event"]["milestone"]["state"] == "achieved"


def test_refresh_with_no_linked_order_is_a_noop(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """A state-change event arriving before the order was linked changes
    nothing (the ensure trigger creates it)."""
    with use_correlation("corr-12"):
        rows = projection.refresh_rollup(ORDER_ID)
    assert rows == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# Flow 3 — apply_jeopardy (the forward seam, D5/T6)
# --------------------------------------------------------------------------


def _seed_for_jeopardy(orders: Any, dsql: Any) -> str:
    with use_correlation("corr-13"):
        projection.ensure_project(ORDER_ID)
    order_row = _tables(dsql)["project_order"][0]
    return str(order_row["id"])


def test_jeopardy_propagates_to_the_milestone(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """The spec scenario: the milestone is shown as in jeopardy with the
    reason naming oi-9 (only the item id — T6)."""
    order_row_id = _seed_for_jeopardy(orders, dsql)
    # The signal names oi-9 — seed it as the order's item to exercise the
    # roll-up (the projection's item rows are the seam).
    _add_item(dsql, order_row_id, "oi-9")
    publisher.published.clear()

    signal = domain.JeopardySignal(
        order_id=ORDER_ID,
        order_item_id="oi-9",
        jeopardy=True,
        reason="plan item pi-4 timer fired",  # the raw signal reason
        at="2026-12-08T00:00:00+00:00",
    )
    with use_correlation("corr-14"):
        projection.apply_jeopardy(signal)

    items = _tables(dsql)["project_order_item"]
    oi9 = next(item for item in items if item["order_item_id"] == "oi-9")
    assert oi9["jeopardy"] is True
    assert oi9["jeopardy_reason"] == "plan item pi-4 timer fired"

    milestones = _tables(dsql)["project_milestone"]
    assert milestones[0]["jeopardy"] is True
    # The milestone reason names ONLY the item id — not the raw signal text.
    assert milestones[0]["jeopardy_reason"] == "order item oi-9 in jeopardy"
    assert "pi-4" not in (milestones[0]["jeopardy_reason"] or "")

    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.project-management.MilestoneStateChangeEvent"
    )


def test_jeopardy_clears_on_recovery(orders: Any, dsql: Any, publisher: Any) -> None:
    """The spec scenario: when the item recovers and all items are on track,
    the milestone's jeopardy clears."""
    _seed_for_jeopardy(orders, dsql)
    order_row_id = str(_tables(dsql)["project_order"][0]["id"])
    _add_item(dsql, order_row_id, "oi-9")
    with use_correlation("corr-15"):
        projection.apply_jeopardy(
            domain.JeopardySignal(
                order_id=ORDER_ID,
                order_item_id="oi-9",
                jeopardy=True,
                reason=None,
                at=None,
            )
        )
    publisher.published.clear()

    with use_correlation("corr-16"):
        projection.apply_jeopardy(
            domain.JeopardySignal(
                order_id=ORDER_ID,
                order_item_id="oi-9",
                jeopardy=False,
                reason=None,
                at=None,
            )
        )
    milestones = _tables(dsql)["project_milestone"]
    assert milestones[0]["jeopardy"] is False
    assert milestones[0]["jeopardy_reason"] is None
    assert len(publisher.published) == 1  # the clear is a change → one event


def test_jeopardy_for_unknown_order_is_transient(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """RC-3: an order not (yet) linked to a project is **transient** — an
    out-of-order signal must not be permanently acked; redelivery re-checks
    once the order is linked, and a genuinely dead order lands in the DLQ
    (the designed operator-redrive path)."""
    with pytest.raises(TmfApiError) as excinfo:
        projection.apply_jeopardy(
            domain.JeopardySignal(
                order_id=str(uuid.uuid4()),
                order_item_id="oi-1",
                jeopardy=True,
                reason=None,
                at=None,
            )
        )
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(excinfo.value)


def test_jeopardy_for_unknown_item_is_permanent_no_partial_write(
    orders: Any, dsql: Any, publisher: Any
) -> None:
    """T6: a signal naming an unknown order item is rejected with no partial
    write."""
    _seed_for_jeopardy(orders, dsql)
    with pytest.raises(TmfApiError) as excinfo:
        projection.apply_jeopardy(
            domain.JeopardySignal(
                order_id=ORDER_ID,
                order_item_id="oi-unknown",
                jeopardy=True,
                reason=None,
                at=None,
            )
        )
    assert excinfo.value.kind is TmfErrorKind.NOT_FOUND
    # No milestone jeopardy was written.
    milestones = _tables(dsql)["project_milestone"]
    assert milestones[0]["jeopardy"] is False


def _add_item(dsql: Any, order_row_id: str, item_id: str) -> None:
    def work(conn: Any) -> None:
        repository.find_or_create_order_item(
            conn,
            order_project_id=order_row_id,
            order_item_id=item_id,
            state="acknowledged",
        )

    db.transaction(work, provider=deps.get_provider())
