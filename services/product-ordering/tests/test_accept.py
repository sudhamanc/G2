"""Unit tests for the shared accept handler (task 4.3).

Driven through the router with the in-memory DSQL, the fake policy client,
the fake catalog client, the fake hub publisher and the moto idempotency
table — no AWS. Covers the spec scenarios: sync submission creates the order,
re-submission with the same key returns the original result, the unique-
violation cross-entry guard, the 503-then-retry scenario, the catalog
validation 400s (nothing stored), the revision guards and the mass-assignment
closure (T-6).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ACTIVE_VERSION_ID, active_version
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_ordering_principals import CPQ_M2M, PM

from product_ordering import router

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _create_body(
    *,
    external_id: str | None = "ext-1",
    spec_id: str = ACTIVE_VERSION_ID,
    **overrides: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "@type": "ProductOrder",
        "category": "enterprise",
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": spec_id,
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 100}
                    ],
                },
            }
        ],
    }
    if external_id is not None:
        body["externalId"] = [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ]
    body.update(overrides)
    return body


def _create(event_body: dict[str, Any], *, key: str = "key-1") -> dict[str, Any]:
    return make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": key},
        body=event_body,
    )


# ==========================================================================
# Sync submission creates the order
# ==========================================================================


def test_sync_submission_creates_the_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["id"] and body["href"] and body["@type"] == "ProductOrder"
    assert body["state"] == "acknowledged"
    assert result["headers"]["location"] == body["href"]
    # The order is retrievable by id.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{body['id']}"), None
    )
    assert get["statusCode"] == 200
    assert _body(get)["state"] == "acknowledged"
    # Exactly one create event, order-scoped.
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == "galaxy.product-ordering.ProductOrderCreateEvent"
    assert envelope["subject"] == body["id"]
    assert envelope["data"]["event"]["productOrder"]["id"] == body["id"]


def test_reads_make_no_cedar_call(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any
) -> None:
    as_caller(PM)
    result = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert result["statusCode"] == 200
    assert vp.calls == []


# ==========================================================================
# Idempotency: same key returns the original result
# ==========================================================================


def test_sync_resubmission_with_same_key_returns_original(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    first = router.handler(_create(_create_body()), None)
    assert first["statusCode"] == 201
    original_id = _body(first)["id"]
    second = router.handler(_create(_create_body(), key="key-1"), None)
    assert second["statusCode"] == 201
    assert _body(second)["id"] == original_id
    # Exactly one order exists.
    orders = [row for row in dsql.tables.get("product_order", [])]
    assert len(orders) == 1
    # No second event.
    assert len(publisher.published) == 1


def test_unique_violation_returns_original_result_no_second_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    """The cross-entry natural-key guard (D3): an order with the same
    ``externalId`` already exists (created on the other entry) — the create
    resolves to the original, no second order, no second event."""
    as_caller(CPQ_M2M)
    original_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": original_id,
                "external_id": "ext-1",
                "state": "acknowledged",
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
    dsql._unique_violation_on = "INSERT INTO product_order "
    try:
        result = router.handler(_create(_create_body(), key="key-x"), None)
    finally:
        dsql._unique_violation_on = None
    assert result["statusCode"] == 201
    assert _body(result)["id"] == original_id
    # No second order row was committed.
    assert len(dsql.tables.get("product_order", [])) == 1
    # No second event (the outbox row rolled back with the transaction).
    assert publisher.published == []


def test_catalog_503_then_same_key_retry_creates_exactly_one_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    # First attempt: the catalog is unavailable → 503, nothing stored.
    catalog.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="CatalogUnavailable"
    )
    first = router.handler(_create(_create_body(), key="key-1"), None)
    assert first["statusCode"] == 503
    assert _body(first)["reason"] == "CatalogUnavailable"
    assert dsql.tables.get("product_order", []) == []
    # The catalog recovers; the same key retries → exactly one order.
    catalog.raises = None
    second = router.handler(_create(_create_body(), key="key-1"), None)
    assert second["statusCode"] == 201
    assert len(dsql.tables.get("product_order", [])) == 1


# ==========================================================================
# Catalog validation — 400 naming the item, nothing stored
# ==========================================================================


def test_unknown_version_is_400_naming_the_item(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    result = router.handler(
        _create(_create_body(spec_id="99999999-9999-4999-8999-999999999999")), None
    )
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "InvalidInput"
    assert "productOrderItem[0]" in body["message"]
    assert "99999999-9999-4999-8999-999999999999" in body["message"]
    assert dsql.tables.get("product_order", []) == []


def test_draft_version_is_400_naming_the_state(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    draft_id = "88888888-8888-4888-8888-888888888888"
    draft = active_version()
    catalog.versions[draft_id] = type(draft)(
        id=draft_id, version="1", lifecycle_status="draft"
    )
    result = router.handler(_create(_create_body(spec_id=draft_id)), None)
    assert result["statusCode"] == 400
    body = _body(result)
    assert "draft" in body["message"]
    assert dsql.tables.get("product_order", []) == []


def test_bad_characteristic_is_400_naming_item_and_reason(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body()
    body["productOrderItem"][0]["product"]["productCharacteristic"][0]["value"] = 5000
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert "productOrderItem[0]" in error["message"]
    assert "bandwidthMbps" in error["message"]
    assert dsql.tables.get("product_order", []) == []


def test_missing_required_characteristic_is_400(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body()
    del body["productOrderItem"][0]["product"]["productCharacteristic"]
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert "bandwidthMbps" in _body(result)["message"]


# ==========================================================================
# Closed create payload (T-6)
# ==========================================================================


@pytest.mark.parametrize("key", ["state", "id", "href", "creationDate", "unknownKey"])
def test_mass_assignment_keys_are_400_naming_the_key(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    moto_table: Any,
    key: str,
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body()
    body[key] = "inProgress"
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert key in _body(result)["message"]
    assert dsql.tables.get("product_order", []) == []


def test_missing_idempotency_key_is_400(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    event = make_api_event(method="POST", path=COLLECTION, body=_create_body())
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


# ==========================================================================
# Authorization (fail closed)
# ==========================================================================


def test_caller_without_the_action_is_403(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 403
    assert dsql.tables.get("product_order", []) == []


def test_vp_unavailable_is_503_fail_closed(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    vp.raises = RuntimeError("VP timeout")
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert dsql.tables.get("product_order", []) == []


# ==========================================================================
# Revisions (supplements)
# ==========================================================================


def _seed_order(dsql: Any, *, state: str, external_id: str | None = None) -> str:
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": external_id,
                "state": state,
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
    return order_id


def test_revision_of_unknown_order_is_404(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body(
        external_id="ext-2",
        orderRelationship=[
            {
                "id": str(uuid.uuid4()),
                "relationshipType": "supplements",
                "@type": "OrderRelationship",
            }
        ],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 404
    assert dsql.tables.get("product_order", []) == []


def test_revision_of_final_state_order_is_409(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    original = _seed_order(dsql, state="completed")
    body = _create_body(
        external_id="ext-2",
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 409
    # No revision created.
    assert len(dsql.tables.get("product_order", [])) == 1


def test_revision_of_in_flight_order_is_accepted_and_linked(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    original = _seed_order(dsql, state="inProgress")
    body = _create_body(
        external_id="ext-2",
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    revision_id = _body(result)["id"]
    # The relationship is retrievable from both orders.
    original_get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{original}"), None
    )
    assert any(
        rel["id"] == revision_id and rel["relationshipType"] == "supplementedBy"
        for rel in _body(original_get).get("orderRelationship", [])
    )
    revision_get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{revision_id}"), None
    )
    assert any(
        rel["id"] == original and rel["relationshipType"] == "supplements"
        for rel in _body(revision_get).get("orderRelationship", [])
    )


def test_unsupported_relationship_type_is_400(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body(
        orderRelationship=[{"id": str(uuid.uuid4()), "relationshipType": "relatesTo"}]
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400


# ==========================================================================
# Item relationships declared at creation
# ==========================================================================


def test_nested_item_relationship_to_missing_item_is_400(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body()
    body["productOrderItem"].append(
        {
            "id": "2",
            "action": "add",
            "product": {
                "@type": "Product",
                "productSpecification": {"id": ACTIVE_VERSION_ID, "version": "1"},
                "productCharacteristic": [
                    {"name": "bandwidthMbps", "valueType": "integer", "value": 200}
                ],
            },
            "productOrderItemRelationship": [
                {"id": "9", "relationshipType": "bundles"}
            ],
        }
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert "'9'" in _body(result)["message"]
    assert dsql.tables.get("product_order", []) == []


def test_nested_item_relationship_same_order_is_stored(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body()
    body["productOrderItem"].append(
        {
            "id": "2",
            "action": "add",
            "product": {
                "@type": "Product",
                "productSpecification": {"id": ACTIVE_VERSION_ID, "version": "1"},
                "productCharacteristic": [
                    {"name": "bandwidthMbps", "valueType": "integer", "value": 200}
                ],
            },
        }
    )
    body["productOrderItem"][0]["productOrderItemRelationship"] = [
        {"id": "2", "relationshipType": "bundles"}
    ]
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    order_id = _body(result)["id"]
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{order_id}"), None
    )
    item = _body(get)["productOrderItem"][0]
    assert item["productOrderItemRelationship"] == [
        {"id": "2", "relationshipType": "bundles"}
    ]


def test_duplicate_nested_item_relationship_is_400_naming_the_pair(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    """CR-PO-01: a duplicate (item, related item, type) triple inside the
    create payload is a deterministic 400 naming the offender — never a 500
    from the unique constraint, and nothing is stored."""
    as_caller(CPQ_M2M)
    body = _create_body()
    body["productOrderItem"].append(
        {
            "id": "2",
            "action": "add",
            "product": {
                "@type": "Product",
                "productSpecification": {"id": ACTIVE_VERSION_ID, "version": "1"},
                "productCharacteristic": [
                    {"name": "bandwidthMbps", "valueType": "integer", "value": 200}
                ],
            },
        }
    )
    body["productOrderItem"][0]["productOrderItemRelationship"] = [
        {"id": "2", "relationshipType": "bundles"},
        {"id": "2", "relationshipType": "bundles"},  # the duplicate
    ]
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    assert "'2'" in error["message"]
    assert "bundles" in error["message"]
    # Nothing stored: the order rolled back (or was never written).
    assert dsql.tables.get("product_order", []) == []
    assert dsql.tables.get("product_order_item_relationship", []) == []


# ==========================================================================
# product_spec_usage seam (D10/ADR-0009)
# ==========================================================================


def test_spec_usage_rows_written_one_per_distinct_version(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body()
    # Two items referencing the same version → one usage row.
    body["productOrderItem"].append(
        {
            "id": "2",
            "action": "add",
            "product": {
                "@type": "Product",
                "productSpecification": {"id": ACTIVE_VERSION_ID, "version": "1"},
                "productCharacteristic": [
                    {"name": "bandwidthMbps", "valueType": "integer", "value": 200}
                ],
            },
        }
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    usage = dsql.tables.get("product_spec_usage", [])
    assert len(usage) == 1
    assert usage[0]["consumer_component"] == "product-ordering"
    assert usage[0]["external_ref"] == _body(result)["id"]
    assert str(usage[0]["specification_id"]) == ACTIVE_VERSION_ID
