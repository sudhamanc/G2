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

from product_ordering import accept, router, seed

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


# ==========================================================================
# Intake routing — mis-routed orders are rejected (task 4.2)
# ==========================================================================


def _sites(count: int) -> list[dict[str, Any]]:
    return [{"code": f"site-{i}"} for i in range(count)]


def test_misrouted_12_site_sync_submission_is_400_naming_the_rule(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    """The spec scenario: the default site-count rule (threshold 10) fires on
    a 12-site order without an agreement reference — 400 naming the rule, no
    order created, no catalog read."""
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    catalog.calls.clear()
    body = _create_body(place=_sites(12))
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "IntakeRoutingRejected"
    assert "More than ten sites requires the agreement path" in error["message"]
    assert "siteCount 12 > 10" in error["message"]
    assert "agreementReference" in error["message"]
    # No order created and NO catalog read (routing runs first).
    assert dsql.tables.get("product_order", []) == []
    assert catalog.calls == []
    assert publisher.published == []


def test_valid_3_site_order_is_accepted_on_the_transactional_path(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    body = _create_body(place=_sites(3))
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["intakePath"] == "transactional"
    assert "agreementReference" not in resource
    assert "contractedValueValidation" not in resource


def test_async_misrouted_submission_is_rejected_the_same_way(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, moto_table: Any
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    body = _create_body(external_id="ext-async-1", place=_sites(12))
    result = accept.accept_async(
        body, external_id_attribute="ext-async-1", correlation_id="corr-1"
    )
    assert result.outcome == "routing-rejected"
    assert result.response.status == 400
    assert result.response.body["reason"] == "IntakeRoutingRejected"
    assert dsql.tables.get("product_order", []) == []


def test_idempotent_resubmission_returns_the_original_rejection(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    """D11: the routing rejection is persisted in the idempotency layer — a
    re-submission with the same key replays the original 400."""
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    body = _create_body(place=_sites(12))
    first = router.handler(_create(body, key="key-1"), None)
    assert first["statusCode"] == 400
    second = router.handler(_create(body, key="key-1"), None)
    assert second["statusCode"] == 400
    assert _body(second) == _body(first)
    assert dsql.tables.get("product_order", []) == []


def test_custom_product_order_without_a_reference_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    body = _create_body(place=_sites(3))
    body["productOrderItem"][0]["product"]["productCharacteristic"].append(
        {"name": "customProduct", "value": True}
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "IntakeRoutingRejected"
    assert "Custom product requires the agreement path" in error["message"]
    assert dsql.tables.get("product_order", []) == []


def test_revision_crossing_the_threshold_is_rejected_original_unchanged(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    original = _seed_order(dsql, state="inProgress")
    body = _create_body(
        external_id="ext-rev-1",
        place=_sites(12),
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "IntakeRoutingRejected"
    # The original order is unchanged: still the only row, state untouched,
    # and no revision link was created.
    assert len(dsql.tables.get("product_order", [])) == 1
    stored = next(row for row in dsql.tables["product_order"] if row["id"] == original)
    assert stored["state"] == "inProgress"
    assert dsql.tables.get("product_order_revision", []) == []


# ==========================================================================
# Agreement path — accept with reference (task 4.3)
# ==========================================================================


def _agreement_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "agr-1",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1"}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": ACTIVE_VERSION_ID},
                "quantity": 5,
            }
        ],
    }
    payload.update(overrides)
    return payload


def _agreement_path_body(**overrides: Any) -> dict[str, Any]:
    body = _create_body(
        place=_sites(3),
        relatedParty=[{"role": "customer", "partyOrPartyRole": {"id": "cust-1"}}],
        requestedCompletionDate="2027-03-01T00:00:00Z",
        agreementReference={
            "id": "agr-1",
            "href": "/tmf-api/agreementManagement/v5/agreement/agr-1",
            "@type": "AgreementRef",
        },
    )
    # D14 (corrected): carrying the agreementReference is the trigger for the
    # agreement path — the read runs regardless of the fired rule. The
    # custom-product characteristic also fires the custom-product rule (both
    # readings agree here); the reference is what places the order on the
    # agreement path.
    body["productOrderItem"][0]["product"]["productCharacteristic"].append(
        {"name": "customProduct", "value": True}
    )
    # The seeded quantity rule compares the ordered quantity (3, within the
    # contracted 5) against the agreement item's contracted quantity.
    body["productOrderItem"][0]["quantity"] = 3
    body.update(overrides)
    return body


def test_agreement_path_accept_records_reference_and_results(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    agreement_client.agreements["agr-1"] = _agreement_payload()
    result = router.handler(_create(_agreement_path_body()), None)
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["intakePath"] == "agreement"
    assert resource["agreementReference"]["id"] == "agr-1"
    assert resource["agreementReference"]["href"] == (
        "/tmf-api/agreementManagement/v5/agreement/agr-1"
    )
    validation_results = resource["contractedValueValidation"]
    assert validation_results["agreementId"] == "agr-1"
    assert len(validation_results["checks"]) == 2  # quantity + completion date
    assert all(check["outcome"] == "pass" for check in validation_results["checks"])
    # The reference + results are retrievable from the order.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{resource['id']}"), None
    )
    assert get["statusCode"] == 200
    assert _body(get)["agreementReference"]["id"] == "agr-1"
    assert _body(get)["intakePath"] == "agreement"
    assert len(_body(get)["contractedValueValidation"]["checks"]) == 2
    # The create event carries the reference + results (D6).
    assert len(publisher.published) == 1
    event_order = publisher.published[0]["data"]["event"]["productOrder"]
    assert event_order["agreementReference"]["id"] == "agr-1"
    assert event_order["intakePath"] == "agreement"
    assert event_order["contractedValueValidation"]["agreementId"] == "agr-1"
    # The hub read used the derived, deterministic idempotency key.
    assert agreement_client.calls[0]["idempotency_key"] == "agreement-read:key-1"


def test_unknown_agreement_is_400_and_nothing_stored(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    # No agreement seeded — the fake raises the target-4xx verdict.
    result = router.handler(_create(_agreement_path_body()), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "AgreementVerificationFailed"
    assert "agr-1" in error["message"]
    assert dsql.tables.get("product_order", []) == []
    assert publisher.published == []


def test_non_active_agreement_is_400_naming_the_state(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    agreement_client.agreements["agr-1"] = _agreement_payload(status="suspended")
    result = router.handler(_create(_agreement_path_body()), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "AgreementVerificationFailed"
    assert "suspended" in error["message"]
    assert dsql.tables.get("product_order", []) == []


def test_customer_that_is_not_a_party_is_400(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    agreement_client.agreements["agr-1"] = _agreement_payload(
        engagedParty=[{"id": "cust-9"}]
    )
    result = router.handler(_create(_agreement_path_body()), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "AgreementVerificationFailed"
    assert "cust-1" in error["message"]
    assert dsql.tables.get("product_order", []) == []


def test_over_quantity_is_400_enumerating_both_values(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    agreement_client.agreements["agr-1"] = _agreement_payload()
    body = _agreement_path_body()
    body["productOrderItem"][0]["quantity"] = 8
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "ContractedValueViolation"
    assert "8" in error["message"]
    assert "5" in error["message"]
    assert dsql.tables.get("product_order", []) == []


def test_agreement_503_retry_creates_exactly_one_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    moto_table: Any,
) -> None:
    """D13: the agreement read failure raises — the idempotency key is not
    consumed; a retry after the system recovers creates exactly one order."""
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    agreement_client.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="AgreementSystemUnavailable"
    )
    first = router.handler(_create(_agreement_path_body(), key="key-1"), None)
    assert first["statusCode"] == 503
    assert _body(first)["reason"] == "AgreementSystemUnavailable"
    assert dsql.tables.get("product_order", []) == []
    # The agreement system recovers; the same key retries.
    agreement_client.raises = None
    agreement_client.agreements["agr-1"] = _agreement_payload()
    second = router.handler(_create(_agreement_path_body(), key="key-1"), None)
    assert second["statusCode"] == 201
    assert len(dsql.tables.get("product_order", [])) == 1


def test_reference_without_a_rule_match_triggers_the_agreement_read(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    moto_table: Any,
) -> None:
    """D14 (corrected) / spec scenario "The agreement read is triggered by the
    reference, not by a rule match": a standard order — no complexity signal,
    within the site-count threshold, so NO routing rule fires — still undergoes
    the agreement read + contracted-value validation because it carries an
    ``agreementReference``, and is accepted with ``intakePath=agreement``."""
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    agreement_client.agreements["agr-1"] = _agreement_payload()
    body = _create_body(
        place=_sites(3),  # 3 sites — the site-count rule (threshold 10) does not fire
        relatedParty=[{"role": "customer", "partyOrPartyRole": {"id": "cust-1"}}],
        requestedCompletionDate="2027-03-01T00:00:00Z",
        agreementReference={
            "id": "agr-1",
            "href": "/tmf-api/agreementManagement/v5/agreement/agr-1",
            "@type": "AgreementRef",
        },
    )
    # No complexity characteristic — no routing rule matches this order.
    body["productOrderItem"][0]["quantity"] = 3  # within the contracted 5
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    resource = _body(result)
    # The reference is the trigger: the order is on the agreement path.
    assert resource["intakePath"] == "agreement"
    assert resource["agreementReference"]["id"] == "agr-1"
    # The agreement read ran (the reference triggered it, not a rule match).
    assert len(agreement_client.calls) == 1
    assert agreement_client.calls[0]["agreement_id"] == "agr-1"
    # The contracted-value validation ran and its results are recorded.
    validation_results = resource["contractedValueValidation"]
    assert validation_results["agreementId"] == "agr-1"
    assert len(validation_results["checks"]) == 2  # quantity + completion date
    assert all(check["outcome"] == "pass" for check in validation_results["checks"])
    # The reference + path are retrievable from the order.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{resource['id']}"), None
    )
    assert get["statusCode"] == 200
    assert _body(get)["intakePath"] == "agreement"
    assert _body(get)["agreementReference"]["id"] == "agr-1"


# ==========================================================================
# Closed payloads for the new fields (T-7)
# ==========================================================================


@pytest.mark.parametrize("key", ["intakePath", "contractedValueValidation"])
def test_create_rejects_server_assigned_intake_fields(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    moto_table: Any,
    key: str,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    body = _create_body()
    body[key] = "agreement"
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert key in _body(result)["message"]
    assert dsql.tables.get("product_order", []) == []


@pytest.mark.parametrize(
    "key", ["agreementReference", "intakePath", "contractedValueValidation"]
)
def test_patch_rejects_the_new_fields(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    moto_table: Any,
    key: str,
) -> None:
    """The ProductOrderUpdate allowlist is unchanged — the three new fields
    are not patchable (T-7)."""
    as_caller(CPQ_M2M)
    order_id = _seed_order(dsql, state="acknowledged")
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{COLLECTION}/{order_id}",
            headers={"Content-Type": "application/merge-patch+json"},
            body={key: "x"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert key in _body(result)["message"]
