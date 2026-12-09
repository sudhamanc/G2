"""Unit tests for galaxy_common.events.HubPublisher (task 3.7).

The hub publish path with a fake HTTP transport: success, the 400
``InvalidEnvelope`` propagation (the hub's message rides the error; the
outbox row stays unpublished and the sweeper retries), the bearer token from
the injected token provider, and the ``Publisher`` protocol conformance.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from galaxy_common.events import (
    EventSpec,
    HubPublisher,
    HubPublishError,
    build_envelope,
)

CORRELATION_ID = "corr-abc-123"


class FakeTransport:
    """Records the POST; returns a scripted (status, body) pair."""

    def __init__(self, status: int = 202, body: str = "") -> None:
        self.status = status
        self.body = body
        self.calls: list[dict[str, Any]] = []

    def post(self, *, url: str, body: str, headers: dict[str, str]) -> tuple[int, str]:
        self.calls.append({"url": url, "body": body, "headers": headers})
        return self.status, self.body


def _envelope() -> dict[str, Any]:
    spec = EventSpec(
        component="demo",
        event_type="DemoStateChangeEvent",
        subject="demo-1",
        event={"demo": {"id": "demo-1"}},
    )
    return build_envelope(spec, correlation_id=CORRELATION_ID)


def test_publisher_protocol_conformance() -> None:
    publisher = HubPublisher(token_provider=lambda: "tok", url="https://hub/publish")
    # The Publisher protocol is not runtime_checkable (existing surface,
    # untouched); the conformance is structural: the publish method exists
    # with the protocol's signature.
    assert callable(getattr(publisher, "publish", None))


def test_success_posts_envelope_with_bearer_token() -> None:
    transport = FakeTransport(status=202)
    tokens = ["tok-1"]
    publisher = HubPublisher(
        token_provider=tokens.pop,
        url="https://hub.example/publish",
        transport=transport,
    )
    envelope = _envelope()
    publisher.publish(envelope)
    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"] == "https://hub.example/publish"
    assert json.loads(call["body"]) == envelope
    assert call["headers"]["Authorization"] == "Bearer tok-1"
    assert call["headers"]["Content-Type"] == "application/json"


def test_token_provider_is_called_per_publish() -> None:
    transport = FakeTransport(status=202)
    tokens = iter(["tok-1", "tok-2"])
    publisher = HubPublisher(
        token_provider=lambda: next(tokens),
        url="https://hub.example/publish",
        transport=transport,
    )
    publisher.publish(_envelope())
    publisher.publish(_envelope())
    assert [c["headers"]["Authorization"] for c in transport.calls] == [
        "Bearer tok-1",
        "Bearer tok-2",
    ]


def test_400_invalid_envelope_raises_with_the_hub_message() -> None:
    # The hub's TMF Error body names the missing field; the publisher raises
    # with that message (the outbox row stays unpublished; the sweeper retries).
    transport = FakeTransport(
        status=400,
        body=json.dumps(
            {
                "code": "400",
                "reason": "InvalidEnvelope",
                "message": "missing required extension: correlationid",
            }
        ),
    )
    publisher = HubPublisher(
        token_provider=lambda: "tok",
        url="https://hub.example/publish",
        transport=transport,
    )
    with pytest.raises(HubPublishError) as excinfo:
        publisher.publish(_envelope())
    assert excinfo.value.status == 400
    assert excinfo.value.hub_message == "missing required extension: correlationid"
    assert "missing required extension: correlationid" in str(excinfo.value)


def test_non_2xx_raises_with_truncated_body() -> None:
    transport = FakeTransport(status=503, body="x" * 500)
    publisher = HubPublisher(
        token_provider=lambda: "tok",
        url="https://hub.example/publish",
        transport=transport,
    )
    with pytest.raises(HubPublishError) as excinfo:
        publisher.publish(_envelope())
    assert excinfo.value.status == 503
    assert len(excinfo.value.hub_message) <= 500


def test_missing_url_raises() -> None:
    publisher = HubPublisher(
        token_provider=lambda: "tok", url="", transport=FakeTransport()
    )
    with pytest.raises(HubPublishError):
        publisher.publish(_envelope())


def test_url_defaults_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_HUB_PUBLISH_URL", "https://env-hub/publish")
    transport = FakeTransport(status=202)
    publisher = HubPublisher(token_provider=lambda: "tok", transport=transport)
    publisher.publish(_envelope())
    assert transport.calls[0]["url"] == "https://env-hub/publish"
