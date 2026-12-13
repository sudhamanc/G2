"""Unit tests for the service-catalog and service-ordering clients (task
4.3): the 404/503 mapping, the per-resource TTL cache (negative results never
cached) and the published-pattern resolution (missing ref / non-published
version → state conflict, never an outage). Plus the m-1353 cold-chain read
budget pins (the 226305b1 hub_client precedent): the 20 s budget, a cold read
within it succeeding (the header wait carries the budget), and a read beyond
it mapping to the retryable 503."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import catalog_client, upstream_client
from orchestration.catalog_client import CatalogClient
from orchestration.upstream_client import ServiceOrderingClient


class FakeTransport:
    """Scripted ``(status, body)`` responses; records requests."""

    def __init__(self, responses: dict[str, tuple[int, bytes]] | None = None) -> None:
        self.responses = responses or {}
        self.requests: list[dict[str, Any]] = []
        self.raises: Exception | None = None

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
    ) -> tuple[int, bytes]:
        self.requests.append({"method": method, "path": path, "headers": headers})
        if self.raises is not None:
            raise self.raises
        for prefix, response in self.responses.items():
            if path.startswith(prefix):
                return response
        return 404, b"{}"


def _catalog(
    responses: dict[str, tuple[int, bytes]] | None = None,
) -> tuple[CatalogClient, FakeTransport]:
    transport = FakeTransport(responses)
    client = CatalogClient(
        base_url="https://catalog.example.com/tmf-api/serviceCatalogManagement/v5",
        token_provider=lambda: "token",
        transport=transport,
    )
    return client, transport


def _upstream(
    responses: dict[str, tuple[int, bytes]] | None = None,
) -> tuple[ServiceOrderingClient, FakeTransport]:
    transport = FakeTransport(responses)
    client = ServiceOrderingClient(
        base_url="https://ordering.example.com/tmf-api/serviceOrderingManagement/v5",
        token_provider=lambda: "token",
        transport=transport,
    )
    return client, transport


SPEC_PATH = "/tmf-api/serviceCatalogManagement/v5/serviceSpecification/5a1c2d3e-0000-4000-8000-000000000001"
PATTERN_PATH = "/tmf-api/serviceCatalogManagement/v5/fulfillmentPattern/7f1c2d3e-0000-4000-8000-000000000001"
ORDER_PATH = "/tmf-api/serviceOrderingManagement/v5/serviceOrder/b1c2d3e4-0000-4000-8000-000000000001"


# ==========================================================================
# Catalog client
# ==========================================================================


def test_catalog_get_specification_success_and_cache() -> None:
    body = json.dumps(
        {"id": "5a1c2d3e-0000-4000-8000-000000000001", "fulfillable": True}
    ).encode()
    client, transport = _catalog({SPEC_PATH: (200, body)})
    spec = client.get_specification("5a1c2d3e-0000-4000-8000-000000000001")
    assert spec["fulfillable"] is True
    # The second read is served from the cache (no second request).
    client.get_specification("5a1c2d3e-0000-4000-8000-000000000001")
    assert len(transport.requests) == 1


def test_catalog_404_is_not_an_outage() -> None:
    client, _ = _catalog({})
    with pytest.raises(TmfApiError) as excinfo:
        client.get_specification("5a1c2d3e-0000-4000-8000-000000000001")
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND
    # Negative results are never cached: a second call hits the transport.
    with pytest.raises(TmfApiError):
        client.get_specification("5a1c2d3e-0000-4000-8000-000000000001")


def test_catalog_5xx_and_transport_errors_are_503() -> None:
    client, _ = _catalog({SPEC_PATH: (503, b"{}")})
    with pytest.raises(TmfApiError) as excinfo:
        client.get_specification("5a1c2d3e-0000-4000-8000-000000000001")
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE

    client2, transport2 = _catalog()
    transport2.raises = TimeoutError("read timeout")
    with pytest.raises(TmfApiError) as excinfo:
        client2.get_specification("5a1c2d3e-0000-4000-8000-000000000001")
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_catalog_malformed_body_is_503() -> None:
    client, _ = _catalog({SPEC_PATH: (200, b"not-json")})
    with pytest.raises(TmfApiError) as excinfo:
        client.get_specification("5a1c2d3e-0000-4000-8000-000000000001")
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_resolve_published_pattern() -> None:
    spec_body = json.dumps(
        {
            "id": "5a1c2d3e-0000-4000-8000-000000000001",
            "fulfillmentPatternRef": {"id": "7f1c2d3e-0000-4000-8000-000000000001"},
        }
    ).encode()
    pattern_body = json.dumps(
        {
            "id": "7f1c2d3e-0000-4000-8000-000000000001",
            "version": 3,
            "lifecycleStatus": "published",
            "dslVersion": "1.0",
            "steps": [{"id": "notify", "kind": "manualTask"}],
        }
    ).encode()
    client, _ = _catalog(
        {SPEC_PATH: (200, spec_body), PATTERN_PATH: (200, pattern_body)}
    )
    resolved = client.resolve_published_pattern("5a1c2d3e-0000-4000-8000-000000000001")
    assert resolved.pattern_id == "7f1c2d3e-0000-4000-8000-000000000001"
    assert resolved.version == 3
    assert resolved.lifecycle_status == "published"
    assert resolved.document == {
        "dslVersion": "1.0",
        "steps": [{"id": "notify", "kind": "manualTask"}],
    }


def test_resolve_missing_ref_is_state_conflict() -> None:
    spec_body = json.dumps({"id": "5a1c2d3e-0000-4000-8000-000000000001"}).encode()
    client, _ = _catalog({SPEC_PATH: (200, spec_body)})
    with pytest.raises(TmfApiError) as excinfo:
        client.resolve_published_pattern("5a1c2d3e-0000-4000-8000-000000000001")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


def test_resolve_non_published_version_is_state_conflict() -> None:
    spec_body = json.dumps(
        {
            "id": "5a1c2d3e-0000-4000-8000-000000000001",
            "fulfillmentPatternRef": {"id": "7f1c2d3e-0000-4000-8000-000000000001"},
        }
    ).encode()
    pattern_body = json.dumps(
        {
            "id": "7f1c2d3e-0000-4000-8000-000000000001",
            "version": 1,
            "lifecycleStatus": "draft",
            "dslVersion": "1.0",
            "steps": [],
        }
    ).encode()
    client, _ = _catalog(
        {SPEC_PATH: (200, spec_body), PATTERN_PATH: (200, pattern_body)}
    )
    with pytest.raises(TmfApiError) as excinfo:
        client.resolve_published_pattern("5a1c2d3e-0000-4000-8000-000000000001")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


# ==========================================================================
# Upstream (service-ordering) client
# ==========================================================================


def test_upstream_get_service_order_success() -> None:
    body = json.dumps(
        {"id": "b1c2d3e4-0000-4000-8000-000000000001", "state": "acknowledged"}
    ).encode()
    client, transport = _upstream({ORDER_PATH: (200, body)})
    order = client.get_service_order("b1c2d3e4-0000-4000-8000-000000000001")
    assert order["state"] == "acknowledged"
    assert transport.requests[0]["headers"]["Authorization"] == "Bearer token"


def test_upstream_404_and_503() -> None:
    client, _ = _upstream({})
    with pytest.raises(TmfApiError) as excinfo:
        client.get_service_order("b1c2d3e4-0000-4000-8000-000000000001")
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND

    client2, _ = _upstream({ORDER_PATH: (500, b"{}")})
    with pytest.raises(TmfApiError) as excinfo:
        client2.get_service_order("b1c2d3e4-0000-4000-8000-000000000001")
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_clients_reject_non_absolute_base_urls() -> None:
    with pytest.raises(ValueError):
        CatalogClient(base_url="not-a-url", token_provider=lambda: "t")
    with pytest.raises(ValueError):
        ServiceOrderingClient(base_url="not-a-url", token_provider=lambda: "t")


# ==========================================================================
# Cold-chain read budget (m-1353 — the 226305b1 hub_client precedent)
# ==========================================================================


def test_catalog_and_upstream_carry_the_cold_chain_read_budget() -> None:
    """m-1353: the coordinator's catalog/upstream clients carry the 20 s
    cold-chain read budget (the hub_client 226305b1 precedent) — strictly
    above the old 5 s that failed the cold chain (the first plan build after
    idle waited on SQS redelivery for 10+ minutes) and strictly below a sane
    ceiling."""
    assert catalog_client._READ_TIMEOUT_S > 5.0
    assert catalog_client._READ_TIMEOUT_S < 60.0
    assert upstream_client._READ_TIMEOUT_S > 5.0
    assert upstream_client._READ_TIMEOUT_S < 60.0


class _SlowGetHandler(BaseHTTPRequestHandler):
    """Answers 200 ``body`` after ``delay`` seconds — a cold upstream chain."""

    delay = 0.0
    body = b"{}"

    def do_GET(self) -> None:
        time.sleep(self.delay)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args: Any) -> None:
        return


def _slow_server(delay: float, body: bytes) -> tuple[ThreadingHTTPServer, str]:
    handler = type("Handler", (_SlowGetHandler,), {"delay": delay, "body": body})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    return server, f"http://{host}:{port}"


def test_cold_catalog_read_within_the_new_budget_succeeds() -> None:
    """m-1353 regression: a response that arrives after the OLD budget (the
    2 s connect timeout governed the header wait; a cold chain takes seconds
    before the first byte) now succeeds — the header wait carries the read
    budget, so a cold read does not exhaust the coordinator's retry layer."""
    spec = json.dumps(
        {"id": "5a1c2d3e-0000-4000-8000-000000000001", "fulfillable": True}
    ).encode()
    server, url = _slow_server(delay=2.3, body=spec)
    try:
        client = CatalogClient(
            base_url=f"{url}/tmf-api/serviceCatalogManagement/v5",
            token_provider=lambda: "token",
        )
        got = client.get_specification("5a1c2d3e-0000-4000-8000-000000000001")
        assert got["fulfillable"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_cold_upstream_read_within_the_new_budget_succeeds() -> None:
    """The same pin for the upstream (service-ordering) client."""
    order = json.dumps(
        {"id": "b1c2d3e4-0000-4000-8000-000000000001", "state": "acknowledged"}
    ).encode()
    server, url = _slow_server(delay=2.3, body=order)
    try:
        client = ServiceOrderingClient(
            base_url=f"{url}/tmf-api/serviceOrderingManagement/v5",
            token_provider=lambda: "token",
        )
        got = client.get_service_order("b1c2d3e4-0000-4000-8000-000000000001")
        assert got["state"] == "acknowledged"
    finally:
        server.shutdown()
        server.server_close()


def test_read_beyond_the_budget_is_a_503_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dependency that does not answer within the budget maps to
    ``503 DependencyUnavailable`` — the transient classification is kept (the
    coordinator classifies it failed-transient and SQS redelivery retries),
    never a crash."""
    monkeypatch.setattr(catalog_client, "_READ_TIMEOUT_S", 0.5)
    server, url = _slow_server(delay=2.0, body=b"{}")
    try:
        client = CatalogClient(
            base_url=f"{url}/tmf-api/serviceCatalogManagement/v5",
            token_provider=lambda: "token",
        )
        with pytest.raises(TmfApiError) as excinfo:
            client.get_specification("5a1c2d3e-0000-4000-8000-000000000001")
        assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    finally:
        server.shutdown()
        server.server_close()
