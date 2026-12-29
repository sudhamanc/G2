"""Unit tests for the catalog client's real ``http.client`` transport (task 8.5).

The :class:`~product_ordering.catalog_client._BoundedTransport` is the
production HTTP transport (real ``http.client``). The unit suite's
fake-transport seam covers the ``CatalogClient`` logic (caching, error
mapping, the 404→400 branch) but not this class — the coverage gap flagged in
board m-0289. These tests close that gap by driving the transport against a
local ``http.server`` (no AWS, no external network): the 200+body path, a
non-200 status, and the bounded-read oversize guard.

(req: product-ordering › Catalog unavailability fails order intake cleanly;
design › §4; threat-model T-8; AGENTS.md §8.7 coverage.)
"""

from __future__ import annotations

import http.server
import json
import threading
import time
from typing import Any

import pytest

from product_ordering.catalog_client import _BoundedTransport


class _Handler(http.server.BaseHTTPRequestHandler):
    """Serves the per-server configured body/status; records request headers."""

    def do_GET(self) -> None:
        self.server.request_headers = dict(self.headers)
        time.sleep(getattr(self.server, "response_delay", 0))
        body = getattr(self.server, "response_body", b"")
        status = getattr(self.server, "response_status", 200)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # silence the request log
        pass


@pytest.fixture
def server() -> Any:
    """A local HTTP server on an OS-assigned port (no port conflicts)."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.response_body = b""
    srv.response_status = 200
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def _transport(server: Any, *, max_bytes: int = 1024 * 1024) -> _BoundedTransport:
    return _BoundedTransport(
        host="127.0.0.1",
        port=server.server_address[1],
        secure=False,
        connect_timeout_s=2.0,
        read_timeout_s=5.0,
        max_bytes=max_bytes,
    )


def test_bounded_transport_returns_200_and_the_body(server: Any) -> None:
    payload = json.dumps({"id": "v1", "lifecycle_status": "active"}).encode("utf-8")
    server.response_body = payload
    server.response_status = 200
    status, body = _transport(server).get(path="/productSpecification/v1", headers={})
    assert status == 200
    assert json.loads(body) == {"id": "v1", "lifecycle_status": "active"}


def test_bounded_transport_non_200_returns_status_and_empty_body(server: Any) -> None:
    server.response_body = b""
    server.response_status = 404
    status, body = _transport(server).get(
        path="/productSpecification/missing", headers={}
    )
    assert status == 404
    assert body == b""


def test_bounded_transport_rejects_an_oversized_response(server: Any) -> None:
    server.response_body = b"x" * 4096
    server.response_status = 200
    with pytest.raises(ValueError, match="response too large"):
        _transport(server, max_bytes=1024).get(
            path="/productSpecification/v1", headers={}
        )


def test_bounded_transport_sends_the_request_headers(server: Any) -> None:
    # The transport must forward the caller's headers (the M2M bearer token).
    server.response_body = b"{}"
    server.response_status = 200
    status, _body = _transport(server).get(
        path="/productSpecification/v1", headers={"Authorization": "Bearer t"}
    )
    assert status == 200
    received = {k.lower(): v for k, v in getattr(server, "request_headers", {}).items()}
    assert received.get("authorization") == "Bearer t", "the header is forwarded"


def test_slow_first_byte_is_not_cut_at_the_connect_timeout(server: Any) -> None:
    """The first byte has the read budget: an idle upstream answers slowly."""
    server.response_body = b"{}"
    server.response_delay = 0.6
    transport = _BoundedTransport(
        host="127.0.0.1",
        port=server.server_address[1],
        secure=False,
        connect_timeout_s=0.2,
        read_timeout_s=5.0,
        max_bytes=1024,
    )
    assert transport.get(path="/x", headers={}) == (200, b"{}")
