"""Unit tests for the bounded service-catalog registry client (task 4.2).

The client resolves the service-catalog API base URL from the deployment-fixed
SSM parameter ``GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER`` once per execution
environment, validates it against the pinned API Gateway allowlist (F-4) before
use or cache, and performs at most two bounded GETs with the caller's forwarded
bearer token. Failures map to the fixed ``503 UpstreamUnavailable`` naming the
archetype and modifier registry. No AWS: the SSM lookup is injected through
``parameter_resolver`` and the transport through ``connection_factory``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_catalog import deps, service_catalog_client
from product_catalog.service_catalog_client import (
    ENDPOINT_PARAMETER_ENV,
    MAX_RESPONSE_BYTES,
    ArchetypeView,
    ModifierView,
    ServiceCatalogClient,
    reset_endpoint_cache,
)

PARAMETER_NAME = "/galaxy/dev/service-catalog/api-endpoint"
VALID_URL = (
    "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
    "/tmf-api/serviceCatalogManagement/v5"
)
VALID_HOST = "a1b2c3d4.execute-api.us-east-2.amazonaws.com"
TOKEN = "Bearer secret-token-do-not-log"
REGISTRY_NAME = "archetype and modifier registry"


def _archetype_item(
    *,
    code: str = "managed-hardware-service",
    status: str = "active",
    applicable_modifiers: tuple[str, ...] = ("siteBound", "delivery"),
    ponr_milestone: str = "Service activated",
) -> dict[str, Any]:
    return {
        "id": "a1c2d3e4-0000-4000-8000-000000000001",
        "href": (
            "/tmf-api/serviceCatalogManagement/v5/archetype/"
            "a1c2d3e4-0000-4000-8000-000000000001"
        ),
        "@type": "Archetype",
        "code": code,
        "name": "Managed Hardware + Service",
        "status": status,
        "pattern": {
            "id": "7f1c2d3e-0000-4000-8000-000000000001",
            "@type": "FulfillmentPatternRef",
        },
        "ponrMilestone": ponr_milestone,
        "applicableModifiers": list(applicable_modifiers),
    }


def _archetype_page(
    *,
    code: str = "managed-hardware-service",
    status: str = "active",
    applicable_modifiers: tuple[str, ...] = ("siteBound", "delivery"),
    ponr_milestone: str = "Service activated",
) -> bytes:
    item = _archetype_item(
        code=code,
        status=status,
        applicable_modifiers=applicable_modifiers,
        ponr_milestone=ponr_milestone,
    )
    return json.dumps([item]).encode()


def _modifier_page() -> bytes:
    items = [
        {
            "id": "8d4e5f6a-0000-4000-8000-000000000001",
            "href": (
                "/tmf-api/serviceCatalogManagement/v5/modifier/"
                "8d4e5f6a-0000-4000-8000-000000000001"
            ),
            "@type": "Modifier",
            "code": "delivery",
            "name": "Delivery",
            "effect": "Inserts partner ordering steps.",
            "valueType": "enumerated",
            "allowedValues": ["onNet", "offNet"],
            "status": "active",
        },
        {
            "id": "8d4e5f6a-0000-4000-8000-000000000008",
            "href": (
                "/tmf-api/serviceCatalogManagement/v5/modifier/"
                "8d4e5f6a-0000-4000-8000-000000000008"
            ),
            "@type": "Modifier",
            "code": "quantitySeat",
            "name": "Quantity / seat",
            "effect": "Per-unit provisioning and billing.",
            "valueType": "integer",
            "minimum": 1,
            "maximum": 10000,
            "status": "active",
        },
    ]
    return json.dumps(items).encode()


class FakeResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"[]",
        *,
        read_error: Exception | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._pos = 0
        self._read_error = read_error

    def read(self, n: int) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        chunk = self._body[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk


class FakeConnection:
    """Minimal ``http.client.HTTPConnection`` stand-in, scriptable per phase."""

    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"[]",
        connect_error: Exception | None = None,
        request_error: Exception | None = None,
        response_error: Exception | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.sock: Any = None
        self._status = status
        self._body = body
        self._connect_error = connect_error
        self._request_error = request_error
        self._response_error = response_error
        self._read_error = read_error
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.connected = False
        self.closed = False

    def connect(self) -> None:
        if self._connect_error is not None:
            raise self._connect_error
        self.connected = True

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
    ) -> None:
        self.requests.append((method, path, dict(headers or {})))
        if self._request_error is not None:
            raise self._request_error

    def getresponse(self) -> FakeResponse:
        if self._response_error is not None:
            raise self._response_error
        return FakeResponse(self._status, self._body, read_error=self._read_error)

    def close(self) -> None:
        self.closed = True


class RecordingFactory:
    """An injectable ``connection_factory`` that records host/port/timeout."""

    def __init__(self, connection: FakeConnection | Any) -> None:
        self._connection = connection
        self.calls: list[tuple[str, int, float]] = []
        self.connections: list[FakeConnection] = []

    def __call__(self, host: str, port: int, timeout: float) -> Any:
        self.calls.append((host, port, timeout))
        conn = self._connection() if callable(self._connection) else self._connection
        self.connections.append(conn)
        return conn


class RecordingResolver:
    """An injectable ``parameter_resolver`` recording the parameter name."""

    def __init__(self, value: Any) -> None:
        self.value = value
        self.calls: list[str] = []

    def __call__(self, name: str) -> str:
        self.calls.append(name)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


@pytest.fixture(autouse=True)
def _endpoint_environment(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv(ENDPOINT_PARAMETER_ENV, PARAMETER_NAME)
    reset_endpoint_cache()
    yield
    reset_endpoint_cache()


def _client(
    resolver: RecordingResolver,
    factory: RecordingFactory,
) -> ServiceCatalogClient:
    return ServiceCatalogClient(
        parameter_resolver=resolver,
        connection_factory=factory,
    )


# ==========================================================================
# Endpoint resolution and the pinned allowlist (F-4)
# ==========================================================================


def test_valid_endpoint_is_resolved_once_and_cached() -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    first = client.get_archetype(
        "managed-hardware-service",
        authorization=TOKEN,
        correlation_id="corr-1",
        traceparent="00-abc-def-01",
    )
    second = client.get_archetype("managed-hardware-service", authorization=TOKEN)

    expected = ArchetypeView(
        code="managed-hardware-service",
        status="active",
        applicable_modifiers=("siteBound", "delivery"),
        ponr_milestone="Service activated",
    )
    assert first == expected
    assert second == expected
    assert resolver.calls == [PARAMETER_NAME]
    assert factory.calls == [
        (VALID_HOST, 443, 1.0),
        (VALID_HOST, 443, 1.0),
    ]
    assert len(factory.connections) == 2
    connection = factory.connections[0]
    assert connection.closed is True
    assert connection.requests == [
        (
            "GET",
            (
                "/tmf-api/serviceCatalogManagement/v5/archetype"
                "?code=managed-hardware-service&limit=1"
            ),
            {
                "Authorization": TOKEN,
                "Accept": "application/json",
                "X-Correlation-Id": "corr-1",
                "traceparent": "00-abc-def-01",
            },
        )
    ]


def test_allowlist_accepts_explicit_default_port() -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    resolver = RecordingResolver(
        "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com:443"
        "/tmf-api/serviceCatalogManagement/v5"
    )
    client = _client(resolver, factory)
    view = client.get_archetype("managed-hardware-service", authorization=TOKEN)
    assert view is not None
    assert factory.calls == [(VALID_HOST, 443, 1.0)]


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/tmf-api/serviceCatalogManagement/v5",
        (
            "https://a1b2c3d4.execute-api.us-east-1.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5"
        ),
        (
            "https://a1b2c3d4.execute-api.us-west-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5"
        ),
        (
            "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com:8443"
            "/tmf-api/serviceCatalogManagement/v5"
        ),
        (
            "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com:80"
            "/tmf-api/serviceCatalogManagement/v5"
        ),
        (
            "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v4"
        ),
        (
            "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5/archetype"
        ),
        (
            "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5/"
        ),
        (
            "http://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5"
        ),
        (
            "https://user:pass@a1b2c3d4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5"
        ),
        (
            "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5?x=1"
        ),
        (
            "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5#frag"
        ),
        (
            "https://A1B2C3D4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5"
        ),
        (
            "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com"
            "/tmf-api/serviceCatalogManagement/v5\n"
        ),
        "not-a-url",
        "",
    ],
)
def test_allowlist_rejects_url_outside_pinned_endpoint(url: str) -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    resolver = RecordingResolver(url)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("ship-and-bill", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.code == "503"
    assert err.reason == "UpstreamUnavailable"
    assert REGISTRY_NAME in (err.message or "")
    assert factory.calls == []
    assert resolver.calls == [PARAMETER_NAME]

    # A rejected URL is never cached: the next call resolves again.
    with pytest.raises(TmfApiError):
        client.get_archetype("ship-and-bill", authorization=TOKEN)
    assert factory.calls == []
    assert resolver.calls == [PARAMETER_NAME, PARAMETER_NAME]


@pytest.mark.parametrize(
    "resolver_value",
    [RuntimeError("ssm down"), TimeoutError(), "", "   ", None],
)
def test_ssm_failure_or_empty_value_is_503(
    resolver_value: Any,
) -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    resolver = RecordingResolver(resolver_value)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.reason == "UpstreamUnavailable"
    assert REGISTRY_NAME in (err.message or "")
    assert factory.calls == []
    assert "ssm down" not in (err.message or "")
    assert err.__cause__ is None
    if isinstance(resolver_value, Exception):
        assert err.__suppress_context__ is True
    else:
        assert err.__context__ is None


def test_missing_endpoint_parameter_env_is_503_before_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENDPOINT_PARAMETER_ENV, raising=False)
    factory = RecordingFactory(FakeConnection())
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert REGISTRY_NAME in (excinfo.value.message or "")
    assert resolver.calls == []
    assert factory.calls == []


def test_empty_endpoint_parameter_env_is_503_before_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENDPOINT_PARAMETER_ENV, "")
    factory = RecordingFactory(FakeConnection())
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert resolver.calls == []
    assert factory.calls == []


# ==========================================================================
# Read shapes: get_archetype and list_active_modifiers
# ==========================================================================


def test_get_archetype_empty_page_is_not_found() -> None:
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=b"[]"))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    assert client.get_archetype("ship-and-bill", authorization=TOKEN) is None
    assert factory.calls == [(VALID_HOST, 443, 1.0)]
    assert len(factory.connections) == 1


def test_get_archetype_picks_first_item_with_exact_code() -> None:
    body = json.dumps(
        [
            _archetype_item(
                code="other-archetype",
                ponr_milestone="Other milestone",
            ),
            _archetype_item(
                code="ship-and-bill",
                ponr_milestone="Delivery confirmed",
            ),
        ]
    ).encode()
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=body))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    view = client.get_archetype("ship-and-bill", authorization=TOKEN)
    assert view == ArchetypeView(
        code="ship-and-bill",
        status="active",
        applicable_modifiers=("siteBound", "delivery"),
        ponr_milestone="Delivery confirmed",
    )


def test_get_archetype_parses_retired_status() -> None:
    body = _archetype_page(code="legacy-dial-up", status="retired")
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=body))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    view = client.get_archetype("legacy-dial-up", authorization=TOKEN)
    assert view == ArchetypeView(
        code="legacy-dial-up",
        status="retired",
        applicable_modifiers=("siteBound", "delivery"),
        ponr_milestone="Service activated",
    )


def test_list_active_modifiers_parses_enumerated_and_integer_shapes() -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_modifier_page())
    )
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    views = client.list_active_modifiers(
        authorization=TOKEN,
        correlation_id="corr-2",
        traceparent="00-abc-def-01",
    )
    assert views == (
        ModifierView(
            code="delivery",
            status="active",
            value_type="enumerated",
            allowed_values=("onNet", "offNet"),
        ),
        ModifierView(
            code="quantitySeat",
            status="active",
            value_type="integer",
            minimum=1,
            maximum=10000,
        ),
    )
    connection = factory.connections[0]
    assert connection.requests == [
        (
            "GET",
            ("/tmf-api/serviceCatalogManagement/v5/modifier?status=active&limit=1000"),
            {
                "Authorization": TOKEN,
                "Accept": "application/json",
                "X-Correlation-Id": "corr-2",
                "traceparent": "00-abc-def-01",
            },
        )
    ]


def test_list_active_modifiers_empty_page_is_empty_tuple() -> None:
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=b"[]"))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    assert client.list_active_modifiers(authorization=TOKEN) == ()


# ==========================================================================
# Fail-closed mapping: non-200, timeout, transport, malformed, oversize
# ==========================================================================


@pytest.mark.parametrize("status", [302, 401, 403, 404, 409, 500, 503])
def test_non_200_status_is_503_naming_registry(status: int) -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=status, body=b'{"secret": "peer body"}')
    )
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("ship-and-bill", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.code == "503"
    assert err.reason == "UpstreamUnavailable"
    assert REGISTRY_NAME in (err.message or "")
    assert f"{status // 100}xx" in (err.message or "")
    assert "peer body" not in (err.message or "")
    # one attempt only: no retries and no redirect following
    assert len(factory.calls) == 1
    connection = factory.connections[0]
    assert len(connection.requests) == 1
    assert connection.closed is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"connect_error": TimeoutError()},
        {"request_error": TimeoutError()},
        {"response_error": TimeoutError()},
        {"read_error": TimeoutError()},
    ],
)
def test_timeout_is_503_naming_registry(kwargs: dict[str, Any]) -> None:
    connection = FakeConnection(status=200, body=_archetype_page(), **kwargs)
    factory = RecordingFactory(connection)
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.reason == "UpstreamUnavailable"
    assert REGISTRY_NAME in (err.message or "")
    assert "timed out" in (err.message or "")
    assert connection.closed is True


def test_transport_error_is_503_without_leaking_exception_or_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    exc = ConnectionError(f"boom Authorization: {TOKEN}")
    connection = FakeConnection(connect_error=exc)
    factory = RecordingFactory(connection)
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.reason == "UpstreamUnavailable"
    assert REGISTRY_NAME in (err.message or "")
    assert "unreachable" in (err.message or "")
    assert "boom" not in (err.message or "")
    assert TOKEN not in (err.message or "")
    assert TOKEN not in caplog.text
    assert "boom" not in caplog.text
    assert err.__cause__ is None
    assert err.__context__ is None
    assert connection.closed is True


def _malformed_archetype_bodies() -> list[bytes]:
    item = _archetype_item()
    return [
        b"not json",
        b"\xff\xfe",
        json.dumps({"not": "a list"}).encode(),
        json.dumps(["not an object"]).encode(),
        json.dumps([{k: v for k, v in item.items() if k != "code"}]).encode(),
        json.dumps([{k: v for k, v in item.items() if k != "status"}]).encode(),
        json.dumps([{**item, "status": "archived"}]).encode(),
        json.dumps([{**item, "applicableModifiers": []}]).encode(),
        json.dumps([{**item, "applicableModifiers": "install"}]).encode(),
        json.dumps([{**item, "applicableModifiers": [1]}]).encode(),
        json.dumps([{**item, "ponrMilestone": ""}]).encode(),
        json.dumps([{**item, "code": ""}]).encode(),
    ]


@pytest.mark.parametrize("body", _malformed_archetype_bodies())
def test_malformed_archetype_response_is_503_raised_from_none(body: bytes) -> None:
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=body))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.reason == "UpstreamUnavailable"
    assert "malformed" in (err.message or "")
    assert REGISTRY_NAME in (err.message or "")
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert factory.connections[0].closed is True


def _malformed_modifier_bodies() -> list[bytes]:
    enumerated = {
        "code": "delivery",
        "status": "active",
        "valueType": "enumerated",
        "allowedValues": ["onNet"],
    }
    integer = {
        "code": "quantitySeat",
        "status": "active",
        "valueType": "integer",
        "minimum": 1,
        "maximum": 10,
    }
    return [
        b"not json",
        json.dumps({"not": "a list"}).encode(),
        json.dumps([{k: v for k, v in enumerated.items() if k != "code"}]).encode(),
        json.dumps([{**enumerated, "status": "archived"}]).encode(),
        json.dumps([{**enumerated, "valueType": "bogus"}]).encode(),
        json.dumps(
            [{k: v for k, v in enumerated.items() if k != "allowedValues"}]
        ).encode(),
        json.dumps([{**enumerated, "allowedValues": []}]).encode(),
        json.dumps([{**enumerated, "allowedValues": ["onNet", 2]}]).encode(),
        json.dumps([{k: v for k, v in integer.items() if k != "maximum"}]).encode(),
        json.dumps([{**integer, "minimum": 10, "maximum": 1}]).encode(),
        json.dumps([{**integer, "minimum": True}]).encode(),
    ]


@pytest.mark.parametrize("body", _malformed_modifier_bodies())
def test_malformed_modifier_response_is_503(body: bytes) -> None:
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=body))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.list_active_modifiers(authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.reason == "UpstreamUnavailable"
    assert "malformed" in (err.message or "")
    assert REGISTRY_NAME in (err.message or "")


def test_oversize_response_is_503() -> None:
    body = b"[" + b" " * (MAX_RESPONSE_BYTES + 1) + b"]"
    connection = FakeConnection(status=200, body=body)
    factory = RecordingFactory(connection)
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.reason == "UpstreamUnavailable"
    assert "too large" in (err.message or "")
    assert REGISTRY_NAME in (err.message or "")
    assert connection.closed is True


def test_body_at_exact_cap_is_accepted() -> None:
    body = b"[" + b" " * (MAX_RESPONSE_BYTES - 2) + b"]"
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=body))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    assert client.get_archetype("ship-and-bill", authorization=TOKEN) is None


# ==========================================================================
# Input validation: code pattern, header sanitisation, logging
# ==========================================================================


@pytest.mark.parametrize(
    "code",
    [
        "Managed-Hardware-Service",
        "managed_hardware",
        "1leading",
        "a" * 65,
        "",
        "-abc",
        "ship and bill",
        "ship/bill",
        "ship?x=1",
    ],
)
def test_invalid_archetype_code_is_400_before_resolving_or_calling(code: str) -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype(code, authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.VALIDATION
    assert err.code == "400"
    assert err.reason == "InvalidInput"
    assert "archetype" in (err.message or "")
    assert resolver.calls == []
    assert factory.calls == []


def test_valid_code_at_max_length_is_accepted() -> None:
    code = "a" * 64
    body = json.dumps(
        [_archetype_item(code=code, applicable_modifiers=("install",))]
    ).encode()
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=body))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    view = client.get_archetype(code, authorization=TOKEN)
    assert view is not None
    assert view.code == code
    assert factory.connections[0].requests[0][1] == (
        f"/tmf-api/serviceCatalogManagement/v5/archetype?code={code}&limit=1"
    )


@pytest.mark.parametrize(
    "headers_kwargs",
    [
        {"authorization": "Bearer a\r\nX-Injected: 1"},
        {"authorization": "Bearer a\nX-Injected: 1"},
        {"authorization": "Bearer a\x00b"},
        {"correlation_id": "corr\r\nX-Injected: 1"},
        {"traceparent": "00-abc\ndef-01"},
    ],
)
def test_bad_header_is_503_before_any_outbound_request(
    headers_kwargs: dict[str, str],
) -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    kwargs: dict[str, Any] = {"authorization": TOKEN, **headers_kwargs}
    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", **kwargs)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.reason == "UpstreamUnavailable"
    assert "invalid request header" in (err.message or "")
    assert factory.calls == []


def test_token_is_never_logged_or_echoed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    factory = RecordingFactory(lambda: FakeConnection(status=200, body=b"not json"))
    resolver = RecordingResolver(VALID_URL)
    client = _client(resolver, factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    assert TOKEN not in caplog.text
    assert TOKEN not in (excinfo.value.message or "")
    assert "Authorization" not in caplog.text


# ==========================================================================
# Production SSM resolver (get_parameter, WithDecryption=False)
# ==========================================================================


class FakeSSM:
    def __init__(
        self,
        response: Any = None,
        raises: Exception | None = None,
    ) -> None:
        self.response = response
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get_parameter(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return self.response


def test_default_resolver_calls_get_parameter_without_decryption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import boto3

    created: list[tuple[str, dict[str, Any]]] = []
    ssm = FakeSSM({"Parameter": {"Value": VALID_URL}})

    def fake_client(service: str, **kwargs: Any) -> Any:
        created.append((service, kwargs))
        return ssm

    monkeypatch.setattr(boto3, "client", fake_client)
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    client = ServiceCatalogClient(connection_factory=factory)

    view = client.get_archetype("managed-hardware-service", authorization=TOKEN)

    assert view is not None
    assert created == [("ssm", {"region_name": "us-east-2"})]
    assert ssm.calls == [{"Name": PARAMETER_NAME, "WithDecryption": False}]
    assert factory.calls == [(VALID_HOST, 443, 1.0)]


@pytest.mark.parametrize(
    "response",
    [{"Parameter": {}}, {}, {"Parameter": "nope"}, {"Parameter": {"Value": 7}}],
)
def test_default_resolver_missing_value_is_503(
    monkeypatch: pytest.MonkeyPatch, response: Any
) -> None:
    import boto3

    ssm = FakeSSM(response)
    monkeypatch.setattr(boto3, "client", lambda *a, **k: ssm)
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    client = ServiceCatalogClient(connection_factory=factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.reason == "UpstreamUnavailable"
    assert REGISTRY_NAME in (err.message or "")
    assert factory.calls == []


def test_default_resolver_ssm_error_is_503_without_exception_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import boto3

    ssm = FakeSSM(raises=RuntimeError("ParameterNotFound: /galaxy/dev/..."))
    monkeypatch.setattr(boto3, "client", lambda *a, **k: ssm)
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    client = ServiceCatalogClient(connection_factory=factory)

    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("managed-hardware-service", authorization=TOKEN)

    err = excinfo.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert REGISTRY_NAME in (err.message or "")
    assert "ParameterNotFound" not in (err.message or "")
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert factory.calls == []


# ==========================================================================
# Constants and deps seam wiring
# ==========================================================================


def test_client_constants_match_design() -> None:
    assert ENDPOINT_PARAMETER_ENV == "GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER"
    assert MAX_RESPONSE_BYTES == 1024 * 1024
    assert service_catalog_client.CONNECT_TIMEOUT_S == 1.0
    assert service_catalog_client.TOTAL_TIMEOUT_S == 10.0


def test_deps_service_catalog_client_get_set_reset() -> None:
    deps.reset()
    default = deps.get_service_catalog_client()
    assert isinstance(default, ServiceCatalogClient)
    assert deps.get_service_catalog_client() is default

    fake = object()
    deps.set_service_catalog_client(fake)  # type: ignore[arg-type]
    assert deps.get_service_catalog_client() is fake

    deps.set_service_catalog_client(None)
    assert isinstance(deps.get_service_catalog_client(), ServiceCatalogClient)
    deps.reset()


def test_deps_reset_clears_the_resolved_endpoint_cache() -> None:
    factory = RecordingFactory(
        lambda: FakeConnection(status=200, body=_archetype_page())
    )
    resolver_a = RecordingResolver(VALID_URL)
    client_a = _client(resolver_a, factory)
    client_a.get_archetype("managed-hardware-service", authorization=TOKEN)
    assert resolver_a.calls == [PARAMETER_NAME]

    # The validated endpoint is cached for the execution environment.
    resolver_b = RecordingResolver(VALID_URL)
    client_b = _client(resolver_b, factory)
    client_b.get_archetype("managed-hardware-service", authorization=TOKEN)
    assert resolver_b.calls == []

    # deps.reset() clears the execution-environment cache.
    deps.reset()
    resolver_c = RecordingResolver(VALID_URL)
    client_c = _client(resolver_c, factory)
    client_c.get_archetype("managed-hardware-service", authorization=TOKEN)
    assert resolver_c.calls == [PARAMETER_NAME]
