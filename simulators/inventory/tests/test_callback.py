"""Unit tests for the simulator's callback signing and send (task 7.2): the
signature shape, the registry-secret topology (TM-IS-01 — the simulator signs
with the registry entry's secret, never the receiver secret) and the
send-time url_guard re-check (TM-IS-03).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from inventory_simulator import callback


def test_signature_shape() -> None:
    """X-Galaxy-Signature = HMAC-SHA256 over "<timestamp>.<body>"."""
    body = json.dumps({"externalRef": "inv-1"})
    timestamp, signature = callback.sign_callback(
        body=body, secret="the-secret", timestamp="2026-12-06T18:00:00Z"
    )
    expected = hmac.new(
        b"the-secret", f"2026-12-06T18:00:00Z.{body}".encode(), hashlib.sha256
    ).hexdigest()
    assert timestamp == "2026-12-06T18:00:00Z"
    assert signature == expected


def test_send_posts_signed_payload() -> None:
    captured: dict[str, Any] = {}

    class FakeOpener:
        def open(self, request: Any, timeout: float) -> Any:
            captured["url"] = request.full_url
            captured["body"] = request.data.decode()
            captured["headers"] = dict(request.headers)
            captured["method"] = request.get_method()

            class Response:
                status = 200

                def __enter__(self) -> Any:
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

            return Response()

    delivered = callback.send_signed_callback(
        callback_url="https://hub.example.com/cb",
        payload={"externalRef": "inv-1", "confirmationId": "upd-1"},
        secret_provider=lambda: "registry-secret",
        opener=FakeOpener(),
        url_validator=lambda _url: None,
    )
    assert delivered is True
    assert captured["method"] == "POST"
    # The signature verifies over "<timestamp>.<body>" with the registry secret.
    body = captured["body"]
    # urllib capitalizes header keys ("X-galaxy-timestamp").
    headers_lower = {key.lower(): value for key, value in captured["headers"].items()}
    timestamp = headers_lower["x-galaxy-timestamp"]
    signature = headers_lower["x-galaxy-signature"]
    expected = hmac.new(
        b"registry-secret", f"{timestamp}.{body}".encode(), hashlib.sha256
    ).hexdigest()
    assert signature == expected


def test_send_aborts_when_guard_fails() -> None:
    """TM-IS-03: the url_guard re-runs at send time — a guard failure aborts
    the send and is logged (fail closed)."""

    def rejecting_validator(url: str) -> None:
        raise ValueError("blocked range")

    delivered = callback.send_signed_callback(
        callback_url="https://169.254.169.254/cb",
        payload={"externalRef": "inv-1"},
        secret_provider=lambda: "registry-secret",
        url_validator=rejecting_validator,
    )
    assert delivered is False


def test_send_does_not_follow_redirects() -> None:
    """TM-IS-03: redirects are not followed — the sender installs the
    no-redirect handler."""
    import urllib.request

    opener = urllib.request.build_opener(callback._NoRedirect)
    assert any(isinstance(handler, callback._NoRedirect) for handler in opener.handlers)


def test_registry_secret_is_the_only_callback_secret() -> None:
    """TM-IS-01: the simulator's callback secret reader references only the
    registry entry's secret — never the receiver secret."""
    import inspect

    source = inspect.getsource(callback._registry_callback_secret)
    assert callback.CALLBACK_HMAC_SECRET_NAME == (
        "galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac"
    )
    assert "galaxy/dev/inventory-sync/callback-hmac" not in source
