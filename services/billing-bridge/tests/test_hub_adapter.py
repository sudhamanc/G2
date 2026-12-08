"""Unit tests for hub_adapter.py (task 4.1) — completed/accepted/failed
invoke results, poll outcomes, the registry-resolution cache (hit/expiry,
zero-entry and multi-entry resolution) and the catalog client — all against a
fake HTTP layer."""

from __future__ import annotations

import json
from typing import Any

import pytest

from billing_bridge.hub_adapter import (
    CatalogClient,
    CatalogUnavailableError,
    HttpHubSeam,
    RegistryResolver,
    RegistryUnavailableError,
)


class FakeTransport:
    """The injectable HTTP layer: scripted (status, body) responses."""

    def __init__(self, responses: list[tuple[int, Any]]) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]:
        self.requests.append(
            {"method": method, "url": url, "headers": headers, "body": body}
        )
        status, payload = self.responses.pop(0) if self.responses else (200, {})
        return status, payload if isinstance(payload, str) else json.dumps(payload)


# ==========================================================================
# HttpHubSeam — invoke outcomes
# ==========================================================================


def test_invoke_completed() -> None:
    transport = FakeTransport(
        [
            (
                200,
                {
                    "status": "completed",
                    "externalRef": "ch-1",
                    "data": {"chargeId": "ch-1"},
                },
            )
        ]
    )
    seam = HttpHubSeam(base_url="https://hub.test", transport=transport)
    result = seam.invoke(
        system_id="nrm-simulator",
        operation="stopCharge",
        payload={"chargeId": "ch-1"},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "completed"
    assert result.external_ref == "ch-1"
    assert result.data == {"chargeId": "ch-1"}
    assert result.error is None
    # The request carried the idempotency key and correlation id.
    body = json.loads(transport.requests[0]["body"])
    assert body["idempotencyKey"] == "key-1"
    assert body["correlationId"] == "corr-1"


def test_invoke_accepted() -> None:
    transport = FakeTransport([(200, {"status": "accepted", "externalRef": "ch-2"})])
    seam = HttpHubSeam(base_url="https://hub.test", transport=transport)
    result = seam.invoke(
        system_id="nrm-simulator",
        operation="startCharge",
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "accepted"
    assert result.external_ref == "ch-2"


def test_invoke_failed_carries_the_classified_error() -> None:
    transport = FakeTransport(
        [
            (
                200,
                {
                    "status": "failed",
                    "error": {
                        "retryable": True,
                        "code": "target-timeout",
                        "message": "read timeout",
                    },
                },
            )
        ]
    )
    seam = HttpHubSeam(base_url="https://hub.test", transport=transport)
    result = seam.invoke(
        system_id="nrm-simulator",
        operation="startCharge",
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is True
    assert result.error.code == "target-timeout"


def test_hub_5xx_is_a_retryable_failure_result() -> None:
    transport = FakeTransport([(503, {"message": "hub down"})])
    seam = HttpHubSeam(base_url="https://hub.test", transport=transport)
    result = seam.invoke(
        system_id="nrm-simulator",
        operation="startCharge",
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is True


def test_poll_outcomes() -> None:
    for status, expected in [
        ("confirmed", "confirmed"),
        ("pending", "pending"),
        ("failed", "failed"),
    ]:
        transport = FakeTransport(
            [(200, {"status": status, "confirmedAt": "2026-12-01T09:00:05Z"})]
        )
        seam = HttpHubSeam(base_url="https://hub.test", transport=transport)
        result = seam.poll_status(
            system_id="nrm-simulator",
            operation="startCharge",
            external_ref="ch-1",
            correlation_id="corr-1",
        )
        assert result.status == expected


# ==========================================================================
# RegistryResolver — cache hit/expiry, zero/multi entries
# ==========================================================================


def test_registry_resolution_returns_entries() -> None:
    transport = FakeTransport(
        [(200, {"integrationSystem": [{"id": "nrm-simulator", "kind": "billing"}]})]
    )
    resolver = RegistryResolver(base_url="https://hub.test", transport=transport)
    entries = resolver.resolve()
    assert len(entries) == 1
    assert entries[0]["id"] == "nrm-simulator"
    assert "kind=billing" in transport.requests[0]["url"]


def test_registry_cache_hit_avoids_a_second_call() -> None:
    transport = FakeTransport(
        [
            (200, {"integrationSystem": [{"id": "nrm-simulator"}]}),
            (200, {"integrationSystem": [{"id": "other"}]}),
        ]
    )
    resolver = RegistryResolver(
        base_url="https://hub.test", transport=transport, cache_seconds=30.0
    )
    first = resolver.resolve()
    second = resolver.resolve()
    assert first == second  # the cached resolution — no second call
    assert len(transport.requests) == 1


def test_registry_cache_expiry_triggers_a_refetch() -> None:
    transport = FakeTransport(
        [
            (200, {"integrationSystem": [{"id": "nrm-simulator"}]}),
            (200, {"integrationSystem": [{"id": "live-nrm"}]}),
        ]
    )
    clock = {"now": 0.0}
    resolver = RegistryResolver(
        base_url="https://hub.test",
        transport=transport,
        cache_seconds=30.0,
        clock=lambda: clock["now"],
    )
    assert resolver.resolve()[0]["id"] == "nrm-simulator"
    clock["now"] = 31.0  # past the window
    assert resolver.resolve()[0]["id"] == "live-nrm"
    assert len(transport.requests) == 2


def test_registry_zero_and_multi_entries() -> None:
    transport = FakeTransport(
        [
            (200, {"integrationSystem": []}),
            (200, {"integrationSystem": [{"id": "a"}, {"id": "b"}]}),
        ]
    )
    resolver = RegistryResolver(base_url="https://hub.test", transport=transport)
    assert resolver.resolve() == []  # zero → the caller rejects 400
    resolver.reset_cache()
    transport.responses = [(200, {"integrationSystem": [{"id": "a"}, {"id": "b"}]})]
    assert len(resolver.resolve()) == 2  # multi → the caller rejects 400


def test_registry_unreachable_raises() -> None:
    transport = FakeTransport([(503, {})])
    resolver = RegistryResolver(base_url="https://hub.test", transport=transport)
    with pytest.raises(RegistryUnavailableError):
        resolver.resolve()


def test_registry_falls_back_to_a_stale_cache_on_failure() -> None:
    """D4: the cache absorbs hub blips — a stale resolution is used when the
    hub is unreachable and one exists."""
    transport = FakeTransport(
        [
            (200, {"integrationSystem": [{"id": "nrm-simulator"}]}),
            (503, {}),
        ]
    )
    clock = {"now": 0.0}
    resolver = RegistryResolver(
        base_url="https://hub.test",
        transport=transport,
        cache_seconds=30.0,
        clock=lambda: clock["now"],
    )
    assert resolver.resolve()[0]["id"] == "nrm-simulator"
    clock["now"] = 31.0
    entries = resolver.resolve()  # stale cache — no raise
    assert entries[0]["id"] == "nrm-simulator"


# ==========================================================================
# CatalogClient
# ==========================================================================


def test_catalog_returns_the_specification() -> None:
    transport = FakeTransport([(200, {"id": "spec-1", "characteristics": []})])
    catalog = CatalogClient(base_url="https://catalog.test", transport=transport)
    spec = catalog.get_product_specification("spec-1")
    assert spec is not None
    assert spec["id"] == "spec-1"


def test_catalog_encodes_the_spec_id_into_the_path() -> None:
    """SEC-01: a traversal-/query-shaped spec id is percent-encoded into the
    path segment — it cannot steer the M2M-authenticated GET to a different
    path on the catalog host."""
    transport = FakeTransport([(404, {})])
    catalog = CatalogClient(base_url="https://catalog.test", transport=transport)
    catalog.get_product_specification("../../admin?x=1#frag")
    url = transport.requests[0]["url"]
    segment = url.rsplit("/productSpecification/", 1)[1]
    # The raw '/', '?' and '#' are percent-encoded — the request stays a
    # single path segment under the spec endpoint (no path/query steering).
    assert segment == "..%2F..%2Fadmin%3Fx%3D1%23frag"
    assert "/" not in segment and "?" not in segment and "#" not in segment


def test_catalog_missing_spec_is_none() -> None:
    transport = FakeTransport([(404, {})])
    catalog = CatalogClient(base_url="https://catalog.test", transport=transport)
    assert catalog.get_product_specification("spec-x") is None


def test_catalog_unreachable_raises() -> None:
    transport = FakeTransport([(503, {})])
    catalog = CatalogClient(base_url="https://catalog.test", transport=transport)
    with pytest.raises(CatalogUnavailableError):
        catalog.get_product_specification("spec-1")


def test_catalog_caches_resolved_specifications() -> None:
    transport = FakeTransport(
        [
            (200, {"id": "spec-1", "characteristics": [{"name": "billable"}]}),
            (200, {"id": "spec-1", "characteristics": []}),
        ]
    )
    catalog = CatalogClient(base_url="https://catalog.test", transport=transport)
    first = catalog.get_product_specification("spec-1")
    second = catalog.get_product_specification("spec-1")
    assert first == second  # immutable versioned catalog data — cached
    assert len(transport.requests) == 1
