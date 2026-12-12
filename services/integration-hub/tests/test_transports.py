"""Transport tests (task 5.2, design §3.5; threat-model F-02/TM-IH-06/23).

Per-transport unit tests: the REST transport's error classification (the
§3.5 rows), the queue transport's SQS/EventBridge delivery (moto), and the
destination-derivation rule. The one-immediate-connection-retry rule is
proven in ``test_ssrf.py``; the off-pattern destination rejection is proven
in ``test_registry.py`` (F-02, save time).
"""

from __future__ import annotations

import json
from typing import Any

import boto3
import pytest
from moto import mock_aws

from integration_hub import ssrf, transports
from integration_hub.domain import ErrorCode
from integration_hub.transports import (
    QueueTransport,
    RestTransport,
    TransportRequest,
    derive_queue_url,
)

REGION = "us-east-2"
ACCOUNT = "123456789012"


class StubHttpClient:
    """Returns a canned response (no network)."""

    def __init__(self, *, status: int = 200, body: Any = None) -> None:
        self.status = status
        self.body = body if body is not None else {"ok": True}

    def request(self, method: str, url: str, **kwargs: Any) -> ssrf.HttpResponse:
        return ssrf.HttpResponse(
            status=self.status, headers={}, body=json.dumps(self.body).encode("utf-8")
        )


def _req(**overrides: Any) -> TransportRequest:
    base: dict[str, Any] = {
        "system_id": "cosmos",
        "operation": "activateService",
        "method": "POST",
        "url": "https://cosmos-sim.test/services/activations",
        "auth": {"type": "none"},
    }
    base.update(overrides)
    return TransportRequest(**base)


# --------------------------------------------------------------------------
# REST transport — error classification (the §3.5 rows)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (429, "target-429", True),
        (500, "target-5xx", True),
        (503, "target-5xx", True),
        (400, "target-4xx", False),
        (401, "target-4xx", False),
        (403, "target-4xx", False),
        (409, "target-4xx", False),  # a target's TMF 409 reject
        (301, "target-redirect", False),
        (302, "target-redirect", False),
    ],
)
def test_rest_error_classification(status: int, code: str, retryable: bool) -> None:
    transport = RestTransport(http_client=StubHttpClient(status=status))  # type: ignore[arg-type]
    outcome = transport.execute(_req())
    assert outcome.status == "failed"
    assert outcome.error is not None
    assert outcome.error.code == code
    assert outcome.error.retryable is retryable


def test_rest_success_returns_completed_with_body() -> None:
    transport = RestTransport(
        http_client=StubHttpClient(status=200, body={"activationId": "a1"})
    )  # type: ignore[arg-type]
    outcome = transport.execute(_req())
    assert outcome.status == "completed"
    assert outcome.body == {"activationId": "a1"}


def test_rest_connection_failure_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Connect-phase failure → connection-error (retryable) after the shared
    one-immediate-retry rule (proven in test_ssrf)."""

    class _RefusingPinned:
        def request(self, *args: Any, **kwargs: Any) -> ssrf.HttpResponse:
            raise ConnectionError("connection failed after one retry")

    transport = RestTransport(http_client=_RefusingPinned())  # type: ignore[arg-type]
    outcome = transport.execute(_req())
    assert outcome.status == "failed"
    assert outcome.error is not None
    assert outcome.error.code == ErrorCode.CONNECTION_ERROR.value
    assert outcome.error.retryable is True


def test_rest_read_timeout_classifies_target_timeout() -> None:
    """test-1 regression: a read-phase TimeoutError propagated by
    PinnedHttpClient (never retried — proven in test_ssrf) is classified
    ``target-timeout`` (retryable), not wrapped as a connection error."""

    class _TimingOutPinned:
        calls = 0

        def request(self, *args: Any, **kwargs: Any) -> ssrf.HttpResponse:
            type(self).calls += 1
            raise TimeoutError("the read operation timed out")

    transport = RestTransport(http_client=_TimingOutPinned())  # type: ignore[arg-type]
    outcome = transport.execute(_req())
    assert outcome.status == "failed"
    assert outcome.error is not None
    assert outcome.error.code == ErrorCode.TARGET_TIMEOUT.value
    assert outcome.error.retryable is True
    assert _TimingOutPinned.calls == 1


def test_rest_forwards_idempotency_and_correlation_headers() -> None:
    """The forwarded Idempotency-Key + X-Correlation-Id ride the request."""
    captured: dict[str, Any] = {}

    class _Capturing:
        def request(self, method: str, url: str, **kwargs: Any) -> ssrf.HttpResponse:
            captured.update(kwargs.get("headers") or {})
            return ssrf.HttpResponse(status=200, headers={}, body=b"{}")

    transport = RestTransport(http_client=_Capturing())  # type: ignore[arg-type]
    transport.execute(_req(idempotency_key="k-1", correlation_id="corr-9"))
    assert captured["Idempotency-Key"] == "k-1"
    assert captured["X-Correlation-Id"] == "corr-9"


# --------------------------------------------------------------------------
# Queue transport (moto: SQS + EventBridge)
# --------------------------------------------------------------------------


def test_derive_queue_url() -> None:
    url = derive_queue_url(f"arn:aws:sqs:us-east-2:{ACCOUNT}:galaxy-hub-jobs")
    assert url == f"https://sqs.us-east-2.amazonaws.com/{ACCOUNT}/galaxy-hub-jobs"


@mock_aws
def test_queue_transport_delivers_to_sqs() -> None:
    """Spec: "Queue transport delivers the message" — accepted with the
    transport message id as the external ref."""
    sqs = boto3.client("sqs", region_name=REGION)
    queue_url = sqs.create_queue(QueueName="galaxy-hub-jobs")["QueueUrl"]
    destination = f"arn:aws:sqs:{REGION}:{ACCOUNT}:galaxy-hub-jobs"
    transport = QueueTransport(
        queue_config={"type": "sqs", "destination": destination},
        sqs_client=sqs,
    )
    outcome = transport.execute(
        _req(
            body=json.dumps({"serviceType": "dia"}).encode("utf-8"),
            idempotency_key="k-1",
            correlation_id="corr-9",
        )
    )
    assert outcome.status == "accepted"
    assert outcome.external_ref  # the MessageId
    messages = boto3.client("sqs", region_name=REGION).receive_message(
        QueueUrl=queue_url, MaxNumberOfMessages=1
    )["Messages"]
    assert len(messages) == 1
    envelope = json.loads(messages[0]["Body"])
    assert envelope["systemId"] == "cosmos"
    assert envelope["operation"] == "activateService"
    assert envelope["correlationId"] == "corr-9"
    assert envelope["idempotencyKey"] == "k-1"
    assert envelope["payload"] == {"serviceType": "dia"}


@mock_aws
def test_queue_transport_delivers_to_eventbridge() -> None:
    events = boto3.client("events", region_name=REGION)
    events.create_event_bus(Name="galaxy-jobs")
    transport = QueueTransport(
        queue_config={
            "type": "eventbridge",
            "destination": "galaxy-jobs",
            "detailType": "galaxy.hub.dispatch",
        },
        events_client=events,
    )
    outcome = transport.execute(
        _req(body=json.dumps({"serviceType": "dia"}).encode("utf-8"))
    )
    assert outcome.status == "accepted"
    assert outcome.external_ref  # the event id


@mock_aws
def test_queue_transport_throttling_is_retryable() -> None:
    """AWS SDK throttling → target-429 (retryable)."""
    from botocore.exceptions import ClientError

    class _ThrottlingSqs:
        def send_message(self, **kwargs: Any) -> dict[str, Any]:
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
                "SendMessage",
            )

    transport = QueueTransport(
        queue_config={
            "type": "sqs",
            "destination": f"arn:aws:sqs:{REGION}:{ACCOUNT}:galaxy-x",
        },
        sqs_client=_ThrottlingSqs(),
    )
    outcome = transport.execute(_req(body=b"{}"))
    assert outcome.status == "failed"
    assert outcome.error is not None
    assert outcome.error.code == ErrorCode.TARGET_429.value
    assert outcome.error.retryable is True


def test_select_transport_is_data_driven() -> None:
    assert isinstance(
        transports.select_transport({"transport": "queue"}), QueueTransport
    )
    assert isinstance(transports.select_transport({}), RestTransport)
    assert isinstance(
        transports.select_transport({"completion": "sync"}), RestTransport
    )
