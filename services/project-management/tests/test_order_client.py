"""Unit tests for the product-order read client (design §3/§6, D3/ADR-0015 —
task 6.1): URL construction, the UUID boundary validation and the error
mapping that drives the consumer's retry classification — a product-ordering
**404** is a **permanent** rejection (the order no longer exists), while a
connection error, timeout, 5xx, 3xx, 401/403 or a malformed body is a
**transient** ``503 DependencyUnavailable`` (→ redelivery → DLQ after 5).

This is the T5 mitigation's read-back leg: the event is a trigger, not a data
source, so the client always reads the **current** order over M2M (no cache).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import domain
from project_management.order_client import OrderClient

BASE = "https://product-ordering.example.com/tmf-api/productOrderingManagement/v5"
ORDER_ID = "11111111-2222-4333-8444-555555555555"


class FakeTransport:
    """Scriptable transport: a list of (status, body) or a raised exception."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.calls.append({"url": url, "headers": headers})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, body = response
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


def _order_resource(order_id: str = ORDER_ID, **kwargs: Any) -> dict[str, Any]:
    resource: dict[str, Any] = {
        "id": order_id,
        "@type": "ProductOrder",
        "state": "acknowledged",
    }
    resource.update(kwargs)
    return resource


def _client(transport: FakeTransport, base_url: str = BASE) -> OrderClient:
    return OrderClient(
        base_url=base_url,
        token_provider=lambda: "m2m-token",
        transport=transport,
    )


def test_returns_the_current_order_resource() -> None:
    """The happy path: a 200 + JSON object is returned as-is (no cache — the
    current order is read on every trigger)."""
    transport = FakeTransport([(200, _order_resource())])
    order = _client(transport).get_order(ORDER_ID)
    assert order["id"] == ORDER_ID
    assert order["@type"] == "ProductOrder"


def test_builds_the_url_from_the_fixed_base_and_the_uuid() -> None:
    """The URL is ``{base}/productOrder/{uuid}`` — the base is fixed stack
    configuration (never caller-supplied; no SSRF surface)."""
    transport = FakeTransport([(200, _order_resource())])
    _client(transport).get_order(ORDER_ID)
    assert len(transport.calls) == 1
    assert transport.calls[0]["url"] == f"{BASE}/productOrder/{ORDER_ID}"


def test_sends_the_m2m_bearer_token() -> None:
    """The read carries the component's own M2M bearer token."""
    transport = FakeTransport([(200, _order_resource())])
    _client(transport).get_order(ORDER_ID)
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer m2m-token"


def test_malformed_order_id_is_400_without_a_request() -> None:
    """A non-UUID id is refused at the boundary with a 400 — the client never
    builds a URL from it (no request is made)."""
    transport = FakeTransport([])
    with pytest.raises(TmfApiError) as exc_info:
        _client(transport).get_order("not-a-uuid")
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert transport.calls == [], "no request is made for a malformed id"


@pytest.mark.parametrize("base", ["", "not-a-url", "ftp://host/path", "/relative"])
def test_non_absolute_base_url_is_rejected(base: str) -> None:
    """The base URL must be an absolute http(s) URL (SSRF guard)."""
    with pytest.raises(ValueError):
        OrderClient(
            base_url=base, token_provider=lambda: "t", transport=FakeTransport([])
        )


def test_upstream_404_is_a_permanent_not_found() -> None:
    """A product-ordering 404 (the order no longer exists) maps to a 404 — a
    **permanent** consumer rejection, not an outage."""
    transport = FakeTransport([(404, {"code": "404"})])
    with pytest.raises(TmfApiError) as exc_info:
        _client(transport).get_order(ORDER_ID)
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND
    assert domain.is_permanent(exc_info.value), "a 404 is permanent"


@pytest.mark.parametrize("status", [500, 502, 503, 302, 401, 403, 429])
def test_unexpected_upstream_status_is_transient(status: int) -> None:
    """A 5xx, 3xx, 401/403 (own-token misconfiguration) or any other unexpected
    status maps to a 503 DependencyUnavailable — a **transient** consumer
    failure (→ redelivery → DLQ)."""
    transport = FakeTransport([(status, b"")])
    with pytest.raises(TmfApiError) as exc_info:
        _client(transport).get_order(ORDER_ID)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "DependencyUnavailable"
    assert not domain.is_permanent(exc_info.value), "a 503 is transient"


def test_transport_error_is_transient() -> None:
    """A connection error / timeout maps to a 503 DependencyUnavailable —
    transient (the error names only the exception type, never the detail)."""
    transport = FakeTransport([OSError("connection refused")])
    with pytest.raises(TmfApiError) as exc_info:
        _client(transport).get_order(ORDER_ID)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(exc_info.value)


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[1, 2, 3]", b'"a string"', b""],
)
def test_malformed_body_is_transient(body: bytes) -> None:
    """A malformed / non-object body maps to a 503 DependencyUnavailable —
    transient (never a partial or phantom projection)."""
    transport = FakeTransport([(200, body)])
    with pytest.raises(TmfApiError) as exc_info:
        _client(transport).get_order(ORDER_ID)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(exc_info.value)


def test_uuid_is_canonicalised_in_the_url() -> None:
    """The id is canonicalised (``str(uuid.UUID(...))``) before the URL is
    built — an uppercase (but valid) UUID resolves to its lowercase canonical
    form."""
    transport = FakeTransport([(200, _order_resource())])
    upper = "AABBCCDD-EEFF-4A0B-8C0D-EFF012345678"
    canonical = str(uuid.UUID(upper))  # lowercase
    _client(transport).get_order(upper)
    assert transport.calls[0]["url"] == f"{BASE}/productOrder/{canonical}"
    assert canonical == canonical.lower()
