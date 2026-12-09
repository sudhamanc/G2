"""Unit tests for the demo publisher (task 5.1).

Covers the task verify clauses: the outbox write + publish call with the
demo source (``urn:galaxy:demo``, D10), and ``sweeper-demo`` mode leaving
the row unpublished (no immediate publish — the sweeper recovers it).
"""

from __future__ import annotations

import json
from typing import Any, Self

import pytest
from conftest import FakeDSQL

from event_hub import deps
from event_hub.demo import publisher


class FakeProvider:
    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn


class RecordingPublisher:
    """Replaces HubPublisher; records the published envelopes."""

    def __init__(self, *, token_provider: Any) -> None:
        self.token_provider = token_provider

    def publish(self, envelope: dict[str, Any]) -> None:
        _published.append(envelope)


_published: list[dict[str, Any]] = []


@pytest.fixture(autouse=True)
def _reset_recorder() -> Any:
    _published.clear()
    yield
    _published.clear()


def _handler_event(**overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "eventType": "DemoOrderStateChangeEvent",
        "subject": "demo-1",
        "orderid": "demo-1",
        "mode": "normal",
    }
    event.update(overrides)
    return event


def test_normal_mode_writes_outbox_and_publishes_as_demo(
    dsql: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps.set_provider(FakeProvider(dsql))
    tokens = ["tok-demo"]
    deps.set_token_provider(lambda: tokens.pop(0))
    monkeypatch.setattr(publisher, "HubPublisher", RecordingPublisher)

    result = publisher.handler(_handler_event(), None)

    assert result["published"] is True
    assert result["eventId"]
    # The demo_outbox row was written (the outbox contract).
    inserts = dsql.sql_for("INSERT INTO demo_outbox")
    assert len(inserts) == 1
    params = inserts[0][1]
    assert params is not None
    assert str(params[0]) == result["eventId"]  # row id == envelope eventId
    # The publish went through the hub boundary as urn:galaxy:demo (D10).
    assert len(_published) == 1
    envelope = _published[0]
    assert envelope["source"] == "urn:galaxy:demo"
    assert envelope["type"] == "galaxy.demo.DemoOrderStateChangeEvent"
    assert envelope["orderid"] == "demo-1"
    assert envelope["correlationid"]


def test_sweeper_demo_mode_leaves_the_row_unpublished(
    dsql: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps.set_provider(FakeProvider(dsql))
    deps.set_token_provider(lambda: "tok-demo")
    monkeypatch.setattr(publisher, "HubPublisher", RecordingPublisher)

    result = publisher.handler(_handler_event(mode="sweeper-demo"), None)

    assert result["published"] is False
    # The outbox row exists (unpublished — the sweeper recovers it)...
    assert len(dsql.sql_for("INSERT INTO demo_outbox")) == 1
    # ...and NO immediate publish happened.
    assert _published == []


def test_non_order_event_without_orderid(
    dsql: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps.set_provider(FakeProvider(dsql))
    deps.set_token_provider(lambda: "tok-demo")
    monkeypatch.setattr(publisher, "HubPublisher", RecordingPublisher)

    result = publisher.handler(
        _handler_event(
            eventType="DemoStateChangeEvent", subject="demo-1", orderid=None
        ),
        None,
    )

    assert result["published"] is True
    envelope = _published[0]
    assert "orderid" not in envelope  # non-order event: orderid omitted


def test_invalid_input_rejected(dsql: FakeDSQL) -> None:
    deps.set_provider(FakeProvider(dsql))
    with pytest.raises(ValueError):
        publisher.handler({"subject": "demo-1"}, None)  # no eventType
    with pytest.raises(ValueError):
        publisher.handler(_handler_event(mode="bogus"), None)


def test_m2m_token_provider_reads_the_secret_and_exchanges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The token provider reads the client secret from Secrets Manager at run
    time and exchanges it for an access token (the secret is never echoed)."""
    from event_hub.demo import m2m

    m2m.reset_token_cache()

    class FakeSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            assert SecretId == m2m.M2M_SECRET_NAME
            return {"SecretString": "the-client-secret"}

    class FakeResponse:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    calls: list[dict[str, Any]] = []

    def fake_urlopen(request: Any, timeout: Any = None) -> FakeResponse:
        calls.append({"url": request.full_url, "data": request.data})
        return FakeResponse(json.dumps({"access_token": "tok-1"}).encode())

    monkeypatch.setattr(m2m.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-demo")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT",
        "https://example.auth.us-east-2.amazonaws.com/oauth2/token",
    )
    deps.set_secrets(FakeSecrets())

    token = m2m.m2m_token_provider()()

    assert token == "tok-1"
    assert calls[0]["url"].endswith("/oauth2/token")
    body = calls[0]["data"].decode()
    assert "grant_type=client_credentials" in body
    assert "client_id=client-demo" in body
    assert "the-client-secret" in body  # sent to the token endpoint only
    # The second call is cached (no second exchange).
    assert m2m.m2m_token_provider()() == "tok-1"
    assert len(calls) == 1
    m2m.reset_token_cache()
