"""Unit tests for the item-relationship handlers (task 4.5).

Driven through the router with the in-memory DSQL — no AWS. Covers the spec
scenarios: create and read an item relationship (readable from both items),
a relationship to a missing item rejected (400, nothing stored), the duplicate
pair+type 409 and the either-side list filter.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from product_ordering_principals import ORDER_OPERATIONS

from product_ordering import repository, router

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"


@pytest.fixture(autouse=True)
def _idempotency_table(moto_table: Any) -> Any:
    """The relationship POST is idempotency-wrapped; give them all the table."""
    return moto_table


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_order_with_items(dsql: Any) -> tuple[str, dict[str, str]]:
    """An order with two items; returns (order_id, {item_key: item uuid})."""
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": None,
                "state": "inProgress",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    keys: dict[str, str] = {}
    for key in ("1", "2"):
        item_id = repository.insert_item(
            dsql,
            order_id,
            item_key=key,
            action="add",
            quantity=None,
            product_specification_id="6b1c2d3e-0000-4000-8000-000000000001",
            product_specification_version=None,
            item_payload={"id": key},
        )
        keys[key] = item_id
    return order_id, keys


def _create_rel(
    order_id: str, payload: dict[str, Any], *, key: str = "key-1"
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{COLLECTION}/{order_id}/productOrderItemRelationship",
            headers={"Idempotency-Key": key},
            body=payload,
        ),
        None,
    )


def _rel_payload(item: str, related: str, rel_type: str = "bundles") -> dict[str, Any]:
    return {
        "@type": "ProductOrderItemRelationship",
        "relationshipType": rel_type,
        "productOrderItem": {"@type": "ProductOrderItemRef", "id": item},
        "relatedProductOrderItem": {"@type": "ProductOrderItemRef", "id": related},
    }


# ==========================================================================
# Create and read
# ==========================================================================


def test_create_and_read_an_item_relationship(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id, _keys = _seed_order_with_items(dsql)
    result = _create_rel(order_id, _rel_payload("1", "2"))
    assert result["statusCode"] == 201
    body = _body(result)
    assert (
        body["id"] and body["href"] and body["@type"] == "ProductOrderItemRelationship"
    )
    assert body["relationshipType"] == "bundles"
    assert body["productOrderItem"]["id"] == "1"
    assert body["relatedProductOrderItem"]["id"] == "2"
    assert result["headers"]["location"] == body["href"]

    # Readable from both items (the list filter matches from either side).
    listing = router.handler(
        make_api_event(
            method="GET",
            path=f"{COLLECTION}/{order_id}/productOrderItemRelationship",
            query_string="productOrderItemId=1",
        ),
        None,
    )
    assert listing["statusCode"] == 200
    assert len(_body(listing)) == 1
    listing = router.handler(
        make_api_event(
            method="GET",
            path=f"{COLLECTION}/{order_id}/productOrderItemRelationship",
            query_string="productOrderItemId=2",
        ),
        None,
    )
    assert len(_body(listing)) == 1
    # And from the unfiltered list.
    listing = router.handler(
        make_api_event(
            method="GET",
            path=f"{COLLECTION}/{order_id}/productOrderItemRelationship",
        ),
        None,
    )
    assert listing["headers"]["x-total-count"] == "1"


def test_relationship_to_missing_item_is_rejected(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id, _keys = _seed_order_with_items(dsql)
    result = _create_rel(order_id, _rel_payload("1", "9"))
    assert result["statusCode"] == 400
    assert "'9'" in _body(result)["message"]
    # Nothing stored.
    assert dsql.tables.get("product_order_item_relationship", []) == []


def test_relationship_to_item_of_another_order_is_rejected(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id, _keys = _seed_order_with_items(dsql)
    other_order, _other_keys = _seed_order_with_items(dsql)
    # An item key that exists only in the OTHER order must be rejected here
    # (the same-order constraint, D9).
    repository.insert_item(
        dsql,
        other_order,
        item_key="unique-other",
        action="add",
        quantity=None,
        product_specification_id="6b1c2d3e-0000-4000-8000-000000000001",
        product_specification_version=None,
        item_payload={"id": "unique-other"},
    )
    result = _create_rel(order_id, _rel_payload("1", "unique-other"))
    assert result["statusCode"] == 400
    assert "unique-other" in _body(result)["message"]
    assert dsql.tables.get("product_order_item_relationship", []) == []


def test_duplicate_relationship_is_409(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id, _keys = _seed_order_with_items(dsql)
    first = _create_rel(order_id, _rel_payload("1", "2"), key="key-1")
    assert first["statusCode"] == 201
    second = _create_rel(order_id, _rel_payload("1", "2"), key="key-2")
    assert second["statusCode"] == 409
    assert _body(second)["reason"] == "AlreadyProcessed"


def test_concurrent_duplicate_relationship_race_is_409(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    """CR-PO-02: two concurrent creates with different Idempotency-Keys both
    pass the pre-check; the loser hits ``uq_product_order_item_rel``. The
    UniqueViolation must map to the documented 409 AlreadyProcessed — never a
    500 — and the transaction rolls back cleanly."""
    as_caller(ORDER_OPERATIONS)
    order_id, _keys = _seed_order_with_items(dsql)
    # Simulate the race: the relationship is not visible to the pre-check
    # (nothing stored yet), but the insert collides with a concurrent
    # winner's row via the unique constraint.
    dsql._unique_violation_on = "INSERT INTO product_order_item_relationship"
    try:
        result = _create_rel(order_id, _rel_payload("1", "2"), key="key-race")
    finally:
        dsql._unique_violation_on = None
    assert result["statusCode"] == 409
    body = _body(result)
    assert body["reason"] == "AlreadyProcessed"
    assert body["message"]
    # Nothing stored: the loser's transaction rolled back.
    assert dsql.tables.get("product_order_item_relationship", []) == []


def test_self_relationship_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id, _keys = _seed_order_with_items(dsql)
    result = _create_rel(order_id, _rel_payload("1", "1"))
    assert result["statusCode"] == 400


def test_unsupported_relationship_type_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id, _keys = _seed_order_with_items(dsql)
    result = _create_rel(order_id, _rel_payload("1", "2", rel_type="relatesTo"))
    assert result["statusCode"] == 400


def test_relationship_unknown_order_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _create_rel(str(uuid.uuid4()), _rel_payload("1", "2"))
    assert result["statusCode"] == 404


def test_relationship_list_unknown_fields_is_400(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id, _keys = _seed_order_with_items(dsql)
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{COLLECTION}/{order_id}/productOrderItemRelationship",
            query_string="fields=bogus",
        ),
        None,
    )
    assert result["statusCode"] == 400
