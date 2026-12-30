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
from product_ordering_principals import CPQ_M2M, ORDER_OPERATIONS, PM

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
    """Rewritten auth-only pin (scope-order-reads-to-assigned-customers, task
    3.4 / board m-4818): order reads are policy-decided. The collection gate
    decision on ``ProductOrderCollection`` is made before any order load
    (one decision, no ``targetCustomers``), a scripted deny returns 403 with a
    TMF ``Error`` body and no order-store SQL, and the positive leg (an
    unrestricted caller) is 200 while still making that gate decision."""
    as_caller(ORDER_OPERATIONS)
    vp.decision = "IMPLICIT_DENY"
    denied = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert denied["statusCode"] == 403
    body = _body(denied)
    assert body["code"] == "403"
    assert body["reason"] == "Forbidden"
    assert set(body) <= {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "@type",
    }
    assert "x-total-count" not in denied["headers"]
    assert "x-result-count" not in denied["headers"]
    # The gate decision was made (and denied) before any order load.
    assert len(vp.calls) == 1
    assert vp.calls[0]["action"]["actionId"] == "readProductOrderData"
    assert vp.calls[0]["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in vp.calls[0]["context"]
    assert dsql.sql_for("FROM product_order WHERE") == []
    assert dsql.sql_for("product_order_customer") == []
    audit_rows = dsql.tables.get("identity_audit_entry", [])
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "request.denied"
    assert audit_rows[0]["outcome"] == "denied"
    assert audit_rows[0]["target"] == "ProductOrderCollection"

    # Positive leg with the unrestricted caller: 200 and the same single gate
    # decision (reads are no longer authentication-only with zero VP calls).
    vp.decision = "ALLOW"
    vp.calls.clear()
    dsql.executed.clear()
    allowed = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert allowed["statusCode"] == 200
    assert len(vp.calls) == 1
    assert vp.calls[0]["action"]["actionId"] == "readProductOrderData"
    assert vp.calls[0]["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in vp.calls[0]["context"]
    assert len(dsql.sql_for("SELECT COUNT(*) FROM product_order")) == 1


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


# ==========================================================================
# Action-aware version-state rule — the retired legs (PO-4…PO-7, PO-9;
# allow-retired-versions-for-lifecycle-orders, tasks 1.2/1.3)
# ==========================================================================

#: A retired version the fake catalog serves (same shape and characteristics
#: as the active fixture — retired versions are immutable, so the seeded
#: ``bandwidthMbps`` 10–1000 constraints still apply).
RETIRED_VERSION_ID = "77777777-7777-4777-8777-877777777777"


def _retired_version(catalog: Any, version_id: str = RETIRED_VERSION_ID) -> None:
    """Register a ``retired`` version in the fake catalog — the delivered
    fake-catalog pattern, carrying the active fixture's characteristics (a
    retired version is immutable: its stored constraints still apply)."""
    base = active_version()
    catalog.versions[version_id] = type(base)(
        id=version_id,
        version="1",
        lifecycle_status="retired",
        characteristics=base.characteristics,
    )


def _retired_body(*, action: str = "delete", **overrides: Any) -> dict[str, Any]:
    body = _create_body(spec_id=RETIRED_VERSION_ID, **overrides)
    body["productOrderItem"][0]["action"] = action
    # Lifecycle items (modify/delete) carry the installed-base reference
    # (add-installed-base-read-and-adopt — required on every lifecycle item;
    # the ``installed_base`` fixture scripts the entry's state).
    if action in ("modify", "delete"):
        body["productOrderItem"][0]["installedBaseReference"] = {
            "id": "ib-1",
            "inventoryType": "service",
        }
    return body


def test_delete_item_citing_retired_version_is_accepted(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
    installed_base: Any,
) -> None:
    """PO-4: a disconnect (``delete``) citing a retired version is accepted —
    201 ``acknowledged``, a ``product_spec_usage`` row and exactly one
    ``ProductOrderCreateEvent``."""
    as_caller(CPQ_M2M)
    _retired_version(catalog)
    result = router.handler(_create(_retired_body(action="delete")), None)
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["state"] == "acknowledged"
    # The usage seam row is written for the retired reference as for any one.
    usage = dsql.tables.get("product_spec_usage", [])
    assert len(usage) == 1
    assert str(usage[0]["specification_id"]) == RETIRED_VERSION_ID
    # Exactly one create event for the order.
    create_events = [
        envelope
        for envelope in publisher.published
        if envelope["type"] == "galaxy.product-ordering.ProductOrderCreateEvent"
    ]
    assert len(create_events) == 1
    assert create_events[0]["subject"] == resource["id"]


def test_modify_item_citing_retired_version_is_accepted_and_retrievable(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
    installed_base: Any,
) -> None:
    """PO-5: a change (``modify``) citing a retired version is accepted — 201
    and the retired reference is retrievable from the accepted order."""
    as_caller(CPQ_M2M)
    _retired_version(catalog)
    result = router.handler(_create(_retired_body(action="modify")), None)
    assert result["statusCode"] == 201
    resource = _body(result)
    item = resource["productOrderItem"][0]
    assert item["action"] == "modify"
    assert item["product"]["productSpecification"]["id"] == RETIRED_VERSION_ID
    # The retired reference is retrievable from the stored order.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{resource['id']}"), None
    )
    assert get["statusCode"] == 200
    stored_item = _body(get)["productOrderItem"][0]
    assert stored_item["action"] == "modify"
    assert stored_item["product"]["productSpecification"]["id"] == RETIRED_VERSION_ID


def test_new_sales_item_citing_retired_version_is_400_nothing_stored(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """PO-6: a new-sales (``add``) citing a retired version is rejected with
    the reason — 400 naming item, version, state and reason; NOTHING stored
    (no order, no usage row, no outbox row)."""
    as_caller(CPQ_M2M)
    _retired_version(catalog)
    result = router.handler(_create(_retired_body(action="add")), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    message = error["message"]
    assert "productOrderItem[0]" in message
    assert RETIRED_VERSION_ID in message
    assert "which is in state 'retired'" in message
    assert "not available for new sales" in message
    assert "(item action 'add')" in message
    assert dsql.tables.get("product_order", []) == []
    assert dsql.tables.get("product_spec_usage", []) == []
    assert dsql.tables.get("product_ordering_outbox", []) == []
    assert publisher.published == []


def test_nochange_item_citing_retired_version_is_rejected(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """PO-7: a ``noChange`` item citing a retired version is rejected with the
    reason; nothing stored."""
    as_caller(CPQ_M2M)
    _retired_version(catalog)
    result = router.handler(_create(_retired_body(action="noChange")), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    assert "which is in state 'retired'" in error["message"]
    assert "not available for new sales" in error["message"]
    assert dsql.tables.get("product_order", []) == []
    assert dsql.tables.get("product_spec_usage", []) == []
    assert dsql.tables.get("product_ordering_outbox", []) == []


def test_characteristics_of_retired_version_are_still_validated(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """PO-9: the retired version's stored constraints are still enforced —
    ``bandwidthMbps`` 5000 > 1000 on an accepted-action item is a 400 naming
    the item and the characteristic."""
    as_caller(CPQ_M2M)
    _retired_version(catalog)
    body = _retired_body(action="modify")
    body["productOrderItem"][0]["product"]["productCharacteristic"][0]["value"] = 5000
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    assert "productOrderItem[0]" in error["message"]
    assert "bandwidthMbps" in error["message"]
    assert dsql.tables.get("product_order", []) == []
    assert dsql.tables.get("product_ordering_outbox", []) == []


def test_one_offending_item_rejects_the_whole_order_no_partial_order(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """PO-8: a mixed order — item[0] ``modify``-retired ∥ item[1]
    ``add``-retired — is rejected WHOLE: 400 naming ``productOrderItem[1]``
    and the valid lifecycle item produces no partial order (all-or-nothing;
    threat model §7(2))."""
    as_caller(CPQ_M2M)
    _retired_version(catalog)
    body = _retired_body(action="modify", external_id="ext-mixed-1")
    body["productOrderItem"].append(
        {
            "id": "2",
            "action": "add",  # the offending new-sale item
            "product": {
                "@type": "Product",
                "productSpecification": {
                    "id": RETIRED_VERSION_ID,
                    "version": "1",
                    "@type": "ProductSpecificationRef",
                },
                "productCharacteristic": [
                    {"name": "bandwidthMbps", "valueType": "integer", "value": 200}
                ],
            },
        }
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    assert "productOrderItem[1]" in error["message"]
    assert "not available for new sales" in error["message"]
    # Zero rows anywhere: no order, no usage, no outbox, no event.
    assert dsql.tables.get("product_order", []) == []
    assert dsql.tables.get("product_spec_usage", []) == []
    assert dsql.tables.get("product_ordering_outbox", []) == []
    assert publisher.published == []


def test_revision_modify_onto_retired_version_is_accepted(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
    installed_base: Any,
) -> None:
    """PO-10: a revision whose ``modify`` item cites a retired version is
    accepted — 201, references the original order, the original is unchanged
    apart from the revision relationship."""
    as_caller(CPQ_M2M)
    _retired_version(catalog)
    original = _seed_order(dsql, state="inProgress", external_id="ext-original-1")
    body = _retired_body(
        action="modify",
        external_id="ext-revision-1",
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    revision_id = _body(result)["id"]
    # The revision references the original order.
    revision_get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{revision_id}"), None
    )
    assert any(
        rel["id"] == original and rel["relationshipType"] == "supplements"
        for rel in _body(revision_get).get("orderRelationship", [])
    )
    # The original is unchanged apart from the revision relationship.
    original_get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{original}"), None
    )
    original_body = _body(original_get)
    assert original_body["state"] == "inProgress"
    assert any(
        rel["id"] == revision_id and rel["relationshipType"] == "supplementedBy"
        for rel in original_body.get("orderRelationship", [])
    )
    revisions = dsql.tables.get("product_order_revision", [])
    assert len(revisions) == 1


def test_revision_add_onto_retired_version_is_rejected_original_untouched(
    as_caller: Any, dsql: Any, vp: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """PO-11: a revision whose NEW item ``add``s onto a retired version is
    rejected — 400 naming item + state; the original order is untouched
    (structural: the rejection precedes any write)."""
    as_caller(CPQ_M2M)
    _retired_version(catalog)
    original = _seed_order(dsql, state="inProgress", external_id="ext-original-2")
    body = _retired_body(
        action="add",
        external_id="ext-revision-2",
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    assert "productOrderItem[0]" in error["message"]
    assert "which is in state 'retired'" in error["message"]
    # The original order is untouched: still the only row, state unchanged,
    # no revision link, nothing published.
    assert len(dsql.tables.get("product_order", [])) == 1
    stored = next(row for row in dsql.tables["product_order"] if row["id"] == original)
    assert stored["state"] == "inProgress"
    assert dsql.tables.get("product_order_revision", []) == []
    assert publisher.published == []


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


# ==========================================================================
# Order-customer projection maintenance in the accept transaction (task 2.3;
# ADR-0049; design › Data model §2 accept points)
# ==========================================================================


def _customer_parties(*customer_ids: str) -> list[dict[str, Any]]:
    return [
        {"role": "customer", "partyOrPartyRole": {"id": customer_id}}
        for customer_id in customer_ids
    ]


def _projection_rows(dsql: Any, order_id: str) -> list[tuple[str, bool]]:
    return sorted(
        (str(row["customer_key"]), bool(row["inherited"]))
        for row in dsql.tables.get("product_order_customer", [])
        if str(row["product_order_id"]) == order_id
    )


def test_sync_accept_writes_own_customer_projection_rows(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    """The sync accept writes one own row (``inherited=false``) per distinct
    ``relatedParty`` customer reference, in the same transaction."""
    as_caller(CPQ_M2M)
    body = _create_body(
        relatedParty=_customer_parties("customer-a", "customer-b", "customer-a")
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    order_id = _body(result)["id"]
    assert _projection_rows(dsql, order_id) == [
        ("customer-a", False),
        ("customer-b", False),
    ]


def test_async_accept_writes_own_customer_projection_rows(
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
) -> None:
    """The async SQS accept runs the same core and writes the same own rows."""
    body = _create_body(
        external_id="ext-async-proj-1",
        relatedParty=_customer_parties("customer-a"),
    )
    result = accept.accept_async(
        body, external_id_attribute="ext-async-proj-1", correlation_id="corr-1"
    )
    assert result.outcome == "accepted"
    assert _projection_rows(dsql, result.order_id) == [("customer-a", False)]


def test_transactional_revision_without_related_party_copies_the_source_rows(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    """A transactional revision carrying no ``relatedParty`` copies the
    supplemented order's current projection rows with ``inherited=true``."""
    as_caller(CPQ_M2M)
    original = _seed_order(dsql, state="inProgress", external_id="ext-orig-proj")
    dsql.seed_order_customer(original, "customer-a")
    body = _create_body(
        external_id="ext-rev-proj",
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    revision_id = _body(result)["id"]
    assert _projection_rows(dsql, revision_id) == [("customer-a", True)]
    assert _projection_rows(dsql, original) == [("customer-a", False)]


def test_revision_with_own_customer_references_owns_its_rows(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    """A revision carrying its own customer reference gets its own
    ``inherited=false`` rows, not the supplemented order's rows."""
    as_caller(CPQ_M2M)
    original = _seed_order(dsql, state="inProgress", external_id="ext-orig-own")
    dsql.seed_order_customer(original, "customer-a")
    body = _create_body(
        external_id="ext-rev-own",
        relatedParty=_customer_parties("customer-b"),
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    revision_id = _body(result)["id"]
    assert _projection_rows(dsql, revision_id) == [("customer-b", False)]
    assert _projection_rows(dsql, original) == [("customer-a", False)]


def test_order_without_customer_references_writes_no_projection_rows(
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
    assert dsql.tables.get("product_order_customer", []) == []


def test_transactional_revision_of_no_customer_order_writes_no_projection_rows(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    original = _seed_order(dsql, state="inProgress", external_id="ext-orig-none")
    body = _create_body(
        external_id="ext-rev-none",
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    revision_id = _body(result)["id"]
    assert _projection_rows(dsql, revision_id) == []


def test_duplicate_external_id_rollback_leaves_no_projection_rows(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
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
        result = router.handler(
            _create(
                _create_body(relatedParty=_customer_parties("customer-a")), key="key-x"
            ),
            None,
        )
    finally:
        dsql._unique_violation_on = None
    assert result["statusCode"] == 201
    assert _body(result)["id"] == original_id
    assert dsql.tables.get("product_order_customer", []) == []


def test_routing_rejection_writes_no_projection_rows(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    body = _create_body(place=_sites(12), relatedParty=_customer_parties("customer-a"))
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "IntakeRoutingRejected"
    assert dsql.tables.get("product_order_customer", []) == []


def test_catalog_rejection_writes_no_projection_rows(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body(
        spec_id="99999999-9999-4999-8999-999999999999",
        relatedParty=_customer_parties("customer-a"),
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert dsql.tables.get("product_order_customer", []) == []


def test_hierarchy_rejection_writes_no_projection_rows(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    as_caller(CPQ_M2M)
    body = _create_body(
        relatedParty=_customer_parties("customer-a"),
        projectReference={"id": "proj-incomplete"},
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidReference"
    assert dsql.tables.get("product_order_customer", []) == []
