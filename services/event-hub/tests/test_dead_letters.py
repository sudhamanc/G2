"""Unit tests for the ``deadLetter`` handler (task 3.5).

Covers the task verify clauses: redrive happy path with the audit row;
unknown message id → 404 with nothing touched; redrive failure → audit
``failed`` and no deletion (the message stays in the DLQ); the live list
view with the ``consumerId`` filter and in-hub paging; inspect.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from botocore.exceptions import ClientError
from conftest import FakeDSQL, FakeEventBridge, FakePolicyClient, FakeSqs
from event_hub_principals import OPERATOR
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from event_hub.dead_letters import (
    dead_letter_business,
    list_dead_letters,
    redrive_dead_letter,
    retrieve_dead_letter,
)

BASE = "/tmf-api/event/v4"

ENVELOPE = {
    "specversion": "1.0",
    "id": "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c",
    "source": "urn:galaxy:product-ordering",
    "type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
    "subject": "po-1",
    "datacontenttype": "application/json",
    "correlationid": "corr-abc-123",
    "orderid": "po-1",
    "data": {
        "eventId": "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c",
        "eventTime": "2026-12-04T10:00:00Z",
        "eventType": "ProductOrderStateChangeEvent",
        "correlationId": "corr-abc-123",
        "event": {"productOrder": {"id": "po-1", "state": "inProgress"}},
    },
}

#: The EventBridge event JSON whose ``detail`` is the envelope (what SQS holds).
EB_EVENT = {
    "version": "0",
    "id": "eb-event-1",
    "detail-type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
    "source": "urn:galaxy:product-ordering",
    "detail": ENVELOPE,
}


def _request(
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> TmfRequest:
    return parse_request(
        make_api_event(
            method=method,
            path=path,
            body=body,
            headers=headers or {},
            query_string=query_string,
        )
    )


def _seed_registration(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    *,
    consumer_id: str = "demo-consumer",
    messages: list[dict[str, Any]] | None = None,
) -> uuid.UUID:
    """An active registration with its queues; the DLQ holds ``messages``."""
    sub_id = uuid.uuid4()
    queue_name = f"galaxy-eventhub-{consumer_id}"
    dlq_name = f"{queue_name}-dlq"
    dsql.seed(
        "event_subscription",
        [
            {
                "id": sub_id,
                "callback": f"sqs:{consumer_id}",
                "consumer_id": consumer_id,
                "query": "",
                "query_json": {},
                "state": "active",
                "queue_name": queue_name,
                "dlq_name": dlq_name,
                "rule_name": f"galaxy-eventhub-rule-{sub_id}",
                "queue_hub_owned": True,
                "created_by": "operator-sub",
                "created_at": "2026-12-04T10:00:00+00:00",
                "retired_at": None,
            }
        ],
    )
    sqs.seed_queue(queue_name)
    sqs.seed_queue(dlq_name)
    if messages:
        sqs.seed_messages(dlq_name, messages)
    return sub_id


# --------------------------------------------------------------------------
# redrive
# --------------------------------------------------------------------------


def test_redrive_happy_path_with_audit_row(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge, vp: FakePolicyClient
) -> None:
    msg = sqs.message(
        "msg-1",
        EB_EVENT,
        message_attributes={"k": {"DataType": "String", "StringValue": "v"}},
    )
    _seed_registration(dsql, sqs, messages=[msg])

    with use_caller(OPERATOR):
        resp = redrive_dead_letter(_request("POST", f"{BASE}/deadLetter/msg-1/redrive"))
    assert resp.status == 200
    body = resp.body
    assert body["messageId"] == "msg-1"
    assert body["consumerId"] == "demo-consumer"
    assert body["eventId"] == "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c"
    assert body["redrivenAt"]

    # The body + attributes went back to the SOURCE queue...
    assert len(sqs.sent) == 1
    assert sqs.sent[0]["queue_url"].endswith("galaxy-eventhub-demo-consumer")
    assert json.loads(sqs.sent[0]["body"]) == EB_EVENT
    assert sqs.sent[0]["attributes"] == msg["MessageAttributes"]
    # ...and the message was deleted from the DLQ.
    assert sqs.messages["galaxy-eventhub-demo-consumer-dlq"] == []

    # The audit row: outcome redriven, operator subject, message id, event id.
    audits = dsql.tables.get("event_redrive_audit", [])
    assert len(audits) == 1
    audit = audits[0]
    assert audit["outcome"] == "redriven"
    assert audit["operator"] == "operator-sub"
    assert audit["message_id"] == "msg-1"
    assert audit["event_id"] == "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c"
    assert audit["consumer_id"] == "demo-consumer"


def test_redrive_unknown_message_id_is_404_and_touches_nothing(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge, vp: FakePolicyClient
) -> None:
    msg = sqs.message("msg-1", EB_EVENT)
    _seed_registration(dsql, sqs, messages=[msg])

    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        redrive_dead_letter(_request("POST", f"{BASE}/deadLetter/nope/redrive"))
    error = excinfo.value
    assert error.kind is TmfErrorKind.NOT_FOUND
    assert error.code == "404"
    assert error.reason == "NotFound"
    assert error.message  # non-empty reason/message per the spec scenario
    # Nothing touched: no send, no delete, the message stays in the DLQ.
    assert sqs.sent == []
    assert len(sqs.messages["galaxy-eventhub-demo-consumer-dlq"]) == 1
    assert dsql.tables.get("event_redrive_audit", []) == []


def test_redrive_failure_audits_failed_and_message_stays(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge, vp: FakePolicyClient
) -> None:
    # A post-receive failure (SendMessage fails) audits outcome=failed → 503;
    # the message stays in the DLQ (no DeleteMessage).
    msg = sqs.message("msg-1", EB_EVENT)
    _seed_registration(dsql, sqs, messages=[msg])
    sqs.send_error = ClientError(
        {"Error": {"Code": "InternalError", "Message": "boom"}}, "SendMessage"
    )

    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        redrive_dead_letter(_request("POST", f"{BASE}/deadLetter/msg-1/redrive"))
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.code == "503"
    # The message was NOT deleted from the DLQ.
    assert len(sqs.messages["galaxy-eventhub-demo-consumer-dlq"]) == 1
    # The audit row records the failure with the operator.
    audits = dsql.tables.get("event_redrive_audit", [])
    assert len(audits) == 1
    assert audits[0]["outcome"] == "failed"
    assert audits[0]["operator"] == "operator-sub"
    assert audits[0]["message_id"] == "msg-1"


def test_redrive_requires_idempotency_key(dsql: FakeDSQL) -> None:
    request = _request("POST", f"{BASE}/deadLetter/msg-1/redrive")
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        dead_letter_business(request)
    assert excinfo.value.reason == "MissingIdempotencyKey"
    assert excinfo.value.code == "400"


# --------------------------------------------------------------------------
# list / inspect — the live view
# --------------------------------------------------------------------------


def test_list_dead_letters_with_filter_and_paging(
    dsql: FakeDSQL, sqs: FakeSqs, vp: FakePolicyClient
) -> None:
    _seed_registration(
        dsql, sqs, consumer_id="demo-consumer", messages=[sqs.message("m-1", EB_EVENT)]
    )
    _seed_registration(
        dsql,
        sqs,
        consumer_id="other-consumer",
        messages=[sqs.message("m-2", EB_EVENT)],
    )

    with use_caller(OPERATOR):
        resp = list_dead_letters(_request("GET", f"{BASE}/deadLetter"))
    assert resp.status == 200
    assert resp.headers["X-Total-Count"] == "2"
    assert resp.headers["X-Result-Count"] == "2"
    ids = {item["messageId"] for item in resp.body}
    assert ids == {"m-1", "m-2"}
    assert all(item["@type"] == "DeadLetterMessage" for item in resp.body)
    # The body is the EventBridge event JSON whose detail is the envelope.
    assert resp.body[0]["body"]["detail"] == ENVELOPE

    # consumerId filter + in-hub paging.
    with use_caller(OPERATOR):
        filtered = list_dead_letters(
            _request(
                "GET", f"{BASE}/deadLetter", query_string="consumerId=demo-consumer"
            )
        )
    assert filtered.headers["X-Total-Count"] == "1"
    assert filtered.body[0]["consumerId"] == "demo-consumer"

    with use_caller(OPERATOR):
        paged = list_dead_letters(
            _request("GET", f"{BASE}/deadLetter", query_string="limit=1&offset=1")
        )
    assert paged.headers["X-Total-Count"] == "2"
    assert paged.headers["X-Result-Count"] == "1"


def test_retrieve_dead_letter_200_and_404(
    dsql: FakeDSQL, sqs: FakeSqs, vp: FakePolicyClient
) -> None:
    _seed_registration(dsql, sqs, messages=[sqs.message("m-1", EB_EVENT)])

    with use_caller(OPERATOR):
        resp = retrieve_dead_letter(_request("GET", f"{BASE}/deadLetter/m-1"))
    assert resp.status == 200
    assert resp.body["messageId"] == "m-1"
    assert resp.body["consumerId"] == "demo-consumer"
    assert resp.body["approximateReceiveCount"] == 5

    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        retrieve_dead_letter(_request("GET", f"{BASE}/deadLetter/unknown"))
    assert excinfo.value.kind is TmfErrorKind.NOT_FOUND


def test_list_skips_registrations_without_a_dlq(
    dsql: FakeDSQL, sqs: FakeSqs, vp: FakePolicyClient
) -> None:
    sub_id = uuid.uuid4()
    dsql.seed(
        "event_subscription",
        [
            {
                "id": sub_id,
                "callback": "sqs:legacy",
                "consumer_id": "legacy",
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
    with use_caller(OPERATOR):
        resp = list_dead_letters(_request("GET", f"{BASE}/deadLetter"))
    assert resp.body == []
    assert resp.headers["X-Total-Count"] == "0"


# --------------------------------------------------------------------------
# rc-1: view receives keep messages visible; only the redrive search window
# --------------------------------------------------------------------------


def test_list_then_inspect_then_redrive_finds_the_message(
    dsql: FakeDSQL, sqs: FakeSqs, vp: FakePolicyClient
) -> None:
    """rc-1 regression: the view receives use visibility_timeout=0, so a
    message discovered by a list is still findable by a subsequent inspect
    and redrive (the fake models SQS visibility hiding — with the old
    visibility_timeout=30 the inspect/redrive would 404 on a present
    message)."""
    msg = sqs.message("m-1", EB_EVENT)
    _seed_registration(dsql, sqs, messages=[msg])

    with use_caller(OPERATOR):
        listed = list_dead_letters(_request("GET", f"{BASE}/deadLetter"))
    assert listed.body[0]["messageId"] == "m-1"

    with use_caller(OPERATOR):
        inspected = retrieve_dead_letter(_request("GET", f"{BASE}/deadLetter/m-1"))
    assert inspected.body["messageId"] == "m-1"

    with use_caller(OPERATOR):
        redriven = redrive_dead_letter(
            _request("POST", f"{BASE}/deadLetter/m-1/redrive")
        )
    assert redriven.body["messageId"] == "m-1"


def test_view_receives_use_zero_visibility_redrive_uses_short_window(
    dsql: FakeDSQL, sqs: FakeSqs, vp: FakePolicyClient
) -> None:
    """The two receive call sites use different visibility timeouts (rc-1):
    list/inspect (view) → 0 (the message stays immediately re-visible);
    redrive search → a short window (guards a concurrent double-redrive)."""
    msg = sqs.message("m-1", EB_EVENT)
    _seed_registration(dsql, sqs, messages=[msg])

    with use_caller(OPERATOR):
        list_dead_letters(_request("GET", f"{BASE}/deadLetter"))
    assert sqs.receive_calls
    assert all(c["visibility_timeout"] == 0 for c in sqs.receive_calls)

    sqs.receive_calls.clear()
    with use_caller(OPERATOR):
        retrieve_dead_letter(_request("GET", f"{BASE}/deadLetter/m-1"))
    assert sqs.receive_calls
    assert all(c["visibility_timeout"] == 0 for c in sqs.receive_calls)

    sqs.receive_calls.clear()
    with use_caller(OPERATOR):
        redrive_dead_letter(_request("POST", f"{BASE}/deadLetter/m-1/redrive"))
    assert sqs.receive_calls
    assert all(c["visibility_timeout"] == 30 for c in sqs.receive_calls)


# --------------------------------------------------------------------------
# test-eh-4: dedupe by MessageId + stop paging when a page adds nothing new
# --------------------------------------------------------------------------


def test_list_dedupes_repeated_receives_and_pages_advance(
    dsql: FakeDSQL, sqs: FakeSqs, vp: FakePolicyClient
) -> None:
    """test-eh-4: with visibility 0 the messages stay immediately re-visible
    and SQS hands back the SAME oldest messages on every page — the live view
    must dedupe by MessageId and stop paging when a page adds nothing new
    (no 30 copies of one message; pages must advance to distinct messages)."""
    # A full page (10 messages): the old code paged 3× and returned 30
    # entries (the same 10 three times); the dedupe stops at 10 distinct.
    messages = [sqs.message(f"m-{i}", EB_EVENT) for i in range(10)]
    _seed_registration(dsql, sqs, messages=messages)

    with use_caller(OPERATOR):
        resp = list_dead_letters(_request("GET", f"{BASE}/deadLetter"))

    assert resp.headers["X-Total-Count"] == "10"
    ids = [item["messageId"] for item in resp.body]
    assert len(ids) == 10
    assert len(set(ids)) == 10  # no duplicates


def test_list_two_message_dlq_returns_both_distinct(
    dsql: FakeDSQL, sqs: FakeSqs, vp: FakePolicyClient
) -> None:
    """The observed scenario: a 2-message DLQ must surface BOTH messages
    (once each), not repeated copies of the oldest."""
    messages = [sqs.message("m-1", EB_EVENT), sqs.message("m-2", EB_EVENT)]
    _seed_registration(dsql, sqs, messages=messages)

    with use_caller(OPERATOR):
        resp = list_dead_letters(_request("GET", f"{BASE}/deadLetter"))

    assert resp.headers["X-Total-Count"] == "2"
    ids = sorted(item["messageId"] for item in resp.body)
    assert ids == ["m-1", "m-2"]


# --------------------------------------------------------------------------
# test-eh-5: a missing DLQ skips that registration, never fails the listing
# --------------------------------------------------------------------------


class FakeMetrics:
    def __init__(self) -> None:
        self.records: list[tuple[str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, value))

    def count(self, name: str) -> float:
        return sum(value for metric, value in self.records if metric == name)


def _seed_stranded_registration(
    dsql: FakeDSQL, *, consumer_id: str, created_at: str = "2026-12-04T10:00:00+00:00"
) -> uuid.UUID:
    """An active row whose DLQ does NOT exist (a stranded failed unregister)."""
    sub_id = uuid.uuid4()
    dsql.seed(
        "event_subscription",
        [
            {
                "id": sub_id,
                "callback": f"sqs:{consumer_id}",
                "consumer_id": consumer_id,
                "query": "",
                "query_json": {},
                "state": "active",
                "queue_name": f"galaxy-eventhub-{consumer_id}",
                "dlq_name": f"galaxy-eventhub-{consumer_id}-dlq",  # never seeded
                "rule_name": f"galaxy-eventhub-{consumer_id}",
                "queue_hub_owned": True,
                "created_by": "operator-sub",
                "created_at": created_at,
                "retired_at": None,
            }
        ],
    )
    return sub_id


def test_listing_skips_a_missing_dlq(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    vp: FakePolicyClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """test-eh-5: one active registration's DLQ is missing (a stranded row
    from a failed unregister) — the listing must skip it (log + OrphanQueue
    metric) and return the rest, never 500 the whole listing."""
    from event_hub import dead_letters

    metrics = FakeMetrics()
    monkeypatch.setattr(dead_letters, "_metrics", metrics)

    _seed_registration(
        dsql, sqs, consumer_id="demo-consumer", messages=[sqs.message("m-1", EB_EVENT)]
    )
    _seed_stranded_registration(dsql, consumer_id="stranded-consumer")

    with use_caller(OPERATOR):
        resp = list_dead_letters(_request("GET", f"{BASE}/deadLetter"))

    # The healthy registration's message is returned; the missing DLQ skipped.
    assert resp.headers["X-Total-Count"] == "1"
    assert resp.body[0]["messageId"] == "m-1"
    assert metrics.count("OrphanQueue") == 1


def test_search_skips_missing_dlq_and_finds_message_in_other(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    vp: FakePolicyClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """test-eh-5: the redrive/inspect search continues past a missing DLQ —
    a message in one registration's DLQ is still found when another
    registration's DLQ does not exist."""
    from event_hub import dead_letters

    metrics = FakeMetrics()
    monkeypatch.setattr(dead_letters, "_metrics", metrics)

    _seed_registration(
        dsql, sqs, consumer_id="demo-consumer", messages=[sqs.message("m-1", EB_EVENT)]
    )
    # The stranded registration sorts FIRST (earlier created_at) so the search
    # reaches its missing DLQ, skips it (metric), and then finds m-1 in the
    # healthy registration's DLQ.
    _seed_stranded_registration(
        dsql, consumer_id="stranded-consumer", created_at="2026-12-04T09:00:00+00:00"
    )

    with use_caller(OPERATOR):
        resp = retrieve_dead_letter(_request("GET", f"{BASE}/deadLetter/m-1"))
    assert resp.body["messageId"] == "m-1"
    assert metrics.count("OrphanQueue") == 1
