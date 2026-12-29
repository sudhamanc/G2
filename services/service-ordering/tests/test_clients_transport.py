"""Unit tests for the service-ordering clients' real ``http.client`` transports
(task 8.4 test hardening).

The :class:`~service_ordering.product_order_client._BoundedTransport` and
:class:`~service_ordering.service_catalog_client._BoundedTransport` are the
production HTTP transports (real ``http.client``). The unit suite's
fake-transport seam (:mod:`services/service-ordering/tests/test_clients.py`)
covers the clients' logic (caching, error mapping, the 404→400 branch, the
percent-encoding guard) but not these classes — the same coverage gap the
product-ordering change closed with its ``test_catalog_transport.py`` (board
m-0289). These tests close that gap by driving the transports against a local
``http.server`` (no AWS, no external network): the 200+body path, a non-200
status, the bounded-read oversize guard, header/body forwarding, and the
clients' base-URL-validation and malformed-body error paths.

(req: product-ordering › Catalog unavailability fails decomposition cleanly;
design › §4; threat-model T-8/T-18; AGENTS.md §8.7 coverage.)
"""

from __future__ import annotations

import http.server
import json
import threading
import time
import uuid
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError

from service_ordering.product_order_client import ProductOrderClient
from service_ordering.product_order_client import _BoundedTransport as POTransport
from service_ordering.service_catalog_client import (
    ServiceCatalogClient,
)
from service_ordering.service_catalog_client import (
    _BoundedTransport as SCTransport,
)


class _Handler(http.server.BaseHTTPRequestHandler):
    """Serves the per-server configured body/status; records request headers
    and body (GET and POST)."""

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.server.request_body = self.rfile.read(length) if length else b""
        self.server.request_headers = dict(self.headers)
        time.sleep(getattr(self.server, "response_delay", 0))
        body = getattr(self.server, "response_body", b"")
        status = getattr(self.server, "response_status", 200)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def log_message(self, *args: Any) -> None:  # silence the request log
        pass


@pytest.fixture
def server() -> Any:
    """A local HTTP server on an OS-assigned port (no port conflicts)."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.response_body = b""
    srv.response_status = 200
    srv.request_headers = {}
    srv.request_body = b""
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _po_transport(server: Any, *, max_bytes: int = 1024 * 1024) -> POTransport:
    return POTransport(
        host="127.0.0.1",
        port=server.server_address[1],
        secure=False,
        connect_timeout_s=2.0,
        read_timeout_s=5.0,
        max_bytes=max_bytes,
    )


def _sc_transport(server: Any, *, max_bytes: int = 1024 * 1024) -> SCTransport:
    return SCTransport(
        host="127.0.0.1",
        port=server.server_address[1],
        secure=False,
        connect_timeout_s=2.0,
        read_timeout_s=5.0,
        max_bytes=max_bytes,
    )


# ---------------------------------------------------------------------------
# product-ordering transport (GET)
# ---------------------------------------------------------------------------


def test_po_transport_returns_200_and_the_body(server: Any) -> None:
    payload = json.dumps({"id": "o1", "state": "acknowledged"}).encode("utf-8")
    server.response_body = payload
    server.response_status = 200
    status, body = _po_transport(server).get(path="/productOrder/o1", headers={})
    assert status == 200
    assert json.loads(body) == {"id": "o1", "state": "acknowledged"}


def test_po_transport_non_200_returns_status_and_empty_body(server: Any) -> None:
    server.response_body = b""
    server.response_status = 404
    status, body = _po_transport(server).get(path="/productOrder/missing", headers={})
    assert status == 404
    assert body == b""


def test_po_transport_rejects_an_oversized_response(server: Any) -> None:
    server.response_body = b"x" * 4096
    server.response_status = 200
    with pytest.raises(ValueError, match="response too large"):
        _po_transport(server, max_bytes=1024).get(path="/productOrder/o1", headers={})


def test_po_transport_sends_the_request_headers(server: Any) -> None:
    # The transport must forward the caller's headers (the M2M bearer token).
    server.response_body = b"{}"
    server.response_status = 200
    status, _body = _po_transport(server).get(
        path="/productOrder/o1", headers={"Authorization": "Bearer t"}
    )
    assert status == 200
    received = {k.lower(): v for k, v in getattr(server, "request_headers", {}).items()}
    assert received.get("authorization") == "Bearer t", "the header is forwarded"


# ---------------------------------------------------------------------------
# service-catalog transport (GET + POST)
# ---------------------------------------------------------------------------


def test_sc_transport_post_returns_200_and_the_body(server: Any) -> None:
    payload = json.dumps({"outcome": "MATCHED", "results": []}).encode("utf-8")
    server.response_body = payload
    server.response_status = 200
    status, body = _sc_transport(server).request(
        method="POST",
        path="/decompositionEvaluation",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"productSpecificationVersionId": str(uuid.uuid4())}),
    )
    assert status == 200
    assert json.loads(body) == {"outcome": "MATCHED", "results": []}
    # The request body is forwarded.
    assert json.loads(server.request_body)["productSpecificationVersionId"]


def test_sc_transport_non_200_returns_status_and_empty_body(server: Any) -> None:
    server.response_body = b""
    server.response_status = 503
    status, body = _sc_transport(server).request(
        method="GET", path="/serviceSpecification/x", headers={}
    )
    assert status == 503
    assert body == b""


def test_sc_transport_rejects_an_oversized_response(server: Any) -> None:
    server.response_body = b"x" * 4096
    server.response_status = 200
    with pytest.raises(ValueError, match="response too large"):
        _sc_transport(server, max_bytes=1024).request(
            method="GET", path="/serviceSpecification/x", headers={}
        )


def test_sc_transport_sends_the_request_headers(server: Any) -> None:
    server.response_body = b"{}"
    server.response_status = 200
    status, _body = _sc_transport(server).request(
        method="GET",
        path="/serviceSpecification/x",
        headers={"Authorization": "Bearer t"},
    )
    assert status == 200
    received = {k.lower(): v for k, v in getattr(server, "request_headers", {}).items()}
    assert received.get("authorization") == "Bearer t", "the header is forwarded"


# ---------------------------------------------------------------------------
# Client error paths over the real transport (base-URL validation, malformed
# body) — the lines the fake-transport seam cannot reach.
# ---------------------------------------------------------------------------


def test_po_client_rejects_a_non_absolute_base_url() -> None:
    """T-18: the client refuses a base URL that is not an absolute http(s)
    URL (a misconfigured ``GALAXY_PRODUCT_ORDERING_API_URL`` fails at
    construction, never as a silent outbound call)."""
    with pytest.raises(ValueError, match="absolute http"):
        ProductOrderClient(base_url="not-a-url")
    with pytest.raises(ValueError, match="absolute http"):
        ProductOrderClient(base_url="")


def test_sc_client_rejects_a_non_absolute_base_url() -> None:
    with pytest.raises(ValueError, match="absolute http"):
        ServiceCatalogClient(base_url="not-a-url")
    with pytest.raises(ValueError, match="absolute http"):
        ServiceCatalogClient(base_url="")


def test_po_client_malformed_body_is_an_outage(server: Any) -> None:
    """T-18: a 200 whose body is not a JSON object is a dependency outage
    (503 ``DependencyUnavailable``), never a silent acceptance."""
    server.response_body = b"not-json"
    server.response_status = 200
    client = ProductOrderClient(
        base_url=f"http://127.0.0.1:{server.server_address[1]}",
        token_provider=lambda: "t",
    )
    with pytest.raises(TmfApiError) as exc_info:
        client.get_order(str(uuid.uuid4()))
    assert exc_info.value.kind.value == 503


def test_po_client_reads_the_order_over_the_real_transport(server: Any) -> None:
    """The happy read over the real transport: a 200 JSON body is returned."""
    order_id = str(uuid.uuid4())
    server.response_body = json.dumps(
        {"id": order_id, "state": "acknowledged"}
    ).encode()
    server.response_status = 200
    client = ProductOrderClient(
        base_url=f"http://127.0.0.1:{server.server_address[1]}",
        token_provider=lambda: "t",
    )
    order = client.get_order(order_id)
    assert order["id"] == order_id
    assert order["state"] == "acknowledged"


def test_sc_client_malformed_body_is_an_outage(server: Any) -> None:
    server.response_body = b"not-json"
    server.response_status = 200
    client = ServiceCatalogClient(
        base_url=f"http://127.0.0.1:{server.server_address[1]}",
        token_provider=lambda: "t",
    )
    with pytest.raises(TmfApiError) as exc_info:
        client.evaluate(
            product_specification_version_id=str(uuid.uuid4()),
            characteristics={},
            sites=[],
        )
    assert exc_info.value.kind.value == 503


def test_sc_client_reset_cache_drops_the_spec_cache(server: Any) -> None:
    """``reset_cache`` (the test-isolation seam) empties the spec cache."""
    spec_id = str(uuid.uuid4())
    server.response_body = json.dumps(
        {"id": spec_id, "name": "CFS", "lifecycleStatus": "active", "fulfillable": True}
    ).encode()
    server.response_status = 200
    client = ServiceCatalogClient(
        base_url=f"http://127.0.0.1:{server.server_address[1]}",
        token_provider=lambda: "t",
    )
    first = client.get_specification(spec_id)
    assert first["id"] == spec_id
    # The second read is served from the cache (the transport is hit once).
    server.request_headers = {}
    second = client.get_specification(spec_id)
    assert second["id"] == spec_id
    assert server.request_headers == {}, "the cached read made no outbound call"
    client.reset_cache()
    # After the reset the next read hits the transport again.
    third = client.get_specification(spec_id)
    assert third["id"] == spec_id
    assert server.request_headers != {}, "the reset forced a fresh read"


@pytest.mark.parametrize("cls", [POTransport, SCTransport])
def test_slow_first_byte_is_not_cut_at_the_connect_timeout(
    server: Any, cls: Any
) -> None:
    """The first byte has the read budget: an idle upstream answers slowly."""
    server.response_body = b"{}"
    server.response_delay = 0.6
    transport = cls(
        host="127.0.0.1",
        port=server.server_address[1],
        secure=False,
        connect_timeout_s=0.2,
        read_timeout_s=5.0,
        max_bytes=1024,
    )
    if cls is POTransport:
        result = transport.get(path="/x", headers={})
    else:
        result = transport.request(method="GET", path="/x", headers={})
    assert result == (200, b"{}")
