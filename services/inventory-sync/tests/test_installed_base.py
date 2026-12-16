"""Unit tests for the installed-base read module + read handlers
(add-installed-base-read-and-adopt — tasks 3.1/4.1).

Covers the design's mapping table (200 → stamped entries + totals; 404 by-id;
503 naming the source system), the unassigned 400, the assignment switch (a
read resolves the assignment **per call** — no call to the previous system),
retry-after-recovery, the no-projection-import guarantee, the handler-side
401/403/503/400 gates, the ``maxLength: 256`` mirror (the 257-character pin),
the totals headers and the ``fields=`` allow-list.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from inventory_sync import installed_base, router
from inventory_sync.config import API_BASE_PATH
from inventory_sync.hub_adapter import ConnectorError, ConnectorResult

BASE = API_BASE_PATH


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _patch_auth(monkeypatch: pytest.MonkeyPatch, *, raises: TmfApiError | None) -> None:
    def fake_authenticate(event: Any, config: Any) -> Any:
        if raises is not None:
            raise raises
        return None

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)


ENTRY = {
    "id": "inv-a1b2c3d4e5f6",
    "@type": "Product",
    "status": "active",
    "productSpecification": {"id": "spec-1", "version": "1"},
}


# ==========================================================================
# The read module (task 3.1) — the mapping table
# ==========================================================================


def test_read_by_id_returns_stamped_entry(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """200 → the entry stamped with sourceSystem (the registry entry id) +
    readAt."""
    seam.invoke_result = ConnectorResult(
        status="completed", external_ref=None, data=dict(ENTRY), error=None
    )
    entry, system_id = installed_base.read_by_id("product", "inv-a1b2c3d4e5f6")
    assert system_id == "inventory-simulator"
    assert entry["sourceSystem"] == "inventory-simulator"
    assert entry["readAt"]
    assert entry["id"] == ENTRY["id"]
    # The invoke payload is the by-id {id} shape on the declared operation.
    invocation = seam.invocations[0]
    assert invocation["operation"] == "getProductInventoryById"
    assert invocation["payload"] == {"id": "inv-a1b2c3d4e5f6"}
    assert invocation["system_id"] == "inventory-simulator"


def test_read_by_id_404_maps_to_not_found(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """404 (by-id) → TMF 404 (the entry does not exist in the source of
    truth). The seam collapses the 4xx band — the status is recovered from
    the classified error message."""
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(
            retryable=False, code="target-4xx", message="target responded 404"
        ),
    )
    with pytest.raises(TmfApiError) as excinfo:
        installed_base.read_by_id("product", "nope")
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND


def test_read_by_id_503_names_the_source_system(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """Timeout / 5xx / unreachable → 503 ``SourceSystemUnavailable`` naming
    the source system — never a projection-derived or empty substitute."""
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(
            retryable=True, code="target-timeout", message="read timed out"
        ),
    )
    with pytest.raises(TmfApiError) as excinfo:
        installed_base.read_by_id("service", "svc-1")
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "SourceSystemUnavailable"
    assert "inventory-simulator" in (excinfo.value.message or "")


def test_read_by_id_misconfigured_operation_is_503(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """A misconfigured operation (the hub's unknown-operation) → 503 naming
    the source system."""
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(
            retryable=False, code="unknown-operation", message="no operation"
        ),
    )
    with pytest.raises(TmfApiError) as excinfo:
        installed_base.read_by_id("product", "x")
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "SourceSystemUnavailable"


def test_read_unassigned_type_is_400_naming_the_type(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """Unassigned type → 400 ``NoSourceOfTruthAssigned`` naming the type
    (the resource assignment is NULL in the seed)."""
    with pytest.raises(TmfApiError) as excinfo:
        installed_base.read_by_id("resource", "res-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "NoSourceOfTruthAssigned"
    assert "resource" in (excinfo.value.message or "")
    assert seam.invocations == []  # no call was made


def test_read_collection_carries_offset_limit_and_filters(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """The collection payload always carries offset/limit (defaults 0/50 —
    the falsy-zero pin: offset=0 is present); the filters ride when given."""
    seam.invoke_result = ConnectorResult(
        status="completed",
        external_ref=None,
        data={"value": [dict(ENTRY)]},
        error=None,
    )
    entries, total, system_id = installed_base.read_collection(
        "product",
        customer_id="cust-1",
        site_id="site-1",
        specification_id=None,
        state="active",
        offset=0,
        limit=10,
    )
    invocation = seam.invocations[0]
    assert invocation["operation"] == "listProductInventory"
    assert invocation["payload"] == {
        "customerId": "cust-1",
        "siteId": "site-1",
        "state": "active",
        "offset": 0,
        "limit": 10,
    }
    assert entries[0]["sourceSystem"] == "inventory-simulator"
    assert entries[0]["readAt"]
    # A short page → the exact total.
    assert total == 1
    assert system_id == "inventory-simulator"


def test_read_collection_full_page_total_is_a_lower_bound(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """The seam carries no target headers: a full page's total is the lower
    bound ``offset + limit`` (flagged on the board); a short page is exact."""
    seam.invoke_result = ConnectorResult(
        status="completed",
        external_ref=None,
        data={"value": [dict(ENTRY), dict(ENTRY, id="inv-2")]},
        error=None,
    )
    _entries, total, _system = installed_base.read_collection(
        "product",
        customer_id=None,
        site_id=None,
        specification_id=None,
        state=None,
        offset=0,
        limit=2,
    )
    assert total == 2  # offset + limit — the lower bound


def test_read_follows_the_assignment_switch(
    provider: Any, seam: Any, seeded_assignments: Any, db_conn: Any
) -> None:
    """A read resolves the assignment **per call** — after the switch, the
    new system serves and no call is made to the previous one."""
    seam.invoke_result = ConnectorResult(
        status="completed", external_ref=None, data={"value": []}, error=None
    )
    installed_base.read_collection(
        "product",
        customer_id=None,
        site_id=None,
        specification_id=None,
        state=None,
        offset=0,
        limit=10,
    )
    assert seam.invocations[0]["system_id"] == "inventory-simulator"
    # Switch the assignment to a second registry entry.
    db_conn.tables["inventory_assignment"][0]["system_id"] = "inventory-simulator-2"
    installed_base.read_collection(
        "product",
        customer_id=None,
        site_id=None,
        specification_id=None,
        state=None,
        offset=0,
        limit=10,
    )
    assert seam.invocations[1]["system_id"] == "inventory-simulator-2"
    # No call went to the previous system after the switch.
    assert all(
        call["system_id"] != "inventory-simulator" for call in seam.invocations[1:]
    )


def test_retry_after_recovery_returns_current_entries(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """A read failed with 503 because the source was unavailable; after the
    source becomes readable the same read returns the current entries (the
    source is re-read; nothing is cached)."""
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(retryable=True, code="target-5xx", message="boom"),
    )
    with pytest.raises(TmfApiError):
        installed_base.read_by_id("product", "inv-1")
    seam.invoke_result = ConnectorResult(
        status="completed", external_ref=None, data=dict(ENTRY), error=None
    )
    entry, _system = installed_base.read_by_id("product", "inv-1")
    assert entry["id"] == ENTRY["id"]


def test_read_path_never_imports_the_projection() -> None:
    """The grep pin (task 3.1 verify): no code path from any read to
    ``inventory_projection`` — the read module never imports or references
    the projection."""
    source = Path(installed_base.__file__).resolve().read_text(encoding="utf-8")
    assert "projection" not in source.lower()
    assert "inventory_projection" not in source


# ==========================================================================
# The read handlers (task 4.1) — the auth/authZ gates + the boundary pins
# ==========================================================================


def test_unauthenticated_read_is_tmf_401(
    db_conn: Any, provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_auth(
        monkeypatch,
        raises=TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken"),
    )
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/installedBase/productInventory"),
        None,
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"] == "401"
    assert body["reason"] == "MissingToken"


def test_read_without_permission_is_403(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cedar deny → 403 (the fail-closed ``readInstalledBase`` gate)."""
    _patch_auth(monkeypatch, raises=None)
    vp.decision = "DENY"
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/installedBase/productInventory"),
        None,
    )
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"


def test_read_vp_outage_is_503_never_access(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VP error → 503 ``PolicyServiceUnavailable``, never access."""
    _patch_auth(monkeypatch, raises=None)
    vp.raises = RuntimeError("VP unavailable")
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/installedBase/productInventory"),
        None,
    )
    assert result["statusCode"] == 503
    body = _body(result)
    assert body["reason"] == "PolicyServiceUnavailable"


def test_read_unassigned_type_is_400(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/installedBase/resourceInventory"),
        None,
    )
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "NoSourceOfTruthAssigned"


def test_read_source_timeout_is_503(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario "Source timeout fails the read with 503": the 503 names the
    source system; no projection-derived entries are returned."""
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(retryable=True, code="target-timeout", message="t/o"),
    )
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/installedBase/productInventory"),
        None,
    )
    assert result["statusCode"] == 503
    body = _body(result)
    assert body["reason"] == "SourceSystemUnavailable"
    assert "inventory-simulator" in (body.get("message") or "")


def test_over_length_filter_value_is_400_at_the_boundary(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``maxLength: 256`` mirror pin (SR-TM-2): a 257-character filter
    value is a TMF 400 InvalidInput **at the inventory-sync boundary** and
    never reaches the hub query string (no invoke was made)."""
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    long_value = "x" * 257
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/installedBase/productInventory",
            query_string=f"customerId={long_value}",
        ),
        None,
    )
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "InvalidInput"
    assert seam.invocations == []  # the value never reached the hub


def test_collection_read_is_paginated_with_totals(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario "Collection read is paginated with totals": at most ``limit``
    entries with X-Total-Count / X-Result-Count consistent with the query."""
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    seam.invoke_result = ConnectorResult(
        status="completed",
        external_ref=None,
        data={"value": [dict(ENTRY), dict(ENTRY, id="inv-2")]},
        error=None,
    )
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/installedBase/productInventory",
            query_string="offset=0&limit=10",
        ),
        None,
    )
    assert result["statusCode"] == 200
    headers = {k.lower(): v for k, v in result["headers"].items()}
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == "2"
    assert len(_body(result)) == 2


def test_fields_allow_list_rejects_unknown_attribute(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/installedBase/productInventory",
            query_string="fields=secretColumn",
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"


def test_by_id_read_handler_returns_stamped_entry(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    seam.invoke_result = ConnectorResult(
        status="completed", external_ref=None, data=dict(ENTRY), error=None
    )
    result = router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/installedBase/productInventory/inv-a1b2c3d4e5f6"
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["sourceSystem"] == "inventory-simulator"
    assert body["readAt"]


def test_by_id_read_404(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(
            retryable=False, code="target-4xx", message="target responded 404"
        ),
    )
    result = router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/installedBase/productInventory/nope"
        ),
        None,
    )
    assert result["statusCode"] == 404
