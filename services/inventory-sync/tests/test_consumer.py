"""Unit tests for ``consumer.py`` (task 6.1): the spec scenario "Async
submission with the same key returns the original result" (resolves to the
original instruction, no second instruction), the missing-attribute case as a
permanent rejection, and 503/OCC/unexpected as transient.
"""

from __future__ import annotations

import json
from typing import Any

from principals import SUBMITTER_M2M

from inventory_sync import consumer, router
from inventory_sync.config import API_BASE_PATH

BASE = API_BASE_PATH


def _record(
    body: dict[str, Any],
    *,
    attributes: dict[str, str] | None = None,
    message_id: str = "m-1",
) -> dict[str, Any]:
    attrs = {
        name: {"stringValue": value, "dataType": "String"}
        for name, value in (attributes or {}).items()
    }
    return {
        "messageId": message_id,
        "body": json.dumps(body),
        "messageAttributes": attrs,
        "attributes": {"approximateReceiveCount": "1"},
    }


def _create_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "inventoryType": "product",
        "action": "activate",
        "orderId": "order-1",
        "orderItemId": "1",
        "siteId": "site-a",
        "inventory": {
            "@type": "ProductInventoryInput",
            "productSpecification": {"id": "spec-1"},
        },
    }
    body.update(overrides)
    return body


def _event(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {"Records": records}


# ==========================================================================
# Async submission with the same key returns the original result
# ==========================================================================


def test_async_submission_with_same_key_returns_original(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    moto_table: Any,
    seeded_assignments: Any,
) -> None:
    """The instruction was created synchronously; the same instruction over
    the async channel with the same key resolves to the original — no second
    instruction."""
    from galaxy_common.testing import make_api_event

    as_caller(SUBMITTER_M2M)
    create = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/inventoryUpdate",
            headers={"Idempotency-Key": "key-1"},
            body=_create_body(),
        ),
        None,
    )
    assert create["statusCode"] == 201
    first_id = json.loads(create["body"])["id"]

    result = consumer.handler(
        _event(
            [
                _record(
                    _create_body(),
                    attributes={
                        "Idempotency-Key": "key-1",
                        "X-Correlation-Id": "corr-async",
                    },
                )
            ]
        ),
        None,
    )
    assert result["batchItemFailures"] == []
    # No second instruction.
    assert len(db_conn.tables.get("inventory_update", [])) == 1
    assert db_conn.tables["inventory_update"][0]["id"] == first_id


def test_async_submission_creates_the_instruction(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    result = consumer.handler(
        _event([_record(_create_body(), attributes={"Idempotency-Key": "key-1"})]),
        None,
    )
    assert result["batchItemFailures"] == []
    assert len(db_conn.tables.get("inventory_update", [])) == 1
    assert db_conn.tables["inventory_update"][0]["idempotency_key"] == "key-1"


# ==========================================================================
# Permanent rejections (logged + acked)
# ==========================================================================


def test_missing_idempotency_attribute_is_permanent(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    """The required attribute is absent → permanent 400-class (logged +
    acked — retrying cannot help)."""
    result = consumer.handler(_event([_record(_create_body())]), None)
    assert result["batchItemFailures"] == []
    assert db_conn.tables.get("inventory_update", []) == []


def test_invalid_payload_is_permanent(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    result = consumer.handler(
        _event(
            [
                _record(
                    {"inventoryType": "product"},  # missing action/orderId/...
                    attributes={"Idempotency-Key": "key-1"},
                )
            ]
        ),
        None,
    )
    assert result["batchItemFailures"] == []
    assert db_conn.tables.get("inventory_update", []) == []


def test_unassigned_type_is_permanent(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    result = consumer.handler(
        _event(
            [
                _record(
                    _create_body(
                        inventoryType="resource",
                        inventory={
                            "@type": "ResourceInventoryInput",
                            "resourceSpecification": {"id": "ont-1"},
                        },
                    ),
                    attributes={"Idempotency-Key": "key-1"},
                )
            ]
        ),
        None,
    )
    assert result["batchItemFailures"] == []
    assert db_conn.tables.get("inventory_update", []) == []


def test_malformed_body_is_permanent(
    as_caller: Any, db_conn: Any, provider: Any, vp: Any, seam: Any
) -> None:
    record = {"messageId": "m-1", "body": "not json", "messageAttributes": {}}
    result = consumer.handler(_event([record]), None)
    assert result["batchItemFailures"] == []


# ==========================================================================
# Transient failures (batch item failure → redelivery → DLQ after 5)
# ==========================================================================


def test_db_unavailable_is_transient(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    db_conn._fail_on = "INSERT INTO inventory_update"
    result = consumer.handler(
        _event(
            [
                _record(
                    _create_body(),
                    attributes={"Idempotency-Key": "key-1"},
                    message_id="m-transient",
                )
            ]
        ),
        None,
    )
    assert result["batchItemFailures"] == [{"itemIdentifier": "m-transient"}]


def test_occ_exhaustion_is_transient(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    """A serialization conflict that exhausts the OCC retry is transient
    (503-class — redelivery → DLQ after 5)."""

    class OccError(Exception):
        sqlstate = "40001"

    original_execute = db_conn.execute

    def fail_with_occ(sql: str, params: Any = None) -> Any:
        if "INSERT INTO inventory_update" in sql:
            raise OccError("serialization conflict")
        return original_execute(sql, params)

    db_conn.execute = fail_with_occ  # type: ignore[method-assign]
    result = consumer.handler(
        _event(
            [
                _record(
                    _create_body(),
                    attributes={"Idempotency-Key": "key-1"},
                    message_id="m-occ",
                )
            ]
        ),
        None,
    )
    assert result["batchItemFailures"] == [{"itemIdentifier": "m-occ"}]


def test_unexpected_error_is_transient(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    db_conn._fail_on = "INSERT INTO inventory_update"
    result = consumer.handler(
        _event(
            [
                _record(
                    _create_body(),
                    attributes={"Idempotency-Key": "key-1"},
                    message_id="m-x",
                )
            ]
        ),
        None,
    )
    assert result["batchItemFailures"] == [{"itemIdentifier": "m-x"}]


def test_batch_mixed_permanent_and_transient(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
) -> None:
    """One bad message must not redeliver the whole batch."""
    db_conn._fail_on = "INSERT INTO inventory_update"
    result = consumer.handler(
        _event(
            [
                _record({}, message_id="m-invalid"),  # permanent (400)
                _record(
                    _create_body(),
                    attributes={"Idempotency-Key": "key-1"},
                    message_id="m-transient",
                ),
            ]
        ),
        None,
    )
    # Only the transient one is reported.
    assert result["batchItemFailures"] == [{"itemIdentifier": "m-transient"}]
