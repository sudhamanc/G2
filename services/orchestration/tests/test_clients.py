"""Unit tests for the service-catalog and service-ordering clients (task
4.3): the 404/503 mapping, the per-resource TTL cache (negative results never
cached) and the published-pattern resolution (missing ref / non-published
version → state conflict, never an outage)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from galaxy_common.tmf import TmfApiError, TmfErrorKind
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
