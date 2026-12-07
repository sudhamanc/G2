"""Unit tests for the service-order list/get/patch handlers (task 4.4).

Driven through the router with the in-memory DSQL — no AWS. Covers the spec
scenarios: paginated collection with totals, product-order filter, read by id
/ unknown 404, merge-patch on a patchable field, the state-guard rejection and
the mass-assignment closure (T-5).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfErrorKind
from principals import ORDER_OPERATIONS, PM
from pydantic import BaseModel, ConfigDict, ValidationError

from service_ordering import orders, router

BASE = "/tmf-api/serviceOrderingManagement/v5"
COLLECTION = f"{BASE}/serviceOrder"
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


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


# ==========================================================================
# Collection retrieval (TMF630)
# ==========================================================================


def test_collection_retrieval_is_paginated_with_totals(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(PM)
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


def test_collection_is_filterable_by_product_order(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: every returned item belongs to the filtered product
    order; no item of another product order is returned."""
    as_caller(PM)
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


def test_collection_is_filterable_by_state(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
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


def test_invalid_state_filter_is_400(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    event = make_api_event(method="GET", path=COLLECTION, query_string="state=bogus")
    result = router.handler(event, None)
    assert result["statusCode"] == 400


def test_non_uuid_product_order_filter_is_400(as_caller: Any, dsql: Any) -> None:
    """TM-SO-02: the productOrderId filter is UUID-validated at the boundary."""
    as_caller(PM)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="productOrderId=../admin"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "productOrderId" in json.loads(result["body"])["message"]


def test_unknown_fields_attribute_is_400_never_in_sql(
    as_caller: Any, dsql: Any
) -> None:
    """T-7: an unknown ``fields=`` attribute is a 400 and never reaches SQL."""
    as_caller(PM)
    _seed_order(dsql)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="fields=bogusAttribute"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    for sql, _ in dsql.executed:
        assert "bogusAttribute" not in sql


def test_fields_selection_projects(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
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


def test_read_by_id_returns_the_order(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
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


def test_read_by_unknown_id_returns_404(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    result = _get(str(uuid.uuid4()))
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"


def test_read_by_malformed_id_returns_404(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    result = _get("not-a-uuid")
    assert result["statusCode"] == 404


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
