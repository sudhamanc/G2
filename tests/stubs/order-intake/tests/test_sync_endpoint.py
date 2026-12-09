"""Unit tests for the stub receiver's sync endpoint (task 5.1, design §7).

Each validation rule producing a named 400, dedupe replay returning the
original status + body with no second order, cancel recording, and
unauthenticated → 401 (T-10).
"""

from __future__ import annotations

from typing import Any

from stub_testkit import valid_product_order


def test_valid_order_is_accepted_with_201_and_location(api: Any) -> None:
    client = api
    status, body, headers = client.call(
        "POST",
        "/productOrder",
        valid_product_order(),
        headers={"Idempotency-Key": "key-1"},
    )
    assert status == 201
    assert body["@type"] == "ProductOrder"
    assert body["state"] == "acknowledged"
    assert body["id"]
    assert headers["location"] == body["href"]
    # the externalId is echoed
    assert body["externalId"][0]["id"] == "ext-1"


def test_unauthenticated_caller_is_rejected() -> None:
    """T-10: unauthenticated → 401 (the real auth path: no token → MissingToken).

    Exercises the real ``galaxy_common.auth`` path directly (no monkeypatched
    authenticate), following the delivered service-catalog precedent. The 401 is
    raised before any store access, so nothing is recorded.
    """
    import json

    from galaxy_common.testing import make_api_event

    from stub_order_intake import router

    event = make_api_event(
        method="POST",
        path="/tmf-api/productOrderingManagement/v5/productOrder",
        headers={},
        body=valid_product_order(),
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    body = json.loads(result["body"])
    assert body["code"] == "401" and body["reason"]


# -- validation rules → named 400s ---------------------------------------------


def test_missing_external_id_is_400(api: Any) -> None:
    client = api
    order = valid_product_order()
    del order["externalId"]
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert payload["reason"] == "InvalidInput"
    assert "externalId" in payload["message"]


def test_empty_external_id_array_is_400(api: Any) -> None:
    client = api
    order = valid_product_order(externalId=[])
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert "externalId" in payload["message"]


def test_external_id_without_id_is_400(api: Any) -> None:
    client = api
    order = valid_product_order(
        externalId=[{"@type": "ExternalIdentifier", "owner": "cpq"}]
    )
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert "externalId" in payload["message"]


def test_empty_product_order_item_is_400(api: Any) -> None:
    client = api
    order = valid_product_order(productOrderItem=[])
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert "productOrderItem" in payload["message"]


def test_item_without_action_is_400(api: Any) -> None:
    client = api
    order = valid_product_order()
    del order["productOrderItem"][0]["action"]
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert "productOrderItem[0].action" in payload["message"]


def test_item_with_invalid_action_is_400(api: Any) -> None:
    client = api
    order = valid_product_order()
    order["productOrderItem"][0]["action"] = "explode"
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert "productOrderItem[0].action" in payload["message"]


def test_item_without_product_is_400_naming_the_item(api: Any) -> None:
    """The invalid-payload template's shape: the 400 names productOrderItem[1].product."""
    client = api
    order = valid_product_order()
    order["productOrderItem"].append({"id": "2", "action": "add"})  # no product
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert payload["message"] == "productOrderItem[1].product is required"


def test_item_without_product_spec_id_is_400(api: Any) -> None:
    client = api
    order = valid_product_order()
    order["productOrderItem"][0]["product"] = {
        "@type": "Product",
        "productSpecification": {},
    }
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert "productSpecification.id" in payload["message"]


def test_empty_place_is_400(api: Any) -> None:
    client = api
    order = valid_product_order(place=[])
    status, payload, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "k"}
    )
    assert status == 400
    assert "place" in payload["message"]


# -- dedupe ----------------------------------------------------------------------


def test_duplicate_idempotency_key_returns_the_original_result(api: Any) -> None:
    """Spec: 'Duplicate submission returns the original result' — no second order."""
    client = api
    status1, body1, _h1 = client.call(
        "POST",
        "/productOrder",
        valid_product_order(),
        headers={"Idempotency-Key": "key-dup"},
    )
    assert status1 == 201
    status2, body2, _h2 = client.call(
        "POST",
        "/productOrder",
        valid_product_order(),
        headers={"Idempotency-Key": "key-dup"},
    )
    assert status2 == 201
    assert body2["id"] == body1["id"]  # the original order, not a second one
    assert body2 == body1


def test_duplicate_external_id_returns_the_original_result(api: Any) -> None:
    """Dedupe on the natural key: a different idempotency key, same externalId."""
    client = api
    status1, body1, _h1 = client.call(
        "POST",
        "/productOrder",
        valid_product_order(),
        headers={"Idempotency-Key": "key-a"},
    )
    assert status1 == 201
    # a new idempotency key but the same externalId (ext-1) → the original order
    status2, body2, _h2 = client.call(
        "POST",
        "/productOrder",
        valid_product_order(),
        headers={"Idempotency-Key": "key-b"},
    )
    assert status2 == 201
    assert body2["id"] == body1["id"]


def test_distinct_external_ids_create_distinct_orders(api: Any) -> None:
    client = api
    order1 = valid_product_order()
    order2 = valid_product_order()
    order2["externalId"][0]["id"] = "ext-2"
    _s1, body1, _h1 = client.call(
        "POST", "/productOrder", order1, headers={"Idempotency-Key": "k1"}
    )
    _s2, body2, _h2 = client.call(
        "POST", "/productOrder", order2, headers={"Idempotency-Key": "k2"}
    )
    assert body1["id"] != body2["id"]


# -- cancellation -----------------------------------------------------------------


def test_cancel_product_order_is_accepted_and_recorded(api: Any) -> None:
    client = api
    status, body, headers = client.call(
        "POST",
        "/cancelProductOrder",
        {
            "@type": "CancelProductOrder",
            "productOrder": {"id": "po-1", "@type": "ProductOrderRef"},
            "cancellationReason": "customer-requested",
        },
    )
    assert status == 201
    assert body["@type"] == "CancelProductOrder"
    assert body["productOrder"] == {"id": "po-1", "@type": "ProductOrderRef"}
    assert body["state"] == "acknowledged"
    assert headers["location"] == body["href"]
    # the cancellation is recorded (stub scope: accepts any order reference)
    from stub_order_intake import deps

    store = deps.get_store()
    record = store._table.get_item(Key=store.cancel_key(body["id"]))["Item"]
    assert record["productOrderId"] == "po-1"
    assert record["state"] == "acknowledged"


def test_cancel_without_product_order_id_is_400(api: Any) -> None:
    client = api
    status, payload, _headers = client.call(
        "POST", "/cancelProductOrder", {"@type": "CancelProductOrder"}
    )
    assert status == 400
    assert "productOrder.id" in payload["message"]


# -- routing ----------------------------------------------------------------------


def test_unknown_route_is_404(api: Any) -> None:
    client = api
    status, _payload, _headers = client.call("POST", "/nonsense", {})
    assert status == 404


def test_get_is_not_accepted(api: Any) -> None:
    client = api
    status, _payload, _headers = client.call("GET", "/productOrder")
    assert status == 404
