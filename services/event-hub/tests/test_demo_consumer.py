"""Unit tests for the demo consumer (task 5.2).

Covers the task verify clauses: duplicate-event skip with no double effect,
claim release on fault, and correlation/orderid propagation into the logs.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import pytest
from botocore.exceptions import ClientError

from event_hub import deps
from event_hub.demo import consumer

EVENT_ID = "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c"
CORRELATION_ID = "corr-abc-123"
ORDER_ID = "po-9"


def _eb_record(
    *,
    event_id: str = EVENT_ID,
    correlation_id: str = CORRELATION_ID,
    orderid: str | None = ORDER_ID,
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:demo",
        "type": "galaxy.demo.DemoOrderStateChangeEvent",
        "subject": "demo-1",
        "datacontenttype": "application/json",
        "correlationid": correlation_id,
        "data": {
            "eventId": event_id,
            "eventTime": "2026-12-04T10:00:00Z",
            "eventType": "DemoOrderStateChangeEvent",
            "correlationId": correlation_id,
            "event": {"demo": {"id": "demo-1"}},
        },
    }
    if orderid is not None:
        envelope["orderid"] = orderid
    return {"body": json.dumps({"version": "0", "detail": envelope})}


class FakeDdb:
    """In-memory DynamoDB for the dedupe + faults tables."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.faults: dict[str, dict[str, Any]] = {}
        self.put_calls: list[dict[str, Any]] = []
        self.deleted_claims: list[str] = []

    def put_item(
        self,
        *,
        TableName: str,
        Item: dict[str, Any],
        ConditionExpression: str | None = None,
    ) -> dict[str, Any]:
        self.put_calls.append({"table": TableName, "item": Item})
        key = str(Item["consumer_event_id"])
        if (
            ConditionExpression == "attribute_not_exists(consumer_event_id)"
            and key in self.items
        ):
            raise ClientError(
                {
                    "Error": {
                        "Code": "ConditionalCheckFailedException",
                        "Message": "The conditional request failed",
                    }
                },
                "PutItem",
            )
        self.items[key] = Item
        return {}

    def get_item(self, *, TableName: str, Key: dict[str, Any]) -> dict[str, Any]:
        if TableName == "galaxy-event-demo-faults":
            key = str(Key["fault_key"])
            if key in self.faults:
                return {"Item": self.faults[key]}
        return {}

    def delete_item(self, *, TableName: str, Key: dict[str, Any]) -> dict[str, Any]:
        if TableName == "galaxy-event-dedupe":
            key = str(Key["consumer_event_id"])
            self.deleted_claims.append(key)
            self.items.pop(key, None)
        return {}


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def ddb() -> FakeDdb:
    client = FakeDdb()
    deps.set_ddb(client)
    return client


@pytest.fixture
def log_capture() -> LogCapture:
    capture = LogCapture()
    # The Powertools Logger IS a stdlib Logger; attach after its built-in
    # handler (whose CorrelationFilter stamps correlation_id on the record).
    consumer._logger.addHandler(capture)
    yield capture
    consumer._logger.removeHandler(capture)


# --------------------------------------------------------------------------
# Dedupe: duplicate-event skip with no double effect
# --------------------------------------------------------------------------


def test_first_processing_claims_the_event(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    result = consumer.handler({"Records": [_eb_record()]}, None)

    assert result == {"batchItemFailures": []}
    # The claim was written with the consumer#eventId key and a 7-day TTL.
    assert len(ddb.put_calls) == 1
    claim = ddb.put_calls[0]["item"]
    assert claim["consumer_event_id"] == f"demo-consumer#{EVENT_ID}"
    assert claim["expires_at"] > int(time.time()) + 6 * 24 * 3600
    # The event was processed.
    messages = [r.getMessage() for r in log_capture.records]
    assert any("demo event processed" in m for m in messages)


def test_duplicate_event_skipped_with_no_double_effect(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    # The claim already exists (the event was processed before).
    ddb.items[f"demo-consumer#{EVENT_ID}"] = {
        "consumer_event_id": f"demo-consumer#{EVENT_ID}"
    }

    result = consumer.handler({"Records": [_eb_record()]}, None)

    assert result == {"batchItemFailures": []}
    # The claim was NOT overwritten and the event was NOT reprocessed.
    messages = [r.getMessage() for r in log_capture.records]
    assert any("duplicate event skipped" in m for m in messages)
    assert not any("demo event processed" in m for m in messages)


# --------------------------------------------------------------------------
# Fault flag: release the claim and raise (the ESM retries toward dead-letter)
# --------------------------------------------------------------------------


def test_fault_releases_the_claim_and_raises(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    ddb.faults["demo-consumer-poison"] = {"fault_key": "demo-consumer-poison"}

    with pytest.raises(RuntimeError):
        consumer.handler({"Records": [_eb_record()]}, None)

    # The claim was released (a post-fix redrive can reprocess)...
    assert ddb.deleted_claims == [f"demo-consumer#{EVENT_ID}"]
    assert f"demo-consumer#{EVENT_ID}" not in ddb.items
    # ...and the record failed (the ESM retries; after 5 receives it dead-letters).
    messages = [r.getMessage() for r in log_capture.records]
    assert any("fault flag present" in m for m in messages)


def test_redrive_after_fixing_reprocesses(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    # The demo story: poison → dead-letter → delete the fault flag → redrive.
    ddb.faults["demo-consumer-poison"] = {"fault_key": "demo-consumer-poison"}
    with pytest.raises(RuntimeError):
        consumer.handler({"Records": [_eb_record()]}, None)

    # The operator deletes the fault flag (data, not code)...
    del ddb.faults["demo-consumer-poison"]
    # ...and the redelivered event reprocesses (the claim was released).
    consumer.handler({"Records": [_eb_record()]}, None)
    messages = [r.getMessage() for r in log_capture.records]
    assert any("demo event processed" in m for m in messages)


# --------------------------------------------------------------------------
# Correlation / orderid propagation into the logs
# --------------------------------------------------------------------------


def test_correlation_and_orderid_reach_the_logs(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    consumer.handler({"Records": [_eb_record()]}, None)

    processing = [
        r for r in log_capture.records if "demo event processed" in r.getMessage()
    ]
    assert processing
    record = processing[0]
    # correlation_id is stamped from the envelope's correlationid extension...
    assert getattr(record, "correlation_id", None) == CORRELATION_ID
    # ...and orderid rides on every processing log (structured extra).
    assert getattr(record, "orderid", None) == ORDER_ID


# --------------------------------------------------------------------------
# Canary skip (TM-F1 / task 4.1): the activation probe is never processed
# --------------------------------------------------------------------------


def _canary_record(
    *,
    subscription_id: str = "sub-1",
    detail_type: str = "galaxy.eventhub.canary.ProbeEvent",
) -> dict[str, Any]:
    """A registration activation canary as EventBridge delivers it to SQS."""
    body = {
        "version": "0",
        "id": "canary-1",
        "detail-type": detail_type,
        "source": "urn:galaxy:eventhub-canary",
        "detail": {"canary": True, "subscriptionId": subscription_id},
        "resources": [f"canary:{subscription_id}"],
        "time": "2026-12-06T10:00:00+00:00",
    }
    return {"body": json.dumps(body)}


def test_canary_message_is_skipped_with_no_dedupe_or_fault_interaction(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    """The canary check runs BEFORE the dedupe claim and the fault check:
    the message is skipped (ack), never claimed, never dead-lettered — even
    with the fault flag present."""
    ddb.faults["demo-consumer-poison"] = {"fault_key": "demo-consumer-poison"}

    result = consumer.handler({"Records": [_canary_record()]}, None)

    assert result == {"batchItemFailures": []}
    assert ddb.put_calls == []  # no dedupe claim
    assert ddb.deleted_claims == []  # no fault release
    messages = [r.getMessage() for r in log_capture.records]
    assert any("canary probe message skipped" in m for m in messages)
    assert not any("demo event processed" in m for m in messages)
    assert not any("fault flag present" in m for m in messages)


def test_canary_skip_is_logged_with_a_correlation_id(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    consumer.handler({"Records": [_canary_record()]}, None)
    skips = [
        r
        for r in log_capture.records
        if "canary probe message skipped" in r.getMessage()
    ]
    assert skips
    assert getattr(skips[0], "correlation_id", None)  # non-empty, stamped


def test_normal_event_still_processed_after_a_canary(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    # A canary followed by a normal event in one batch: the canary is
    # skipped, the normal event is processed as before.
    result = consumer.handler({"Records": [_canary_record(), _eb_record()]}, None)
    assert result == {"batchItemFailures": []}
    assert len(ddb.put_calls) == 1  # only the normal event claimed
    messages = [r.getMessage() for r in log_capture.records]
    assert any("canary probe message skipped" in m for m in messages)
    assert any("demo event processed" in m for m in messages)


def test_non_order_event_logs_without_orderid(
    ddb: FakeDdb, log_capture: LogCapture
) -> None:
    consumer.handler({"Records": [_eb_record(orderid=None)]}, None)
    processing = [
        r for r in log_capture.records if "demo event processed" in r.getMessage()
    ]
    assert processing
    assert getattr(processing[0], "correlation_id", None) == CORRELATION_ID
