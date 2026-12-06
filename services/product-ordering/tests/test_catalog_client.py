"""Unit tests for :mod:`product_ordering.catalog_client` (task 4.1).

Covers the per-version TTL cache window (negative results never cached), each
503 ``CatalogUnavailable`` trigger (connection error, timeout, 5xx, own-token
401/403), the 404 → 400 branch (the version does not exist — not an outage),
and a sentinel-secret ``caplog`` test asserting the secret and token appear in
no log record or response (T-9/T-10/T-18).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_ordering import catalog_client

VERSION_ID = "6b1c2d3e-0000-4000-8000-000000000001"
TOKEN = "sentinel-m2m-token-value"
SECRET = "sentinel-m2m-secret-value"


class FakeTransport:
    """Scripted transport: a queue of (status, body) answers or exceptions."""

    def __init__(self, answers: list[Any]) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    def get(self, *, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.calls.append({"path": path, "headers": headers})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


def _client(transport: FakeTransport, **kwargs: Any) -> catalog_client.CatalogClient:
    return catalog_client.CatalogClient(
        base_url="https://catalog.example.com/tmf-api/productCatalogManagement/v5",
        token_provider=lambda: TOKEN,
        transport=transport,
        **kwargs,
    )


def _active_body() -> dict[str, Any]:
    return {
        "id": VERSION_ID,
        "@type": "ProductSpecification",
        "name": "OTT Security",
        "version": 1,
        "lifecycleStatus": "active",
        "characteristics": [
            {
                "name": "bandwidthMbps",
                "valueType": "integer",
                "required": True,
                "cardinality": {"min": 1, "max": 1},
            }
        ],
    }


# --------------------------------------------------------------------------
# Happy path + cache window
# --------------------------------------------------------------------------


def test_fetches_and_parses_the_version() -> None:
    transport = FakeTransport([(200, _active_body())])
    client = _client(transport)
    version = client.get_version(VERSION_ID)
    assert version.id == VERSION_ID
    assert version.version == "1"
    assert version.lifecycle_status == "active"
    assert version.characteristics[0]["name"] == "bandwidthMbps"
    # The token rides the Authorization header; the path is the fixed base.
    assert transport.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert transport.calls[0]["path"].endswith(f"/productSpecification/{VERSION_ID}")


def test_success_is_cached_within_the_ttl_window() -> None:
    transport = FakeTransport([(200, _active_body()), (200, _active_body())])
    client = _client(transport)
    client.get_version(VERSION_ID)
    client.get_version(VERSION_ID)
    assert len(transport.calls) == 1  # cache hit — no second GET


def test_cache_expires_after_the_ttl() -> None:
    transport = FakeTransport([(200, _active_body()), (200, _active_body())])
    client = _client(transport, cache_ttl_s=0.0)
    client.get_version(VERSION_ID)
    client.get_version(VERSION_ID)
    assert len(transport.calls) == 2  # a zero TTL never serves a stale hit


def test_negative_results_are_never_cached() -> None:
    """A failure must not stick (T-18): a 503 answer is followed by a fresh
    GET that succeeds."""
    transport = FakeTransport([(503, {}), (200, _active_body())])
    client = _client(transport)
    with pytest.raises(TmfApiError):
        client.get_version(VERSION_ID)
    version = client.get_version(VERSION_ID)
    assert version.lifecycle_status == "active"
    assert len(transport.calls) == 2


# --------------------------------------------------------------------------
# 503 mapping — every trigger
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 502, 503, 301, 401, 403, 418])
def test_unexpected_statuses_map_to_503_catalog_unavailable(status: int) -> None:
    """Connection-level 5xx, redirects and **own-token 401/403** (our token
    misconfiguration) are all treated as unavailable (T-18)."""
    transport = FakeTransport([(status, {})])
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_version(VERSION_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "CatalogUnavailable"


@pytest.mark.parametrize("error", [TimeoutError(), OSError("connection refused")])
def test_connection_errors_and_timeouts_map_to_503(error: Exception) -> None:
    transport = FakeTransport([error])
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_version(VERSION_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "CatalogUnavailable"


def test_malformed_body_maps_to_503() -> None:
    transport = FakeTransport([(200, b"not-json")])
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_version(VERSION_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


# --------------------------------------------------------------------------
# 404 → 400 (the version does not exist — not an outage)
# --------------------------------------------------------------------------


def test_catalog_404_maps_to_400_invalid_input() -> None:
    transport = FakeTransport([(404, {})])
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_version(VERSION_ID)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert VERSION_ID in str(excinfo.value.message)


def test_non_uuid_id_is_400_without_an_upstream_call() -> None:
    """A malformed id never reaches the catalog (path-trick exclusion)."""
    transport = FakeTransport([])
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_version("../../etc/passwd")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert transport.calls == []


# --------------------------------------------------------------------------
# Secret hygiene (T-9/T-10)
# --------------------------------------------------------------------------


def test_secret_and_token_appear_in_no_log_record_or_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = FakeTransport([(503, {})])
    client = _client(transport)
    with caplog.at_level(logging.DEBUG), pytest.raises(TmfApiError) as excinfo:
        client.get_version(VERSION_ID)
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert TOKEN not in record.getMessage()
    body = str(excinfo.value)
    assert SECRET not in body
    assert TOKEN not in body
