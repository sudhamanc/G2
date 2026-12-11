"""Unit tests for the product-order and service-catalog clients (task 4.1):
the cache window, each 503 trigger, the 404 branch and the TM-SO-02
percent-encoding / non-UUID refusal."""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from service_ordering import product_order_client, service_catalog_client

ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
SPEC_ID = "5a1c2d3e-0000-4000-8000-000000000001"


class FakeOrderTransport:
    """Scripted product-order transport."""

    def __init__(
        self, status: int = 200, body: Any = None, raises: Exception | None = None
    ) -> None:
        self.status = status
        self.body = (
            body if body is not None else {"id": ORDER_ID, "state": "acknowledged"}
        )
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get(self, *, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.calls.append({"path": path, "headers": headers})
        if self.raises is not None:
            raise self.raises
        return self.status, json.dumps(self.body).encode("utf-8")


class FakeCatalogTransport:
    """Scripted service-catalog transport (GET + POST)."""

    def __init__(self) -> None:
        self.responses: list[tuple[int, Any]] = []
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def queue(self, status: int, body: Any) -> None:
        self.responses.append((status, body))

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
    ) -> tuple[int, bytes]:
        self.calls.append(
            {"method": method, "path": path, "headers": headers, "body": body}
        )
        if self.raises is not None:
            raise self.raises
        status, payload = self.responses.pop(0)
        if isinstance(payload, bytes):
            return status, payload
        return status, json.dumps(payload).encode("utf-8")


def order_client(
    transport: FakeOrderTransport,
) -> product_order_client.ProductOrderClient:
    return product_order_client.ProductOrderClient(
        base_url="https://po.example.com",
        token_provider=lambda: "tok",
        transport=transport,
    )


def catalog_client(
    transport: FakeCatalogTransport, ttl: float = service_catalog_client.CACHE_TTL_S
) -> service_catalog_client.ServiceCatalogClient:
    return service_catalog_client.ServiceCatalogClient(
        base_url="https://sc.example.com",
        token_provider=lambda: "tok",
        transport=transport,
        cache_ttl_s=ttl,
    )


# --------------------------------------------------------------------------
# product_order_client
# --------------------------------------------------------------------------


def test_get_order_success() -> None:
    transport = FakeOrderTransport()
    order = order_client(transport).get_order(ORDER_ID)
    assert order["state"] == "acknowledged"
    assert transport.calls[0]["path"] == f"/productOrder/{ORDER_ID}"
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer tok"


def test_get_order_404_maps_to_404() -> None:
    """A dependency 404 is NOT an outage: the referenced order does not
    exist (design §4)."""
    transport = FakeOrderTransport(status=404)
    with pytest.raises(TmfApiError) as exc_info:
        order_client(transport).get_order(ORDER_ID)
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


@pytest.mark.parametrize("status", [401, 403, 500, 502, 503, 302, 418])
def test_get_order_unavailable_triggers(status: int) -> None:
    """Each 503 trigger: 5xx, own-token 401/403 and any unexpected status →
    503 DependencyUnavailable (nothing stored)."""
    transport = FakeOrderTransport(status=status)
    with pytest.raises(TmfApiError) as exc_info:
        order_client(transport).get_order(ORDER_ID)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "DependencyUnavailable"


def test_get_order_connection_error_is_503() -> None:
    transport = FakeOrderTransport(raises=TimeoutError("read timed out"))
    with pytest.raises(TmfApiError) as exc_info:
        order_client(transport).get_order(ORDER_ID)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_get_order_malformed_body_is_503() -> None:
    class BadBodyTransport(FakeOrderTransport):
        def get(self, *, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
            self.calls.append({"path": path, "headers": headers})
            return 200, b"not-json"

    with pytest.raises(TmfApiError) as exc_info:
        order_client(BadBodyTransport()).get_order(ORDER_ID)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_get_order_no_cache_reads_current_state() -> None:
    """D3: the handler reads the CURRENT order — the client never caches the
    order read (a stale read would defeat the state gate)."""
    transport = FakeOrderTransport()
    client = order_client(transport)
    client.get_order(ORDER_ID)
    client.get_order(ORDER_ID)
    assert len(transport.calls) == 2


# -- TM-SO-02: percent-encoding / non-UUID refusal --------------------------


def test_percent_encoding_cannot_reach_another_route() -> None:
    """TM-SO-02: the id segment is percent-encoded (``safe=''``), so a
    path-significant value can never escape the ``/productOrder/{uuid}``
    route — even if a malformed value ever reached the client."""
    transport = FakeOrderTransport()
    client = order_client(transport)
    # A valid UUID is encoded (a no-op for UUIDs, but the encoding is applied).
    client.get_order(ORDER_ID)
    assert transport.calls[0]["path"] == f"/productOrder/{ORDER_ID}"
    # The encoder itself: a path-significant value is fully encoded.
    encoded = product_order_client._encode_segment(
        "a1b2c3d4-0000-4000-8000-000000000001/../../admin"
    )
    assert encoded is None  # not a UUID — refused outright
    # And a value that IS a canonical UUID has no path-significant characters
    # left to encode: the segment can only address the one route.
    assert "/" not in product_order_client._encode_segment(ORDER_ID)


@pytest.mark.parametrize("value", ["../admin", "a/b", "..%2F", "", "not-a-uuid", "1"])
def test_non_uuid_id_is_refused_before_any_outbound_call(value: str) -> None:
    """TM-SO-02: a non-UUID value is refused with a 400 naming the field —
    no outbound call is made."""
    transport = FakeOrderTransport()
    with pytest.raises(TmfApiError) as exc_info:
        order_client(transport).get_order(value)
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert "productOrderId" in (exc_info.value.message or "")
    assert transport.calls == []


# --------------------------------------------------------------------------
# service_catalog_client — evaluation
# --------------------------------------------------------------------------


def test_evaluate_posts_the_request_and_returns_the_result() -> None:
    transport = FakeCatalogTransport()
    transport.queue(
        200,
        {
            "productSpecificationVersionId": "psv-1",
            "outcome": "MATCHED",
            "ruleVersionId": "rv-1",
            "ruleVersionNumber": 1,
            "results": [],
        },
    )
    result = catalog_client(transport).evaluate(
        product_specification_version_id="psv-1",
        characteristics={"bandwidthMbps": 500},
        sites=[{"id": "site-a"}],
    )
    assert result["outcome"] == "MATCHED"
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert call["path"] == "/decompositionEvaluation"
    body = json.loads(call["body"] or "{}")
    assert body["productSpecificationVersionId"] == "psv-1"
    assert body["characteristics"] == {"bandwidthMbps": 500}
    assert body["sites"] == [{"id": "site-a"}]


def test_evaluate_outcomes_pass_through() -> None:
    """The three outcomes are all HTTP 200 at the API — the client returns
    them verbatim (the handler maps them to failure reasons)."""
    for outcome in ("MATCHED", "NO_APPLICABLE_RULE", "NO_ACTIVE_RULE"):
        transport = FakeCatalogTransport()
        transport.queue(
            200,
            {
                "productSpecificationVersionId": "psv-1",
                "outcome": outcome,
                "results": [],
            },
        )
        result = catalog_client(transport).evaluate(
            product_specification_version_id="psv-1", characteristics={}, sites=[]
        )
        assert result["outcome"] == outcome


@pytest.mark.parametrize("status", [500, 503, 401, 403])
def test_evaluate_unavailable_triggers(status: int) -> None:
    transport = FakeCatalogTransport()
    transport.queue(status, {})
    with pytest.raises(TmfApiError) as exc_info:
        catalog_client(transport).evaluate(
            product_specification_version_id="psv-1", characteristics={}, sites=[]
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_evaluate_connection_error_is_503() -> None:
    transport = FakeCatalogTransport()
    transport.raises = OSError("connection refused")
    with pytest.raises(TmfApiError) as exc_info:
        catalog_client(transport).evaluate(
            product_specification_version_id="psv-1", characteristics={}, sites=[]
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_evaluate_oversized_request_is_400() -> None:
    """The evaluation request is bounded by the catalog's own contract limits
    (≤ 64 KB — design › Security); service-ordering enforces the same bound
    before calling."""
    transport = FakeCatalogTransport()
    huge = {"blob": "x" * (65 * 1024)}
    with pytest.raises(TmfApiError) as exc_info:
        catalog_client(transport).evaluate(
            product_specification_version_id="psv-1", characteristics=huge, sites=[]
        )
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert transport.calls == []


# --------------------------------------------------------------------------
# service_catalog_client — specification reads + cache
# --------------------------------------------------------------------------


def test_get_specification_success() -> None:
    transport = FakeCatalogTransport()
    transport.queue(200, {"id": SPEC_ID, "fulfillable": True})
    spec = catalog_client(transport).get_specification(SPEC_ID)
    assert spec["fulfillable"] is True
    assert transport.calls[0]["path"] == f"/serviceSpecification/{SPEC_ID}"


def test_specification_cache_window() -> None:
    """The 60 s TTL cache keyed by spec id: a second read within the window
    does not hit the transport."""
    transport = FakeCatalogTransport()
    transport.queue(200, {"id": SPEC_ID, "fulfillable": True})
    transport.queue(200, {"id": SPEC_ID, "fulfillable": False})
    client = catalog_client(transport)
    first = client.get_specification(SPEC_ID)
    second = client.get_specification(SPEC_ID)
    assert first == second
    assert len(transport.calls) == 1  # cache hit — no second read


def test_specification_cache_expires_after_ttl() -> None:
    transport = FakeCatalogTransport()
    transport.queue(200, {"id": SPEC_ID, "fulfillable": True})
    transport.queue(200, {"id": SPEC_ID, "fulfillable": False})
    client = catalog_client(transport, ttl=0.0)
    client.get_specification(SPEC_ID)
    client.get_specification(SPEC_ID)
    assert len(transport.calls) == 2  # a fresh read after expiry


def test_negative_results_are_never_cached() -> None:
    """A failure must not stick: a 404/503 read is not cached, so a retry
    after recovery reads again (the spec's catalog-unavailability scenario)."""
    transport = FakeCatalogTransport()
    transport.queue(503, {})
    transport.queue(200, {"id": SPEC_ID, "fulfillable": True})
    client = catalog_client(transport)
    with pytest.raises(TmfApiError):
        client.get_specification(SPEC_ID)
    spec = client.get_specification(SPEC_ID)  # retry after recovery
    assert spec["fulfillable"] is True
    assert len(transport.calls) == 2


def test_get_specification_404_maps_to_404() -> None:
    transport = FakeCatalogTransport()
    transport.queue(404, {})
    with pytest.raises(TmfApiError) as exc_info:
        catalog_client(transport).get_specification(SPEC_ID)
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


@pytest.mark.parametrize("status", [500, 503, 401, 403])
def test_get_specification_unavailable_triggers(status: int) -> None:
    transport = FakeCatalogTransport()
    transport.queue(status, {})
    with pytest.raises(TmfApiError) as exc_info:
        catalog_client(transport).get_specification(SPEC_ID)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_get_specification_connection_error_is_503() -> None:
    transport = FakeCatalogTransport()
    transport.raises = TimeoutError
    with pytest.raises(TmfApiError) as exc_info:
        catalog_client(transport).get_specification(SPEC_ID)
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_get_specification_non_uuid_is_404_no_outbound_call() -> None:
    """A non-UUID spec id never reaches the transport (the segment is
    refused — the same TM-SO-02 posture)."""
    transport = FakeCatalogTransport()
    with pytest.raises(TmfApiError) as exc_info:
        catalog_client(transport).get_specification("../admin")
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND
    assert transport.calls == []


def test_specification_percent_encoding() -> None:
    """The spec-id segment is percent-encoded (safe='') — defense in depth."""
    transport = FakeCatalogTransport()
    transport.queue(200, {"id": SPEC_ID, "fulfillable": True})
    catalog_client(transport).get_specification(ORDER_ID)
    assert transport.calls[0]["path"] == f"/serviceSpecification/{ORDER_ID}"
    assert "/" not in transport.calls[0]["path"].split("/serviceSpecification/")[1]
