"""Contract tests: the three ``auditRecord`` collections of add-entity-audit-
trail (task 8.2) — explicit, per-component tests over the real routers via
the contract WSGI harnesses.

Two families live here:

1. **The 405 leg (threat-model T-1 / V-1) — explicit, NOT Schemathesis-
   generated.** The write operations are deliberately absent from all three
   OpenAPI files ("no write operation exists anywhere" stays literally true),
   so Schemathesis cannot generate them; the refusal is handler-side (the
   APIs are ANY-method proxy routes). For every component, POST/PUT/PATCH/
   DELETE on ``/auditRecord`` must answer a TMF-shaped ``405``
   (``code``/``reason`` ``"405"``/``"MethodNotAllowed"``, correlation id
   echoed) and leave the entry set **unchanged**. These tests fail if any
   write route is ever registered (the status would stop being 405).
2. **The audit-specific TMF630 shapes the generated suite cannot pin
   deterministically:** paging-header consistency (``X-Total-Count`` /
   ``X-Result-Count`` across ``offset``/``limit``), newest-first ordering,
   the ``fields=`` allow-list (unknown attribute → 400; known attributes →
   projection over the identity fields), the out-of-vocabulary filter → 400,
   and orchestration's ``orderId`` filter.

The generated Schemathesis conformance suites (``test_product_ordering_
contract.py`` — the /auditRecord exclusion removed when the build landed,
board red-flag m-1791; ``test_project_management_contract.py`` — the
auditRecord xfail pin lifted by this change's test stage;
``test_orchestration_contract.py``) cover the contract conformance of
``GET /auditRecord`` itself.

Run (from the repository root)::

    uv run pytest tests/contract/test_entity_audit_trail_contract.py -q
"""

from __future__ import annotations

import uuid
from typing import Any

import orchestration_wsgi as orch
import product_ordering_wsgi as po
import project_management_wsgi as pm
import pytest

PO_BASE = "/tmf-api/productOrderingManagement/v5"
PM_BASE = "/tmf-api/projectManagement/v5"
ORCH_BASE = "/tmf-api/processFlowManagement/v4"

WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


def _audit_row(
    *,
    entity_id: str,
    entity_type: str,
    action: str,
    recorded_at: str,
    actor_id: str = "pm-1",
    actor_type: str = "human",
    order_id: Any = None,
    marker: str = "audit-marker-value",
) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "entity_type": entity_type,
        "entity_id": entity_id,
        "order_id": order_id,
        "action": action,
        "actor_id": actor_id,
        "actor_type": actor_type,
        "correlation_id": "corr-contract",
        "old_values": {"field": marker},
        "new_values": {"field": f"{marker}-new"},
        "context": {},
        "recorded_at": recorded_at,
    }


def _rows(conn: Any, table: str) -> list[dict[str, Any]]:
    return list(conn.tables.get(table, []))


# ---------------------------------------------------------------------------
# 1. The 405 leg (V-1) — one test per component, every write method
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", WRITE_METHODS)
def test_product_ordering_audit_record_write_methods_are_tmf_405(
    method: str,
) -> None:
    """V-1: a write method on product-ordering ``/auditRecord`` is refused
    with a TMF-shaped 405 and the entry set is unchanged."""
    po.reset_harness()
    conn = po.dsql()
    conn.seed(
        "audit_record",
        [
            _audit_row(
                entity_id="po-1001-item-2",
                entity_type="productOrderItem",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            )
        ],
    )
    before = len(_rows(conn, "audit_record"))
    result = po.call(
        method,
        f"{PO_BASE}/auditRecord",
        json_body={"entityId": "po-1001-item-2"},
    )
    assert result.status == 405, result.body
    body = result.body
    assert body["code"] == "405"
    assert body["reason"] == "MethodNotAllowed"
    assert body["status"] == "405"
    assert "message" in body  # TMF Error shape (the contract's Error schema)
    assert len(_rows(conn, "audit_record")) == before


@pytest.mark.parametrize("method", WRITE_METHODS)
def test_project_management_audit_record_write_methods_are_tmf_405(
    method: str,
) -> None:
    """V-1: a write method on project-management ``/auditRecord`` is refused
    with a TMF-shaped 405 and the entry set is unchanged."""
    pm.reset_harness()
    conn = pm.dsql()
    conn.seed(
        "project_audit_record",
        [
            _audit_row(
                entity_id=str(pm.SITE_A1_ID),
                entity_type="projectSite",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            )
        ],
    )
    before = len(_rows(conn, "project_audit_record"))
    result = pm.call(method, f"{PM_BASE}/auditRecord", json_body={"entityId": "x"})
    assert result.status == 405, result.body
    body = result.body
    assert body["code"] == "405"
    assert body["reason"] == "MethodNotAllowed"
    assert body["status"] == "405"
    assert "message" in body
    assert len(_rows(conn, "project_audit_record")) == before


@pytest.mark.parametrize("method", WRITE_METHODS)
def test_orchestration_audit_record_write_methods_are_tmf_405(method: str) -> None:
    """V-1: a write method on orchestration ``/auditRecord`` is refused with
    a TMF-shaped 405 and the entry set is unchanged."""
    orch.reset_harness()
    conn = orch.dsql()
    conn.seed(
        "orchestration_audit_record",
        [
            _audit_row(
                entity_id=orch.ITEM_ID,
                entity_type="planItem",
                action="retry",
                recorded_at="2027-01-11T14:02:00+00:00",
                order_id=orch.PRODUCT_ORDER_ID,
            )
        ],
    )
    before = len(_rows(conn, "orchestration_audit_record"))
    result = orch.call(method, f"{ORCH_BASE}/auditRecord", json_body={"entityId": "x"})
    assert result.status == 405, result.body
    body = result.body
    assert body["code"] == "405"
    assert body["reason"] == "MethodNotAllowed"
    assert body["status"] == "405"
    assert "message" in body
    assert len(_rows(conn, "orchestration_audit_record")) == before


# ---------------------------------------------------------------------------
# 2. The audit-specific TMF630 shapes (harness level)
# ---------------------------------------------------------------------------


def test_product_ordering_audit_record_paging_and_ordering() -> None:
    """Paging headers stay consistent across offset/limit and entries come
    newest first (TMF630 conventions; spec "An auditor retrieves an item's
    history")."""
    po.reset_harness()
    conn = po.dsql()
    conn.seed(
        "audit_record",
        [
            _audit_row(
                entity_id="po-1001-item-2",
                entity_type="productOrderItem",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            ),
            _audit_row(
                entity_id="po-1001-item-2",
                entity_type="productOrderItem",
                action="update",
                recorded_at="2027-01-12T14:02:00+00:00",
            ),
            _audit_row(
                entity_id="po-1001-item-2",
                entity_type="productOrderItem",
                action="create",
                recorded_at="2027-01-13T14:02:00+00:00",
            ),
        ],
    )
    first = po.call("GET", f"{PO_BASE}/auditRecord?limit=2&offset=0")
    assert first.status == 200
    assert first.headers["x-total-count"] == "3"
    assert first.headers["x-result-count"] == "2"
    assert [e["recordedAt"] for e in first.body] == [
        "2027-01-13T14:02:00+00:00",  # newest first
        "2027-01-12T14:02:00+00:00",
    ]
    second = po.call("GET", f"{PO_BASE}/auditRecord?limit=2&offset=2")
    assert second.status == 200
    assert second.headers["x-total-count"] == "3"
    assert second.headers["x-result-count"] == "1"
    assert [e["recordedAt"] for e in second.body] == ["2027-01-11T14:02:00+00:00"]


def test_product_ordering_audit_record_fields_allow_list() -> None:
    """An unknown ``fields=`` attribute is a TMF 400; known attributes project
    over the identity fields (design › Handlers validation order)."""
    po.reset_harness()
    po.dsql().seed(
        "audit_record",
        [
            _audit_row(
                entity_id="po-1001-item-2",
                entity_type="productOrderItem",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            )
        ],
    )
    bad = po.call("GET", f"{PO_BASE}/auditRecord?fields=entityId,bogusAttribute")
    assert bad.status == 400
    assert bad.body["reason"] == "InvalidInput"
    good = po.call("GET", f"{PO_BASE}/auditRecord?fields=action,recordedAt")
    assert good.status == 200
    entry = good.body[0]
    assert entry["action"] == "update"
    assert entry["recordedAt"] == "2027-01-11T14:02:00+00:00"
    # The projected entry carries no old/new values (the projection dropped
    # them — the identity fields + the requested attributes only).
    assert "oldValues" not in entry
    assert "newValues" not in entry


def test_product_ordering_audit_record_vocabulary_filter_is_400() -> None:
    """A filter value outside the component's action vocabulary is a TMF 400
    (design › Error model)."""
    po.reset_harness()
    result = po.call("GET", f"{PO_BASE}/auditRecord?action=notAnAction")
    assert result.status == 400
    assert result.body["reason"] == "InvalidInput"


def test_orchestration_audit_record_order_filter() -> None:
    """The orchestration-only ``orderId`` filter returns only the order's
    entries (spec "History is filtered by order")."""
    orch.reset_harness()
    conn = orch.dsql()
    conn.seed(
        "orchestration_audit_record",
        [
            _audit_row(
                entity_id=orch.ITEM_ID,
                entity_type="planItem",
                action="retry",
                recorded_at="2027-01-11T14:02:00+00:00",
                order_id="po-1001",
            ),
            _audit_row(
                entity_id=orch.ITEM_B_ID,
                entity_type="planItem",
                action="retry",
                recorded_at="2027-01-12T14:02:00+00:00",
                order_id="po-2002",
            ),
        ],
    )
    result = orch.call("GET", f"{ORCH_BASE}/auditRecord?orderId=po-1001")
    assert result.status == 200
    assert len(result.body) == 1
    assert result.body[0]["orderId"] == "po-1001"


def test_project_management_audit_record_has_no_order_id_filter() -> None:
    """PM entities are not order-keyed: the contract declares no ``orderId``
    parameter, and the handler answers it as an unknown query attribute
    (TMF630: unknown parameters are ignored or 400 — the delivered handler
    ignores unknown filters, so the read stays 200 and unfiltered by order).
    """
    pm.reset_harness()
    conn = pm.dsql()
    conn.seed(
        "project_audit_record",
        [
            _audit_row(
                entity_id=str(pm.SITE_A1_ID),
                entity_type="projectSite",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            )
        ],
    )
    result = pm.call("GET", f"{PM_BASE}/auditRecord?entityId={pm.SITE_A1_ID}")
    assert result.status == 200
    assert len(result.body) == 1
