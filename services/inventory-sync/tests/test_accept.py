"""Unit tests for the shared accept handler (task 4.3) — the spec scenarios:

- "Sync submission creates the instruction" (201 ``accepted``, retrievable);
- "Resent update does not double-apply" (unique-violation → original result,
  no second instruction or event);
- "Unassigned inventory type is rejected at submission" (400 naming the type,
  nothing stored);
- each inline-dispatch outcome;
- invalid-payload 400s naming the key (T-5 mass-assignment closure).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from principals import PM, SUBMITTER_M2M

from inventory_sync import router
from inventory_sync.hub_adapter import ConnectorError, ConnectorResult

BASE = "/tmf-api/inventorySyncManagement/v5"
COLLECTION = f"{BASE}/inventoryUpdate"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _create_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "@type": "InventoryUpdate",
        "inventoryType": "product",
        "action": "activate",
        "orderId": "order-1",
        "orderItemId": "1",
        "siteId": "site-a",
        "inventory": {
            "@type": "ProductInventoryInput",
            "productSpecification": {"id": "spec-1", "version": "1"},
        },
    }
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
# Sync submission creates the instruction
# ==========================================================================


def test_sync_submission_creates_the_instruction(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["id"] and body["href"] and body["@type"] == "InventoryUpdate"
    assert body["state"] == "accepted"
    assert result["headers"]["location"] == body["href"]
    # The instruction is retrievable by id.
    get = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{body['id']}"), None
    )
    assert get["statusCode"] == 200
    assert _body(get)["state"] in ("accepted", "sent")
    # Exactly one instruction, one accepted event, order-scoped.
    assert len(db_conn.tables.get("inventory_update", [])) == 1
    accepted_events = [
        env
        for env in publisher.published
        if env["data"]["event"]["inventoryUpdate"]["state"] == "accepted"
    ]
    assert len(accepted_events) == 1
    envelope = accepted_events[0]
    assert envelope["type"] == "galaxy.inventory-sync.InventoryUpdateStateChangeEvent"
    assert envelope["subject"] == body["id"]
    assert envelope["orderid"] == "order-1"
    assert envelope["correlationid"]
    # The projection entry exists (pending, in-flight ref set).
    projections = db_conn.tables.get("inventory_projection", [])
    assert len(projections) == 1
    assert projections[0]["state"] == "pending"
    assert projections[0]["in_flight_update_id"] == body["id"]


def test_reads_make_no_cedar_call(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(PM)
    result = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert result["statusCode"] == 200
    assert vp.calls == []


# ==========================================================================
# Resent update does not double-apply (the cross-entry guard, D3)
# ==========================================================================


def test_resent_update_does_not_double_apply(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    """The same key over the **other** entry (the async channel, a different
    principal) resolves to the original instruction — no second instruction,
    no second event."""
    from inventory_sync import accept

    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 201
    first_id = _body(result)["id"]
    published_after_first = len(publisher.published)

    # The async entry with the same key (no gateway — the UNIQUE guard is the
    # complete redelivery guard).
    duplicate = accept.accept_async(
        _create_body(), idempotency_key="key-1", correlation_id="corr-async"
    )
    assert duplicate.outcome == "duplicate-key"
    assert duplicate.update_id == first_id
    # No second instruction, no second event.
    assert len(db_conn.tables.get("inventory_update", [])) == 1
    assert len(publisher.published) == published_after_first


def test_sync_resend_with_same_key_replays_via_gateway(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    first = router.handler(_create(_create_body()), None)
    assert first["statusCode"] == 201
    second = router.handler(_create(_create_body()), None)
    assert second["statusCode"] == 201
    assert _body(second)["id"] == _body(first)["id"]
    assert len(db_conn.tables.get("inventory_update", [])) == 1


# ==========================================================================
# Unassigned inventory type is rejected at submission
# ==========================================================================


def test_unassigned_inventory_type_is_rejected(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    """Resource is unassigned (the seed): 400 naming the type, **no
    instruction created**."""
    as_caller(SUBMITTER_M2M)
    body = _create_body(
        inventoryType="resource",
        inventory={
            "@type": "ResourceInventoryInput",
            "resourceSpecification": {"id": "ont-1"},
        },
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "NoSourceOfTruthAssigned"
    assert "resource" in error["message"]
    assert db_conn.tables.get("inventory_update", []) == []
    assert publisher.published == []


# ==========================================================================
# Invalid payloads (T-5 mass-assignment closure)
# ==========================================================================


@pytest.mark.parametrize("forbidden_key", ["state", "id", "href", "attempts"])
def test_mass_assignment_keys_are_rejected_naming_the_key(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
    forbidden_key: str,
) -> None:
    as_caller(SUBMITTER_M2M)
    body = _create_body(**{forbidden_key: "injected"})
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    assert forbidden_key in error["message"]
    assert db_conn.tables.get("inventory_update", []) == []


def test_missing_required_field_is_rejected_naming_it(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    body = _create_body()
    del body["inventoryType"]
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert "inventoryType" in _body(result)["message"]


def test_inventory_type_mismatch_is_rejected(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    body = _create_body(
        inventoryType="product",
        inventory={
            "@type": "ServiceInventoryInput",
            "serviceSpecification": {"id": "svc-1"},
        },
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert "does not match" in _body(result)["message"]


def test_missing_idempotency_key_is_rejected(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    event = make_api_event(method="POST", path=COLLECTION, body=_create_body())
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


# ==========================================================================
# Inline-dispatch outcomes (the 201 never gates on them)
# ==========================================================================


def _set_seam_result(seam: Any, result: ConnectorResult) -> None:
    seam.invoke_result = result


def test_inline_dispatch_completed_confirms(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    _set_seam_result(
        seam,
        ConnectorResult(
            status="completed",
            external_ref="inv-1",
            data={"confirmationId": "conf-1"},
            error=None,
        ),
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_create_body()), None)
    # The 201 reports the creation state — the dispatch outcome never gates it.
    assert result["statusCode"] == 201
    assert _body(result)["state"] == "accepted"
    # …but the instruction confirmed inline (two events: instruction + type).
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "confirmed"
    states = [
        env["data"]["event"]["inventoryUpdate"]["state"]
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    ]
    assert states == ["accepted", "confirmed"]
    type_events = [
        env
        for env in publisher.published
        if env["type"] == "galaxy.inventory-sync.ProductStateChangeEvent"
    ]
    assert len(type_events) == 1
    assert type_events[0]["data"]["event"]["product"]["status"] == "active"


def test_inline_dispatch_accepted_marks_sent(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    _set_seam_result(
        seam,
        ConnectorResult(status="accepted", external_ref="inv-1", data=None, error=None),
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 201
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "sent"
    assert update["external_ref"] == "inv-1"
    states = [
        env["data"]["event"]["inventoryUpdate"]["state"]
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    ]
    assert states == ["accepted", "sent"]


def test_inline_dispatch_failed_retryable_stays_accepted(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    _set_seam_result(
        seam,
        ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=True, code="read-timeout", message="timeout"
            ),
        ),
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 201
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "accepted"  # stays cancellable
    assert update["attempts"] == 1
    # No failure event (the state did not change).
    states = [
        env["data"]["event"]["inventoryUpdate"]["state"]
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    ]
    assert states == ["accepted"]


def test_inline_dispatch_failed_permanent_marks_failed(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    _set_seam_result(
        seam,
        ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=False, code="http-409", message="rejected by the SoT"
            ),
        ),
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 201
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "failed"
    fallout = db_conn.tables.get("inventory_fallout", [])
    assert len(fallout) == 1
    assert fallout[0]["reason"] == "rejected by the SoT"
    states = [
        env["data"]["event"]["inventoryUpdate"]["state"]
        for env in publisher.published
        if env["type"].endswith("InventoryUpdateStateChangeEvent")
    ]
    assert states == ["accepted", "failed"]


def test_seam_exception_is_a_retryable_failure(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    seam.invoke_raises = RuntimeError("hub down")
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_create_body()), None)
    assert result["statusCode"] == 201
    update = db_conn.tables["inventory_update"][0]
    assert update["state"] == "accepted"
    assert update["attempts"] == 1
