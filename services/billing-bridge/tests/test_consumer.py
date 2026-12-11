"""Unit tests for consumer.py (task 6.1) — the spec scenario "Async submission
with the same key returns the original result" (resolves to the original
instruction, no second instruction), the missing-attribute case as a permanent
rejection, and 503/OCC/unexpected as transient."""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.db import OccExhaustedError

from billing_bridge import consumer


def _record(
    body: dict[str, Any], *, key: str | None = "key-1", message_id: str = "m-1"
) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    if key is not None:
        attributes["Idempotency-Key"] = {"stringValue": key}
    attributes["X-Correlation-Id"] = {"stringValue": "corr-async"}
    return {
        "messageId": message_id,
        "body": json.dumps(body),
        "messageAttributes": attributes,
        "attributes": {"approximateReceiveCount": "1"},
    }


_CHARGE_START = {
    "kind": "charge-start",
    "orderId": "po-77",
    "orderItemId": "oi-9",
    "productSpecification": {"id": "spec-billable"},
    "billingAccount": {"id": "ba-77"},
    "chargeStartDate": "2026-12-01",
}


def test_async_submission_creates_the_instruction(
    db_conn: Any, provider: Any, publisher: Any, seam: Any, registry: Any, catalog: Any
) -> None:
    event = {"Records": [_record(_CHARGE_START)]}
    result = consumer.handler(event, None)
    assert result["batchItemFailures"] == []
    assert len(db_conn.tables["billing_instruction"]) == 1


def test_async_duplicate_key_resolves_to_the_original(
    db_conn: Any, provider: Any, publisher: Any, seam: Any, registry: Any, catalog: Any
) -> None:
    """The spec's scenario: the same key on the async channel resolves to the
    original instruction — no second instruction, no second event."""
    first = consumer.handler(
        {"Records": [_record(_CHARGE_START, message_id="m-1")]}, None
    )
    assert first["batchItemFailures"] == []
    assert len(db_conn.tables["billing_instruction"]) == 1
    published_after_first = len(publisher.published)

    second = consumer.handler(
        {"Records": [_record(_CHARGE_START, key="key-1", message_id="m-2")]}, None
    )
    assert second["batchItemFailures"] == []
    # No second instruction, no second event.
    assert len(db_conn.tables["billing_instruction"]) == 1
    assert len(publisher.published) == published_after_first


def test_missing_idempotency_key_is_permanent_rejection(
    db_conn: Any, provider: Any, publisher: Any, seam: Any, registry: Any, catalog: Any
) -> None:
    """Absent Idempotency-Key → permanent 400-class rejection (logged + acked,
    no redelivery)."""
    event = {"Records": [_record(_CHARGE_START, key=None)]}
    result = consumer.handler(event, None)
    assert result["batchItemFailures"] == []  # acked
    assert "billing_instruction" not in db_conn.tables


def test_invalid_payload_is_permanent_rejection(
    db_conn: Any, provider: Any, publisher: Any, seam: Any, registry: Any, catalog: Any
) -> None:
    event = {"Records": [_record({"kind": "charge-start"})]}  # missing fields
    result = consumer.handler(event, None)
    assert result["batchItemFailures"] == []  # acked (permanent)


def test_transient_503_is_a_batch_item_failure(
    db_conn: Any, provider: Any, publisher: Any, seam: Any, registry: Any, catalog: Any
) -> None:
    """A transient failure (hub registry unreachable → 503) is reported as a
    batch item failure → redelivery → DLQ after 5."""
    from billing_bridge.hub_adapter import RegistryUnavailableError

    registry.raises = RegistryUnavailableError("hub down")
    event = {"Records": [_record(_CHARGE_START)]}
    result = consumer.handler(event, None)
    assert result["batchItemFailures"] == [{"itemIdentifier": "m-1"}]
    assert "billing_instruction" not in db_conn.tables


def test_occ_exhaustion_is_transient(
    db_conn: Any,
    provider: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DSQL OCC exhaustion is transient (batch item failure)."""
    from billing_bridge import deps

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise OccExhaustedError(attempts=5)

    monkeypatch.setattr(deps, "get_provider", lambda: _RaisingProvider())
    event = {"Records": [_record(_CHARGE_START)]}
    result = consumer.handler(event, None)
    assert result["batchItemFailures"] == [{"itemIdentifier": "m-1"}]


class _RaisingProvider:
    def connect(self) -> Any:
        raise OccExhaustedError(attempts=5)

    def invalidate(self, conn: Any) -> None:
        pass


def test_mixed_batch_classifies_per_message(
    db_conn: Any, provider: Any, publisher: Any, seam: Any, registry: Any, catalog: Any
) -> None:
    """One bad message must not redeliver the whole batch (batch size 10)."""
    records = [
        _record(_CHARGE_START, message_id="m-good"),
        _record({"kind": "charge-start"}, message_id="m-bad"),  # permanent
    ]
    result = consumer.handler({"Records": records}, None)
    assert result["batchItemFailures"] == []  # both acked (one accepted, one permanent)
    assert len(db_conn.tables["billing_instruction"]) == 1
