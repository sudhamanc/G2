"""Hub seam client tests (m-1255/m-1273 defect 2).

The cold ``/invoke`` chain spans several Lambdas (hub router → invoke → stub
→ receiver; observed 6.66–14.5 s cold) and the hub's own target-read budget
defaults to 15 s — the old 5 s read timeout (and the 2 s connect timeout that
governed the response-header wait) failed every cold invoke, and the retry
layer's attempts failed the same way while the chain stayed cold. These pins:

- the durable invoke path carries the longer read budget (20 s), poll the
  short one (5 s);
- a slow (cold) invoke **within** the new budget succeeds — the response
  header wait is part of the read budget, not the connect timeout;
- an invoke beyond the budget is a retryable ``hub-unavailable`` (the
  layered retry owns it), never a crash.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from orchestration.hub_client import (
    _INVOKE_READ_TIMEOUT_S,
    _READ_TIMEOUT_S,
    HubClient,
)


class RecordingTransport:
    """Records the per-call read budget; returns a scripted 200 envelope."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
        read_timeout_s: float | None = None,
    ) -> tuple[int, bytes]:
        self.calls.append({"method": method, "path": path, "read": read_timeout_s})
        return 200, json.dumps({"status": "accepted", "externalRef": "act-x"}).encode()


def test_invoke_carries_the_long_cold_chain_read_budget() -> None:
    """The durable invoke path passes the 20 s cold-chain budget (strictly
    above the old 5 s that failed the cold chain) and poll keeps the short
    5 s budget — the per-call budget reaches the transport."""
    transport = RecordingTransport()
    client = HubClient(
        base_url="https://hub.example.com",
        token_provider=lambda: "token",
        transport=transport,
    )
    client.invoke(
        system_id="sys-1",
        operation="activate",
        payload={},
        idempotency_key="item-1-a1",
        correlation_id="corr-1",
        callback_id="cb-1",
    )
    client.poll(
        system_id="sys-1",
        operation="activate",
        external_ref="act-x",
        correlation_id="corr-1",
    )
    invoke_call, poll_call = transport.calls
    assert invoke_call["read"] == _INVOKE_READ_TIMEOUT_S
    assert poll_call["read"] == _READ_TIMEOUT_S
    assert _INVOKE_READ_TIMEOUT_S > 5.0, (
        "the invoke budget must absorb the observed 6.66–14.5 s cold chain"
    )
    assert _INVOKE_READ_TIMEOUT_S < 60.0, (
        "the budget must stay far inside the durable step budget"
    )


class _SlowHandler(BaseHTTPRequestHandler):
    """Responds 200 after ``delay`` seconds — a cold chain."""

    delay = 0.0

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        time.sleep(self.delay)
        body = json.dumps({"status": "accepted", "externalRef": "act-x"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        return


def _slow_server(delay: float) -> tuple[ThreadingHTTPServer, str]:
    handler = type("Handler", (_SlowHandler,), {"delay": delay})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    return server, f"http://{host}:{port}"


def test_cold_invoke_within_the_new_budget_succeeds() -> None:
    """m-1273 regression: a response that takes longer than the OLD budget
    (the 2 s connect timeout governed the header wait; the cold chain takes
    seconds before the first byte) now succeeds — the header wait carries the
    20 s read budget, so a cold invoke does not exhaust the retry layer."""
    server, url = _slow_server(delay=2.3)
    try:
        client = HubClient(base_url=url, token_provider=lambda: "token")
        result = client.invoke(
            system_id="sys-1",
            operation="activate",
            payload={},
            idempotency_key="item-1-a1",
            correlation_id="corr-1",
            callback_id="cb-1",
        )
        assert result.status == "accepted"
        assert result.external_ref == "act-x"
        assert result.error is None
    finally:
        server.shutdown()
        server.server_close()


def test_invoke_beyond_the_budget_is_a_retryable_failure() -> None:
    """A hub that does not answer within the budget maps to the retryable
    ``hub-unavailable`` failure (the layered retry owns it) — never a crash,
    never a non-retryable result."""
    server, url = _slow_server(delay=5.0)
    try:
        client = HubClient(
            base_url=url,
            token_provider=lambda: "token",
            invoke_read_timeout_s=0.5,
        )
        result = client.invoke(
            system_id="sys-1",
            operation="activate",
            payload={},
            idempotency_key="item-1-a1",
            correlation_id="corr-1",
        )
        assert result.status == "failed"
        assert result.error is not None
        assert result.error.retryable is True
        assert result.error.code == "hub-unavailable"
    finally:
        server.shutdown()
        server.server_close()
