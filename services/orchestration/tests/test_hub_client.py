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
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

import pytest

from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import config, hub_client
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


# ==========================================================================
# Capability resolution client (add-capability-registry task 3.2)
# ==========================================================================

ADAPTER_ID = "2b3c4d5e-0000-4000-8000-000000000002"
RULE_ID = "3c4d5e6f-0000-4000-8000-000000000003"
INSTANT = "2026-12-15T10:00:00Z"
RESOLUTION_PATH = "/tmf-api/integrationHubManagement/v5/capabilityResolution"


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode()


def _automated_body() -> dict[str, Any]:
    return {
        "capability": "activateService",
        "instant": INSTANT,
        "resolvedAt": INSTANT,
        "adapterKind": "automated",
        "adapterId": ADAPTER_ID,
        "routingRuleId": RULE_ID,
        "routingRuleVersion": 2,
        "systemId": "acme-fulfillment",
        "operation": "activateService",
        "completionMode": "callback",
    }


def _manual_body() -> dict[str, Any]:
    return {
        "capability": "provisionDevice",
        "instant": INSTANT,
        "resolvedAt": INSTANT,
        "adapterKind": "manual",
    }


class ResolutionTransport:
    """Records resolution requests; returns a scripted status/body or raises."""

    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.status = status
        self.body = body if body is not None else _json_bytes(_automated_body())
        self.raises = raises
        self.requests: list[dict[str, Any]] = []

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
        read_timeout_s: float | None = None,
    ) -> tuple[int, bytes]:
        self.requests.append(
            {
                "method": method,
                "path": path,
                "headers": headers,
                "body": body,
                "read": read_timeout_s,
            }
        )
        if self.raises is not None:
            raise self.raises
        return self.status, self.body


def _resolution_client(
    transport: ResolutionTransport, *, base_url: str = "https://hub.example.com"
) -> HubClient:
    return HubClient(
        base_url=base_url,
        token_provider=lambda: "token",
        transport=transport,
    )


def _resolve(client: HubClient) -> Any:
    return client.resolve_capability(
        capability="activateService",
        context={"vendor": "ACME", "region": "US"},
        instant=INSTANT,
    )


def test_config_context_constants_are_pinned() -> None:
    assert config.CUSTOMER_RELATED_PARTY_ROLE == "customer"
    assert config.PRODUCT_ORDER_RELATED_ENTITY_ROLE == "productOrder"
    assert config.CHARACTERISTIC_COUNTRY == "country"
    assert config.CHARACTERISTIC_VENDOR == "vendor"


def test_resolution_constants_are_pinned() -> None:
    assert hub_client.RESOLUTION_CONNECT_TIMEOUT_S == 2.0
    assert hub_client.RESOLUTION_READ_TIMEOUT_S == 5.0
    assert hub_client.HUB_MANAGEMENT_BASE == "/tmf-api/integrationHubManagement/v5"


def test_resolution_applies_connect_and_read_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resolution call carries the 5 s read budget and the default
    bounded transport is built with the 2 s connect timeout and the 1 MiB
    response bound."""
    seen: dict[str, Any] = {}

    class RecordingBoundedTransport:
        def __init__(
            self,
            *,
            host: str,
            port: int,
            secure: bool,
            connect_timeout_s: float,
            read_timeout_s: float,
            max_bytes: int,
        ) -> None:
            seen["connect"] = connect_timeout_s
            seen["default_read"] = read_timeout_s
            seen["max_bytes"] = max_bytes

        def request(
            self,
            *,
            method: str,
            path: str,
            headers: dict[str, str],
            body: str | None = None,
            read_timeout_s: float | None = None,
        ) -> tuple[int, bytes]:
            seen["call_read"] = read_timeout_s
            return 200, _json_bytes(_automated_body())

    monkeypatch.setattr(hub_client, "_BoundedTransport", RecordingBoundedTransport)
    client = HubClient(
        base_url="https://hub.example.com", token_provider=lambda: "token"
    )
    assert seen["connect"] == hub_client.RESOLUTION_CONNECT_TIMEOUT_S
    assert seen["max_bytes"] == 1024 * 1024
    _resolve(client)
    assert seen["call_read"] == hub_client.RESOLUTION_READ_TIMEOUT_S


def test_resolve_capability_builds_percent_encoded_query_with_allowed_keys() -> None:
    transport = ResolutionTransport()
    client = _resolution_client(transport)
    outcome = client.resolve_capability(
        capability="activateService",
        context={
            "vendor": "ACME & Co",
            "productSpecificationId": "spec/1+2",
            "region": "US",
            "customerId": "cust 7",
            "unexpected": "must-not-be-sent",
        },
        instant=INSTANT,
    )
    assert isinstance(outcome, hub_client.ResolutionOutcome)
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request["method"] == "GET"
    assert request["body"] is None
    assert request["headers"] == {
        "Authorization": "Bearer token",
        "Accept": "application/json",
    }
    assert request["read"] == hub_client.RESOLUTION_READ_TIMEOUT_S
    path, _, query = request["path"].partition("?")
    assert path == RESOLUTION_PATH
    assert "%26" in query
    assert "%2F" in query
    assert "%2B" in query
    assert "%20" in query
    assert "unexpected" not in query
    assert parse_qs(query, strict_parsing=True) == {
        "capability": ["activateService"],
        "vendor": ["ACME & Co"],
        "productSpecificationId": ["spec/1+2"],
        "region": ["US"],
        "customerId": ["cust 7"],
        "instant": [INSTANT],
    }


def test_resolve_capability_keeps_the_base_url_path_prefix() -> None:
    transport = ResolutionTransport()
    client = _resolution_client(transport, base_url="https://hub.example.com/stage/")
    _resolve(client)
    path = transport.requests[0]["path"].partition("?")[0]
    assert path == f"/stage{RESOLUTION_PATH}"


def test_resolve_capability_parses_automated_outcome_and_ignores_extra_fields() -> None:
    body = _automated_body()
    body["futureAdditiveField"] = {"anything": True}
    transport = ResolutionTransport(body=_json_bytes(body))
    client = _resolution_client(transport)
    outcome = _resolve(client)
    assert isinstance(outcome, hub_client.ResolutionOutcome)
    assert outcome.capability == "activateService"
    assert outcome.instant == INSTANT
    assert outcome.resolved_at == INSTANT
    assert outcome.adapter_kind == "automated"
    assert outcome.adapter_id == ADAPTER_ID
    assert outcome.routing_rule_id == RULE_ID
    assert outcome.routing_rule_version == 2
    assert outcome.system_id == "acme-fulfillment"
    assert outcome.operation == "activateService"
    assert outcome.completion_mode == "callback"
    assert not hasattr(outcome, "futureAdditiveField")


def test_resolve_capability_parses_manual_fallback_without_ids() -> None:
    transport = ResolutionTransport(body=_json_bytes(_manual_body()))
    client = _resolution_client(transport)
    outcome = client.resolve_capability(
        capability="provisionDevice", context={}, instant=INSTANT
    )
    assert outcome.adapter_kind == "manual"
    assert outcome.capability == "provisionDevice"
    assert outcome.completion_mode is None
    assert outcome.adapter_id is None
    assert outcome.routing_rule_id is None
    assert outcome.routing_rule_version is None
    assert outcome.system_id is None
    assert outcome.operation is None


def test_resolve_capability_maps_hub_404_to_unknown_capability_400() -> None:
    transport = ResolutionTransport(
        status=404, body=_json_bytes({"code": "404", "reason": "NotFound"})
    )
    client = _resolution_client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _resolve(client)
    error = excinfo.value
    assert error.kind == TmfErrorKind.VALIDATION
    assert error.reason == "UnknownCapability"
    assert error.code == "400"
    assert error.message is not None
    assert "activateService" in error.message
    assert len(transport.requests) == 1


def test_resolve_capability_maps_hub_400_to_invalid_input_400() -> None:
    transport = ResolutionTransport(
        status=400, body=_json_bytes({"code": "400", "reason": "InvalidInput"})
    )
    client = _resolution_client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _resolve(client)
    error = excinfo.value
    assert error.kind == TmfErrorKind.VALIDATION
    assert error.reason == "InvalidInput"
    assert error.code == "400"
    assert error.message is not None
    assert "resolution query" in error.message
    assert len(transport.requests) == 1


@pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 503])
def test_resolve_capability_maps_hub_auth_and_outage_statuses_to_503(
    status: int,
) -> None:
    transport = ResolutionTransport(status=status, body=b"{}")
    client = _resolution_client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _resolve(client)
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "DependencyUnavailable"
    assert excinfo.value.code == "503"
    # No in-request retry: exactly one request per resolution call.
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "exc",
    [TimeoutError("read timeout"), ConnectionError("refused"), OSError("down")],
)
def test_resolve_capability_maps_transport_failures_to_503(exc: Exception) -> None:
    transport = ResolutionTransport(raises=exc)
    client = _resolution_client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _resolve(client)
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "DependencyUnavailable"
    assert len(transport.requests) == 1


@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        b"[]",
        b"{}",
        _json_bytes({"capability": "activateService", "adapterKind": "automated"}),
        _json_bytes({**_automated_body(), "adapterKind": "weird"}),
        _json_bytes({**_automated_body(), "completionMode": "weird"}),
        _json_bytes({**_automated_body(), "routingRuleVersion": 0}),
    ],
)
def test_resolve_capability_maps_malformed_response_to_503(body: bytes) -> None:
    transport = ResolutionTransport(body=body)
    client = _resolution_client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _resolve(client)
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "DependencyUnavailable"
    assert len(transport.requests) == 1


def test_resolve_capability_maps_missing_completion_mode_to_unknown_reference() -> None:
    """An automated result whose bound operation is gone (no completionMode)
    is a permanent 400 UnknownReference naming adapter/system/operation."""
    body = _automated_body()
    del body["completionMode"]
    transport = ResolutionTransport(body=_json_bytes(body))
    client = _resolution_client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _resolve(client)
    error = excinfo.value
    assert error.kind == TmfErrorKind.VALIDATION
    assert error.reason == "UnknownReference"
    assert error.message is not None
    assert ADAPTER_ID in error.message
    assert "acme-fulfillment" in error.message
    assert "activateService" in error.message
    assert len(transport.requests) == 1


def test_resolve_capability_maps_null_completion_mode_to_unknown_reference() -> None:
    body = _automated_body()
    body["completionMode"] = None
    transport = ResolutionTransport(body=_json_bytes(body))
    client = _resolution_client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _resolve(client)
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "UnknownReference"


class _OversizedResolutionHandler(BaseHTTPRequestHandler):
    """Returns a valid resolution body padded past the 1 MiB response bound."""

    def do_GET(self) -> None:
        body = json.dumps({**_manual_body(), "pad": "x" * (1024 * 1024 + 64)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            return

    def log_message(self, *args: Any) -> None:
        return


def test_resolve_capability_enforces_one_mib_response_bound() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OversizedResolutionHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    try:
        client = HubClient(
            base_url=f"http://{host}:{port}", token_provider=lambda: "token"
        )
        with pytest.raises(TmfApiError) as excinfo:
            _resolve(client)
        assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
        assert excinfo.value.reason == "DependencyUnavailable"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("status", [400, 404, 503])
def test_resolve_capability_logs_no_query_values(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    transport = ResolutionTransport(status=status, body=b"{}")
    client = _resolution_client(transport)
    with caplog.at_level(logging.WARNING), pytest.raises(TmfApiError):
        client.resolve_capability(
            capability="activateService",
            context={"vendor": "ACME-SECRET-VENDOR", "customerId": "CUST-SECRET-9"},
            instant=INSTANT,
        )
    assert "ACME-SECRET-VENDOR" not in caplog.text
    assert "CUST-SECRET-9" not in caplog.text
    assert "activateService" not in caplog.text
