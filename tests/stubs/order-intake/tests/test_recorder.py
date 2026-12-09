"""Unit tests for the stub async recorder (task 5.2, design §5.3, §7).

A message whose ``externalId`` was already submitted synchronously produces no
second order, and a new one is recorded once (spec: "Same order over both
channels keeps one identity"). The recorder runs the **same** idempotent
handler as the sync endpoint.
"""

from __future__ import annotations

import json
from typing import Any

from stub_testkit import valid_product_order

from stub_order_intake import deps, recorder


def _sqs_event(
    body: dict[str, Any], *, external_id: str, idempotency_key: str
) -> dict[str, Any]:
    """An SQS event-source event carrying one ProductOrder record."""
    return {
        "Records": [
            {
                "messageId": "msg-1",
                "body": json.dumps(body),
                "messageAttributes": {
                    "externalId": {"stringValue": external_id, "type": "String"},
                    "Idempotency-Key": {
                        "stringValue": idempotency_key,
                        "type": "String",
                    },
                    "X-Correlation-Id": {"stringValue": "corr-1", "type": "String"},
                },
            }
        ]
    }


def test_new_order_over_sqs_is_recorded_once(api: Any) -> None:
    """A new order delivered over the queue is recorded once."""
    order = valid_product_order()
    result = recorder.handler(
        _sqs_event(order, external_id="ext-1", idempotency_key="key-1"), None
    )
    assert result == {"batchItemFailures": []}
    # the order was created in the store
    store = deps.get_store()
    idem = store.get_idem_result("key-1")
    assert idem is not None
    assert idem["orderId"]
    external = store.get_external_order("ext-1")
    assert external is not None
    assert external["orderId"] == idem["orderId"]


def test_sync_then_async_keeps_one_identity(api: Any) -> None:
    """Spec: 'Same order over both channels keeps one identity' — the async
    message with an externalId already submitted synchronously creates no
    second order."""
    # 1. submit synchronously
    client = api
    status, body, _headers = client.call(
        "POST",
        "/productOrder",
        valid_product_order(),
        headers={"Idempotency-Key": "key-sync"},
    )
    assert status == 201
    sync_order_id = body["id"]
    # 2. deliver the SAME order over the async channel
    recorder.handler(
        _sqs_event(
            valid_product_order(), external_id="ext-1", idempotency_key="key-async"
        ),
        None,
    )
    # 3. no second order: the natural-key record still points at the sync order
    store = deps.get_store()
    external = store.get_external_order("ext-1")
    assert external is not None
    assert external["orderId"] == sync_order_id
    # and only one IDEM record exists for the sync key (the async dedupe hit
    # wrote nothing new)
    response = store._table.scan(Select="COUNT")
    # IDEM#key-sync + EXTERNAL#ext-1 + (no second order) = 2 records
    assert response["Count"] == 2


def test_async_then_sync_keeps_one_identity(api: Any) -> None:
    """The reverse order: async first, then the same order sync → one order."""
    client = api  # the sync call below uses the API
    # the handler reads externalId from the body (shared with the sync path);
    # the message attribute carries the same value (design §5.3).
    order = valid_product_order()
    order["externalId"][0]["id"] = "ext-9"
    recorder.handler(
        _sqs_event(order, external_id="ext-9", idempotency_key="key-async"), None
    )
    store = deps.get_store()
    async_order_id = store.get_external_order("ext-9")["orderId"]
    # now sync with the same externalId
    status, body, _headers = client.call(
        "POST", "/productOrder", order, headers={"Idempotency-Key": "key-sync"}
    )
    assert status == 201
    assert body["id"] == async_order_id  # the original order, not a second one


def test_duplicate_async_message_is_idempotent(api: Any) -> None:
    """The same async message delivered twice records one order."""
    event = _sqs_event(
        valid_product_order(), external_id="ext-5", idempotency_key="key-5"
    )
    recorder.handler(event, None)
    recorder.handler(event, None)
    store = deps.get_store()
    response = store._table.scan(Select="COUNT")
    # IDEM#key-5 + EXTERNAL#ext-5 = 2 records (one order)
    assert response["Count"] == 2


def test_malformed_record_is_skipped(api: Any) -> None:
    """A record whose body is not JSON is skipped (the queue's DLQ owns redrive)."""
    event = {
        "Records": [{"messageId": "bad", "body": "not-json", "messageAttributes": {}}]
    }
    result = recorder.handler(event, None)
    assert result == {"batchItemFailures": []}
    store = deps.get_store()
    assert store._table.scan(Select="COUNT")["Count"] == 0


def test_invalid_order_is_skipped(api: Any) -> None:
    """A record that fails validation is skipped, not retried by the stub."""
    bad_order = valid_product_order(place=[])  # fails the place rule
    event = _sqs_event(bad_order, external_id="ext-bad", idempotency_key="key-bad")
    result = recorder.handler(event, None)
    assert result == {"batchItemFailures": []}
    store = deps.get_store()
    assert store._table.scan(Select="COUNT")["Count"] == 0


def test_empty_batch_is_acknowledged(api: Any) -> None:
    assert recorder.handler({"Records": []}, None) == {"batchItemFailures": []}
