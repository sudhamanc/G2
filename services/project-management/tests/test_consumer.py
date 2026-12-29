"""Unit tests for the SQS consumer (task 6.2): the dedupe-claim branch
(claimed **after** the commit — RC-2), the event-type branching, the error
classification (permanent ack vs transient redelivery) and the no-Cedar-call
guarantee (AR-1)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from typing import Any

import pytest
from conftest import make_order
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import consumer

ORDER_ID = str(uuid.uuid4())

#: The existing `component=product-ordering` delivery queue (the hub derives
#: the queue name from the registration callback; add-four-date-model task 4.5
#: selects the branch by the consuming queue's component — advisory A-4).
PRODUCT_ORDERING_QUEUE_ARN = (
    "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-project-management"
)


def _envelope(
    event_type: str,
    *,
    event_id: str | None = None,
    orderid: str | None = ORDER_ID,
    event: dict[str, Any] | None = None,
    correlationid: str = "corr-1",
    source: str = "urn:galaxy:product-ordering",
) -> dict[str, Any]:
    """An EventBridge event JSON whose ``detail`` is the CloudEvents envelope."""
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": event_id or str(uuid.uuid4()),
        "source": source,
        "type": event_type,
        "subject": orderid or "x",
        "datacontenttype": "application/json",
        "correlationid": correlationid,
        "data": {
            "eventId": event_id or str(uuid.uuid4()),
            "eventTime": "2026-12-08T00:00:00+00:00",
            "eventType": event_type.rsplit(".", 1)[-1],
            "correlationId": correlationid,
            "event": event or {},
        },
    }
    if orderid:
        envelope["orderid"] = orderid
    return {"detail": envelope}


def _record(
    body: Any,
    message_id: str = "m-1",
    attempt: int = 1,
    queue_arn: str | None = PRODUCT_ORDERING_QUEUE_ARN,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "messageId": message_id,
        "body": json.dumps(body),
        "attributes": {"approximateReceiveCount": str(attempt)},
    }
    if queue_arn is not None:
        record["eventSourceARN"] = queue_arn
    return record


@pytest.fixture
def seeded_order(order_client: Any, dsql: Any) -> None:
    order_client.orders[ORDER_ID] = make_order(
        ORDER_ID,
        places=[{"@type": "GeographicSite", "code": "site-a", "name": "Site A"}],
        items=[{"id": "oi-1"}],
    )


def test_create_event_ensures_the_project(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    response = consumer.handler(
        {
            "Records": [
                _record(_envelope("galaxy.product-ordering.ProductOrderCreateEvent"))
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    assert len(dsql.tables["project_customer_project"]) == 1
    assert order_client.requested == [ORDER_ID]


def test_state_change_event_ensures_and_refreshes(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    order_client.orders[ORDER_ID]["state"] = "inProgress"
    response = consumer.handler(
        {
            "Records": [
                _record(
                    _envelope("galaxy.product-ordering.ProductOrderStateChangeEvent")
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    order_row = dsql.tables["project_order"][0]
    assert order_row["order_state"] == "inProgress"


def test_cancel_event_refreshes_only(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    # First ensure the order (create event), then cancel it.
    consumer.handler(
        {
            "Records": [
                _record(_envelope("galaxy.product-ordering.ProductOrderCreateEvent"))
            ]
        },
        None,
    )
    order_client.orders[ORDER_ID]["state"] = "cancelled"
    response = consumer.handler(
        {
            "Records": [
                _record(
                    _envelope(
                        "galaxy.product-ordering.CancelProductOrderStateChangeEvent"
                    )
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    items = dsql.tables["project_order_item"]
    assert all(item["state"] == "cancelled" for item in items)


def test_other_product_ordering_events_are_deduped_and_logged(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    response = consumer.handler(
        {"Records": [_record(_envelope("galaxy.product-ordering.SomeOtherEvent"))]},
        None,
    )
    assert response == {"batchItemFailures": []}
    # No behavior: nothing was read back or written.
    assert order_client.requested == []
    assert "project_customer_project" not in dsql.tables


def test_legacy_jeopardy_signal_is_applied(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """The legacy forward seam: the consumer branches on the pinned payload
    for a non-prefixed type (D5 — the fallback ``else`` retained by
    add-four-date-model task 4.5). ``galaxy.orchestration.*`` messages are
    handled by the orchestration branch on the orchestration queue, never by
    this legacy leg."""
    consumer.handler(
        {
            "Records": [
                _record(_envelope("galaxy.product-ordering.ProductOrderCreateEvent"))
            ]
        },
        None,
    )
    publisher.published.clear()
    response = consumer.handler(
        {
            "Records": [
                _record(
                    _envelope(
                        "jeopardy.Signal",
                        orderid=None,
                        event={
                            "orderId": ORDER_ID,
                            "orderItemId": "oi-1",
                            "jeopardy": True,
                            "reason": "timer",
                            "at": "2026-12-08T00:00:00+00:00",
                        },
                    )
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    items = dsql.tables["project_order_item"]
    assert items[0]["jeopardy"] is True
    milestones = dsql.tables["project_milestone"]
    assert milestones[0]["jeopardy"] is True


def test_malformed_jeopardy_payload_is_permanent_ack(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """T6: a malformed legacy signal is logged + acked — no partial write."""
    response = consumer.handler(
        {
            "Records": [
                _record(
                    _envelope(
                        "jeopardy.Signal",
                        orderid=None,
                        event={"orderId": ORDER_ID},  # missing orderItemId/jeopardy
                    )
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    assert "project_milestone" not in dsql.tables


def test_missing_event_source_arn_is_permanent_ack(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """Advisory A-4: the branch is chosen by the consuming queue's component,
    and a record with no delivery queue fails closed (permanent ack, no
    write, no event)."""
    response = consumer.handler(
        {
            "Records": [
                _record(
                    _envelope("galaxy.product-ordering.ProductOrderCreateEvent"),
                    queue_arn=None,
                )
            ]
        },
        None,
    )
    assert response == {"batchItemFailures": []}
    assert publisher.published == []
    assert "project_customer_project" not in dsql.tables


def test_duplicate_event_is_acked_without_reapplying(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """T9: redelivery / sweeper republish / DLQ redrive are effect-free.

    RC-2: the claim now follows the commit, so a redelivered copy reprocesses
    first (the projection is idempotent find-or-create — no second project,
    no double effect) and is then acked as a duplicate."""
    envelope = _envelope("galaxy.product-ordering.ProductOrderCreateEvent")
    first = consumer.handler({"Records": [_record(envelope)]}, None)
    assert first == {"batchItemFailures": []}
    assert len(dsql.tables["project_customer_project"]) == 1

    # The SAME event delivered again (same eventId): reprocessed
    # idempotently, then acked as a duplicate — no second project.
    second = consumer.handler({"Records": [_record(envelope, message_id="m-2")]}, None)
    assert second == {"batchItemFailures": []}
    assert len(dsql.tables["project_customer_project"]) == 1
    # The order was read back twice (the duplicate reprocesses before the
    # claim check) — but the projection state is unchanged.
    assert order_client.requested == [ORDER_ID, ORDER_ID]


def test_malformed_envelope_is_permanent_ack(dedupe: Any) -> None:
    response = consumer.handler({"Records": [_record({"not": "an envelope"})]}, None)
    assert response == {"batchItemFailures": []}


def test_missing_event_id_is_permanent_ack(dedupe: Any) -> None:
    envelope = _envelope("galaxy.product-ordering.ProductOrderCreateEvent")
    del envelope["detail"]["data"]["eventId"]
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}


def test_transient_failure_reports_batch_item_failure_and_makes_no_claim(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """A downstream outage is transient: batch item failure → redelivery →
    DLQ after 5. RC-2: the claim follows a successful commit, so a transient
    failure never claims — there is nothing to release and a post-fix
    redrive reprocesses cleanly."""
    order_client.fail_with = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
    )
    envelope = _envelope("galaxy.product-ordering.ProductOrderCreateEvent")
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}
    # No claim was made (the claim follows the commit — RC-2).
    table = dedupe.tables.get("galaxy-event-dedupe")
    assert table is None or table.claims == set()


def test_unknown_order_is_permanent_ack(
    order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """An order that no longer exists (404) is permanent — logged + acked.

    RC-2: the claim follows a successful commit, so a permanent rejection
    makes no claim (redelivery re-validates and re-acks)."""
    envelope = _envelope("galaxy.product-ordering.ProductOrderCreateEvent")
    response = consumer.handler({"Records": [_record(envelope)]}, None)
    assert response == {"batchItemFailures": []}
    # No claim was made (the rejection precedes the claim — RC-2).
    table = dedupe.tables.get("galaxy-event-dedupe")
    assert table is None or len(table.claims) == 0


def test_consumer_makes_no_cedar_call(
    seeded_order: None,
    order_client: Any,
    dsql: Any,
    dedupe: Any,
    publisher: Any,
    vp: Any,
) -> None:
    """AR-1: the queue policy is the authorization boundary — the consumer
    makes no Cedar call."""
    consumer.handler(
        {
            "Records": [
                _record(_envelope("galaxy.product-ordering.ProductOrderCreateEvent"))
            ]
        },
        None,
    )
    assert vp.calls == []


def test_batch_isolates_one_bad_message(
    seeded_order: None, order_client: Any, dsql: Any, dedupe: Any, publisher: Any
) -> None:
    """One malformed message does not redeliver the whole batch."""
    good = _record(
        _envelope("galaxy.product-ordering.ProductOrderCreateEvent"),
        message_id="m-good",
    )
    bad = _record({"garbage": True}, message_id="m-bad")
    response = consumer.handler({"Records": [bad, good]}, None)
    assert response == {"batchItemFailures": []}  # the bad one is a permanent ack
    assert len(dsql.tables["project_customer_project"]) == 1


def test_dedupe_table_missing_env_fails_fast_at_import() -> None:
    """S-3: the consumer fails fast at import when the dedupe-table env is
    missing — it never targets a guessed table name at runtime. Isolated in a
    subprocess so the in-process module (imported with the env set by
    conftest) is untouched."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("EVENT_DEDUPE_TABLE_NAME", "GALAXY_DEDUPE_TABLE")
    }
    result = subprocess.run(
        [sys.executable, "-c", "import project_management.consumer"],
        capture_output=True,
        check=False,
        text=True,
        env=env,
    )
    assert result.returncode != 0
    assert "EVENT_DEDUPE_TABLE_NAME" in result.stderr
