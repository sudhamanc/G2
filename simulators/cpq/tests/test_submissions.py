"""Unit tests for the submission execution path (task 4.4, design §5.1–§5.3).

Spec scenarios: multi-site sync submission, target rejection without retry,
retries reusing the idempotency key, downstream-error retries per policy,
async recording, one identity over both channels, revision and cancellation,
"Submission publishes no hub event", record-before-first-attempt, and the
control command's required Idempotency-Key.
"""

from __future__ import annotations

from typing import Any

import pytest
from cpq_testkit import mint_token

from cpq_simulator.target_client import TargetCallError, TargetResponse

PUBLIC_TARGET = "https://abc123.execute-api.us-east-2.amazonaws.com"
SQS_TARGET = "https://sqs.us-east-2.amazonaws.com/123456789012/order-intake"
EB_TARGET = "arn:aws:events:us-east-2:123456789012:event-bus/galaxy-dev"


@pytest.fixture
def pointed(api: Any) -> Any:
    """The api fixture with the target pointed at the (fake) stub."""
    client = api[0]
    status, _payload, _headers = client.call(
        "PUT", "/config", {"targetUrl": PUBLIC_TARGET}
    )
    assert status == 200
    return api


def test_multi_site_order_is_submitted_synchronously(pointed: Any) -> None:
    """Spec: 201, order id po-1, three place entries recorded."""
    client, target, _sqs, _events, _db = pointed
    status, record, headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-1"}
    )
    assert status == 201
    assert record["status"] == "completed"
    assert record["responseStatus"] == 201
    assert record["orderId"] == "po-1"
    assert record["attempts"] == 1
    assert record["request"]["@type"] == "ProductOrder"
    assert len(record["request"]["place"]) == 3  # one entry per site
    assert record["request"]["externalId"][0]["id"] == record["externalId"]
    assert record["externalId"]  # non-empty
    assert headers["location"] == record["href"]
    # the target saw the identity + correlation headers
    call = target.calls[0]
    assert call["external_id"] == record["externalId"]
    assert call["idempotency_key"] == record["idempotencyKey"]
    assert call["kind"] == "productOrder"


def test_target_rejects_the_order_with_a_validation_error(pointed: Any) -> None:
    """Spec: recorded 400 body, no retry (4xx is non-retryable)."""
    client, target, _sqs, _events, _db = pointed
    tmf_error = {
        "code": "400",
        "reason": "InvalidInput",
        "message": "productOrderItem[1].product is required",
        "status": "400",
    }
    target.script.append(TargetResponse(400, tmf_error))
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-2"}
    )
    assert status == 201  # 201 with the record regardless of the verdict
    assert record["status"] == "rejected"
    assert record["responseStatus"] == 400
    assert record["responseBody"] == tmf_error
    assert record["attempts"] == 1
    assert len(target.calls) == 1  # no retry


def test_invalid_payload_scenario_records_the_rejection(pointed: Any) -> None:
    """Spec: 'Invalid-payload scenario produces a recorded rejection'."""
    client, target, _sqs, _events, _db = pointed
    client.call("PUT", "/scenario", {"scenario": "invalid-payload"})
    tmf_error = {
        "code": "400",
        "reason": "InvalidInput",
        "message": "productOrderItem[1].product is required",
        "status": "400",
    }
    target.script.append(TargetResponse(400, tmf_error))
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-3"}
    )
    assert status == 201
    assert record["scenario"] == "invalid-payload"
    assert record["status"] == "rejected"
    assert record["attempts"] == 1


def test_retries_reuse_the_idempotency_key(pointed: Any) -> None:
    """Spec: 'Retries reuse the idempotency key' — same externalId + key."""
    client, target, _sqs, _events, _db = pointed
    target.script.extend(
        [
            TargetCallError("timeout"),
            TargetResponse(503, {"code": "503", "reason": "ServiceUnavailable"}),
            TargetResponse(201, {"@type": "ProductOrder", "id": "po-1"}),
        ]
    )
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-4"}
    )
    assert status == 201
    assert record["status"] == "completed"
    assert record["attempts"] == 3
    identities = {
        (call["external_id"], call["idempotency_key"]) for call in target.calls
    }
    assert len(identities) == 1  # every attempt carried the same identity
    assert len(target.calls) == 3


def test_downstream_error_scenario_retries_per_policy(pointed: Any) -> None:
    """Spec: 'Downstream error scenario retries per policy' — attempt count recorded."""
    client, target, _sqs, _events, _db = pointed
    client.call("PUT", "/scenario", {"scenario": "downstream-error"})
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-5"}
    )
    assert status == 201
    assert record["status"] == "failed"  # every attempt exhausted
    assert record["attempts"] == 3  # the default maxAttempts
    assert len(target.calls) == 0  # injected failures make no real call
    assert all(entry["injected"] for entry in record["attemptLog"])
    assert all(entry["responseStatus"] == 503 for entry in record["attemptLog"])


def test_injected_latency_is_recorded_and_slept(pointed: Any) -> None:
    """The slow scenario's planned latency is recorded (deterministic under the seed)."""
    client, _target, _sqs, _events, _db = pointed
    slept: list[float] = []
    from cpq_simulator import deps

    deps.set_sleep(lambda seconds: slept.append(seconds))
    client.call("PUT", "/scenario", {"scenario": "slow"})
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-6"}
    )
    assert status == 201
    planned = record["attemptLog"][0]["plannedLatencyMs"]
    assert 0 <= planned <= 2000
    assert slept and abs(slept[0] - planned / 1000.0) < 1e-9


def test_asynchronous_submission_is_recorded(pointed: Any) -> None:
    """Spec: channel marker + acceptance result recorded."""
    client, target, sqs, _events, _db = pointed
    client.call(
        "PUT",
        "/config",
        {"channel": {"mode": "async", "kind": "sqs", "target": SQS_TARGET}},
    )
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-7"}
    )
    assert status == 201
    assert record["channel"] == "async"
    assert record["status"] == "completed"
    acceptance = record["responseBody"]
    assert acceptance["channel"] == "sqs"
    assert acceptance["accepted"] is True
    assert acceptance["messageId"]
    assert (
        record.get("orderId") is None
    )  # the target-side outcome is the target's business
    # the same body + identity went over the queue
    assert len(sqs.sent) == 1
    sent = sqs.sent[0]
    assert sent["QueueUrl"] == SQS_TARGET
    assert (
        sent["MessageAttributes"]["externalId"]["StringValue"] == record["externalId"]
    )
    assert (
        sent["MessageAttributes"]["Idempotency-Key"]["StringValue"]
        == record["idempotencyKey"]
    )
    assert "X-Correlation-Id" in sent["MessageAttributes"]
    assert len(target.calls) == 0  # no sync call in async mode


def test_eventbridge_async_channel(pointed: Any) -> None:
    client, _target, _sqs, events, _db = pointed
    client.call(
        "PUT",
        "/config",
        {"channel": {"mode": "async", "kind": "eventbridge", "target": EB_TARGET}},
    )
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-8"}
    )
    assert status == 201
    assert record["responseBody"]["channel"] == "eventbridge"
    assert len(events.entries) == 1
    entry = events.entries[0]
    assert entry["DetailType"] == "cpq-simulator.ProductOrderSubmission"
    assert entry["EventBusName"] == "galaxy-dev"


def test_same_order_over_both_channels_keeps_one_identity(pointed: Any) -> None:
    """Spec: same externalId + Idempotency-Key on both channels."""
    client, _target, sqs, _events, _db = pointed
    identity = {"externalId": "ext-shared-1", "idempotencyKey": "key-shared-1"}
    status, sync_record, _headers = client.call(
        "POST", "/submissions", identity, headers={"Idempotency-Key": "ctrl-9"}
    )
    assert status == 201
    client.call(
        "PUT",
        "/config",
        {"channel": {"mode": "async", "kind": "sqs", "target": SQS_TARGET}},
    )
    status, async_record, _headers = client.call(
        "POST", "/submissions", identity, headers={"Idempotency-Key": "ctrl-10"}
    )
    assert status == 201
    assert sync_record["externalId"] == async_record["externalId"] == "ext-shared-1"
    assert (
        sync_record["idempotencyKey"]
        == async_record["idempotencyKey"]
        == "key-shared-1"
    )
    assert (
        sqs.sent[0]["MessageAttributes"]["externalId"]["StringValue"] == "ext-shared-1"
    )


def test_revision_scenario_amends_an_in_flight_order(pointed: Any) -> None:
    """Spec: item action modify + orderRelationship referencing po-1."""
    client, _target, _sqs, _events, _db = pointed
    client.call("PUT", "/scenario", {"scenario": "revision"})
    status, record, _headers = client.call(
        "POST",
        "/submissions",
        {"relatedOrderId": "po-1"},
        headers={"Idempotency-Key": "ctrl-11"},
    )
    assert status == 201
    request = record["request"]
    assert request["productOrderItem"][0]["action"] == "modify"
    assert request["orderRelationship"][0]["id"] == "po-1"
    assert request["orderRelationship"][0]["relationshipType"] == "supplements"


def test_cancellation_scenario_sends_the_tmf622_cancellation(pointed: Any) -> None:
    """Spec: a TMF622 cancellation for po-1, recorded with the target's response."""
    client, target, _sqs, _events, _db = pointed
    client.call("PUT", "/scenario", {"scenario": "cancellation"})
    status, record, _headers = client.call(
        "POST",
        "/submissions",
        {"relatedOrderId": "po-1"},
        headers={"Idempotency-Key": "ctrl-12"},
    )
    assert status == 201
    request = record["request"]
    assert request["@type"] == "CancelProductOrder"
    assert request["productOrder"] == {"id": "po-1", "@type": "ProductOrderRef"}
    assert request["cancellationReason"] == "customer-requested"
    # m-0280 / m-0283 (Option A): the closed CancelProductOrderCreate payload
    # rejects server-assigned fields — the body must not carry them.
    assert "state" not in request
    assert "creationDate" not in request
    assert target.calls[0]["kind"] == "cancelProductOrder"


def test_revision_without_related_order_id_is_400(pointed: Any) -> None:
    client, _target, _sqs, _events, _db = pointed
    client.call("PUT", "/scenario", {"scenario": "revision"})
    status, payload, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-13"}
    )
    assert status == 400
    assert "relatedOrderId" in payload["message"]


def test_submission_publishes_no_hub_event(pointed: Any) -> None:
    """Spec: 'Submission publishes no hub event' — no event/outbox write anywhere."""
    client, _target, _sqs, _events, db = pointed
    client.call("POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-14"})
    # scan the state table: only CONFIG/TEMPLATE/SCENARIO/SUBMISSION/AGREEMENT
    # entities (AGREEMENT is the seeded TMF651 read-surface state, not an event)
    table = db.Table("cpq-simulator-state-test")
    entities: set[str] = set()
    for page in table.scan(ProjectionExpression="entity").get("Items", []):
        entities.add(page.get("entity"))
    assert entities <= {"CONFIG", "TEMPLATE", "SCENARIO", "SUBMISSION", "AGREEMENT"}
    assert "EVENT" not in entities and "OUTBOX" not in entities


def test_record_is_written_before_the_first_attempt(pointed: Any) -> None:
    """History survives a timeout: the pending record exists when the target is called."""
    client, target, _sqs, _events, _db = pointed
    # a single-attempt policy so the timeout is the final outcome
    client.call(
        "PUT",
        "/config",
        {
            "retryPolicy": {
                "maxAttempts": 1,
                "initialIntervalMs": 100,
                "backoffCoefficient": 1.0,
                "maxIntervalMs": 1000,
            }
        },
    )
    observed: list[dict[str, Any]] = []

    def inspect_store(**kwargs: Any) -> TargetResponse:
        # During the call, the record must already exist as pending.
        from cpq_simulator import deps

        store = deps.get_store()
        items = store.list_submissions(offset=0, limit=10)[0]
        observed.extend(items)
        raise TargetCallError("timeout after the record was written")

    target.script.append(inspect_store)
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-15"}
    )
    assert status == 201
    assert record["status"] == "failed"  # the single attempt timed out
    assert observed, "the target was called"
    assert observed[0]["status"] == "pending"  # written before the first attempt


def test_201_body_matches_the_get_representation(pointed: Any) -> None:
    """RC-2: the 201 representation is the GET /submissions/{id} projection.

    The raw store item carries the DynamoDB keys (``pk``/``sk``/``entity``)
    plus ``created_at``/``ttl``; the 201 body is projected through the same
    ``_submission_resource`` as the GET, so the two representations of the
    same resource are identical and no storage key leaks.
    """
    client, _target, _sqs, _events, _db = pointed
    status, record, headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "rc2-1"}
    )
    assert status == 201
    assert not {"pk", "sk", "entity", "created_at", "ttl"} & set(record)
    _status, fetched, _headers = client.call("GET", f"/submissions/{record['id']}")
    assert record == fetched
    assert headers["location"] == record["href"]


def test_token_exchange_outage_is_503_and_finalises_failed(pointed: Any) -> None:
    """RC-3: a token-exchange outage answers 503 and the record is failed.

    The design's Error model maps a dependency outage (token endpoint,
    Secrets Manager) to ``503 ServiceUnavailable`` — not 500 — and the
    submission record (written ``pending`` before the first attempt) is
    finalised as ``failed``, never left pending.
    """
    from cpq_simulator.m2m import TokenUnavailableError

    client, target, _sqs, _events, _db = pointed
    target.script.append(TokenUnavailableError("M2M token exchange failed: URLError"))
    status, payload, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "rc3-1"}
    )
    assert status == 503
    assert payload["code"] == "503"
    assert payload["reason"] == "ServiceUnavailable"
    # the record is finalised as failed, not left pending
    _status, page, _headers = client.call("GET", "/submissions")
    assert len(page) == 1
    assert page[0]["status"] == "failed"
    assert page[0]["responseStatus"] == 503
    assert page[0]["responseBody"]["reason"] == "ServiceUnavailable"
    assert page[0]["attemptLog"][0]["outcome"] == "failed"


def test_missing_idempotency_key_is_400(pointed: Any) -> None:
    client, _target, _sqs, _events, _db = pointed
    status, payload, _headers = client.call("POST", "/submissions", {}, token=None)
    # no token → 401 first (auth runs before the idempotency gateway)
    assert status == 401
    # an authenticated admin without the control key → 400 MissingIdempotencyKey
    from cpq_testkit import ADMIN_TOKEN

    status, payload, _headers = client.call(
        "POST", "/submissions", {}, token=ADMIN_TOKEN
    )
    assert status == 400
    assert payload["reason"] == "MissingIdempotencyKey"


def test_duplicate_control_key_replays_the_original_record(pointed: Any) -> None:
    """T-11: a duplicate control submission returns the original record."""
    client, target, _sqs, _events, _db = pointed
    status, first, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-dup"}
    )
    assert status == 201
    status, second, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-dup"}
    )
    assert status == 201
    assert second["id"] == first["id"]
    assert len(target.calls) == 1  # the target saw one submission


def test_control_key_is_principal_scoped(pointed: Any) -> None:
    """T-11: two callers presenting the same key get independent records."""
    client, target, _sqs, _events, _db = pointed
    other_admin = mint_token(sub="admin-two", groups=["admin"])
    status, first, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "shared-key"}
    )
    assert status == 201
    status, second, _headers = client.call(
        "POST",
        "/submissions",
        {},
        headers={"Idempotency-Key": "shared-key"},
        token=other_admin,
    )
    assert status == 201
    assert second["id"] != first["id"]
    assert len(target.calls) == 2


def test_target_not_configured_is_400(api: Any) -> None:
    """The fail-safe default: targetUrl null → 400 TargetNotConfigured."""
    client, _target, _sqs, _events, _db = api
    status, payload, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-16"}
    )
    assert status == 400
    assert payload["reason"] == "TargetNotConfigured"


def test_duplicate_submission_without_a_prior_is_400(pointed: Any) -> None:
    client, _target, _sqs, _events, _db = pointed
    client.call("PUT", "/scenario", {"scenario": "duplicate-submission"})
    status, payload, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-17"}
    )
    assert status == 400
    assert "prior submission" in payload["message"]


def test_duplicate_submission_repeats_the_last_identity(pointed: Any) -> None:
    """Spec: 'Duplicate submission returns the original result' (identity branch)."""
    client, target, _sqs, _events, _db = pointed
    status, first, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-18"}
    )
    assert status == 201
    client.call("PUT", "/scenario", {"scenario": "duplicate-submission"})
    status, second, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-19"}
    )
    assert status == 201
    assert second["externalId"] == first["externalId"]
    assert second["idempotencyKey"] == first["idempotencyKey"]
    # the target dedupes on the repeated identity (its own business)
    assert target.calls[1]["external_id"] == first["externalId"]


def test_different_templates_get_distinct_identities(pointed: Any) -> None:
    client, _target, _sqs, _events, _db = pointed
    status, first, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-20"}
    )
    assert status == 201
    status, second, _headers = client.call(
        "POST",
        "/submissions",
        {"templateId": "tpl-ott-dia-revision", "relatedOrderId": "po-1"},
        headers={"Idempotency-Key": "ctrl-21"},
    )
    assert status == 201
    assert first["externalId"] != second["externalId"]


def test_unknown_template_id_is_400(pointed: Any) -> None:
    client, _target, _sqs, _events, _db = pointed
    status, payload, _headers = client.call(
        "POST",
        "/submissions",
        {"templateId": "nope"},
        headers={"Idempotency-Key": "ctrl-22"},
    )
    assert status == 400
    assert "templateId" in payload["message"]


def test_hostile_related_order_id_is_rejected_at_the_boundary(pointed: Any) -> None:
    """TM-CPQ-03: a hostile value never reaches the builder (400 at the boundary)."""
    client, _target, _sqs, _events, _db = pointed
    hostile = '"}, {"nested": true}]}'
    status, payload, _headers = client.call(
        "POST",
        "/submissions",
        {"relatedOrderId": hostile},
        headers={"Idempotency-Key": "ctrl-23"},
    )
    assert status == 400
    assert "relatedOrderId" in payload["message"]
    # and the hostile value is not echoed
    assert hostile not in str(payload)


def test_closed_submission_payload_rejects_unknown_keys(pointed: Any) -> None:
    client, _target, _sqs, _events, _db = pointed
    status, payload, _headers = client.call(
        "POST",
        "/submissions",
        {"priority": "high"},
        headers={"Idempotency-Key": "ctrl-24"},
    )
    assert status == 400
    assert "priority" in payload["message"]


def test_async_without_channel_config_is_400(pointed: Any) -> None:
    client, _target, _sqs, _events, _db = pointed
    status, payload, _headers = client.call(
        "POST",
        "/submissions",
        {"channel": "async"},
        headers={"Idempotency-Key": "ctrl-25"},
    )
    assert status == 400
    assert "async channel" in payload["message"]


def test_async_injected_failure_is_recorded_failed(pointed: Any) -> None:
    """The seeded RNG also decides async delivery failures (injected, no send)."""
    client, _target, sqs, _events, _db = pointed
    client.call(
        "PUT",
        "/config",
        {
            "channel": {"mode": "async", "kind": "sqs", "target": SQS_TARGET},
            "failureRate": 100,
        },
    )
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": "ctrl-26"}
    )
    assert status == 201
    assert record["status"] == "failed"
    assert record["attemptLog"][0]["injected"] is True
    assert len(sqs.sent) == 0
