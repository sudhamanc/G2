"""Unit tests for add-catalog-effective-dates-and-promotion task 5.2: the
product-catalog ``auditRecord`` read routes.

Driven through the router with the in-memory DSQL — no AWS. Covers the
filters/paging/``fields=`` conventions, newest-first ordering, the 404 on an
unknown id, the structural 405 on every write method on both audit paths, and
the auth-only 401.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from galaxy_common.testing import make_api_event
from product_catalog_principals import CATALOG_MANAGER

from product_catalog import router

BASE = "/tmf-api/productCatalogManagement/v5"
AUDITS = f"{BASE}/auditRecord"
AUDIT_TABLE = "product_catalog_audit_record"


def _audit_item(id_: str) -> str:
    return f"{AUDITS}/{id_}"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_audit(
    dsql: Any,
    *,
    record_id: str | None = None,
    entity_type: str = "productSpecification",
    entity_id: str = "spec-1",
    action: str = "updated",
    actor_id: str = "cm-sub",
    actor_type: str = "human",
    environment: str = "dev",
    correlation_id: str = "corr-1",
    old_values: dict[str, Any] | None = None,
    new_values: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    recorded_at: str = "2026-12-14T10:00:00+00:00",
) -> str:
    record_id = record_id or str(uuid.uuid4())
    dsql.seed(
        AUDIT_TABLE,
        [
            {
                "id": record_id,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "action": action,
                "actor_id": actor_id,
                "actor_type": actor_type,
                "environment": environment,
                "correlation_id": correlation_id,
                # The writer stores jsonb as JSON strings; the read path parses.
                "old_values": json.dumps(old_values or {}),
                "new_values": json.dumps(new_values or {}),
                "context": json.dumps(context or {}),
                "recorded_at": recorded_at,
            }
        ],
    )
    return record_id


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def test_list_audit_records_filters_paging_headers(as_caller: Any, dsql: Any) -> None:
    # Spec scenario: "The audit trail is filterable and paginated".
    as_caller(CATALOG_MANAGER)
    _seed_audit(
        dsql,
        entity_id="spec-1",
        action="updated",
        recorded_at="2026-12-14T10:00:00+00:00",
    )
    _seed_audit(
        dsql,
        entity_id="spec-2",
        action="created",
        recorded_at="2026-12-14T11:00:00+00:00",
    )
    _seed_audit(
        dsql,
        entity_id="spec-1",
        action="created",
        recorded_at="2026-12-14T09:00:00+00:00",
    )

    # Unfiltered: newest first by recordedAt.
    result = router.handler(make_api_event(method="GET", path=AUDITS), None)
    assert result["statusCode"] == 200
    items = _body(result)
    assert len(items) == 3
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "3"
    # Newest first: 11:00, 10:00, 09:00.
    recorded = [item["recordedAt"] for item in items]
    assert recorded == sorted(recorded, reverse=True)

    # Filter by entityId.
    result = router.handler(
        make_api_event(method="GET", path=AUDITS, query_string="entityId=spec-1"), None
    )
    assert result["statusCode"] == 200
    assert len(_body(result)) == 2
    assert result["headers"]["x-total-count"] == "2"

    # Filter by action.
    result = router.handler(
        make_api_event(method="GET", path=AUDITS, query_string="action=created"), None
    )
    assert len(_body(result)) == 2

    # Filter by entityType.
    result = router.handler(
        make_api_event(
            method="GET", path=AUDITS, query_string="entityType=productSpecification"
        ),
        None,
    )
    assert len(_body(result)) == 3

    # Filter by actorId.
    result = router.handler(
        make_api_event(method="GET", path=AUDITS, query_string="actorId=cm-sub"), None
    )
    assert len(_body(result)) == 3

    # Filter by environment.
    result = router.handler(
        make_api_event(method="GET", path=AUDITS, query_string="environment=dev"), None
    )
    assert len(_body(result)) == 3


def test_list_audit_records_paging_offset_limit(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    for i in range(3):
        _seed_audit(
            dsql, entity_id=f"spec-{i}", recorded_at=f"2026-12-14T1{i}:00:00+00:00"
        )
    result = router.handler(
        make_api_event(method="GET", path=AUDITS, query_string="offset=1&limit=1"), None
    )
    assert result["statusCode"] == 200
    items = _body(result)
    assert len(items) == 1
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "1"


def test_list_audit_records_fields_selection(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    _seed_audit(
        dsql, old_values={"description": "old"}, new_values={"description": "new"}
    )
    result = router.handler(
        make_api_event(method="GET", path=AUDITS, query_string="fields=action,actorId"),
        None,
    )
    assert result["statusCode"] == 200
    item = _body(result)[0]
    # Identity fields always present + the selected fields.
    assert item["id"] and item["href"] and item["@type"] == "AuditRecord"
    assert item["action"] == "updated"
    assert item["actorId"] == "cm-sub"
    # Non-selected non-required fields are absent.
    assert "entityId" not in item


def test_list_audit_records_unknown_field_returns_400(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    result = router.handler(
        make_api_event(method="GET", path=AUDITS, query_string="fields=bogus"), None
    )
    assert result["statusCode"] == 400


def test_list_audit_records_invalid_enum_filter_returns_400(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    result = router.handler(
        make_api_event(method="GET", path=AUDITS, query_string="entityType=bogus"), None
    )
    assert result["statusCode"] == 400


def test_get_audit_record_returns_values(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    record_id = _seed_audit(
        dsql,
        old_values={"description": "old"},
        new_values={"description": "new"},
        context={"operation": "test"},
    )
    result = router.handler(
        make_api_event(method="GET", path=_audit_item(record_id)), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == record_id
    assert body["@type"] == "AuditRecord"
    # The jsonb values are parsed back to objects.
    assert body["oldValues"] == {"description": "old"}
    assert body["newValues"] == {"description": "new"}
    assert body["context"] == {"operation": "test"}


def test_get_unknown_audit_record_returns_404(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    result = router.handler(
        make_api_event(method="GET", path=_audit_item(str(uuid.uuid4()))), None
    )
    assert result["statusCode"] == 404


def test_get_non_uuid_audit_record_returns_404(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    result = router.handler(
        make_api_event(method="GET", path=_audit_item("not-a-uuid")), None
    )
    assert result["statusCode"] == 404


def test_write_methods_on_audit_collection_return_405(
    as_caller: Any, dsql: Any
) -> None:
    # Spec scenario: "Audit records cannot be modified" — every write method on
    # the collection is refused with a TMF-shaped 405; the entry set is unchanged.
    as_caller(CATALOG_MANAGER)
    _seed_audit(dsql)
    before = len(_audit_rows(dsql))
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        result = router.handler(
            make_api_event(method=method, path=AUDITS, body={}), None
        )
        assert result["statusCode"] == 405, method
        body = _body(result)
        assert body["reason"] == "MethodNotAllowed"
        assert body["code"] == "405"
    # The entry set is unchanged (a refused operation writes nothing).
    assert len(_audit_rows(dsql)) == before


def test_write_methods_on_audit_item_return_405(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    record_id = _seed_audit(dsql)
    before = len(_audit_rows(dsql))
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        result = router.handler(
            make_api_event(method=method, path=_audit_item(record_id), body={}), None
        )
        assert result["statusCode"] == 405, method
        assert _body(result)["reason"] == "MethodNotAllowed"
    assert len(_audit_rows(dsql)) == before


def test_unauthenticated_audit_read_returns_401() -> None:
    # No as_caller injection: the real handler-side authenticate rejects the
    # missing bearer token with a TMF-shaped 401 (auth-only read).
    result = router.handler(make_api_event(method="GET", path=AUDITS), None)
    assert result["statusCode"] == 401
