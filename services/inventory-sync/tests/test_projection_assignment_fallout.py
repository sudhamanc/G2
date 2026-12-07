"""Unit tests for ``projection.py``, ``assignment.py`` and ``fallout.py``
(task 4.5): the spec scenarios "Projection is queryable by order and site",
"Assignment collection reports every type", "Assignment is read and changed"
(PUT replace → 200; subsequent updates target the new system), fallout
filters, and mass-assignment keys on the PUT → 400 (T-6).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from galaxy_common.testing import make_api_event
from principals import ADMIN, PM, SUBMITTER_M2M

from inventory_sync import router
from inventory_sync.config import API_BASE_PATH

PROJECTION = f"{API_BASE_PATH}/inventoryProjection"
ASSIGNMENT = f"{API_BASE_PATH}/inventoryAssignment"
FALLOUT = f"{API_BASE_PATH}/inventoryFallout"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_projection(db_conn: Any, **overrides: Any) -> str:
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "order_id": "order-1",
        "order_item_id": "1",
        "site_id": "site-a",
        "inventory_type": "product",
        "state": "active",
        "last_confirmed_at": "2026-12-06T18:00:02+00:00",
        "in_flight_update_id": None,
        "created_at": "2026-12-06T18:00:00+00:00",
        "updated_at": "2026-12-06T18:00:02+00:00",
    }
    row.update(overrides)
    db_conn.seed("inventory_projection", [row])
    return str(row["id"])


# ==========================================================================
# Projection
# ==========================================================================


def test_projection_is_queryable_by_order_and_site(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    _seed_projection(db_conn, site_id="site-a")
    _seed_projection(db_conn, site_id="site-b", order_item_id="2")
    _seed_projection(db_conn, order_id="order-2", site_id="site-a")
    result = router.handler(
        make_api_event(
            method="GET",
            path=PROJECTION,
            query_string="orderId=order-1&siteId=site-a",
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert result["headers"]["x-total-count"] == "1"
    assert body[0]["siteId"] == "site-a"
    assert body[0]["orderId"] == "order-1"


def test_projection_site_sentinel_is_surfaced_as_null(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    _seed_projection(db_conn, site_id="")
    result = router.handler(make_api_event(method="GET", path=PROJECTION), None)
    assert result["statusCode"] == 200
    assert _body(result)[0]["siteId"] is None


def test_projection_get_unknown_is_404(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    result = router.handler(
        make_api_event(method="GET", path=f"{PROJECTION}/{uuid.uuid4()}"), None
    )
    assert result["statusCode"] == 404


# ==========================================================================
# Assignment
# ==========================================================================


def test_assignment_collection_reports_every_type(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    result = router.handler(make_api_event(method="GET", path=ASSIGNMENT), None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 3
    by_type = {item["inventoryType"]: item for item in body}
    assert by_type["product"]["systemId"] == "inventory-simulator"
    assert by_type["service"]["systemId"] == "inventory-simulator"
    # The explicit unassigned marker.
    assert by_type["resource"]["systemId"] is None


def test_assignment_is_read_and_changed(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    """PUT replace → 200; subsequent updates target the new system and none
    to the previous one."""

    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="PUT",
            path=f"{ASSIGNMENT}/product",
            body={"systemId": "inventory-simulator-2"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["systemId"] == "inventory-simulator-2"
    assert body["updatedBy"] == "admin-sub"

    # A subsequent product update targets the new system.
    as_caller(SUBMITTER_M2M)
    create = router.handler(
        make_api_event(
            method="POST",
            path=f"{API_BASE_PATH}/inventoryUpdate",
            headers={"Idempotency-Key": "key-new"},
            body={
                "inventoryType": "product",
                "action": "activate",
                "orderId": "order-1",
                "orderItemId": "9",
                "inventory": {
                    "@type": "ProductInventoryInput",
                    "productSpecification": {"id": "spec-1"},
                },
            },
        ),
        None,
    )
    assert create["statusCode"] == 201
    update = db_conn.tables["inventory_update"][-1]
    assert update["assigned_system_id"] == "inventory-simulator-2"
    # The seam was called with the new system.
    assert seam.invocations[-1]["system_id"] == "inventory-simulator-2"


def test_assignment_replace_mass_assignment_is_400(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="PUT",
            path=f"{ASSIGNMENT}/product",
            body={"systemId": "x", "baseUrl": "https://evil.example"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "baseUrl" in _body(result)["message"]
    # The assignment is unchanged.
    product = db_conn.tables["inventory_assignment"][0]
    assert product["system_id"] == "inventory-simulator"


def test_assignment_replace_by_system_client_is_403(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    """System clients are deliberately excluded from
    ``manageInventoryAssignment`` (the Cedar policy names only the
    admin/order-operations principals)."""
    vp.decision = "EXPLICIT_DENY"
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="PUT",
            path=f"{ASSIGNMENT}/product",
            body={"systemId": "x"},
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert db_conn.tables["inventory_assignment"][0]["system_id"] == (
        "inventory-simulator"
    )


def test_assignment_get_unknown_type_is_404(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    result = router.handler(
        make_api_event(method="GET", path=f"{ASSIGNMENT}/unknown"), None
    )
    assert result["statusCode"] == 404


# ==========================================================================
# Fallout
# ==========================================================================


def _seed_fallout(db_conn: Any, **overrides: Any) -> str:
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "update_id": str(uuid.uuid4()),
        "order_id": "order-1",
        "order_item_id": "1",
        "system_id": "inventory-simulator",
        "reason": "rejected by the SoT",
        "state": "open",
        "created_at": "2026-12-06T18:06:30+00:00",
        "resolved_at": None,
    }
    row.update(overrides)
    db_conn.seed("inventory_fallout", [row])
    return str(row["id"])


def test_fallout_filters(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    _seed_fallout(db_conn, state="open")
    _seed_fallout(db_conn, state="resolved", system_id="other", order_item_id="2")
    result = router.handler(
        make_api_event(
            method="GET", path=FALLOUT, query_string="state=open&orderId=order-1"
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert result["headers"]["x-total-count"] == "1"
    assert body[0]["state"] == "open"
    assert body[0]["systemId"] == "inventory-simulator"


def test_fallout_get(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    fallout_id = _seed_fallout(db_conn)
    result = router.handler(
        make_api_event(method="GET", path=f"{FALLOUT}/{fallout_id}"), None
    )
    assert result["statusCode"] == 200
    assert _body(result)["id"] == fallout_id
    assert _body(result)["reason"] == "rejected by the SoT"


def test_fallout_unknown_state_filter_is_400(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seeded_assignments: Any
) -> None:
    as_caller(PM)
    result = router.handler(
        make_api_event(method="GET", path=FALLOUT, query_string="state=nope"), None
    )
    assert result["statusCode"] == 400
