"""Unit tests for the service-order list/get/patch handlers (task 4.4).

Driven through the router with the in-memory DSQL — no AWS. Covers the spec
scenarios: paginated collection with totals, product-order filter, read by id
/ unknown 404, merge-patch on a patchable field, the state-guard rejection and
the mass-assignment closure (T-5).

``scope-order-reads-to-assigned-customers`` (task 4.2): the policy-decided read
flow — collection gate and item decisions, customer-scoped totals through the
``product_order_customer`` projection, the ``productOrderId`` filter refusal
(unknown and out-of-scope identical 403 with a ``request.denied`` audit row),
the empty-scope short-circuit, and the fail-closed 503 paths.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfErrorKind
from principals import ORDER_OPERATIONS, PM
from pydantic import BaseModel, ConfigDict, ValidationError

from service_ordering import deps, orders, router

BASE = "/tmf-api/serviceOrderingManagement/v5"
COLLECTION = f"{BASE}/serviceOrder"
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"

#: The product-order ids of the scoped layout (30/customer-a, 20/customer-b,
#: 10/cust-1, 40 no-customer service orders — the spec's 100-order volume).
PO_A = "a1b2c3d4-0000-4000-8000-0000000000a1"
PO_B = "b1b2c3d4-0000-4000-8000-0000000000b2"
PO_C1 = "c1b2c3d4-0000-4000-8000-0000000000c1"
PO_N = "d1b2c3d4-0000-4000-8000-0000000000d4"
UNKNOWN_PO_ID = "7f0c0f0e-0000-4000-8000-000000000000"

#: The TMF ``Error`` body keys only (refusal-integrity assertion).
_TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)

#: Additional scoped principals (the delivered PM/ORDER_OPERATIONS/ADMIN/M2M
#: live in ``principals.py``).
PM_B = Caller(kind="user", subject="pm-b-sub", roles=("customerProjectManager",))
PGM = Caller(kind="user", subject="pgm-sub", roles=("programManager",))
PM_OPS = Caller(
    kind="user",
    subject="pm-ops-sub",
    roles=("customerProjectManager", "orderOperations"),
)
PM_EMPTY = Caller(
    kind="user", subject="pm-empty-sub", roles=("customerProjectManager",)
)
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))
READ_ONLY = Caller(kind="user", subject="ro-sub", roles=("internalReadOnly",))
CATALOG = Caller(kind="user", subject="cat-sub", roles=("catalogManager",))
CLIENT = Caller(kind="client", subject="client-service-ordering-m2m", roles=())


class _ScriptedVP:
    """A policy-client stand-in scripting one decision per call.

    ``FakePolicyClient`` returns a single fixed decision; a single read makes
    the gate decision then the item decision, so the deny/outage tests need
    per-call control (gate ALLOW then item deny/raise).
    """

    def __init__(self, *steps: str | Exception) -> None:
        self.steps = list(steps)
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
        index = len(self.calls) - 1
        step = self.steps[min(index, len(self.steps) - 1)]
        if isinstance(step, Exception):
            raise step
        return IsAuthorizedResult(decision=step)


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _head(result: dict[str, Any]) -> dict[str, Any]:
    return {str(key).lower(): value for key, value in result["headers"].items()}


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("identity_audit_entry", []))


def _assert_tmf_error(result: dict[str, Any], status: int) -> dict[str, Any]:
    """A refusal carries a TMF ``Error`` body only and no count headers."""
    assert result["statusCode"] == status
    body = _body(result)
    assert set(body) <= _TMF_ERROR_KEYS
    assert body["code"] == str(status)
    assert body["reason"]
    assert body["status"] == str(status)
    headers = _head(result)
    assert "x-total-count" not in headers
    assert "x-result-count" not in headers
    assert headers.get("x-correlation-id")
    return body


def _uuid(n: int) -> str:
    return str(uuid.UUID(int=n))


def _seed_scoped_layout(dsql: Any) -> dict[str, str]:
    """Seed the spec's 100 service orders and the identity assignments.

    30 service orders for product order ``PO_A`` (customer-a), 20 for ``PO_B``
    (customer-b), 10 for ``PO_C1`` (cust-1), 40 for ``PO_N`` (no customer).
    States: 4 customer-a, 6 customer-b and 8 no-customer orders ``inProgress``.
    Returns the ids of the first order of each group plus the known ids.
    """
    base = datetime(2026, 12, 1, tzinfo=UTC)
    rows: list[dict[str, Any]] = []
    ids: dict[str, str] = {}
    groups = [
        (0, 30, PO_A, 4, "so_a"),
        (30, 50, PO_B, 6, "so_b"),
        (50, 60, PO_C1, 0, "so_c1"),
        (60, 100, PO_N, 8, "so_n"),
    ]
    for start, end, product_order_id, in_progress, name in groups:
        for index in range(start, end):
            order_id = _uuid(index + 1)
            if index == start:
                ids[name] = order_id
            timestamp = (base + timedelta(minutes=index)).isoformat()
            rows.append(
                {
                    "id": order_id,
                    "product_order_id": product_order_id,
                    "state": "inProgress"
                    if index - start < in_progress
                    else "acknowledged",
                    "category": None,
                    "description": None,
                    "priority": None,
                    "requested_start_date": None,
                    "requested_completion_date": None,
                    "order_payload": {"relatedParty": []},
                    "created_at": timestamp,
                    "updated_at": timestamp,
                }
            )
    dsql.seed("service_order", rows)
    dsql.seed(
        "product_order_customer",
        [
            {
                "product_order_id": PO_A,
                "customer_key": "customer-a",
                "inherited": False,
            },
            {
                "product_order_id": PO_B,
                "customer_key": "customer-b",
                "inherited": False,
            },
            {
                "product_order_id": PO_C1,
                "customer_key": "cust-1",
                "inherited": False,
            },
        ],
    )
    dsql.seed(
        "identity_customer_assignment",
        [
            {"user_id": "pm-sub", "customer_key": "customer-a"},
            {"user_id": "pm-b-sub", "customer_key": "customer-b"},
            {"user_id": "pm1-sub", "customer_key": "customer-a"},
            {"user_id": "pm2-sub", "customer_key": "customer-b"},
            {"user_id": "pm-ops-sub", "customer_key": "customer-a"},
        ],
    )
    dsql.seed(
        "identity_program_assignment",
        [
            {
                "program_manager_user_id": "pgm-sub",
                "project_manager_user_id": "pm1-sub",
            },
            {
                "program_manager_user_id": "pgm-sub",
                "project_manager_user_id": "pm2-sub",
            },
        ],
    )
    return ids


def _seed_order(
    dsql: Any,
    *,
    state: str = "acknowledged",
    product_order_id: str = PO_ID,
    created_at: str = "2026-12-06T18:00:00+00:00",
    **payload: Any,
) -> str:
    order_id = str(uuid.uuid4())
    row: dict[str, Any] = {
        "id": order_id,
        "product_order_id": product_order_id,
        "state": state,
        "category": payload.get("category"),
        "description": payload.get("description"),
        "priority": payload.get("priority"),
        "requested_start_date": payload.get("requested_start_date"),
        "requested_completion_date": payload.get("requested_completion_date"),
        "order_payload": payload.get(
            "order_payload", {"relatedParty": [{"role": "customer", "id": "party-1"}]}
        ),
        "created_at": created_at,
        "updated_at": created_at,
    }
    dsql.seed("service_order", [row])
    return order_id


def _seed_item(dsql: Any, order_id: str, **payload: Any) -> str:
    item_id = str(uuid.uuid4())
    dsql.seed(
        "service_order_item",
        [
            {
                "id": item_id,
                "service_order_id": order_id,
                "action": payload.get("action", "add"),
                "state": payload.get("state", "acknowledged"),
                "product_order_item_id": payload.get("product_order_item_id", "1"),
                "service_specification_id": payload.get(
                    "service_specification_id", "ss-1"
                ),
                "service_role": payload.get("service_role", "CFS"),
                "site_id": payload.get("site_id", "site-a"),
                "rule_version_id": payload.get("rule_version_id", "rv-1"),
                "rule_version_number": payload.get("rule_version_number", 1),
                "last_applied_revision_id": payload.get("last_applied_revision_id"),
                "past_ponr": payload.get("past_ponr", False),
                "ponr_details": payload.get("ponr_details"),
                "characteristics": payload.get(
                    "characteristics", {"bandwidthMbps": 500}
                ),
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return item_id


def _get(order_id: str, **query: Any) -> dict[str, Any]:
    qs = "&".join(f"{k}={v}" for k, v in query.items())
    return router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{order_id}", query_string=qs),
        None,
    )


def _list(query: str = "") -> dict[str, Any]:
    return router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string=query), None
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
            dsql,
            created_at=f"2026-12-{10 + i // 10:02d}T{10 + i % 10:02d}:00:00+00:00",
        )
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="offset=0&limit=10"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "12"
    assert result["headers"]["x-result-count"] == "10"
    assert len(_body(result)) == 10
    second_page = router.handler(
        make_api_event(
            method="GET", path=COLLECTION, query_string="offset=10&limit=10"
        ),
        None,
    )
    assert len(_body(second_page)) == 2


def test_collection_is_filterable_by_product_order(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    """The spec scenario: every returned item belongs to the filtered product
    order; no item of another product order is returned."""
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql, product_order_id=PO_ID)
    _seed_order(dsql, product_order_id=PO_ID)
    _seed_order(dsql, product_order_id="b2c3d4e5-0000-4000-8000-000000000002")
    event = make_api_event(
        method="GET", path=COLLECTION, query_string=f"productOrderId={PO_ID}"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    items = _body(result)
    assert len(items) == 2
    for item in items:
        assert item["relatedEntity"][0]["id"] == PO_ID
    assert result["headers"]["x-total-count"] == "2"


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


def test_invalid_state_filter_is_400(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    event = make_api_event(method="GET", path=COLLECTION, query_string="state=bogus")
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert vp.calls == []  # validation runs before any policy call


def test_non_uuid_product_order_filter_is_400(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    """TM-SO-02: the productOrderId filter is UUID-validated at the boundary."""
    as_caller(ORDER_OPERATIONS)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="productOrderId=../admin"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "productOrderId" in json.loads(result["body"])["message"]
    assert vp.calls == []  # malformed productOrderId is a 400 before policy


def test_unknown_fields_attribute_is_400_never_in_sql(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    """T-7: an unknown ``fields=`` attribute is a 400 and never reaches SQL."""
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="fields=bogusAttribute"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    for sql, _ in dsql.executed:
        assert "bogusAttribute" not in sql


def test_fields_selection_projects(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql, category="enterprise")
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="fields=state,category"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    item = _body(result)[0]
    # Identity fields are always present; the selection adds state/category.
    assert set(item) == {"id", "href", "@type", "state", "category"}


# ==========================================================================
# Read by id
# ==========================================================================


def test_read_by_id_returns_the_order(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, category="enterprise")
    _seed_item(dsql, order_id)
    result = _get(order_id)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == order_id
    assert body["href"] == f"{BASE}/serviceOrder/{order_id}"
    assert body["@type"] == "ServiceOrder"
    assert body["state"] == "acknowledged"
    assert body["category"] == "enterprise"
    # The relatedEntity product-order link is reconstructed from the typed
    # column.
    assert body["relatedEntity"] == [
        {
            "role": "productOrder",
            "@type": "ProductOrderRef",
            "id": PO_ID,
            "href": f"/tmf-api/productOrderingManagement/v5/productOrder/{PO_ID}",
        }
    ]
    # The item carries the traceability fields.
    item = body["serviceOrderItem"][0]
    assert item["productOrderItemId"] == "1"
    assert item["decompositionRuleVersionId"] == "rv-1"
    assert item["decompositionRuleVersionNumber"] == 1
    assert item["pastPONR"] is False
    assert item["service"]["serviceSpecification"]["id"] == "ss-1"
    assert item["service"]["place"] == [{"id": "site-a", "@type": "GeographicSiteRef"}]
    assert item["service"]["serviceCharacteristic"] == [
        {"name": "bandwidthMbps", "value": 500}
    ]
    # Gate then item decision (2 policy calls for a single read).
    assert len(vp.calls) == 2
    assert vp.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert vp.calls[1]["resource"]["entityType"] == "ServiceOrder"


def test_read_by_unknown_id_returns_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _get(str(uuid.uuid4()))
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    assert len(vp.calls) == 1  # gate only; the unknown target needs no item call


def test_read_by_malformed_id_returns_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    result = _get("not-a-uuid")
    assert result["statusCode"] == 404
    assert vp.calls == []  # malformed path id: 0 policy calls


# ==========================================================================
# Merge-patch (T-5 mass-assignment closure + state guard)
# ==========================================================================


def _patch(order_id: str, payload: dict[str, Any], **headers: str) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="PATCH",
            path=f"{COLLECTION}/{order_id}",
            body=payload,
            headers={"Idempotency-Key": "k1", **headers},
        ),
        None,
    )


def test_patch_updates_a_patchable_field(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"description": "updated"})
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["description"] == "updated"


def test_patch_related_party_replaces_the_payload(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"relatedParty": [{"role": "customer", "id": "party-2"}]})
    assert result["statusCode"] == 200
    assert _body(result)["relatedParty"] == [{"role": "customer", "id": "party-2"}]


@pytest.mark.parametrize(
    "key",
    ["state", "id", "href", "serviceOrderItem", "relatedEntity", "orderDate", "bogus"],
)
@pytest.mark.parametrize("state", ["acknowledged", "inProgress", "completed", "held"])
def test_mass_assignment_keys_are_400_in_every_state(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any, key: str, state: str
) -> None:
    """T-5: any key outside the patchable allowlist — including ``state``,
    ``id``, ``serviceOrderItem`` — is a 400 naming the key, in **every**
    state (the 400 fires before the state guard for a non-patchable state)."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state=state)
    result = _patch(order_id, {key: "x"})
    assert result["statusCode"] == 400
    assert key in json.loads(result["body"])["message"]


def test_patch_null_value_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"description": None})
    assert result["statusCode"] == 400


@pytest.mark.parametrize(
    "state",
    ["completed", "failed", "partial", "cancelled", "rejected", "held", "pending"],
)
def test_patch_outside_patchable_states_is_409(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any, state: str
) -> None:
    """The state guard: a patch is accepted only in acknowledged/inProgress;
    every other state is a 409 and leaves the order unchanged."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state=state)
    result = _patch(order_id, {"description": "x"})
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"


def test_patch_without_authorization_is_403(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(PM)  # no manageServiceOrder
    vp.decision = "IMPLICIT_DENY"
    order_id = _seed_order(dsql)
    result = _patch(order_id, {"description": "x"})
    assert result["statusCode"] == 403


def test_validation_error_names_the_nested_offender_path() -> None:
    """DEF-SO-02: an extra key nested in a closed payload is named by its
    full loc path (``serviceOrder.state``), not just the container field
    (``serviceOrder``)."""

    class _Inner(BaseModel):
        model_config = ConfigDict(extra="forbid")
        id: str

    class _Outer(BaseModel):
        model_config = ConfigDict(extra="forbid")
        serviceOrder: _Inner

    with pytest.raises(ValidationError) as excinfo:
        _Outer.model_validate({"serviceOrder": {"id": "x", "state": "y"}})
    error = orders.validation_error(excinfo.value)
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.message is not None
    assert "'serviceOrder.state'" in error.message


# ==========================================================================
# Customer-scoped reads (scope-order-reads-to-assigned-customers, task 4.2)
# ==========================================================================


def test_pm_collection_lists_only_assigned_customers(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)
    layout = _seed_scoped_layout(dsql)
    result = _list("offset=0&limit=50")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "30"
    assert result["headers"]["x-result-count"] == "30"
    items = _body(result)
    assert len(items) == 30
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in items)
    returned = {item["id"] for item in items}
    assert layout["so_b"] not in returned
    assert layout["so_n"] not in returned
    # One collection gate decision; a success read writes no audit row.
    assert len(vp.calls) == 1
    assert vp.calls[0]["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "readServiceOrderData",
    }
    assert vp.calls[0]["resource"] == {
        "entityType": "ServiceOrderCollection",
        "entityId": "collection",
    }
    assert _audit_rows(dsql) == []


def test_pm_collection_paging_counts_only_visible_orders(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)
    _seed_scoped_layout(dsql)
    result = _list("offset=20&limit=10")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "30"
    assert result["headers"]["x-result-count"] == "10"
    items = _body(result)
    assert len(items) == 10
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in items)


def test_pm_state_filter_counts_only_visible_orders(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)
    _seed_scoped_layout(dsql)
    result = _list("state=inProgress")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "4"
    assert result["headers"]["x-result-count"] == "4"
    items = _body(result)
    assert len(items) == 4
    assert all(item["state"] == "inProgress" for item in items)
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in items)


def test_pgm_collection_reads_union_of_supervised_customers(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PGM)
    _seed_scoped_layout(dsql)
    result = _list("limit=100")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "50"
    assert result["headers"]["x-result-count"] == "50"
    items = _body(result)
    assert len(items) == 50
    assert {item["relatedEntity"][0]["id"] for item in items} == {PO_A, PO_B}


def test_mixed_role_caller_reads_all_service_orders(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM_OPS)
    layout = _seed_scoped_layout(dsql)
    result = _list("limit=100")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "100"
    assert result["headers"]["x-result-count"] == "100"
    assert len(_body(result)) == 100
    single = _get(layout["so_n"])
    assert single["statusCode"] == 200
    assert _body(single)["id"] == layout["so_n"]


def test_empty_scope_collection_is_200_empty_without_order_sql(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM_EMPTY)
    _seed_scoped_layout(dsql)
    result = _list("limit=100")
    assert result["statusCode"] == 200
    assert _body(result) == []
    assert result["headers"]["x-total-count"] == "0"
    assert result["headers"]["x-result-count"] == "0"
    # No count/page query and no projection query for the empty short-circuit.
    assert dsql.sql_for("service_order") == []
    assert dsql.sql_for("product_order_customer") == []
    assert len(vp.calls) == 1
    assert _audit_rows(dsql) == []


@pytest.mark.parametrize(
    "caller",
    [ADMIN, ORDER_OPERATIONS, READ_ONLY, CATALOG, CLIENT],
    ids=["admin", "orderOperations", "internalReadOnly", "catalogManager", "client"],
)
def test_unrestricted_callers_read_all_service_orders(
    as_caller: Any, dsql: Any, vp: Any, caller: Caller
) -> None:
    as_caller(caller)
    _seed_scoped_layout(dsql)
    result = _list("limit=100")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "100"
    assert result["headers"]["x-result-count"] == "100"
    assert len(_body(result)) == 100


def test_unrestricted_caller_reads_no_customer_service_order(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ADMIN)
    layout = _seed_scoped_layout(dsql)
    result = _get(layout["so_n"])
    assert result["statusCode"] == 200
    assert _body(result)["id"] == layout["so_n"]
    assert len(vp.calls) == 2
    assert vp.calls[1]["resource"] == {
        "entityType": "ServiceOrder",
        "entityId": layout["so_n"],
    }
    assert vp.calls[1]["context"]["targetCustomers"] == {"set": []}


def test_pm_product_order_filter_in_scope_returns_page(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)
    _seed_scoped_layout(dsql)
    result = _list(f"productOrderId={PO_A}&limit=50")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "30"
    assert result["headers"]["x-result-count"] == "30"
    items = _body(result)
    assert len(items) == 30
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in items)
    assert len(vp.calls) == 1


def test_pm_product_order_filter_out_of_scope_and_unknown_are_identical_403(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)
    _seed_scoped_layout(dsql)
    out_of_scope = _list(f"productOrderId={PO_B}")
    unknown = _list(f"productOrderId={UNKNOWN_PO_ID}")
    no_customer = _list(f"productOrderId={PO_N}")
    for result in (out_of_scope, unknown, no_customer):
        body = _assert_tmf_error(result, 403)
        assert PO_B not in result["body"]
        assert PO_N not in result["body"]
        assert "customer-a" not in result["body"]
        assert "customer-b" not in result["body"]
        assert "customer" not in json.dumps(body)
    # Existence is not disclosed: unknown, out-of-scope and no-customer are the
    # identical 403 body and status.
    assert out_of_scope["statusCode"] == unknown["statusCode"] == 403
    assert out_of_scope["body"] == unknown["body"] == no_customer["body"]
    assert dsql.sql_for("service_order") == []  # no orders and no count loaded
    rows = _audit_rows(dsql)
    assert len(rows) == 3
    for row in rows:
        assert row["action"] == "request.denied"
        assert row["target"] == "ServiceOrderCollection"
        assert row["outcome"] == "denied"
        assert row["actor"] == "pm-sub"
        assert row["actor_kind"] == "user"
        assert row["correlation_id"]
    assert len(vp.calls) == 3  # one gate decision per refused request


def test_pm_empty_scope_product_order_filter_is_403(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM_EMPTY)
    _seed_scoped_layout(dsql)
    result = _list(f"productOrderId={PO_A}")
    _assert_tmf_error(result, 403)
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    assert rows[0]["action"] == "request.denied"
    assert rows[0]["target"] == "ServiceOrderCollection"
    assert len(vp.calls) == 1


def test_unrestricted_unknown_product_order_filter_returns_empty_200(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    _seed_scoped_layout(dsql)
    result = _list(f"productOrderId={UNKNOWN_PO_ID}")
    assert result["statusCode"] == 200
    assert _body(result) == []
    assert result["headers"]["x-total-count"] == "0"
    assert result["headers"]["x-result-count"] == "0"
    assert len(vp.calls) == 1


def test_pm_single_read_assigned_customer_returns_200_with_items(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)
    layout = _seed_scoped_layout(dsql)
    _seed_item(dsql, layout["so_a"])
    result = _get(layout["so_a"])
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == layout["so_a"]
    assert len(body["serviceOrderItem"]) == 1
    assert len(vp.calls) == 2
    assert vp.calls[0]["resource"] == {
        "entityType": "ServiceOrderCollection",
        "entityId": "collection",
    }
    assert vp.calls[1]["resource"] == {
        "entityType": "ServiceOrder",
        "entityId": layout["so_a"],
    }
    assert vp.calls[1]["action"]["actionId"] == "readServiceOrderData"
    assert vp.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": "customer-a"}]
    }
    assert _audit_rows(dsql) == []


def test_pm_single_read_out_of_scope_is_403_after_item_decision(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(PM_B)
    layout = _seed_scoped_layout(dsql)
    _seed_item(dsql, layout["so_a"])
    client = _ScriptedVP("ALLOW", "IMPLICIT_DENY")
    deps.set_vp_client(client)
    result = _get(layout["so_a"])
    _assert_tmf_error(result, 403)
    assert layout["so_a"] not in result["body"]
    assert "customer-a" not in result["body"]
    assert len(client.calls) == 2
    assert client.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert client.calls[1]["resource"] == {
        "entityType": "ServiceOrder",
        "entityId": layout["so_a"],
    }
    assert client.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": "customer-a"}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    assert rows[0]["action"] == "request.denied"
    assert rows[0]["target"] == f"ServiceOrder:{layout['so_a']}"
    assert rows[0]["outcome"] == "denied"
    assert rows[0]["actor"] == "pm-b-sub"


def test_pm_single_read_no_customer_order_is_403(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    layout = _seed_scoped_layout(dsql)
    _seed_item(dsql, layout["so_n"])
    client = _ScriptedVP("ALLOW", "IMPLICIT_DENY")
    deps.set_vp_client(client)
    result = _get(layout["so_n"])
    _assert_tmf_error(result, 403)
    assert layout["so_n"] not in result["body"]
    assert len(client.calls) == 2
    assert client.calls[1]["context"]["targetCustomers"] == {"set": []}
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    assert rows[0]["target"] == f"ServiceOrder:{layout['so_n']}"
    assert rows[0]["action"] == "request.denied"


def test_pm_single_read_unknown_id_is_404_after_gate(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(PM)
    _seed_scoped_layout(dsql)
    result = _get(_uuid(999))
    assert result["statusCode"] == 404
    assert _body(result)["reason"] == "NotFound"
    assert len(vp.calls) == 1
    assert vp.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert _audit_rows(dsql) == []


def test_gate_deny_is_403_with_no_order_load(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    layout = _seed_scoped_layout(dsql)
    client = _ScriptedVP("IMPLICIT_DENY")
    deps.set_vp_client(client)
    listed = _list()
    _assert_tmf_error(listed, 403)
    single = _get(layout["so_a"])
    _assert_tmf_error(single, 403)
    # Gate deny precedes any order/projection load.
    assert dsql.sql_for("service_order") == []
    assert dsql.sql_for("product_order_customer") == []
    assert len(client.calls) == 2  # one gate per request; no item decision
    assert all(
        call["resource"]["entityType"] == "ServiceOrderCollection"
        for call in client.calls
    )
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    assert all(
        row["action"] == "request.denied"
        and row["target"] == "ServiceOrderCollection"
        and row["outcome"] == "denied"
        for row in rows
    )


def test_gate_outage_is_503_before_load(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    layout = _seed_scoped_layout(dsql)
    client = _ScriptedVP(RuntimeError("VP timeout"))
    deps.set_vp_client(client)
    listed = _list()
    body = _assert_tmf_error(listed, 503)
    assert body["reason"] == "PolicyServiceUnavailable"
    single = _get(layout["so_a"])
    body = _assert_tmf_error(single, 503)
    assert body["reason"] == "PolicyServiceUnavailable"
    assert dsql.sql_for("service_order") == []
    assert dsql.sql_for("product_order_customer") == []
    assert len(client.calls) == 2
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    assert all(
        row["action"] == "request.unavailable"
        and row["outcome"] == "failed"
        and row["target"] == "ServiceOrderCollection"
        for row in rows
    )


def test_item_decision_outage_is_503_with_no_order_data(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(PM)
    layout = _seed_scoped_layout(dsql)
    _seed_item(dsql, layout["so_a"])
    client = _ScriptedVP("ALLOW", RuntimeError("VP timeout"))
    deps.set_vp_client(client)
    result = _get(layout["so_a"])
    body = _assert_tmf_error(result, 503)
    assert body["reason"] == "PolicyServiceUnavailable"
    assert layout["so_a"] not in result["body"]
    assert "customer-a" not in result["body"]
    assert len(client.calls) == 2
    assert client.calls[1]["resource"] == {
        "entityType": "ServiceOrder",
        "entityId": layout["so_a"],
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    assert rows[0]["action"] == "request.unavailable"
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["target"] == f"ServiceOrder:{layout['so_a']}"
    assert rows[0]["actor"] == "pm-sub"


def test_policy_force_fail_gate_returns_503(
    as_caller: Any, dsql: Any, vp: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_caller(PM)
    _seed_scoped_layout(dsql)
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")
    result = _list()
    body = _assert_tmf_error(result, 503)
    assert body["reason"] == "PolicyServiceUnavailable"
    assert dsql.sql_for("service_order") == []
    assert len(vp.calls) == 0
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    assert rows[0]["action"] == "request.unavailable"
    assert rows[0]["target"] == "ServiceOrderCollection"


def test_scope_lookup_failure_is_503_without_audit_row(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_caller(PM)
    _seed_scoped_layout(dsql)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("directory unavailable")

    monkeypatch.setattr("galaxy_common.order_scope.customer_scope", fail)
    result = _list()
    body = _assert_tmf_error(result, 503)
    assert body["reason"] == "PolicyServiceUnavailable"
    assert len(vp.calls) == 1  # gate allowed; the handler-side scope read failed
    assert _audit_rows(dsql) == []


def test_service_order_snapshot_does_not_change_scope(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    """The service order's own ``order_payload.relatedParty`` snapshot is data,
    not scope: the product order's current projection keys decide."""
    as_caller(PM)
    layout = _seed_scoped_layout(dsql)
    row = next(r for r in dsql.tables["service_order"] if r["id"] == layout["so_a"])
    row["order_payload"] = {"relatedParty": [{"role": "customer", "id": "customer-b"}]}
    allowed = _get(layout["so_a"])
    assert allowed["statusCode"] == 200
    as_caller(PM_B)
    client = _ScriptedVP("ALLOW", "IMPLICIT_DENY")
    deps.set_vp_client(client)
    denied = _get(layout["so_a"])
    _assert_tmf_error(denied, 403)
    # The item decision sees the product order's customer-a key, never the
    # snapshot's customer-b.
    assert client.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": "customer-a"}]
    }


def test_product_order_customer_change_moves_service_order_scope(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    # Move PO_A from customer-a to customer-b in the projection.
    dsql.tables["product_order_customer"] = [
        row
        for row in dsql.tables["product_order_customer"]
        if not (row["product_order_id"] == PO_A and row["customer_key"] == "customer-a")
    ] + [{"product_order_id": PO_A, "customer_key": "customer-b", "inherited": False}]
    as_caller(PM_B)
    allowed = _get(so_a)
    assert allowed["statusCode"] == 200
    listed = _list("limit=100")
    assert listed["statusCode"] == 200
    assert listed["headers"]["x-total-count"] == "50"
    as_caller(PM)
    client = _ScriptedVP("ALLOW", "IMPLICIT_DENY")
    deps.set_vp_client(client)
    denied = _get(so_a)
    _assert_tmf_error(denied, 403)
