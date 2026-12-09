"""Unit tests for ``source_client.py`` (task 3.3).

The fixed-URL-only call path (no caller-supplied URL — T-7), the timeout
behaviour and the outage mapping.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from party_account import source_client
from party_account.source_client import SourceClient, SourceUnavailableError


class FakeTransport:
    def __init__(
        self,
        *,
        status: int = 200,
        body: Any = None,
        raise_exc: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._status = status
        self._body = body
        self._raise_exc = raise_exc

    def get(self, *, url: str, timeout_s: float) -> tuple[int, bytes]:
        self.calls.append({"url": url, "timeout_s": timeout_s})
        if self._raise_exc is not None:
            raise self._raise_exc
        body = (
            self._body
            if isinstance(self._body, bytes)
            else json.dumps(self._body).encode()
        )
        return self._status, body


def test_listings_call_only_the_fixed_base_url() -> None:
    import inspect

    transport = FakeTransport(body=[])
    client = SourceClient(base_url="https://party.example.com/api", transport=transport)
    client.list_customers()
    client.list_party_roles()
    client.list_billing_accounts()
    urls = [call["url"] for call in transport.calls]
    assert urls == [
        "https://party.example.com/api/customers",
        "https://party.example.com/api/partyRoles",
        "https://party.example.com/api/billingAccounts",
    ]
    # The client exposes no URL-accepting method: the base URL is fixed at
    # construction (T-7 — no SSRF surface).
    for name in ("list_customers", "list_party_roles", "list_billing_accounts"):
        params = inspect.signature(getattr(client, name)).parameters
        assert "url" not in params, f"{name} must not accept a URL"


def test_bounded_read_timeout_on_every_call() -> None:
    transport = FakeTransport(body=[])
    client = SourceClient(
        base_url="https://party.example.com", read_timeout_s=3.5, transport=transport
    )
    client.list_customers()
    assert transport.calls[0]["timeout_s"] == 3.5


def test_connection_error_maps_to_source_unavailable() -> None:
    transport = FakeTransport(raise_exc=TimeoutError("timed out"))
    client = SourceClient(base_url="https://party.example.com", transport=transport)
    with pytest.raises(SourceUnavailableError):
        client.list_customers()


def test_five_xx_maps_to_source_unavailable() -> None:
    transport = FakeTransport(status=503, body={"error": "service_unavailable"})
    client = SourceClient(base_url="https://party.example.com", transport=transport)
    with pytest.raises(SourceUnavailableError):
        client.list_party_roles()


def test_unexpected_status_maps_to_source_unavailable() -> None:
    transport = FakeTransport(status=401, body={})
    client = SourceClient(base_url="https://party.example.com", transport=transport)
    with pytest.raises(SourceUnavailableError):
        client.list_billing_accounts()


def test_malformed_body_maps_to_source_unavailable() -> None:
    transport = FakeTransport(body=b"not json")
    client = SourceClient(base_url="https://party.example.com", transport=transport)
    with pytest.raises(SourceUnavailableError):
        client.list_customers()


def test_non_array_body_maps_to_source_unavailable() -> None:
    transport = FakeTransport(body={"customers": []})
    client = SourceClient(base_url="https://party.example.com", transport=transport)
    with pytest.raises(SourceUnavailableError):
        client.list_customers()


def test_missing_base_url_maps_to_source_unavailable() -> None:
    client = SourceClient(base_url="", transport=FakeTransport(body=[]))
    with pytest.raises(SourceUnavailableError):
        client.list_customers()


def test_listing_returns_dict_records_only() -> None:
    transport = FakeTransport(body=[{"id": "1"}, "junk", 42])
    client = SourceClient(base_url="https://party.example.com", transport=transport)
    assert client.list_customers() == [{"id": "1"}]


def test_system_of_record_constant() -> None:
    assert source_client.SYSTEM_OF_RECORD == "party-simulator"
