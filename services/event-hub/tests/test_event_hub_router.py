"""Unit tests for the router dispatch + error model (task 4.1).

Covers the task verify clauses: each route family reaches its handler;
missing token → 401; Cedar deny → 403; policy outage → 503 fail-closed; and
the unknown-route TMF-shaped 404 carrying the request's correlation id.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from conftest import FakeDSQL, FakeEventBridge, FakePolicyClient, FakeSqs
from event_hub_principals import M2M_DEMO, OPERATOR
from galaxy_common.testing import make_api_event

from event_hub.router import handler

BASE = "/tmf-api/event/v4"


class FakeLambdaContext:
    function_name = "event-hub-router-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def _publish_envelope() -> dict[str, Any]:
    event_id = "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c"
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:demo",
        "type": "galaxy.demo.DemoOrderStateChangeEvent",
        "subject": "demo-1",
        "datacontenttype": "application/json",
        "correlationid": "corr-abc-123",
        "orderid": "demo-1",
        "data": {
            "eventId": event_id,
            "eventTime": "2026-12-04T10:00:00Z",
            "eventType": "DemoOrderStateChangeEvent",
            "correlationId": "corr-abc-123",
            "event": {"demo": {"id": "demo-1"}},
        },
    }


# --------------------------------------------------------------------------
# Dispatch: each route family reaches its handler
# --------------------------------------------------------------------------


def test_hub_route_reaches_the_hub_handler(
    dsql: FakeDSQL, vp: FakePolicyClient, as_caller: Any
) -> None:
    as_caller(OPERATOR)
    sub_id = uuid.uuid4()
    dsql.seed(
        "event_subscription",
        [
            {
                "id": sub_id,
                "callback": "sqs:demo-consumer",
                "consumer_id": "demo-consumer",
                "query": "",
                "query_json": {},
                "state": "active",
                "queue_name": None,
                "dlq_name": None,
                "rule_name": None,
                "queue_hub_owned": False,
                "created_by": "operator-sub",
                "created_at": "2026-12-04T10:00:00+00:00",
                "retired_at": None,
            }
        ],
    )
    response = handler(
        make_api_event(method="GET", path=f"{BASE}/hub/{sub_id}"), FakeLambdaContext()
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["id"] == str(sub_id)


def test_publish_route_reaches_the_publish_handler(
    events: FakeEventBridge, vp: FakePolicyClient, as_caller: Any, moto_table: str
) -> None:
    as_caller(M2M_DEMO)
    response = handler(
        make_api_event(method="POST", path=f"{BASE}/publish", body=_publish_envelope()),
        FakeLambdaContext(),
    )
    assert response["statusCode"] == 202
    assert json.loads(response["body"])["status"] == "accepted"
    assert len(events.put_events_calls) == 1


def test_dead_letter_route_reaches_the_dead_letter_handler(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    vp: FakePolicyClient,
    as_caller: Any,
    moto_table: str,
) -> None:
    as_caller(OPERATOR)
    sub_id = uuid.uuid4()
    dsql.seed(
        "event_subscription",
        [
            {
                "id": sub_id,
                "callback": "sqs:demo-consumer",
                "consumer_id": "demo-consumer",
                "query": "",
                "query_json": {},
                "state": "active",
                "queue_name": "galaxy-eventhub-demo-consumer",
                "dlq_name": "galaxy-eventhub-demo-consumer-dlq",
                "rule_name": f"galaxy-eventhub-rule-{sub_id}",
                "queue_hub_owned": True,
                "created_by": "operator-sub",
                "created_at": "2026-12-04T10:00:00+00:00",
                "retired_at": None,
            }
        ],
    )
    sqs.seed_queue("galaxy-eventhub-demo-consumer")
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")
    sqs.seed_messages(
        "galaxy-eventhub-demo-consumer-dlq",
        [
            {
                "MessageId": "msg-1",
                "ReceiptHandle": "rh-1",
                "Body": json.dumps({"detail": {"data": {"eventId": "ev-1"}}}),
                "MessageAttributes": {},
                "Attributes": {"ApproximateReceiveCount": "5"},
            }
        ],
    )
    response = handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/deadLetter/msg-1/redrive",
            headers={"Idempotency-Key": "key-1"},
        ),
        FakeLambdaContext(),
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["messageId"] == "msg-1"


# --------------------------------------------------------------------------
# The error model: 401 / 403 / 503 / 404
# --------------------------------------------------------------------------


def test_missing_token_is_401(dsql: FakeDSQL) -> None:
    # No as_caller: the real authenticate runs and rejects the missing token.
    response = handler(
        make_api_event(method="GET", path=f"{BASE}/hub"), FakeLambdaContext()
    )
    assert response["statusCode"] == 401
    body = json.loads(response["body"])
    assert body["code"] == "401"
    assert body["reason"]  # non-empty reason (TMF-shaped)


def test_cedar_deny_is_403(
    vp: FakePolicyClient, as_caller: Any, dsql: FakeDSQL
) -> None:
    vp.decision = "IMPLICIT_DENY"
    as_caller(OPERATOR)
    response = handler(
        make_api_event(method="GET", path=f"{BASE}/hub"), FakeLambdaContext()
    )
    assert response["statusCode"] == 403
    body = json.loads(response["body"])
    assert body["code"] == "403"
    assert body["reason"]


def test_policy_outage_fails_closed_503(
    vp: FakePolicyClient, as_caller: Any, dsql: FakeDSQL
) -> None:
    vp.raises = RuntimeError("VP unavailable")
    as_caller(OPERATOR)
    response = handler(
        make_api_event(method="GET", path=f"{BASE}/hub"), FakeLambdaContext()
    )
    assert response["statusCode"] == 503
    body = json.loads(response["body"])
    assert body["code"] == "503"


def test_unknown_route_is_tmf_404_with_correlation_id() -> None:
    response = handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/nope",
            headers={"X-Correlation-Id": "corr-route-1"},
        ),
        FakeLambdaContext(),
    )
    assert response["statusCode"] == 404
    body = json.loads(response["body"])
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"
    # The 404 carries the request's correlation id.
    assert response["headers"]["x-correlation-id"] == "corr-route-1"
