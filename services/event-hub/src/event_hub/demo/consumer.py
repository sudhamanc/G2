"""Demo consumer Lambda (task 5.2).

SQS event-source-mapping handler (``batchSize: 1``) — **no function URL**
(TM-02). Per record:

1. parse the EventBridge event JSON (``detail`` = the CloudEvents envelope);
   take ``detail.data.eventId`` and ``detail.correlationid`` /
   ``detail.orderid`` — every processing log carries ``correlation_id`` (and
   ``orderid`` when present), so a trace of one order follows events across
   components;
2. **claim** the event: conditional ``PutItem`` on ``galaxy-event-dedupe``
   (``consumer_event_id = "demo-consumer#<eventId>"``, ``expires_at`` =
   now + 7 days). ``ConditionalCheckFailed`` → duplicate → **skip** (ack;
   the spec's "no double effect" scenario);
3. **fault check**: ``GetItem`` on ``galaxy-event-demo-faults``
   (``fault_key = "demo-consumer-poison"``); present → **release the claim**
   (``DeleteItem``) and **raise** — the ESM retries; after 5 receives the
   message dead-letters. Releasing on failure is what lets a post-fix
   redrive reprocess;
4. **process**: log + count (the demo effect); keep the claim (ack). A crash
   between process and ack → redelivery finds the claim → skip (at-least-once
   delivery + dedupe = exactly-once effect).

The fault flag is data, not a feature flag: the demo deletes the item (AWS
CLI / console) to "fix the consumer" before redriving — no code change, no
deploy.

**Canary skip (TM-F1):** a message whose ``detail.canary == true`` is a
registration activation probe (design › Handlers › canary) — it is skipped
BEFORE the dedupe claim and the fault check: never processed, never
dead-lettered, never counted as a delivery. The skip is logged with the
correlation id.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from botocore.exceptions import ClientError
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)

from event_hub import deps

__all__ = ["CONSUMER_ID", "FAULT_KEY", "handler"]

# The platform observability setup: the CorrelationFilter stamps every
# record with the active correlation_id (the spec's correlation scenarios).
_logger = setup_observability().logger

#: The demo consumer's identity (the dedupe key prefix + the fault flag).
CONSUMER_ID = "demo-consumer"
FAULT_KEY = "demo-consumer-poison"

#: Dedupe claim TTL: 7 days (design › Data model — DynamoDB; the operational
#: rule "redrive within 7 days" is recorded in the threat model TM-07).
DEDUPE_TTL_S = 7 * 24 * 3600


def _dedupe_table() -> str:
    return os.environ.get("GALAXY_DEDUPE_TABLE", "galaxy-event-dedupe")


def _faults_table() -> str:
    return os.environ.get("GALAXY_DEMO_FAULTS_TABLE", "galaxy-event-demo-faults")


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The SQS event-source-mapping entry point (batchSize: 1)."""
    records = event.get("Records") or []
    for record in records:
        _process_record(record)
    # No batchItemFailures: a raised record fails the whole (single-record)
    # batch and the ESM retries toward dead-letter.
    return {"batchItemFailures": []}


def _process_record(record: dict[str, Any]) -> None:
    body = record.get("body")
    if not isinstance(body, str):
        raise TypeError("SQS record carries no string body")
    eb_event = json.loads(body)
    detail = eb_event.get("detail")
    if not isinstance(detail, dict):
        raise TypeError("EventBridge event carries no detail envelope")

    correlation_id = detail.get("correlationid") or new_correlation_id()
    orderid = detail.get("orderid")

    with use_correlation(str(correlation_id), str(orderid) if orderid else None):
        # TM-F1: the registration activation canary is never processed,
        # dead-lettered or counted as a delivery — the check runs BEFORE the
        # dedupe claim and the fault check, and is logged with the
        # correlation id.
        if detail.get("canary") is True:
            _logger.info(
                "canary probe message skipped (registration activation probe)",
                extra={"detail_type": eb_event.get("detail-type")},
            )
            return

        data = detail.get("data")
        if not isinstance(data, dict):
            raise TypeError("envelope carries no data payload")
        event_id = data.get("eventId")
        if not event_id:
            raise ValueError("envelope carries no eventId")

        _logger.info(
            "demo event received",
            extra={"eventId": str(event_id), "orderid": orderid},
        )
        if not _claim_or_skip(str(event_id), orderid):
            return  # duplicate: the claim exists — no double effect
        _fault_check(str(event_id), orderid)
        _logger.info(
            "demo event processed",
            extra={"eventId": str(event_id), "orderid": orderid},
        )


def _claim_or_skip(event_id: str, orderid: Any) -> bool:
    """Conditional PutItem claim; returns False when the event is a duplicate."""
    claim_key = f"{CONSUMER_ID}#{event_id}"
    try:
        deps.get_ddb().put_item(
            TableName=_dedupe_table(),
            Item={
                "consumer_event_id": claim_key,
                "expires_at": int(time.time()) + DEDUPE_TTL_S,
            },
            ConditionExpression="attribute_not_exists(consumer_event_id)",
        )
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ConditionalCheckFailedException":
            # Duplicate: the event was already claimed (processed, or being
            # processed) — skip; no double effect (the spec scenario).
            _logger.info(
                "duplicate event skipped (dedupe claim exists)",
                extra={"eventId": event_id, "orderid": orderid},
            )
            return False
        raise
    return True


def _fault_check(event_id: str, orderid: Any) -> None:
    """The controllable fault flag: release the claim and fail the record."""
    response = deps.get_ddb().get_item(
        TableName=_faults_table(), Key={"fault_key": FAULT_KEY}
    )
    if not response.get("Item"):
        return
    # Release the claim so a post-fix redrive can reprocess (design › Q6).
    deps.get_ddb().delete_item(
        TableName=_dedupe_table(),
        Key={"consumer_event_id": f"{CONSUMER_ID}#{event_id}"},
    )
    _logger.error(
        "demo fault flag present; releasing the claim and failing the record "
        "(the ESM retries toward dead-letter)",
        extra={"eventId": event_id, "orderid": orderid},
    )
    raise RuntimeError("demo consumer fault flag present")
