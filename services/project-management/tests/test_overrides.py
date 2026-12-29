"""Unit tests for the PM forecast override commands (add-four-date-model task 4.7).

Covers the project-management spec scenarios "A PM overrides the forecast with
a reason and the status updates", "The override survives a recomputation from
upstream", "Clearing the override restores the computed forecast", "An
override without a reason is rejected", "A duplicate override submission is
idempotent", "An unassigned project manager is refused", "An unauthenticated
override is refused" and "A rejected operation publishes nothing", plus the
four routes' 400/401/403/404/503 behaviour, the closed payload rules, the
audit entry and the exactly-one-event rule.

**Accepted residual (threat-model advisory A-1).** The override commands load
the target before they authorize it (the delivered ``patchCustomerProject``
order), so an authenticated caller who is not assigned to the target's
customer gets ``404`` for a nonexistent id and ``403`` for an existing one —
a target-id existence oracle that UUIDv4 ids make impractical. The 403 body
carries no item data, and the order is kept as the design accepts it.

The clock is fixed through ``projection._now`` / ``overrides._now`` and the
shared scheduling defaults through the injectable reader seam; no sleeps, no
AWS.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import (
    ASSIGNED_CUSTOMER,
    PM,
    UNASSIGNED_CUSTOMER,
    make_order,
)
from galaxy_common import db
from galaxy_common.observability import use_correlation
from galaxy_common.scheduling_config import (
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import deps, overrides, projection, repository, router
from project_management.config import BASE_PATH

ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000471"
MILESTONE_STATE_CHANGE = "galaxy.project-management.MilestoneStateChangeEvent"
SITE_STATE_CHANGE = "galaxy.project-management.SiteStateChangeEvent"
AUDIT_TABLE = "project_audit_record"
OUTBOX_TABLE = "project_outbox"

OVERRIDE_REASON = "vendor confirmed earlier delivery"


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
        self.now = datetime(2027, 1, 20, 12, tzinfo=UTC)

    def set(self, value: datetime) -> None:
        self.now = value


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fixed = _Clock()
    monkeypatch.setattr(projection, "_now", lambda: fixed.now, raising=False)
    monkeypatch.setattr(overrides, "_now", lambda: fixed.now, raising=False)
    return fixed


# --------------------------------------------------------------------------
# Seeding and request helpers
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
    state: str = "inProgress",
    creation: str = "2027-01-15T00:00:00Z",
    requested: str = "2027-03-31T00:00:00Z",
    expected: str | None = "2027-02-20T00:00:00Z",
    items: tuple[tuple[str, list[dict[str, str]]], ...] = (("A", []),),
    sites: tuple[tuple[str, str], ...] = (("site-a", "Site A"),),
    customer: str = ASSIGNED_CUSTOMER,
) -> dict[str, Any]:
    order = make_order(
        order_id,
        customer=customer,
        state=state,
        places=[{"code": code, "name": name} for code, name in sites],
        items=[_product_item(item_id, rels) for item_id, rels in items],
        requested_completion_date=requested,
    )
    order["creationDate"] = creation
    if expected is not None:
        order["expectedCompletionDate"] = expected
    return order


def _project(
    defaults: _FakeDefaults,
    order_client: Any,
    *,
    lead: int = 14,
    customer: str = ASSIGNED_CUSTOMER,
    items: tuple[tuple[str, list[dict[str, str]]], ...] = (("A", []),),
    sites: tuple[tuple[str, str], ...] = (("site-a", "Site A"),),
    expected: str | None = "2027-02-20T00:00:00Z",
    order_id: str = ORDER_ID,
) -> dict[str, Any]:
    """Create the project/order/site/item/milestone through the projection."""
    defaults.lead = lead
    order_client.orders[order_id] = _order(
        order_id,
        customer=customer,
        items=items,
        sites=sites,
        expected=expected,
    )
    with use_correlation("corr-seed"):
        projection.ensure_project(order_id)
    return _ids(order_id)


def _ids(order_id: str = ORDER_ID) -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any]:
        order = repository.get_order_by_order_id(conn, order_id)
        assert order is not None
        order_row_id = str(order["id"])
        items = repository.get_order_items(conn, order_row_id)
        milestone = repository.get_milestone_by_order(conn, order_row_id)
        assert milestone is not None
        return {
            "order_row_id": order_row_id,
            "milestone_id": str(milestone["id"]),
            "item_ids": {str(item["order_item_id"]): str(item["id"]) for item in items},
            "site_ids": repository.site_ids_for_order(conn, order_row_id),
            "project_id": str(order["customer_project_id"]),
        }

    result: dict[str, Any] = db.transaction(work, provider=deps.get_provider())
    return result


def _fetch_milestone(order_row_id: str) -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_milestone_by_order(conn, order_row_id)

    milestone = db.transaction(work, provider=deps.get_provider())
    assert milestone is not None
    return milestone


def _fetch_items(order_row_id: str) -> dict[str, dict[str, Any]]:
    def work(conn: Any) -> list[dict[str, Any]]:
        return repository.get_order_items(conn, order_row_id)

    rows = db.transaction(work, provider=deps.get_provider())
    return {str(item["order_item_id"]): item for item in rows}


def _fetch_site(site_id: str) -> dict[str, Any]:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_site_by_id(conn, site_id)

    site = db.transaction(work, provider=deps.get_provider())
    assert site is not None
    return site


def _item_row(dsql: Any, item_id: str) -> dict[str, Any]:
    rows = [
        row
        for row in dsql.tables.get("project_order_item", [])
        if str(row["id"]) == item_id
    ]
    assert len(rows) == 1
    return rows[0]


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def _override_audit_rows(dsql: Any, action: str | None = None) -> list[dict[str, Any]]:
    rows = [
        row
        for row in _audit_rows(dsql)
        if isinstance(row.get("context"), dict)
        and row["context"].get("overrideAction") is not None
    ]
    if action is not None:
        return [row for row in rows if row["context"]["overrideAction"] == action]
    return rows


def _events(published: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [envelope for envelope in published if envelope["type"] == event_type]


def _outbox_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(OUTBOX_TABLE, []))


def _override_path(target_type: str, target_id: str) -> str:
    resource = "milestone" if target_type == "milestone" else "siteService"
    return f"{BASE_PATH}/{resource}/{target_id}/forecastOverride"


def _put_override(
    target_type: str,
    target_id: str,
    body: Any,
    *,
    key: str | None = "k-1",
    correlation: str = "corr-override",
) -> dict[str, Any]:
    headers = {"X-Correlation-Id": correlation}
    if key is not None:
        headers["Idempotency-Key"] = key
    return router.handler(
        make_api_event(
            method="PUT",
            path=_override_path(target_type, target_id),
            headers=headers,
            body=body,
        ),
        None,
    )


def _delete_override(
    target_type: str,
    target_id: str,
    *,
    key: str | None = "k-clear",
    correlation: str = "corr-clear",
) -> dict[str, Any]:
    headers = {"X-Correlation-Id": correlation}
    if key is not None:
        headers["Idempotency-Key"] = key
    return router.handler(
        make_api_event(
            method="DELETE",
            path=_override_path(target_type, target_id),
            headers=headers,
        ),
        None,
    )


# --------------------------------------------------------------------------
# Milestone override: set / clear
# --------------------------------------------------------------------------


def test_milestone_override_updates_effective_forecast_status_audit_and_event(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
    clock: _Clock,
) -> None:
    """Spec scenario: a PM overrides the forecast with a reason and the status
    updates (``atRisk`` → ``onTrack``); the audit entry records actor, date
    change and reason; exactly one ``MilestoneStateChangeEvent`` is published.

    The 41-day lead time makes the computed forecast 2027-02-25 against the
    committed SLA basis 2027-02-20 (At-Risk) — the spec scenario's dates."""
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    milestone_id = ids["milestone_id"]

    before = _fetch_milestone(ids["order_row_id"])
    assert before["sla_basis_date"] == datetime(2027, 2, 20, tzinfo=UTC)
    assert before["sla_basis_source"] == "committed"
    assert before["computed_forecast_date"] == datetime(2027, 2, 25, tzinfo=UTC)
    assert before["derived_status"] == "atRisk"

    publisher.published.clear()
    clock.set(datetime(2027, 1, 20, 12, tzinfo=UTC))
    response = _put_override(
        "milestone",
        milestone_id,
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["id"] == milestone_id
    assert body["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert body["computedForecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["derivedStatus"] == "onTrack"
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert body["slaBasisSource"] == "committed"
    assert body["forecastOverridden"] is True
    assert body["forecastOverride"] == {
        "forecastDate": "2027-02-05T00:00:00+00:00",
        "reason": OVERRIDE_REASON,
        "actor": "user-pm",
        "overriddenAt": "2027-01-20T12:00:00+00:00",
    }

    after = _fetch_milestone(ids["order_row_id"])
    assert after["forecast_override_date"] == datetime(2027, 2, 5, tzinfo=UTC)
    assert after["forecast_override_reason"] == OVERRIDE_REASON
    assert after["forecast_override_actor"] == "user-pm"
    assert after["forecast_override_at"] == datetime(2027, 1, 20, 12, tzinfo=UTC)
    # The stored computed forecast is never overwritten by the override.
    assert after["computed_forecast_date"] == datetime(2027, 2, 25, tzinfo=UTC)
    assert after["derived_status"] == "onTrack"

    entries = _override_audit_rows(dsql, "set")
    assert len(entries) == 1
    entry = entries[0]
    assert entry["entity_type"] == "projectSite"
    assert entry["entity_id"] == ids["site_ids"][0]
    assert entry["action"] == "update"
    assert entry["actor_id"] == "user-pm"
    assert entry["actor_type"] == "human"
    assert entry["correlation_id"] == "corr-override"
    assert entry["old_values"]["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert entry["new_values"]["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert entry["context"]["targetType"] == "milestone"
    assert entry["context"]["targetId"] == milestone_id
    assert entry["context"]["field"] == "forecastDate"
    assert entry["context"]["oldValue"] == "2027-02-25T00:00:00+00:00"
    assert entry["context"]["newValue"] == "2027-02-05T00:00:00+00:00"
    assert entry["context"]["reason"] == OVERRIDE_REASON
    assert entry["context"]["overrideAction"] == "set"

    milestone_events = _events(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(milestone_events) == 1
    envelope = milestone_events[0]
    assert envelope["subject"] == milestone_id
    assert envelope["correlationid"] == "corr-override"
    assert envelope["orderid"] == ORDER_ID
    payload = envelope["data"]["event"]["milestone"]
    assert payload["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert payload["derivedStatus"] == "onTrack"
    assert payload["forecastOverridden"] is True
    assert payload["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert payload["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert payload["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert payload["slaBasisSource"] == "committed"
    # A-3 / I-6: the override reason is untrusted free text and never rides an event.
    assert OVERRIDE_REASON not in json.dumps(publisher.published)


def test_milestone_override_audits_every_site_of_the_order(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """The milestone audit rides one ``projectSite`` ``update`` entry per site
    the milestone's order is delivered to (the delivered due-date precedent)."""
    as_caller(PM)
    ids = _project(
        defaults,
        order_client,
        lead=41,
        sites=(("site-a", "Site A"), ("site-b", "Site B")),
    )
    assert len(ids["site_ids"]) == 2
    publisher.published.clear()

    response = _put_override(
        "milestone",
        ids["milestone_id"],
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert response["statusCode"] == 200
    entries = _override_audit_rows(dsql, "set")
    assert len(entries) == 2
    assert {entry["entity_id"] for entry in entries} == set(ids["site_ids"])
    for entry in entries:
        assert entry["entity_type"] == "projectSite"
        assert entry["action"] == "update"
        assert entry["context"]["targetType"] == "milestone"
    # Exactly one event for the transition (the milestone), never one per site.
    assert len(_events(publisher.published, MILESTONE_STATE_CHANGE)) == 1
    assert len(_events(publisher.published, SITE_STATE_CHANGE)) == 0


def test_override_survives_upstream_recomputation(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
    clock: _Clock,
) -> None:
    """Spec scenario: the override survives a recomputation from upstream —
    A completes late at 2027-02-20, B and the milestone's computed forecast
    recompute to 2027-03-06, while the milestone's effective forecast stays
    2027-02-05 and its derived status is unchanged (``onTrack``)."""
    as_caller(PM)
    ids = _project(
        defaults,
        order_client,
        lead=14,
        items=(
            ("A", []),
            ("B", [{"id": "A", "relationshipType": "reliesOn"}]),
        ),
    )
    clock.set(datetime(2027, 1, 20, 12, tzinfo=UTC))
    response = _put_override(
        "milestone",
        ids["milestone_id"],
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["derivedStatus"] == "onTrack"
    publisher.published.clear()

    with use_correlation("corr-upstream"):
        projection.record_actual_date(
            ORDER_ID,
            "A",
            datetime(2027, 2, 20, tzinfo=UTC),
            now=datetime(2027, 1, 30, tzinfo=UTC),
        )

    milestone = _fetch_milestone(ids["order_row_id"])
    assert milestone["computed_forecast_date"] == datetime(2027, 3, 6, tzinfo=UTC)
    assert milestone["forecast_override_date"] == datetime(2027, 2, 5, tzinfo=UTC)
    assert milestone["forecast_override_actor"] == "user-pm"
    assert milestone["forecast_override_reason"] == OVERRIDE_REASON
    # The effective forecast is the override; the status derives from it.
    assert milestone["derived_status"] == "onTrack"

    items = _fetch_items(ids["order_row_id"])
    assert items["A"]["actual_date"] == datetime(2027, 2, 20, tzinfo=UTC)
    assert items["A"]["computed_forecast_date"] == datetime(2027, 2, 20, tzinfo=UTC)
    assert items["B"]["computed_forecast_date"] == datetime(2027, 3, 6, tzinfo=UTC)


def test_clearing_override_restores_computed_forecast_and_is_audited(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
    clock: _Clock,
) -> None:
    """Spec scenario: clearing the override restores the computed forecast
    (2027-03-06), recalculates the derived status (``atRisk``), audits the
    clear and publishes one ``MilestoneStateChangeEvent``."""
    as_caller(PM)
    ids = _project(
        defaults,
        order_client,
        lead=14,
        items=(
            ("A", []),
            ("B", [{"id": "A", "relationshipType": "reliesOn"}]),
        ),
    )
    clock.set(datetime(2027, 1, 30, tzinfo=UTC))
    projection.record_actual_date(
        ORDER_ID,
        "A",
        datetime(2027, 2, 20, tzinfo=UTC),
        now=datetime(2027, 1, 30, tzinfo=UTC),
    )
    milestone = _fetch_milestone(ids["order_row_id"])
    assert milestone["computed_forecast_date"] == datetime(2027, 3, 6, tzinfo=UTC)
    assert milestone["derived_status"] == "atRisk"

    clock.set(datetime(2027, 1, 20, 12, tzinfo=UTC))
    set_response = _put_override(
        "milestone",
        ids["milestone_id"],
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
        key="k-set",
    )
    assert set_response["statusCode"] == 200
    assert json.loads(set_response["body"])["derivedStatus"] == "onTrack"
    publisher.published.clear()
    clock.set(datetime(2027, 1, 21, 9, tzinfo=UTC))

    response = _delete_override("milestone", ids["milestone_id"], key="k-clear")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["forecastDate"] == "2027-03-06T00:00:00+00:00"
    assert body["computedForecastDate"] == "2027-03-06T00:00:00+00:00"
    assert body["derivedStatus"] == "atRisk"
    assert body["forecastOverridden"] is False
    assert "forecastOverride" not in body

    after = _fetch_milestone(ids["order_row_id"])
    assert after["forecast_override_date"] is None
    assert after["forecast_override_reason"] is None
    assert after["forecast_override_actor"] is None
    assert after["forecast_override_at"] is None
    assert after["computed_forecast_date"] == datetime(2027, 3, 6, tzinfo=UTC)
    assert after["derived_status"] == "atRisk"

    clears = _override_audit_rows(dsql, "clear")
    assert len(clears) == 1
    clear_entry = clears[0]
    assert clear_entry["action"] == "update"
    assert clear_entry["actor_id"] == "user-pm"
    assert clear_entry["context"]["targetType"] == "milestone"
    assert clear_entry["context"]["targetId"] == ids["milestone_id"]
    assert clear_entry["context"]["oldValue"] == "2027-02-05T00:00:00+00:00"
    assert clear_entry["context"]["newValue"] == "2027-03-06T00:00:00+00:00"
    assert clear_entry["context"]["overrideAction"] == "clear"

    milestone_events = _events(publisher.published, MILESTONE_STATE_CHANGE)
    assert len(milestone_events) == 1
    payload = milestone_events[0]["data"]["event"]["milestone"]
    assert payload["forecastDate"] == "2027-03-06T00:00:00+00:00"
    assert payload["derivedStatus"] == "atRisk"
    assert payload["forecastOverridden"] is False


def test_clear_with_no_active_override_returns_unchanged_and_publishes_nothing(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """Spec scenario: clearing when no override is active returns 200 with the
    resource unchanged and publishes nothing (and audits nothing-as-change)."""
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    publisher.published.clear()
    audit_before = len(_audit_rows(dsql))

    response = _delete_override("milestone", ids["milestone_id"])
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["computedForecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["derivedStatus"] == "atRisk"
    assert body["forecastOverridden"] is False
    assert "forecastOverride" not in body

    assert publisher.published == []
    assert len(_audit_rows(dsql)) == audit_before
    after = _fetch_milestone(ids["order_row_id"])
    assert after["forecast_override_date"] is None
    assert after["derived_status"] == "atRisk"


def test_duplicate_submission_returns_original_result_with_one_override_and_one_event(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """Spec scenario: a duplicate override submission under the same
    ``Idempotency-Key`` returns the original result, exactly one override
    exists, exactly one audit entry is written and exactly one event is
    published."""
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    publisher.published.clear()
    outbox_before = len(_outbox_rows(dsql))
    payload = {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON}

    first = _put_override("milestone", ids["milestone_id"], payload, key="k-dup")
    second = _put_override("milestone", ids["milestone_id"], payload, key="k-dup")
    assert first["statusCode"] == 200
    assert second["statusCode"] == 200
    assert second["body"] == first["body"]

    assert len(_override_audit_rows(dsql, "set")) == 1
    assert len(_events(publisher.published, MILESTONE_STATE_CHANGE)) == 1
    assert len(_outbox_rows(dsql)) - outbox_before == 1
    milestone = _fetch_milestone(ids["order_row_id"])
    assert milestone["forecast_override_date"] == datetime(2027, 2, 5, tzinfo=UTC)
    assert milestone["forecast_override_actor"] == "user-pm"


# --------------------------------------------------------------------------
# Payload validation / dates
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected_fragment"),
    [
        pytest.param(
            {"forecastDate": "2027-02-05T00:00:00Z"}, "reason", id="missing-reason"
        ),
        pytest.param(
            {"forecastDate": "2027-02-05T00:00:00Z", "reason": ""},
            "reason",
            id="empty-reason",
        ),
        pytest.param(
            {"forecastDate": "2027-02-05T00:00:00Z", "reason": "   "},
            "reason",
            id="whitespace-reason",
        ),
        pytest.param(
            {"forecastDate": "2027-02-05T00:00:00Z", "reason": "x" * 501},
            "reason",
            id="over-500-reason",
        ),
        pytest.param(
            {"forecastDate": "2027-02-05T00:00:00Z", "reason": "bad\u0000reason"},
            "reason",
            id="null-control-character-reason",
        ),
        pytest.param(
            {"forecastDate": "2027-02-05T00:00:00Z", "reason": "bad\u0007bell"},
            "reason",
            id="bell-control-character-reason",
        ),
        pytest.param(
            {
                "forecastDate": "2027-02-05T00:00:00Z",
                "reason": "ok",
                "actor": "attacker",
            },
            "actor",
            id="unknown-key",
        ),
        pytest.param({"reason": "ok"}, "forecastDate", id="missing-forecast-date"),
        pytest.param(
            {"forecastDate": "2027-02-05", "reason": "ok"},
            "forecastDate",
            id="date-only-forecast-date",
        ),
        pytest.param(
            {"forecastDate": "2027-02-05T00:00:00", "reason": "ok"},
            "forecastDate",
            id="naive-timestamp",
        ),
        pytest.param(
            {"forecastDate": "not-a-date", "reason": "ok"},
            "forecastDate",
            id="malformed-forecast-date",
        ),
    ],
)
def test_invalid_override_payload_is_rejected_and_stores_nothing(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
    body: dict[str, Any],
    expected_fragment: str,
) -> None:
    """400 with a TMF ``Error`` naming the offending field; nothing is stored,
    audited-as-change or published."""
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    publisher.published.clear()
    audit_before = len(_audit_rows(dsql))

    response = _put_override("milestone", ids["milestone_id"], body)
    assert response["statusCode"] == 400
    error = json.loads(response["body"])
    assert error["code"] == "400"
    assert error["reason"] == "InvalidInput"
    assert expected_fragment in error["message"]

    after = _fetch_milestone(ids["order_row_id"])
    assert after["forecast_override_date"] is None
    assert after["forecast_override_actor"] is None
    assert after["derived_status"] == "atRisk"
    assert publisher.published == []
    assert len(_audit_rows(dsql)) == audit_before


def test_override_without_a_body_is_rejected_400(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    publisher.published.clear()

    response = _put_override("milestone", ids["milestone_id"], None)
    assert response["statusCode"] == 400
    error = json.loads(response["body"])
    assert error["code"] == "400"
    assert error["reason"] == "InvalidInput"
    assert publisher.published == []
    assert _fetch_milestone(ids["order_row_id"])["forecast_override_date"] is None


def test_offset_timestamp_is_accepted_and_reason_is_stripped(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """Review focus: an offset timestamp is accepted and normalised to a UTC
    instant; the reason is stored stripped."""
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)

    response = _put_override(
        "milestone",
        ids["milestone_id"],
        {
            "forecastDate": "2027-02-05T02:00:00+02:00",
            "reason": f"  {OVERRIDE_REASON}  ",
        },
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert body["forecastOverride"]["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert body["forecastOverride"]["reason"] == OVERRIDE_REASON

    after = _fetch_milestone(ids["order_row_id"])
    assert after["forecast_override_date"] == datetime(2027, 2, 5, tzinfo=UTC)
    assert after["forecast_override_reason"] == OVERRIDE_REASON
    entry = _override_audit_rows(dsql, "set")[0]
    assert entry["context"]["reason"] == OVERRIDE_REASON


def test_override_requires_idempotency_key(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """The override commands are commands: no ``Idempotency-Key`` is 400."""
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    publisher.published.clear()

    put = _put_override(
        "milestone",
        ids["milestone_id"],
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
        key=None,
    )
    assert put["statusCode"] == 400
    assert json.loads(put["body"])["reason"] == "MissingIdempotencyKey"

    delete = _delete_override("milestone", ids["milestone_id"], key=None)
    assert delete["statusCode"] == 400
    assert json.loads(delete["body"])["reason"] == "MissingIdempotencyKey"

    assert publisher.published == []
    assert _fetch_milestone(ids["order_row_id"])["forecast_override_date"] is None


# --------------------------------------------------------------------------
# Authorization: 403 / 401 / 503 / 404
# --------------------------------------------------------------------------


def test_unassigned_pm_is_forbidden_with_no_item_data(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """Spec scenario: an unassigned PM gets 403 with a TMF Error body carrying
    **no item data**; no override is stored and nothing is published."""
    ids = _project(defaults, order_client, lead=41, customer=UNASSIGNED_CUSTOMER)
    publisher.published.clear()
    audit_before = len(_audit_rows(dsql))
    as_caller(PM)

    response = _put_override(
        "milestone",
        ids["milestone_id"],
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert response["statusCode"] == 403
    error = json.loads(response["body"])
    assert error["code"] == "403"
    assert error["reason"] == "Forbidden"
    # No item data in the error body (id, name, dates, reason).
    assert ids["milestone_id"] not in response["body"]
    assert "Order completion" not in response["body"]
    assert "2027" not in response["body"]
    assert OVERRIDE_REASON not in response["body"]

    after = _fetch_milestone(ids["order_row_id"])
    assert after["forecast_override_date"] is None
    assert after["derived_status"] == "atRisk"
    assert publisher.published == []
    assert len(_audit_rows(dsql)) == audit_before


def test_load_before_authorize_residual_404_for_unknown_id_a1(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """Advisory A-1 (accepted residual): the target is loaded before it is
    authorized, so an unassigned PM gets 404 for an unknown id and 403 for an
    existing one of the same unassigned customer — and nothing else."""
    ids = _project(defaults, order_client, lead=41, customer=UNASSIGNED_CUSTOMER)
    as_caller(PM)

    existing = _put_override(
        "milestone",
        ids["milestone_id"],
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert existing["statusCode"] == 403

    missing = _put_override(
        "milestone",
        str(uuid.uuid4()),
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert missing["statusCode"] == 404
    assert json.loads(missing["body"])["reason"] == "NotFound"


def test_unknown_target_is_404(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    as_caller(PM)
    unknown = str(uuid.uuid4())
    payload = {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON}

    milestone = _put_override("milestone", unknown, payload)
    assert milestone["statusCode"] == 404
    assert json.loads(milestone["body"])["reason"] == "NotFound"

    site_service = _put_override("siteService", unknown, payload)
    assert site_service["statusCode"] == 404
    assert json.loads(site_service["body"])["reason"] == "NotFound"

    clear = _delete_override("siteService", unknown)
    assert clear["statusCode"] == 404

    malformed = _put_override("milestone", "not-a-uuid", payload)
    assert malformed["statusCode"] == 404
    assert publisher.published == []


def test_unauthenticated_override_is_401(
    as_caller: Any,
    monkeypatch: pytest.MonkeyPatch,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """Spec scenario: an override request without a valid access token is 401
    with a TMF Error body and stores nothing."""
    ids = _project(defaults, order_client, lead=41)
    publisher.published.clear()

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    payload = {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON}
    put = _put_override("milestone", ids["milestone_id"], payload)
    assert put["statusCode"] == 401
    body = json.loads(put["body"])
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"

    delete = _delete_override("milestone", ids["milestone_id"])
    assert delete["statusCode"] == 401

    assert publisher.published == []
    assert _fetch_milestone(ids["order_row_id"])["forecast_override_date"] is None


def test_policy_outage_is_503_fail_closed(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """Threat-model fail-closed rule: Verified Permissions unavailable → 503
    ``PolicyServiceUnavailable``, no change, no event."""
    ids = _project(defaults, order_client, lead=41)
    vp.raises = RuntimeError("vp down")
    as_caller(PM)
    publisher.published.clear()
    audit_before = len(_audit_rows(dsql))

    response = _put_override(
        "milestone",
        ids["milestone_id"],
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["reason"] == "PolicyServiceUnavailable"

    assert _fetch_milestone(ids["order_row_id"])["forecast_override_date"] is None
    assert publisher.published == []
    assert len(_audit_rows(dsql)) == audit_before


# --------------------------------------------------------------------------
# Site-service override: set / clear / dependent recomputation
# --------------------------------------------------------------------------


def test_site_service_override_updates_effective_forecast_status_audit_and_site_event(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
    clock: _Clock,
) -> None:
    """The site-service command overrides the ``project_order_item`` row by
    its uuid, recomputes the services, the site and the milestone roll-up,
    audits the change and publishes exactly one ``SiteStateChangeEvent``."""
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    item_id = ids["item_ids"]["A"]
    site_id = ids["site_ids"][0]
    before = _item_row(dsql, item_id)
    assert before["derived_status"] == "atRisk"
    assert before["computed_forecast_date"] == datetime(2027, 2, 25, tzinfo=UTC)

    publisher.published.clear()
    clock.set(datetime(2027, 1, 20, 12, tzinfo=UTC))
    response = _put_override(
        "siteService",
        item_id,
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["id"] == item_id
    assert body["orderItemId"] == "A"
    assert body["orderId"] == ORDER_ID
    assert body["siteId"] == site_id
    assert body["fulfillmentStatus"] == "inProgress"
    assert body["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert body["computedForecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["derivedStatus"] == "onTrack"
    assert body["forecastOverridden"] is True
    assert body["forecastOverride"] == {
        "forecastDate": "2027-02-05T00:00:00+00:00",
        "reason": OVERRIDE_REASON,
        "actor": "user-pm",
        "overriddenAt": "2027-01-20T12:00:00+00:00",
    }

    item_after = _item_row(dsql, item_id)
    assert item_after["forecast_override_date"] == datetime(2027, 2, 5, tzinfo=UTC)
    assert item_after["forecast_override_reason"] == OVERRIDE_REASON
    assert item_after["forecast_override_actor"] == "user-pm"
    assert item_after["computed_forecast_date"] == datetime(2027, 2, 25, tzinfo=UTC)
    assert item_after["derived_status"] == "onTrack"

    # The site and milestone roll-ups recompute from the override's effective
    # completion (the service effective forecast), preserving the item's
    # computed forecast.
    site_after = _fetch_site(site_id)
    assert site_after["computed_forecast_date"] == datetime(2027, 2, 5, tzinfo=UTC)
    assert site_after["derived_status"] == "onTrack"
    milestone_after = _fetch_milestone(ids["order_row_id"])
    assert milestone_after["computed_forecast_date"] == datetime(2027, 2, 5, tzinfo=UTC)
    assert milestone_after["derived_status"] == "onTrack"

    entries = _override_audit_rows(dsql, "set")
    assert len(entries) == 1
    entry = entries[0]
    assert entry["entity_type"] == "projectSite"
    assert entry["entity_id"] == site_id
    assert entry["action"] == "update"
    assert entry["actor_id"] == "user-pm"
    assert entry["context"]["targetType"] == "siteService"
    assert entry["context"]["targetId"] == item_id
    assert entry["context"]["oldValue"] == "2027-02-25T00:00:00+00:00"
    assert entry["context"]["newValue"] == "2027-02-05T00:00:00+00:00"
    assert entry["context"]["reason"] == OVERRIDE_REASON
    assert entry["context"]["overrideAction"] == "set"

    site_events = _events(publisher.published, SITE_STATE_CHANGE)
    assert len(site_events) == 1
    assert len(_events(publisher.published, MILESTONE_STATE_CHANGE)) == 0
    envelope = site_events[0]
    assert envelope["subject"] == site_id
    assert envelope["orderid"] == ORDER_ID
    assert envelope["correlationid"] == "corr-override"
    payload = envelope["data"]["event"]["site"]
    assert payload["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert payload["derivedStatus"] == "onTrack"
    assert OVERRIDE_REASON not in json.dumps(publisher.published)


def test_site_service_clear_restores_computed_forecast(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
    clock: _Clock,
) -> None:
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    item_id = ids["item_ids"]["A"]
    site_id = ids["site_ids"][0]
    clock.set(datetime(2027, 1, 20, 12, tzinfo=UTC))
    set_response = _put_override(
        "siteService",
        item_id,
        {"forecastDate": "2027-02-05T00:00:00Z", "reason": OVERRIDE_REASON},
        key="k-set",
    )
    assert set_response["statusCode"] == 200
    publisher.published.clear()
    clock.set(datetime(2027, 1, 21, 9, tzinfo=UTC))

    response = _delete_override("siteService", item_id, key="k-clear")
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["id"] == item_id
    assert body["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["computedForecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["derivedStatus"] == "atRisk"
    assert body["forecastOverridden"] is False
    assert "forecastOverride" not in body

    item_after = _item_row(dsql, item_id)
    assert item_after["forecast_override_date"] is None
    assert item_after["forecast_override_reason"] is None
    assert item_after["forecast_override_actor"] is None
    assert item_after["forecast_override_at"] is None
    assert item_after["computed_forecast_date"] == datetime(2027, 2, 25, tzinfo=UTC)
    assert item_after["derived_status"] == "atRisk"
    site_after = _fetch_site(site_id)
    assert site_after["computed_forecast_date"] == datetime(2027, 2, 25, tzinfo=UTC)
    assert site_after["derived_status"] == "atRisk"
    milestone_after = _fetch_milestone(ids["order_row_id"])
    assert milestone_after["computed_forecast_date"] == datetime(
        2027, 2, 25, tzinfo=UTC
    )
    assert milestone_after["derived_status"] == "atRisk"

    entries = _override_audit_rows(dsql, "clear")
    assert len(entries) == 1
    assert entries[0]["actor_id"] == "user-pm"
    assert entries[0]["context"]["targetType"] == "siteService"
    assert entries[0]["context"]["targetId"] == item_id
    assert entries[0]["context"]["oldValue"] == "2027-02-05T00:00:00+00:00"
    assert entries[0]["context"]["newValue"] == "2027-02-25T00:00:00+00:00"
    assert entries[0]["context"]["overrideAction"] == "clear"

    site_events = _events(publisher.published, SITE_STATE_CHANGE)
    assert len(site_events) == 1
    assert site_events[0]["subject"] == site_id
    assert (
        site_events[0]["data"]["event"]["site"]["forecastDate"]
        == "2027-02-25T00:00:00+00:00"
    )
    assert site_events[0]["data"]["event"]["site"]["derivedStatus"] == "atRisk"


def test_site_service_clear_with_no_active_override_returns_unchanged(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """Clearing a site service that has no active override is 200 unchanged,
    audits nothing-as-change and publishes nothing."""
    as_caller(PM)
    ids = _project(defaults, order_client, lead=41)
    item_id = ids["item_ids"]["A"]
    publisher.published.clear()
    audit_before = len(_audit_rows(dsql))

    response = _delete_override("siteService", item_id)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["id"] == item_id
    assert body["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["derivedStatus"] == "atRisk"
    assert body["forecastOverridden"] is False
    assert "forecastOverride" not in body

    assert publisher.published == []
    assert len(_audit_rows(dsql)) == audit_before
    assert _item_row(dsql, item_id).get("forecast_override_date") is None


def test_site_service_override_recomputes_dependent_service_forecast(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    publisher: Any,
    defaults: _FakeDefaults,
    order_client: Any,
) -> None:
    """The override replaces the service's effective completion in the
    dependent service's recomputation while its own stored computed forecast
    is preserved."""
    as_caller(PM)
    ids = _project(
        defaults,
        order_client,
        lead=14,
        items=(
            ("A", []),
            ("B", [{"id": "A", "relationshipType": "reliesOn"}]),
        ),
    )
    item_a = ids["item_ids"]["A"]
    publisher.published.clear()

    response = _put_override(
        "siteService",
        item_a,
        {"forecastDate": "2027-02-17T00:00:00Z", "reason": OVERRIDE_REASON},
    )
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["forecastDate"] == "2027-02-17T00:00:00+00:00"
    assert body["computedForecastDate"] == "2027-01-29T00:00:00+00:00"
    assert body["derivedStatus"] == "onTrack"

    items = _fetch_items(ids["order_row_id"])
    assert items["A"]["computed_forecast_date"] == datetime(2027, 1, 29, tzinfo=UTC)
    assert items["A"]["forecast_override_date"] == datetime(2027, 2, 17, tzinfo=UTC)
    assert items["B"]["computed_forecast_date"] == datetime(2027, 3, 3, tzinfo=UTC)
    assert items["B"]["derived_status"] == "atRisk"
    assert items["B"]["forecast_override_date"] is None

    site = _fetch_site(ids["site_ids"][0])
    assert site["computed_forecast_date"] == datetime(2027, 3, 3, tzinfo=UTC)
    assert site["derived_status"] == "atRisk"
    milestone = _fetch_milestone(ids["order_row_id"])
    assert milestone["computed_forecast_date"] == datetime(2027, 3, 3, tzinfo=UTC)
    assert milestone["derived_status"] == "atRisk"
    assert len(_events(publisher.published, SITE_STATE_CHANGE)) == 1
