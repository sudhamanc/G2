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
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from product_ordering_principals import ORDER_OPERATIONS

from product_ordering import deps, repository, router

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


# ==========================================================================
# GET relationship read scoping (scope-order-reads-to-assigned-customers)
# ==========================================================================
# Design › Handlers row 3: parse/validate (malformed id 404, no policy call) →
# gate readProductOrderData on ProductOrderCollection before load → load_order
# + list_order_customers in one transaction (unknown 404) → item decision on
# the parent ProductOrder with the order's effective customer keys → 403 with
# no data/count on deny → 200 with page/total from the loaded order.

_PM_ROLES = frozenset({"customerProjectManager", "programManager"})
_UNRESTRICTED_ROLES = frozenset(
    {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
)
_PM = Caller(kind="user", subject="galaxy-pm", roles=("customerProjectManager",))
_TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)


class OrderReadPolicy:
    """Stand-in that evaluates the order-read permits like Verified Permissions
    (role partition, ``assignedCustomers.containsAny(targetCustomers)``, Client
    allow) and records every call. ``forced``/``raises`` script a gate or item
    failure; ``raise_on_call`` limits the failure to one call number."""

    def __init__(
        self,
        *,
        raises: Exception | None = None,
        raise_on_call: int | None = None,
        forced: dict[int, str] | None = None,
    ) -> None:
        self.raises = raises
        self.raise_on_call = raise_on_call
        self.forced = forced or {}
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        call_number = len(self.calls)
        if self.raises is not None and (
            self.raise_on_call is None or self.raise_on_call == call_number
        ):
            raise self.raises
        forced = self.forced.get(call_number)
        if forced is not None:
            return IsAuthorizedResult(decision=forced)
        return IsAuthorizedResult(
            decision=self._decide(principal, resource, context, entities)
        )

    @staticmethod
    def _decide(
        principal: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        if principal["entityType"] == "Client":
            return "ALLOW"
        roles: set[str] = set()
        if entities:
            attributes = entities[0].get("attributes") or {}
            roles_set = attributes.get("roles") or {}
            roles = {entry["string"] for entry in roles_set.get("set", [])}
        scoped = bool(roles & _PM_ROLES) and not (roles & _UNRESTRICTED_ROLES)
        if not scoped:
            return "ALLOW"
        if resource["entityType"] == "ProductOrderCollection":
            return "ALLOW"
        if resource["entityType"] == "ProductOrder":
            target = context.get("targetCustomers") or {}
            targets = {entry["string"] for entry in target.get("set", [])}
            assigned_value = context.get("assignedCustomers") or {}
            assigned = {entry["string"] for entry in assigned_value.get("set", [])}
            if targets and (assigned & targets):
                return "ALLOW"
            return "IMPLICIT_DENY"
        return "IMPLICIT_DENY"


def _list_rel(order_id: str, **query: Any) -> dict[str, Any]:
    qs = "&".join(f"{k}={v}" for k, v in query.items())
    return router.handler(
        make_api_event(
            method="GET",
            path=f"{COLLECTION}/{order_id}/productOrderItemRelationship",
            query_string=qs,
        ),
        None,
    )


def _seed_two_relationships(
    dsql: Any, order_id: str, keys: dict[str, str]
) -> list[str]:
    ids = [
        repository.insert_item_relationship(
            dsql,
            order_id,
            item_id=keys["1"],
            related_item_id=keys["2"],
            relationship_type="bundles",
        ),
        repository.insert_item_relationship(
            dsql,
            order_id,
            item_id=keys["2"],
            related_item_id=keys["1"],
            relationship_type="reliesOn",
        ),
    ]
    return ids


def test_relationship_list_assigned_order_is_200_with_totals(
    as_caller: Any, dsql: Any
) -> None:
    """Spec: A project manager reads their order's item relationships."""
    policy = OrderReadPolicy()
    deps.set_vp_client(policy)
    as_caller(_PM)
    dsql.seed_customer_assignment("galaxy-pm", "customer-a")
    order_id, keys = _seed_order_with_items(dsql)
    dsql.seed_order_customer(order_id, "customer-a")
    _seed_two_relationships(dsql, order_id, keys)

    result = _list_rel(order_id)
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 2
    assert result["headers"]["x-total-count"] == "2"
    assert result["headers"]["x-result-count"] == "2"
    assert {rel["relationshipType"] for rel in body} == {"bundles", "reliesOn"}
    assert {rel["productOrderItem"]["id"] for rel in body} == {"1", "2"}

    # Gate first (collection, no target), then the parent order record with
    # the order's effective customer keys.
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["action"]["actionId"] == "readProductOrderData"
    assert gate["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in gate["context"]
    assert item["resource"] == {"entityType": "ProductOrder", "entityId": order_id}
    assert item["context"]["targetCustomers"] == {"set": [{"string": "customer-a"}]}


def test_relationship_list_out_of_scope_order_is_403_without_data_or_count(
    as_caller: Any, dsql: Any
) -> None:
    """Spec: Item-relationship reads of an out-of-scope order are forbidden."""
    policy = OrderReadPolicy()
    deps.set_vp_client(policy)
    as_caller(_PM)
    dsql.seed_customer_assignment("galaxy-pm", "customer-a")
    order_id, keys = _seed_order_with_items(dsql)
    dsql.seed_order_customer(order_id, "customer-b")
    rel_ids = _seed_two_relationships(dsql, order_id, keys)

    result = _list_rel(order_id)
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert set(body) <= _TMF_ERROR_KEYS
    assert "x-total-count" not in result["headers"]
    assert "x-result-count" not in result["headers"]
    for rel_id in rel_ids:
        assert rel_id not in result["body"]
    assert order_id not in result["body"]
    assert "customer-b" not in result["body"]
    assert "relationshipType" not in result["body"]

    assert len(policy.calls) == 2
    assert policy.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": "customer-b"}]
    }
    audit_rows = [
        row
        for row in dsql.tables.get("identity_audit_entry", [])
        if row["target"] == f"ProductOrder:{order_id}"
    ]
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "request.denied"
    assert audit_rows[0]["outcome"] == "denied"


def test_relationship_list_no_customer_order_is_403_without_data_or_count(
    as_caller: Any, dsql: Any
) -> None:
    """Spec: Item-relationship reads of an order with no customer are 403."""
    policy = OrderReadPolicy()
    deps.set_vp_client(policy)
    as_caller(_PM)
    dsql.seed_customer_assignment("galaxy-pm", "customer-a")
    order_id, keys = _seed_order_with_items(dsql)
    rel_ids = _seed_two_relationships(dsql, order_id, keys)

    result = _list_rel(order_id)
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert set(body) <= _TMF_ERROR_KEYS
    assert "x-total-count" not in result["headers"]
    assert "x-result-count" not in result["headers"]
    for rel_id in rel_ids:
        assert rel_id not in result["body"]
    assert "relationshipType" not in result["body"]

    assert len(policy.calls) == 2
    assert policy.calls[1]["context"]["targetCustomers"] == {"set": []}


def test_relationship_list_unknown_order_is_404_after_gate(
    as_caller: Any, dsql: Any
) -> None:
    """Spec: An unknown product-order id returns 404 (gate decided first)."""
    policy = OrderReadPolicy()
    deps.set_vp_client(policy)
    as_caller(_PM)
    dsql.seed_customer_assignment("galaxy-pm", "customer-a")
    unknown = str(uuid.uuid4())

    result = _list_rel(unknown)
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert set(body) <= _TMF_ERROR_KEYS
    assert "x-total-count" not in result["headers"]
    assert "x-result-count" not in result["headers"]
    # The gate ran; no item decision is made for an unknown order.
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"


def test_relationship_list_malformed_path_id_is_404_with_zero_policy_calls(
    as_caller: Any, dsql: Any
) -> None:
    """A malformed path id is 404 with no policy call and no SQL."""
    policy = OrderReadPolicy()
    deps.set_vp_client(policy)
    as_caller(_PM)

    result = _list_rel("not-a-uuid")
    assert result["statusCode"] == 404
    assert _body(result)["code"] == "404"
    assert policy.calls == []
    assert dsql.executed == []


def test_relationship_list_gate_deny_has_no_order_load(
    as_caller: Any, dsql: Any
) -> None:
    """Gate deny (explicit) returns 403 before any order load and audits."""
    policy = OrderReadPolicy(forced={1: "EXPLICIT_DENY"})
    deps.set_vp_client(policy)
    as_caller(_PM)
    dsql.seed_customer_assignment("galaxy-pm", "customer-a")
    order_id, keys = _seed_order_with_items(dsql)
    dsql.seed_order_customer(order_id, "customer-a")
    rel_ids = _seed_two_relationships(dsql, order_id, keys)

    result = _list_rel(order_id)
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert set(body) <= _TMF_ERROR_KEYS
    assert "x-total-count" not in result["headers"]
    assert "x-result-count" not in result["headers"]
    for rel_id in rel_ids:
        assert rel_id not in result["body"]

    # Only the gate decision ran, and no order SQL was issued.
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert dsql.sql_for("FROM product_order WHERE") == []
    assert dsql.sql_for("FROM product_order_item") == []
    assert dsql.sql_for("FROM product_order_item_relationship") == []
    assert dsql.sql_for("FROM product_order_customer") == []

    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "request.denied"
    assert audit_rows[0]["outcome"] == "denied"
    assert audit_rows[0]["target"] == "ProductOrderCollection"


def test_relationship_list_gate_outage_is_503_without_order_load(
    as_caller: Any, dsql: Any
) -> None:
    """Policy-service outage at the gate fails closed 503 before any load."""
    policy = OrderReadPolicy(raises=RuntimeError("vp unavailable"))
    deps.set_vp_client(policy)
    as_caller(_PM)
    dsql.seed_customer_assignment("galaxy-pm", "customer-a")
    order_id, keys = _seed_order_with_items(dsql)
    dsql.seed_order_customer(order_id, "customer-a")
    _seed_two_relationships(dsql, order_id, keys)

    result = _list_rel(order_id)
    assert result["statusCode"] == 503
    body = _body(result)
    assert body["code"] == "503"
    assert body["reason"] == "PolicyServiceUnavailable"
    assert set(body) <= _TMF_ERROR_KEYS
    assert "x-total-count" not in result["headers"]
    assert "x-result-count" not in result["headers"]
    assert len(policy.calls) == 1
    assert dsql.sql_for("FROM product_order WHERE") == []
    assert dsql.sql_for("FROM product_order_item_relationship") == []
    assert dsql.sql_for("FROM product_order_customer") == []

    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "request.unavailable"
    assert audit_rows[0]["outcome"] == "failed"
    assert audit_rows[0]["target"] == "ProductOrderCollection"


def test_relationship_list_item_outage_is_503_without_data(
    as_caller: Any, dsql: Any
) -> None:
    """An item-decision outage fails closed 503 and discards loaded rows."""
    policy = OrderReadPolicy(raises=RuntimeError("vp unavailable"), raise_on_call=2)
    deps.set_vp_client(policy)
    as_caller(_PM)
    dsql.seed_customer_assignment("galaxy-pm", "customer-a")
    order_id, keys = _seed_order_with_items(dsql)
    dsql.seed_order_customer(order_id, "customer-a")
    rel_ids = _seed_two_relationships(dsql, order_id, keys)

    result = _list_rel(order_id)
    assert result["statusCode"] == 503
    body = _body(result)
    assert body["code"] == "503"
    assert body["reason"] == "PolicyServiceUnavailable"
    assert set(body) <= _TMF_ERROR_KEYS
    assert "x-total-count" not in result["headers"]
    assert "x-result-count" not in result["headers"]
    for rel_id in rel_ids:
        assert rel_id not in result["body"]
    assert len(policy.calls) == 2
    assert policy.calls[1]["resource"]["entityType"] == "ProductOrder"

    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "request.unavailable"
    assert audit_rows[0]["outcome"] == "failed"
    assert audit_rows[0]["target"] == f"ProductOrder:{order_id}"
