"""Unit tests for the order list/get/patch handlers (task 4.4).

Driven through the router with the in-memory DSQL — no AWS. Covers the spec
scenarios: paginated collection with totals, state filter, read by id /
unknown 404, merge-patch on a patchable field, the final-state patch
rejection and the mass-assignment closure (T-5).

Task 3.1 adds the policy-decided read flow for ``GET /productOrder`` and
``GET /productOrder/{id}``: the collection gate decision runs before any load,
a customer-scoped caller is filtered through ``product_order_customer``, the
single read makes the record decision with the order's effective customer
keys (empty set when none), and denials/outages fail closed (403/503 with a
TMF ``Error`` body and no order data). The read tests that previously used
``PM`` now use the unrestricted ``ORDER_OPERATIONS`` caller they intended.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from product_ordering_principals import ADMIN, CPQ_M2M, ORDER_OPERATIONS, PM

from product_ordering import deps, router

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_order(
    dsql: Any,
    *,
    state: str = "acknowledged",
    created_at: str = "2026-12-06T18:00:00+00:00",
    **payload: Any,
) -> str:
    order_id = str(uuid.uuid4())
    row: dict[str, Any] = {
        "id": order_id,
        "external_id": payload.get("external_id"),
        "state": state,
        "category": payload.get("category"),
        "description": payload.get("description"),
        "priority": payload.get("priority"),
        "requested_start_date": payload.get("requested_start_date"),
        "requested_completion_date": payload.get("requested_completion_date"),
        "expected_completion_date": payload.get("expected_completion_date"),
        "order_payload": payload.get("order_payload", {"@type": "ProductOrder"}),
        "created_at": created_at,
        "updated_at": created_at,
    }
    dsql.seed("product_order", [row])
    return order_id


def _get(order_id: str, **query: Any) -> dict[str, Any]:
    qs = "&".join(f"{k}={v}" for k, v in query.items())
    return router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{order_id}", query_string=qs),
        None,
    )


# ==========================================================================
# Collection retrieval (TMF630)
# ==========================================================================


def test_collection_retrieval_is_paginated_with_totals(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    for i in range(12):
        _seed_order(
            dsql, created_at=f"2026-12-{10 + i // 10:02d}T{10 + i % 10:02d}:00:00+00:00"
        )
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="offset=0&limit=10"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "12"
    assert result["headers"]["x-result-count"] == "10"
    assert len(_body(result)) == 10
    # Newest first.
    second_page = router.handler(
        make_api_event(
            method="GET", path=COLLECTION, query_string="offset=10&limit=10"
        ),
        None,
    )
    assert len(_body(second_page)) == 2


def test_collection_is_filterable_by_state(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql, state="acknowledged")
    _seed_order(dsql, state="inProgress")
    _seed_order(dsql, state="inProgress")
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="state=inProgress"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    items = _body(result)
    assert len(items) == 2
    assert all(item["state"] == "inProgress" for item in items)
    assert result["headers"]["x-total-count"] == "2"


def test_invalid_state_filter_is_400(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    event = make_api_event(method="GET", path=COLLECTION, query_string="state=bogus")
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    # Validation precedes the policy decision (0 decisions, 0 queries).
    assert vp.calls == []
    assert dsql.executed == []


def test_unknown_fields_attribute_is_400_never_in_sql(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    """T-7: an unknown ``fields=`` attribute is a 400 and never reaches SQL."""
    as_caller(ORDER_OPERATIONS)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="fields=bogusAttribute"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "bogusAttribute" in _body(result)["message"]
    assert vp.calls == []
    for sql, _params in dsql.executed:
        assert "bogusAttribute" not in sql


def test_fields_selection_keeps_identity_fields(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="fields=category"
    )
    result = router.handler(event, None)
    item = _body(result)[0]
    # Identity (+ required) fields survive the projection.
    assert {"id", "href", "@type", "state"} <= set(item)


# ==========================================================================
# Read by id
# ==========================================================================


def test_read_by_id_returns_order_unknown_is_404(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _get(order_id)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == order_id
    assert body["href"] and body["@type"] == "ProductOrder"
    assert body["state"] == "inProgress"

    missing = _get(str(uuid.uuid4()))
    assert missing["statusCode"] == 404
    body = _body(missing)
    assert body["code"] and body["reason"]


def test_malformed_id_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _get("not-a-uuid")
    assert result["statusCode"] == 404
    # A malformed path id addresses no resource: 404 before any policy call
    # or query (design › Handlers shared flow step 1).
    assert vp.calls == []
    assert dsql.executed == []


# ==========================================================================
# expectedCompletionDate read model (add-four-date-model task 2.4)
# ==========================================================================


def test_expected_completion_date_is_exposed_on_read_and_collection(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(
        dsql,
        state="inProgress",
        expected_completion_date="2027-02-20T00:00:00+00:00",
        requested_completion_date="2027-03-31T00:00:00+00:00",
    )
    read = _get(order_id)
    assert read["statusCode"] == 200
    body = _body(read)
    assert body["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"
    assert body["requestedCompletionDate"] == "2027-03-31T00:00:00+00:00"
    # Absent until set: an order with no committed date omits the attribute.
    other = _seed_order(dsql, state="acknowledged")
    assert "expectedCompletionDate" not in _body(_get(other))
    collection = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert collection["statusCode"] == 200
    items = {item["id"]: item for item in _body(collection)}
    assert items[order_id]["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"


def test_fields_selection_accepts_expected_completion_date(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(
        dsql,
        state="inProgress",
        expected_completion_date="2027-02-20T00:00:00+00:00",
        category="enterprise",
    )
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{COLLECTION}/{order_id}",
            query_string="fields=expectedCompletionDate",
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"
    assert "category" not in body


# ==========================================================================
# Policy-decided reads — GET /productOrder and GET /productOrder/{id}
# (task 3.1; design › Handlers rows 1–2 and shared flow; ADR-0050)
# ==========================================================================

#: The TMF ``Error`` body members (tmf.py ``TmfError``) — the only keys a
#: refusal body may carry.
_TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)


class _OrderReadPolicyClient:
    """Test stand-in evaluating the order-read permits (ADR-0050).

    Records every decision call and decides like the Cedar permits: a
    customer-scoped user (``customerProjectManager``/``programManager`` and
    none of ``admin``/``orderOperations``/``integrationEngineer``/
    ``internalReadOnly``) passes the collection gate and passes a record
    decision only when ``assignedCustomers`` intersects ``targetCustomers``;
    unrestricted users and Client principals always read. When constructed
    with the fake DSQL, it snapshots how many order-store statements ran at
    each decision (proves the gate runs before any load).
    """

    _UNRESTRICTED = frozenset(
        {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
    )
    _SCOPED = frozenset({"customerProjectManager", "programManager"})

    def __init__(self, dsql: Any | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.dsql = dsql
        self.order_sql_counts: list[int] = []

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
        if self.dsql is not None:
            self.order_sql_counts.append(len(_order_store_queries(self.dsql)))
        if principal["entityType"] == "Client":
            return IsAuthorizedResult(decision="ALLOW")
        roles: set[str] = set()
        for entity in entities or []:
            if entity.get("identifier") == principal:
                role_set = entity.get("attributes", {}).get("roles", {}).get("set", [])
                roles = {entry["string"] for entry in role_set}
        if roles & self._UNRESTRICTED or not (roles & self._SCOPED):
            return IsAuthorizedResult(decision="ALLOW")
        resource_type = resource["entityType"]
        if resource_type == "ProductOrderCollection":
            return IsAuthorizedResult(decision="ALLOW")
        if resource_type == "ProductOrder":
            assigned = _cedar_strings(context.get("assignedCustomers"))
            targets = _cedar_strings(context.get("targetCustomers"))
            if assigned & targets:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


def _cedar_strings(value: Any) -> set[str]:
    if not isinstance(value, dict):
        return set()
    return {item["string"] for item in value.get("set", []) if isinstance(item, dict)}


def _install_policy(client: Any) -> Any:
    deps.set_vp_client(client)
    return client


def _order_store_queries(dsql: Any) -> list[str]:
    """Statements that read the order store (never the projection table)."""
    return [
        sql
        for sql, _params in dsql.executed
        if "FROM product_order" in sql and "product_order_customer" not in sql
    ]


def _customer_parties(customer_id: str) -> list[dict[str, Any]]:
    return [{"role": "customer", "partyOrPartyRole": {"id": customer_id}}]


def _seed_read_order(
    dsql: Any,
    *,
    customer: str | None = None,
    state: str = "acknowledged",
    created_at: str = "2026-12-06T18:00:00+00:00",
    external_id: str | None = None,
    with_items: bool = False,
) -> str:
    """Seed an order plus its ``product_order_customer`` projection rows."""
    payload: dict[str, Any] = {"@type": "ProductOrder"}
    if customer is not None:
        payload["relatedParty"] = _customer_parties(customer)
    order_id = _seed_order(
        dsql,
        state=state,
        created_at=created_at,
        external_id=external_id,
        order_payload=payload,
    )
    if customer is not None:
        dsql.seed_order_customer(order_id, customer)
    if with_items:
        for item_key in ("1", "2"):
            dsql.seed(
                "product_order_item",
                [
                    {
                        "id": str(uuid.uuid4()),
                        "order_id": order_id,
                        "item_key": item_key,
                        "action": "add",
                        "quantity": 1,
                        "product_specification_id": str(uuid.uuid4()),
                        "product_specification_version": "1",
                        "item_payload": {"product": {"name": f"item-{item_key}"}},
                        "installed_base_entry_id": None,
                        "installed_base_inventory_type": None,
                        "installed_base_source_system": None,
                        "installed_base_read_at": None,
                        "created_at": "2026-12-06T18:00:01+00:00",
                    }
                ],
            )
    return order_id


def _assert_refusal(result: dict[str, Any], *, forbidden: tuple[str, ...]) -> None:
    """Refusal integrity (T-16): TMF Error keys only, no data, no counts."""
    body = _body(result)
    assert isinstance(body, dict)
    assert set(body) <= _TMF_ERROR_KEYS
    assert body["code"] and body["reason"]
    raw = result["body"] or ""
    for token in forbidden:
        assert token not in raw
    headers = {key.lower() for key in result["headers"]}
    assert "x-total-count" not in headers
    assert "x-result-count" not in headers


def test_scoped_collection_pages_and_counts_only_assigned_customers(
    as_caller: Any, dsql: Any
) -> None:
    policy = _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(PM)
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    visible: set[str] = set()
    for i in range(60):
        visible.add(
            _seed_read_order(
                dsql,
                customer="customer-a",
                created_at=f"2026-12-06T18:{i:02d}:00+00:00",
            )
        )
    hidden: set[str] = set()
    for i in range(17):
        hidden.add(
            _seed_read_order(
                dsql,
                customer="customer-b",
                created_at=f"2026-12-05T18:{i:02d}:00+00:00",
            )
        )
    for i in range(5):
        hidden.add(
            _seed_read_order(
                dsql,
                customer=None,
                created_at=f"2026-12-04T18:{i:02d}:00+00:00",
            )
        )
    first = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="offset=0&limit=50"),
        None,
    )
    assert first["statusCode"] == 200
    assert first["headers"]["x-total-count"] == "60"
    assert first["headers"]["x-result-count"] == "50"
    items = _body(first)
    assert len(items) == 50
    assert {item["id"] for item in items} <= visible
    assert all(
        item["relatedParty"] == _customer_parties("customer-a") for item in items
    )
    # Exactly one collection gate decision, before any order-store query.
    assert len(policy.calls) == 1
    gate = policy.calls[0]
    assert gate["action"]["actionId"] == "readProductOrderData"
    assert gate["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in gate["context"]
    assert policy.order_sql_counts == [0]
    # Count and page share the scoped predicate and the bound scope list.
    scoped_first = dsql.sql_for("EXISTS (SELECT 1 FROM product_order_customer c")
    assert len(scoped_first) == 2
    assert all(params[0] == ["customer-a"] for _sql, params in scoped_first)
    dsql.executed.clear()
    second = router.handler(
        make_api_event(
            method="GET", path=COLLECTION, query_string="offset=50&limit=50"
        ),
        None,
    )
    assert second["statusCode"] == 200
    assert second["headers"]["x-total-count"] == "60"
    assert second["headers"]["x-result-count"] == "10"
    second_items = _body(second)
    assert len(second_items) == 10
    assert {item["id"] for item in second_items} <= visible
    assert (
        not ({item["id"] for item in items} | {item["id"] for item in second_items})
        & hidden
    )
    assert len(policy.calls) == 2
    assert policy.calls[1]["resource"] == gate["resource"]
    assert policy.order_sql_counts == [0, 0]
    scoped = dsql.sql_for("EXISTS (SELECT 1 FROM product_order_customer c")
    assert len(scoped) == 2
    assert all(params[0] == ["customer-a"] for _sql, params in scoped)


def test_scoped_collection_state_filter_counts_only_visible_orders(
    as_caller: Any, dsql: Any
) -> None:
    _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(PM)
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    for i in range(5):
        _seed_read_order(
            dsql,
            customer="customer-a",
            state="inProgress",
            created_at=f"2026-12-06T18:{i:02d}:00+00:00",
        )
    for i in range(7):
        _seed_read_order(
            dsql,
            customer="customer-b",
            state="inProgress",
            created_at=f"2026-12-05T18:{i:02d}:00+00:00",
        )
    for i in range(9):
        _seed_read_order(
            dsql,
            customer=None,
            state="inProgress",
            created_at=f"2026-12-04T18:{i:02d}:00+00:00",
        )
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="state=inProgress"),
        None,
    )
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "5"
    items = _body(result)
    assert len(items) == 5
    assert all(item["state"] == "inProgress" for item in items)
    assert all(
        item["relatedParty"] == _customer_parties("customer-a") for item in items
    )
    # The state condition and the scoped predicate share the predicate list
    # (condition order: state, then scope, with bound params only).
    scoped = dsql.sql_for("EXISTS (SELECT 1 FROM product_order_customer c")
    assert len(scoped) == 2
    assert all(
        params[0] == "inProgress" and params[1] == ["customer-a"]
        for _sql, params in scoped
    )


def test_empty_scope_collection_is_200_zero_without_count_or_page_query(
    as_caller: Any, dsql: Any
) -> None:
    policy = _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(PM)
    _seed_read_order(dsql, customer="customer-a")
    result = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert result["statusCode"] == 200
    assert _body(result) == []
    assert result["headers"]["x-total-count"] == "0"
    assert result["headers"]["x-result-count"] == "0"
    # The gate allowed and the empty scope short-circuited before any count or
    # page query against the order store.
    assert len(policy.calls) == 1
    assert _order_store_queries(dsql) == []


@pytest.mark.parametrize(
    "caller",
    [
        pytest.param(ADMIN, id="admin"),
        pytest.param(ORDER_OPERATIONS, id="orderOperations"),
        pytest.param(
            Caller(kind="user", subject="ie-sub", roles=("integrationEngineer",)),
            id="integrationEngineer",
        ),
        pytest.param(
            Caller(kind="user", subject="ro-sub", roles=("internalReadOnly",)),
            id="internalReadOnly",
        ),
        pytest.param(
            Caller(kind="user", subject="cat-sub", roles=("catalogManager",)),
            id="catalogManager",
        ),
        pytest.param(
            Caller(
                kind="user",
                subject="pm-ops-sub",
                roles=("customerProjectManager", "orderOperations"),
            ),
            id="pm-plus-orderOperations",
        ),
        pytest.param(CPQ_M2M, id="client"),
    ],
)
def test_unrestricted_callers_read_all_orders_including_no_customer(
    as_caller: Any, dsql: Any, caller: Caller
) -> None:
    _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(caller)
    order_a = _seed_read_order(dsql, customer="customer-a")
    order_b = _seed_read_order(dsql, customer="customer-b")
    order_n = _seed_read_order(dsql, customer=None)
    result = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "3"
    assert {item["id"] for item in _body(result)} == {order_a, order_b, order_n}
    # Unrestricted callers keep the existing SQL: no projection predicate and
    # no per-row customer lookup on the collection.
    assert dsql.sql_for("product_order_customer") == []
    read_n = _get(order_n)
    assert read_n["statusCode"] == 200
    assert _body(read_n)["id"] == order_n


def test_scoped_get_assigned_order_is_200_with_items_and_sorted_decisions(
    as_caller: Any, dsql: Any
) -> None:
    policy = _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(PM)
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    order_id = _seed_read_order(
        dsql, customer="customer-a", state="inProgress", with_items=True
    )
    result = _get(order_id)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == order_id
    assert len(body["productOrderItem"]) == 2
    # Two decisions: the collection gate, then the record decision.
    assert len(policy.calls) == 2
    gate, record = policy.calls
    assert gate["action"]["actionId"] == "readProductOrderData"
    assert gate["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in gate["context"]
    assert record["action"]["actionId"] == "readProductOrderData"
    assert record["resource"] == {
        "entityType": "ProductOrder",
        "entityId": order_id,
    }
    assert record["context"]["targetCustomers"] == {"set": [{"string": "customer-a"}]}
    assert "targetCustomer" not in record["context"]
    # Gate before any order-store query; record after the load.
    assert policy.order_sql_counts[0] == 0
    assert policy.order_sql_counts[1] > 0


def test_scoped_get_other_customers_order_is_403_with_tmf_error_only(
    as_caller: Any, dsql: Any
) -> None:
    policy = _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(PM)
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    order_id = _seed_read_order(
        dsql,
        customer="customer-b",
        state="inProgress",
        external_id="ext-b",
        with_items=True,
    )
    result = _get(order_id)
    assert result["statusCode"] == 403
    _assert_refusal(
        result,
        forbidden=(order_id, "externalId", "ext-b", "customer-b", "productOrderItem"),
    )
    assert _body(result)["reason"] == "Forbidden"
    assert len(policy.calls) == 2
    item = policy.calls[1]
    assert item["resource"] == {"entityType": "ProductOrder", "entityId": order_id}
    assert item["context"]["targetCustomers"] == {"set": [{"string": "customer-b"}]}


def test_scoped_get_no_customer_order_is_403_with_empty_target_set(
    as_caller: Any, dsql: Any
) -> None:
    policy = _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(PM)
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    order_id = _seed_read_order(dsql, customer=None)
    result = _get(order_id)
    assert result["statusCode"] == 403
    _assert_refusal(result, forbidden=(order_id,))
    assert len(policy.calls) == 2
    assert policy.calls[1]["resource"]["entityType"] == "ProductOrder"
    assert policy.calls[1]["resource"]["entityId"] == order_id
    assert policy.calls[1]["context"]["targetCustomers"] == {"set": []}


def test_item_decision_receives_sorted_distinct_effective_customer_keys(
    as_caller: Any, dsql: Any
) -> None:
    policy = _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(PM)
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    order_id = _seed_read_order(dsql, customer=None)
    # Seeded out of order; the decision context carries the sorted distinct set.
    dsql.seed_order_customer(order_id, "customer-b")
    dsql.seed_order_customer(order_id, "customer-a")
    result = _get(order_id)
    assert result["statusCode"] == 200
    record = policy.calls[1]
    assert record["context"]["targetCustomers"] == {
        "set": [{"string": "customer-a"}, {"string": "customer-b"}]
    }


def test_scoped_get_unknown_order_is_404_after_gate_only(
    as_caller: Any, dsql: Any
) -> None:
    policy = _install_policy(_OrderReadPolicyClient(dsql))
    as_caller(PM)
    dsql.seed_customer_assignment(PM.subject, "customer-a")
    result = _get(str(uuid.uuid4()))
    assert result["statusCode"] == 404
    assert _body(result)["reason"] == "NotFound"
    # The gate allowed; the unknown id resolves to 404 before the record
    # decision (exactly one policy call).
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"


def test_gate_deny_is_403_with_no_order_load_sql(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    vp.decision = "EXPLICIT_DENY"
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_read_order(dsql, customer="customer-a")
    listing = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    single = _get(order_id)
    for result in (listing, single):
        assert result["statusCode"] == 403
        _assert_refusal(result, forbidden=(order_id,))
        assert _body(result)["reason"] == "Forbidden"
    # Both were refused at the gates: no order-store SQL ran at all.
    assert _order_store_queries(dsql) == []
    assert len(vp.calls) == 2
    assert all(
        call["resource"]["entityType"] == "ProductOrderCollection" for call in vp.calls
    )
    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert len(audit_rows) == 2
    assert all(row["action"] == "request.denied" for row in audit_rows)
    assert all(row["target"] == "ProductOrderCollection" for row in audit_rows)


def test_gate_policy_outage_is_503_before_any_order_load(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    vp.raises = RuntimeError("policy service unavailable")
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_read_order(dsql, customer="customer-a")
    listing = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    single = _get(order_id)
    for result in (listing, single):
        assert result["statusCode"] == 503
        _assert_refusal(result, forbidden=(order_id,))
        body = _body(result)
        assert body["code"] == "503"
        assert body["reason"] == "PolicyServiceUnavailable"
    # Fail closed before any order-store SQL runs.
    assert _order_store_queries(dsql) == []
    assert len(vp.calls) == 2
    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert len(audit_rows) == 2
    assert all(row["action"] == "request.unavailable" for row in audit_rows)
    assert all(row["outcome"] == "failed" for row in audit_rows)


# ==========================================================================
# Merge-patch (T-5)
# ==========================================================================


def _patch(order_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="PATCH",
            path=f"{COLLECTION}/{order_id}",
            headers={"Content-Type": "application/merge-patch+json"},
            body=patch,
        ),
        None,
    )


def test_merge_patch_updates_a_patchable_field(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(
        dsql,
        state="inProgress",
        requested_completion_date="2027-01-15T00:00:00+00:00",
        category="enterprise",
    )
    result = _patch(order_id, {"requestedCompletionDate": "2027-02-01T00:00:00+00:00"})
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["requestedCompletionDate"].startswith("2027-02-01")
    # Every other field is unchanged.
    assert body["category"] == "enterprise"
    assert body["state"] == "inProgress"


def test_merge_patch_sets_expected_completion_date(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _patch(order_id, {"expectedCompletionDate": "2027-02-20T00:00:00+00:00"})
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"
    assert body["state"] == "inProgress"


def test_patching_a_final_state_order_is_rejected(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="completed")
    result = _patch(order_id, {"category": "premium"})
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    # The order is unchanged.
    row = dsql.tables["product_order"][0]
    assert row["state"] == "completed"
    assert row["category"] is None


@pytest.mark.parametrize(
    "state", ["held", "pending", "pendingCancellation", "cancelled"]
)
def test_patching_outside_allowed_states_is_409(
    as_caller: Any, dsql: Any, vp: Any, state: str
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state=state)
    result = _patch(order_id, {"category": "premium"})
    assert result["statusCode"] == 409


@pytest.mark.parametrize(
    "key",
    [
        "state",
        "externalId",
        "productOrderItem",
        "orderRelationship",
        "id",
        "href",
        "creationDate",
    ],
)
def test_mass_assignment_keys_are_400_naming_the_key(
    as_caller: Any, dsql: Any, vp: Any, key: str
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _patch(order_id, {key: "whatever"})
    assert result["statusCode"] == 400
    assert key in _body(result)["message"]
    row = dsql.tables["product_order"][0]
    assert row["state"] == "inProgress"


def test_null_value_in_merge_patch_is_400(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="inProgress")
    result = _patch(order_id, {"category": None})
    assert result["statusCode"] == 400
    assert "category" in _body(result)["message"]


def test_patch_replaces_jsonb_arrays_wholesale(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(
        dsql,
        state="inProgress",
        order_payload={"@type": "ProductOrder", "place": [{"name": "Site A"}]},
    )
    result = _patch(order_id, {"place": [{"name": "Site B"}, {"name": "Site C"}]})
    assert result["statusCode"] == 200
    body = _body(result)
    assert [place["name"] for place in body["place"]] == ["Site B", "Site C"]
