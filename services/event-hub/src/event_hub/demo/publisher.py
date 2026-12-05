"""Demo publisher Lambda (task 5.1).

**IAM-authenticated ``aws lambda invoke`` only — no function URL, no HTTP
route** (TM-02: none of the three internal Lambdas is a public endpoint).

Input ``{eventType, subject, orderid?, mode: "normal"|"sweeper-demo"}``:

- writes a ``demo_outbox`` row via ``OutboxWriter(table="demo_outbox")``
  (the outbox row and the event commit atomically — py-common's contract);
- ``normal`` mode: publishes immediately via ``HubPublisher`` with the M2M
  token from Secrets Manager (``galaxy/dev/identity/m2m-client-secret``),
  publishing as ``urn:galaxy:demo`` (D10 — the demo client is bound to
  ``demo`` only);
- ``sweeper-demo`` mode: **skips the immediate publish** so the outbox row
  stays unpublished and the sweeper recovers it (the demo story's recovery
  proof).

Returns ``{eventId, published}``.
"""

from __future__ import annotations

from typing import Any

from galaxy_common import EventSpec, OutboxWriter, db
from galaxy_common.events import HubPublisher
from galaxy_common.observability import (
    new_correlation_id,
    setup_observability,
    use_correlation,
)

from event_hub import deps

__all__ = ["handler"]

# The platform observability setup: the CorrelationFilter stamps every
# record with the active correlation_id (the spec's correlation scenarios).
_logger = setup_observability().logger

#: The demo component's outbox table (D9: component-prefixed).
OUTBOX_TABLE = "demo_outbox"

#: The demo publishes only as ``urn:galaxy:demo`` (D10).
DEMO_COMPONENT = "demo"

_MODES = ("normal", "sweeper-demo")


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The demo publisher entry point (IAM-authenticated invoke only)."""
    event_type = str(event.get("eventType", ""))
    subject = str(event.get("subject", ""))
    if not event_type or not subject:
        raise ValueError("input requires eventType and subject")
    mode = str(event.get("mode", "normal"))
    if mode not in _MODES:
        raise ValueError(f"mode must be one of {_MODES}")
    orderid = event.get("orderid")
    if orderid is not None and not isinstance(orderid, str):
        raise ValueError("orderid must be a string when present")

    correlation_id = new_correlation_id()
    with use_correlation(correlation_id):
        spec = EventSpec(
            component=DEMO_COMPONENT,
            event_type=event_type,
            subject=subject,
            event={"demo": {"id": subject}},
            order_id=orderid,
        )
        writer = OutboxWriter(table=OUTBOX_TABLE)
        row = db.transaction(
            lambda conn: writer.write(conn, spec, correlation_id=correlation_id),
            provider=deps.get_provider(),
        )
        _logger.info(
            "demo outbox row written",
            extra={"table": OUTBOX_TABLE, "eventId": row.id, "mode": mode},
        )

        if mode == "sweeper-demo":
            # The immediate publish is skipped on purpose: the row stays
            # unpublished and the scheduled sweeper recovers it.
            _logger.info("sweeper-demo mode: immediate publish skipped")
            return {"eventId": row.id, "published": False}

        publisher = HubPublisher(token_provider=deps.get_token_provider())
        publisher.publish(row.envelope)
        _logger.info(
            "demo event published via the hub boundary", extra={"eventId": row.id}
        )
        return {"eventId": row.id, "published": True}
