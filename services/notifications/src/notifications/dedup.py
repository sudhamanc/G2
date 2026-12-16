"""The two-layer dedup — layer 1: the DynamoDB consumed-event marker
(design › Data model › DynamoDB; threat-model TM-2 ordering).

**The marker is a post-commit skip cache, never a pre-commit gate** (TM-2 —
the ordering is load-bearing):

1. :func:`marker_exists` — the consumer **reads** the marker first (present →
   ack, no effect: the fast-path skip);
2. :func:`write_marker_best_effort` — **after the DSQL commit succeeds**, a
   conditional ``attribute_not_exists(event_id)`` write with a 7-day TTL,
   **best-effort**: a write failure is logged + metric'd and never fails the
   message.

A missing marker after a crash is harmless — the redelivery reprocesses and
the DSQL unique key ``(source_event_id, recipient_user_id, channel)``
dedups (the authoritative layer 2). A marker written before processing would
leave a crash window with marker-present + notification-absent, and the
redelivery would ack on the marker — **silent notification loss** (TM-2).

The table (``galaxy-notifications-consumed-events``): PK ``event_id``
(STRING), TTL attribute ``expires_at`` (epoch seconds, 7 days). PAY_PER_REQUEST,
no indexes, no streams.
"""

from __future__ import annotations

import time
from typing import Any

from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError

from notifications import config, deps

__all__ = [
    "MARKER_TTL_S",
    "marker_exists",
    "write_marker_best_effort",
]

#: The marker TTL: 7 days (design › Data model).
MARKER_TTL_S = 7 * 24 * 3600

_metrics = Metrics()


def _table() -> Any:
    return deps.get_dedupe_client().Table(config.consumed_events_table())


def marker_exists(event_id: str) -> bool:
    """True when the consumed-event marker is present (the fast-path skip).

    A read failure is treated as **absent** (fail open toward processing —
    the DSQL unique key is the authoritative layer; a dedup-table outage
    must never silently drop notifications).
    """
    try:
        response = _table().get_item(Key={"event_id": event_id})
    except ClientError:
        _metrics.add_metric("DedupReadFailures", "Count", 1)
        return False
    return bool(response.get("Item"))


def write_marker_best_effort(event_id: str) -> bool:
    """The post-commit marker write (TM-2 ordering — called only AFTER the
    DSQL commit succeeds). Conditional ``attribute_not_exists(event_id)``;
    returns True when written (or already present).

    **Best-effort:** any failure is logged + metric'd and returns False —
    it never fails the message (the notifications are already committed; a
    redelivery reprocesses and the unique key dedups).
    """
    try:
        _table().put_item(
            Item={
                "event_id": event_id,
                "expires_at": int(time.time()) + MARKER_TTL_S,
            },
            ConditionExpression="attribute_not_exists(event_id)",
        )
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ConditionalCheckFailedException":
            # A concurrent invocation already wrote it — effect-free.
            return True
        _metrics.add_metric("DedupMarkerWriteFailures", "Count", 1)
        return False
    except Exception:  # noqa: BLE001 — a marker failure is never fatal
        _metrics.add_metric("DedupMarkerWriteFailures", "Count", 1)
        return False
    return True
