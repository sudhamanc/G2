"""The NRM simulator's signed-callback SEND path (coverage gap fill — task 9.4).

The unit suite (``test_api.py``) covers ``sign_callback`` and the send-time
url_guard abort, but not the actual HTTP send body of
:func:`nrm_simulator.callback.send_signed_callback` (the request build, the
opener call, the response classification and the redirect refusal). These tests
drive it with an injectable fake opener — no real HTTP — so the send path's
success and every failure branch are covered (TM-IS-03 / threat-model 5).
"""

from __future__ import annotations

import importlib
import urllib.error
from typing import Any, Self

import pytest

from nrm_simulator import callback


@pytest.fixture(autouse=True)
def _ensure_real_callback_module() -> None:
    """The contract harness (``tests/contract/nrm_simulator_wsgi.py``) rebinds
    ``nrm_simulator.callback.send_signed_callback`` to a recorder for its runs
    (process-wide — the m-0200 last-imported-harness-wins class). This unit
    suite tests the **real** send path, so reload the module before each test:
    the attribute is then the real function regardless of collection order.
    (Harmless no-op when the suite runs alone; the contract tests re-install
    their recorder per test via ``reset_harness()``, so they are unaffected.)"""
    importlib.reload(callback)


class _FakeResponse:
    """A context-managed fake HTTP response carrying a status."""

    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class _FakeOpener:
    """Records the requests and answers with a scripted status or exception."""

    def __init__(self, *, status: int = 200, raises: Exception | None = None) -> None:
        self.status = status
        self.raises = raises
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: Any = None) -> _FakeResponse:
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises
        return _FakeResponse(self.status)


def _headers(request: Any) -> dict[str, str]:
    """The request's headers, lower-cased (urllib capitalizes the keys)."""
    return {str(k).lower(): str(v) for k, v in request.headers.items()}


def _pass_guard(url: str) -> None:
    """A url_validator that always passes (the guard's own ranges are pinned by
    ``test_url_guard.py`` and the security suite)."""


def test_send_signed_callback_success_carries_the_signature() -> None:
    """The happy path: a 2xx answer delivers the callback (True); the request
    carries the HMAC signature, the timestamp and the JSON body. The payload
    is the vendor charge resource (D5a item 3 — chargeId at the root)."""
    opener = _FakeOpener(status=200)
    delivered = callback.send_signed_callback(
        callback_url="https://hub.example.com/cb",
        payload={
            "chargeId": "ch-1",
            "status": "active",
            "activatedAt": "2026-12-09T00:00:00Z",
        },
        secret_provider=lambda: "s3cret",
        opener=opener,
        url_validator=_pass_guard,
    )
    assert delivered is True
    assert len(opener.requests) == 1
    request = opener.requests[0]
    headers = _headers(request)
    assert headers.get("x-galaxy-signature"), "the signature header is set"
    assert headers.get("x-galaxy-timestamp"), "the timestamp header is set"
    # deploy-2 (m-1063): the timestamp is Unix epoch seconds — the hub
    # receiver parses it as int() (an ISO value is rejected 401).
    assert headers["x-galaxy-timestamp"].isdigit(), (
        "the timestamp header must be a decimal-integer epoch string"
    )
    assert request.method == "POST"
    # The signature is over "<timestamp>.<body>" with the secret.
    import hashlib
    import hmac as hmac_mod
    import json

    body = request.data.decode("utf-8")
    assert json.loads(body) == {
        "chargeId": "ch-1",
        "status": "active",
        "activatedAt": "2026-12-09T00:00:00Z",
    }
    expected = hmac_mod.new(
        b"s3cret",
        f"{headers['x-galaxy-timestamp']}.{body}".encode(),
        hashlib.sha256,
    ).hexdigest()
    assert headers["x-galaxy-signature"] == expected


def test_send_signed_callback_reads_the_registry_secret_from_the_store(
    secrets: Any,
) -> None:
    """With no ``secret_provider``, the registry entry's callback secret is
    read from the Secrets Manager seam at run time (never the receiver
    secret — TM-IS-01) and used to sign."""
    opener = _FakeOpener(status=200)
    delivered = callback.send_signed_callback(
        callback_url="https://hub.example.com/cb",
        payload={"chargeId": "ch-2", "status": "active"},
        opener=opener,
        url_validator=_pass_guard,
    )
    assert delivered is True
    # The registry callback secret was read from the store.
    assert (
        "galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac"
        in secrets.calls
    )
    # The receiver secret was NEVER read (TM-IS-01 split).
    assert "galaxy/dev/billing-bridge/callback-hmac" not in secrets.calls


def test_send_signed_callback_http_error_is_false() -> None:
    """A receiver rejection (HTTPError) is contained: the send returns False
    (the platform's retry/poll path owns the recovery)."""
    opener = _FakeOpener(
        raises=urllib.error.HTTPError("https://x", 500, "err", {}, None)
    )  # type: ignore[arg-type]
    delivered = callback.send_signed_callback(
        callback_url="https://hub.example.com/cb",
        payload={"chargeId": "ch-3", "status": "active"},
        secret_provider=lambda: "s3cret",
        opener=opener,
        url_validator=_pass_guard,
    )
    assert delivered is False


def test_send_signed_callback_url_error_is_false() -> None:
    """A connection failure (URLError/timeout) is contained: False."""
    opener = _FakeOpener(raises=urllib.error.URLError("connection refused"))
    delivered = callback.send_signed_callback(
        callback_url="https://hub.example.com/cb",
        payload={"chargeId": "ch-4", "status": "active"},
        secret_provider=lambda: "s3cret",
        opener=opener,
        url_validator=_pass_guard,
    )
    assert delivered is False


def test_send_signed_callback_non_2xx_is_false() -> None:
    """A non-success answer (e.g. 500) is not a delivery: False."""
    opener = _FakeOpener(status=500)
    delivered = callback.send_signed_callback(
        callback_url="https://hub.example.com/cb",
        payload={"chargeId": "ch-5", "status": "active"},
        secret_provider=lambda: "s3cret",
        opener=opener,
        url_validator=_pass_guard,
    )
    assert delivered is False


def test_redirects_are_not_followed() -> None:
    """TM-IS-03: redirects are not followed — the no-redirect handler refuses
    the redirect request (a 3xx surfaces as an HTTPError, never a follow)."""
    handler = callback._NoRedirect()  # the handler under test
    import urllib.request

    request = urllib.request.Request("https://hub.example.com/cb")
    result = handler.redirect_request(
        request, None, 302, "Found", {}, "https://evil.example.com/redirect"
    )
    assert result is None, "the redirect is refused (never followed)"
