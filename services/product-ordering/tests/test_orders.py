"""Unit tests for the order list/get/patch handlers (task 4.4).

Driven through the router with the in-memory DSQL — no AWS. Covers the spec
scenarios: paginated collection with totals, state filter, read by id /
unknown 404, merge-patch on a patchable field, the final-state patch
rejection and the mass-assignment closure (T-5).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from product_ordering_principals import ORDER_OPERATIONS, PM

from product_ordering import router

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
    as_caller: Any, dsql: Any
) -> None:
    as_caller(PM)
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
    assert result["headers"]["x-total-count"] == "2"


def test_invalid_state_filter_is_400(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    event = make_api_event(method="GET", path=COLLECTION, query_string="state=bogus")
    result = router.handler(event, None)
    assert result["statusCode"] == 400


def test_unknown_fields_attribute_is_400_never_in_sql(
    as_caller: Any, dsql: Any
) -> None:
    """T-7: an unknown ``fields=`` attribute is a 400 and never reaches SQL."""
    as_caller(PM)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="fields=bogusAttribute"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "bogusAttribute" in _body(result)["message"]
    for sql, _params in dsql.executed:
        assert "bogusAttribute" not in sql


def test_fields_selection_keeps_identity_fields(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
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


def test_read_by_id_returns_order_unknown_is_404(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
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


def test_malformed_id_is_404(as_caller: Any, dsql: Any) -> None:
    as_caller(PM)
    result = _get("not-a-uuid")
    assert result["statusCode"] == 404


# ==========================================================================
# expectedCompletionDate read model (add-four-date-model task 2.4)
# ==========================================================================


def test_expected_completion_date_is_exposed_on_read_and_collection(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(PM)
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
    as_caller: Any, dsql: Any
) -> None:
    as_caller(PM)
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
