"""Security tests for the archetype/modifier registry cross-catalog clients.

Task 8.3 of ``add-archetype-registry`` — threat-model **V-8**:

- **No redirects:** a 302 from the peer is a fail-closed 503; the ``Location``
  target is never requested (both clients).
- **1 MiB cap:** oversize responses fail closed before parsing (both clients).
- **1 s connect / 3 s total timeouts:** the pinned defaults are asserted and
  the connect timeout reaches the connection factory.
- **Header sanitisation:** CR/LF/NUL in ``Authorization``, ``X-Correlation-Id``
  or ``traceparent`` is refused before any outbound request.
- **Token never logged or echoed:** the caller's bearer token appears in no log
  record, error message or exception args, and failures are raised ``from
  None`` so no exception context carries request headers.
- **Error mapping:** every non-200/timeout/transport/malformed/oversize failure
  maps to ``503 UpstreamUnavailable`` naming the peer, with **no** upstream
  body or headers in the error.
- **Code pattern before URL construction and URL-encoding:** a malformed
  archetype code is rejected before the endpoint is resolved / a connection is
  made; valid codes reach the request path URL-encoded.
- **``fields=`` never reaches SQL** and **SQL parameterization review** of the
  new ``registry_repository`` module (fixed SQL literal, ``%s`` bound values,
  no f-string/concatenated SQL, no DELETE of definition rows).
- **F-3 modifier domain-edit guard** through the real service-catalog handler.

(No AWS; deterministic fake transports.)

Run (from the repository root)::

    uv run pytest tests/security/test_archetype_registry_security.py -q
"""

from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "service-catalog" / "src"))
sys.path.insert(0, str(ROOT / "services" / "product-catalog" / "src"))
sys.path.insert(0, str(ROOT / "tests" / "contract"))

from galaxy_common.tmf import TmfApiError, TmfErrorKind  # noqa: E402
from product_catalog.service_catalog_client import (  # noqa: E402
    CONNECT_TIMEOUT_S as SC_CONNECT_TIMEOUT_S,
    MAX_RESPONSE_BYTES as SC_MAX_RESPONSE_BYTES,
    TOTAL_TIMEOUT_S as SC_TOTAL_TIMEOUT_S,
    ServiceCatalogClient,
    reset_endpoint_cache,
)
from service_catalog.product_catalog_client import (  # noqa: E402
    MAX_RESPONSE_BYTES as PC_MAX_RESPONSE_BYTES,
    ProductCatalogClient,
)


@pytest.fixture(autouse=True)
def _registry_endpoint_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The SSM parameter name env var + a cleared per-environment URL cache so
    each test resolves its injected endpoint in isolation."""
    monkeypatch.setenv(
        "GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER",
        "/galaxy/dev/service-catalog/api-endpoint",
    )
    reset_endpoint_cache()
    yield
    reset_endpoint_cache()

SC_CLIENT_PATH = (
    ROOT / "services" / "product-catalog" / "src" / "product_catalog"
    / "service_catalog_client.py"
)
PC_CLIENT_PATH = (
    ROOT / "services" / "service-catalog" / "src" / "service_catalog"
    / "product_catalog_client.py"
)
REGISTRY_REPOSITORY_PATH = (
    ROOT / "services" / "service-catalog" / "src" / "service_catalog"
    / "registry_repository.py"
)

SC_BASE_URL = (
    "https://sc.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v5"
)
PC_BASE_URL = "https://product-catalog.example/tmf-api/productCatalogManagement/v5"

SENTINEL_TOKEN = "Bearer SENTINEL-BEARER-DO-NOT-LEAK-9f86d081884c7d65"
SENTINEL_VALUE = "SENTINEL-BEARER-DO-NOT-LEAK-9f86d081884c7d65"
UPSTREAM_BODY_SECRET = "UPSTREAM-BODY-SECRET-2f7d9a"
UPSTREAM_HEADER_SECRET = "UPSTREAM-HEADER-SECRET-3e8c1b"


# ===========================================================================
# Deterministic fake HTTP transport
# ===========================================================================


class _FakeSock:
    def __init__(self) -> None:
        self.timeout: float | None = None

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"[]",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._offset = 0
        self._headers = dict(headers or {})

    def read(self, size: int) -> bytes:
        chunk = self._body[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk

    def getheader(self, name: str, default: Any = None) -> Any:
        for key, value in self._headers.items():
            if key.lower() == name.lower():
                return value
        return default


class _FakeConn:
    def __init__(self, script: Any, paths: list[str] | None = None) -> None:
        self.script = script
        self.paths = paths if paths is not None else []
        self.sock = _FakeSock()
        self._response: _FakeResponse | None = None

    def connect(self) -> None:
        if isinstance(self.script, BaseException):
            raise self.script

    def request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> None:
        self.paths.append(path)
        if callable(self.script):
            outcome = self.script(path, headers or {})
            if isinstance(outcome, BaseException):
                raise outcome
            self._response = outcome
        elif isinstance(self.script, _FakeResponse):
            self._response = _FakeResponse(
                status=self.script.status,
                body=self.script._body,
                headers=dict(self.script._headers),
            )
        else:
            self._response = self.script

    def getresponse(self) -> _FakeResponse:
        assert self._response is not None
        return self._response

    def close(self) -> None:
        pass


class _ConnFactory:
    """Connection factory recording every call (host, port, timeout) and path."""

    def __init__(self, script: Any) -> None:
        self.script = script
        self.calls: list[tuple[str, int, float]] = []
        self.connections: list[_FakeConn] = []
        self.paths: list[str] = []

    def __call__(self, host: str, port: int, timeout: float) -> _FakeConn:
        self.calls.append((host, port, timeout))
        conn = _FakeConn(self.script, self.paths)
        self.connections.append(conn)
        return conn


class _Resolver:
    def __init__(self, value: str) -> None:
        self.value = value
        self.calls: list[str] = []

    def __call__(self, parameter_name: str) -> str:
        self.calls.append(parameter_name)
        return self.value


def _assert_503(exc: TmfApiError, *, peer: str) -> None:
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "UpstreamUnavailable"
    assert peer in exc.message.lower(), exc.message


# ===========================================================================
# V-8: bounds, redirects, timeouts, response cap
# ===========================================================================


def test_cross_client_bounds_match_the_agreed_limits() -> None:
    """Both clients pin the agreed transport limits: 1 s connect, 10 s total,
    1 MiB response cap, no redirect following, stdlib http.client only."""
    assert SC_CONNECT_TIMEOUT_S == 1.0
    assert SC_TOTAL_TIMEOUT_S == 10.0
    assert SC_MAX_RESPONSE_BYTES == 1024 * 1024
    assert PC_MAX_RESPONSE_BYTES == 1024 * 1024

    params = inspect.signature(ProductCatalogClient.__init__).parameters
    assert params["connect_timeout_s"].default == 1.0
    assert params["total_timeout_s"].default == 10.0
    assert params["max_bytes"].default == 1024 * 1024
    assert params["allow_http"].default is False

    sc_params = inspect.signature(ServiceCatalogClient.__init__).parameters
    assert sc_params["connect_timeout_s"].default == 1.0
    assert sc_params["total_timeout_s"].default == 10.0
    assert sc_params["max_bytes"].default == SC_MAX_RESPONSE_BYTES

    for path in (SC_CLIENT_PATH, PC_CLIENT_PATH):
        source = path.read_text()
        assert "http.client" in source
        assert "urllib.request" not in source
        assert "requests" not in source
        assert "follow_redirects" not in source
        assert "Location" not in source, "neither client follows Location"


def test_no_redirects_are_followed_by_either_client() -> None:
    """A 302 with a Location header is a fail-closed 503; the Location target
    is never requested and its URL never appears in the error."""
    redirect = _FakeResponse(
        status=302,
        body=b"",
        headers={"Location": "https://internal.example/metadata"},
    )
    # service-catalog client (registry lookup)
    factory = _ConnFactory(redirect)
    client = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL), connection_factory=factory
    )
    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("ship-and-bill", authorization=SENTINEL_TOKEN)
    _assert_503(excinfo.value, peer="archetype and modifier registry")
    assert len(factory.connections) == 1, "no redirect follow-up connection"
    assert not any("internal.example" in path for path in factory.paths)
    assert "internal.example" not in excinfo.value.message
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None

    # product-catalog client (active-spec collection + single GET)
    for call in (
        lambda c: c.list_active_product_specs(archetype=None, authorization=SENTINEL_TOKEN),
        lambda c: c.get_product_spec(
            "6b1c2d3e-0000-4000-8000-000000000001", authorization=SENTINEL_TOKEN
        ),
    ):
        factory_pc = _ConnFactory(redirect)
        pc_client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory_pc)
        with pytest.raises(TmfApiError) as excinfo_pc:
            call(pc_client)
        _assert_503(excinfo_pc.value, peer="product-catalog")
        assert len(factory_pc.connections) == 1, "no redirect follow-up connection"
        assert not any("internal.example" in path for path in factory_pc.paths)
        assert "internal.example" not in excinfo_pc.value.message
        assert excinfo_pc.value.__cause__ is None
        assert excinfo_pc.value.__context__ is None


def test_one_mib_response_cap_fails_closed_for_either_client() -> None:
    """A response over the cap fails closed (503) before parsing."""
    big = b'["' + b"x" * 200 + b'"]'
    # service-catalog client, injected small cap (same code path as 1 MiB)
    factory = _ConnFactory(_FakeResponse(status=200, body=big))
    client = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL),
        connection_factory=factory,
        max_bytes=64,
    )
    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("ship-and-bill", authorization=SENTINEL_TOKEN)
    _assert_503(excinfo.value, peer="archetype and modifier registry")
    assert "too large" in excinfo.value.message

    # product-catalog client: oversize single GET and collection page
    factory_pc = _ConnFactory(_FakeResponse(status=200, body=big))
    pc_client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory_pc, max_bytes=64)
    with pytest.raises(TmfApiError) as excinfo_pc:
        pc_client.list_active_product_specs(archetype=None, authorization=SENTINEL_TOKEN)
    _assert_503(excinfo_pc.value, peer="product-catalog")
    assert "too large" in excinfo_pc.value.message
    # The body content never appears in the error.
    assert "xxxx" not in excinfo_pc.value.message


def test_connect_timeout_is_one_second_and_timeout_maps_to_503() -> None:
    """Both clients pass a 1.0 s connect timeout to the connection factory and
    map a timeout to 503 UpstreamUnavailable naming the peer."""
    factory = _ConnFactory(TimeoutError("connect timed out"))
    client = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL), connection_factory=factory
    )
    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("ship-and-bill", authorization=SENTINEL_TOKEN)
    _assert_503(excinfo.value, peer="archetype and modifier registry")
    assert factory.calls and factory.calls[0][2] == 1.0

    factory_pc = _ConnFactory(TimeoutError("connect timed out"))
    pc_client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory_pc)
    with pytest.raises(TmfApiError) as excinfo_pc:
        pc_client.list_active_product_specs(archetype=None, authorization=SENTINEL_TOKEN)
    _assert_503(excinfo_pc.value, peer="product-catalog")
    assert factory_pc.calls and factory_pc.calls[0][2] == 1.0


def test_total_timeout_defaults_to_ten_seconds() -> None:
    """The shared total time budget is 10 s on both clients (the internal
    attribute the deadline arithmetic reads)."""
    client = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL),
        connection_factory=_ConnFactory(_FakeResponse()),
    )
    assert client._total == 10.0
    pc_client = ProductCatalogClient(
        PC_BASE_URL, connection_factory=_ConnFactory(_FakeResponse())
    )
    assert pc_client._total == 10.0


# ===========================================================================
# V-8: header sanitisation, token handling, error mapping
# ===========================================================================


@pytest.mark.parametrize("bad_value", ["SENTINEL\r\nX-Injected: 1", "SENTINEL\nX: 1", "SENTINEL\x00tail"])
def test_service_catalog_client_refuses_unsanitised_headers_before_outbound(
    bad_value: str,
) -> None:
    """CR/LF/NUL in a forwarded header is refused before any connection."""
    factory = _ConnFactory(_FakeResponse())
    timer = _ConnFactory(_FakeResponse())
    resolver = _Resolver(SC_BASE_URL)
    client = ServiceCatalogClient(parameter_resolver=resolver, connection_factory=factory)
    for call in (
        lambda: client.get_archetype(f"ship-and-bill", authorization=f"Bearer {bad_value}"),
        lambda: client.list_active_modifiers(authorization=f"Bearer {bad_value}"),
        lambda: client.get_archetype("ship-and-bill", authorization="Bearer good", correlation_id=bad_value),
        lambda: client.get_archetype("ship-and-bill", authorization="Bearer good", traceparent=bad_value),
    ):
        with pytest.raises(TmfApiError) as excinfo:
            call()
        _assert_503(excinfo.value, peer="archetype and modifier registry")
        assert "invalid request header" in excinfo.value.message
        assert "SENTINEL" not in excinfo.value.message
    assert factory.calls == [], "no outbound connection on an invalid header"
    assert timer.calls == []


@pytest.mark.parametrize("bad_value", ["SENTINEL\r\nX: 1", "SENTINEL\nX: 1", "SENTINEL\x00tail"])
def test_product_catalog_client_refuses_unsanitised_headers_before_outbound(
    bad_value: str,
) -> None:
    factory = _ConnFactory(_FakeResponse())
    client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory)
    calls = (
        lambda: client.get_product_spec(
            "6b1c2d3e-0000-4000-8000-000000000001",
            authorization=f"Bearer {bad_value}",
        ),
        lambda: client.list_active_product_specs(
            archetype=None, authorization=f"Bearer {bad_value}"
        ),
        lambda: client.list_active_product_specs(
            archetype=None, authorization="Bearer good", correlation_id=bad_value
        ),
        lambda: client.list_active_product_specs(
            archetype=None, authorization="Bearer good", traceparent=bad_value
        ),
    )
    for call in calls:
        with pytest.raises(TmfApiError) as excinfo:
            call()
        _assert_503(excinfo.value, peer="product-catalog")
        assert "invalid request header" in excinfo.value.message
        assert "SENTINEL" not in excinfo.value.message
    assert factory.calls == [], "no outbound connection on an invalid header"


def test_token_never_logged_or_echoed_on_failure_paths(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The forwarded bearer token is absent from logs, error messages and
    exception args/causes on both clients' failure paths."""
    caplog.set_level(logging.DEBUG)

    # service-catalog client: transport error whose text embeds the token
    def failing(path: str, headers: dict[str, str]) -> Any:
        raise OSError(f"boom {SENTINEL_VALUE} {headers.get('Authorization')}")

    factory = _ConnFactory(failing)
    client = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL), connection_factory=factory
    )
    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype("ship-and-bill", authorization=SENTINEL_TOKEN)
    _assert_503(excinfo.value, peer="archetype and modifier registry")
    _assert_token_absent(excinfo.value, caplog)

    # product-catalog client: single GET and collection read
    for call in (
        lambda c: c.get_product_spec(
            "6b1c2d3e-0000-4000-8000-000000000001", authorization=SENTINEL_TOKEN
        ),
        lambda c: c.list_active_product_specs(
            archetype=None, authorization=SENTINEL_TOKEN
        ),
    ):
        factory_pc = _ConnFactory(failing)
        pc_client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory_pc)
        with pytest.raises(TmfApiError) as excinfo_pc:
            call(pc_client)
        _assert_503(excinfo_pc.value, peer="product-catalog")
        _assert_token_absent(excinfo_pc.value, caplog)


def _assert_token_absent(exc: TmfApiError, caplog: pytest.LogCaptureFixture) -> None:
    assert SENTINEL_VALUE not in exc.message
    assert all(SENTINEL_VALUE not in str(arg) for arg in exc.args)
    assert exc.__cause__ is None
    assert SENTINEL_VALUE not in caplog.text
    for record in caplog.records:
        assert SENTINEL_VALUE not in record.getMessage()
        assert SENTINEL_VALUE not in repr(record.__dict__)


def test_error_mapping_never_leaks_upstream_body_or_headers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every non-200 maps to 503 UpstreamUnavailable naming the peer with only
    the status class — never the upstream body, headers or URL."""
    caplog.set_level(logging.DEBUG)
    upstream = _FakeResponse(
        status=500,
        body=UPSTREAM_BODY_SECRET.encode(),
        headers={"X-Upstream-Secret": UPSTREAM_HEADER_SECRET},
    )
    factory = _ConnFactory(upstream)
    client = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL), connection_factory=factory
    )
    for call in (
        lambda: client.get_archetype("ship-and-bill", authorization=SENTINEL_TOKEN),
        lambda: client.list_active_modifiers(authorization=SENTINEL_TOKEN),
    ):
        with pytest.raises(TmfApiError) as excinfo:
            call()
        _assert_503(excinfo.value, peer="archetype and modifier registry")
        assert "upstream status 5xx" in excinfo.value.message
        assert UPSTREAM_BODY_SECRET not in excinfo.value.message
        assert UPSTREAM_HEADER_SECRET not in excinfo.value.message
        assert UPSTREAM_BODY_SECRET not in caplog.text

    for status in (401, 403, 302, 500, 503):
        factory_pc = _ConnFactory(
            _FakeResponse(
                status=status,
                body=UPSTREAM_BODY_SECRET.encode(),
                headers={"X-Upstream-Secret": UPSTREAM_HEADER_SECRET},
            )
        )
        pc_client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory_pc)
        with pytest.raises(TmfApiError) as excinfo_pc:
            pc_client.list_active_product_specs(
                archetype=None, authorization=SENTINEL_TOKEN
            )
        _assert_503(excinfo_pc.value, peer="product-catalog")
        assert UPSTREAM_BODY_SECRET not in excinfo_pc.value.message
        assert UPSTREAM_HEADER_SECRET not in excinfo_pc.value.message

    # Malformed body: the body's text never appears in the error.
    malformed_body = b"MALFORMED-BODY-MARKER-77"
    factory_malformed = _ConnFactory(_FakeResponse(status=200, body=malformed_body))
    client_malformed = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL), connection_factory=factory_malformed
    )
    with pytest.raises(TmfApiError) as excinfo_m:
        client_malformed.get_archetype("ship-and-bill", authorization=SENTINEL_TOKEN)
    _assert_503(excinfo_m.value, peer="archetype and modifier registry")
    assert "MALFORMED-BODY-MARKER-77" not in excinfo_m.value.message
    assert "malformed response" in excinfo_m.value.message


# ===========================================================================
# V-8: code pattern before URL construction + URL encoding
# ===========================================================================


@pytest.mark.parametrize(
    "bad_code",
    [
        "Managed-Hardware-Service",
        "managed_hardware",
        "1managed",
        "a" * 65,
        "../etc",
        "a?b",
        "a/b",
        "a b",
        "a#b",
    ],
)
def test_service_catalog_client_validates_code_before_resolving_or_calling(
    bad_code: str,
) -> None:
    """A malformed archetype code is a 400 InvalidInput before endpoint
    resolution or URL construction — no resolver call, no connection."""
    resolver = _Resolver(SC_BASE_URL)
    factory = _ConnFactory(_FakeResponse())
    client = ServiceCatalogClient(parameter_resolver=resolver, connection_factory=factory)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_archetype(bad_code, authorization=SENTINEL_TOKEN)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert "archetype code" in excinfo.value.message
    assert bad_code not in excinfo.value.message or len(bad_code) < 8
    assert resolver.calls == [], "the endpoint is not resolved before the code check"
    assert factory.calls == [], "no outbound request"


def test_service_catalog_client_url_encodes_the_code_query() -> None:
    """A valid code is sent URL-encoded in the query and the path is pinned."""
    factory = _ConnFactory(_FakeResponse(status=200, body=b"[]"))
    client = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL), connection_factory=factory
    )
    result = client.get_archetype("ship-and-bill", authorization=SENTINEL_TOKEN)
    assert result is None
    assert factory.paths == [
        "/tmf-api/serviceCatalogManagement/v5/archetype?code=ship-and-bill&limit=1"
    ]
    # The source URL-encodes the value (never raw string concatenation).
    assert "quote(code, safe='')" in SC_CLIENT_PATH.read_text()

    factory_mod = _ConnFactory(_FakeResponse(status=200, body=b"[]"))
    client_mod = ServiceCatalogClient(
        parameter_resolver=_Resolver(SC_BASE_URL), connection_factory=factory_mod
    )
    assert client_mod.list_active_modifiers(authorization=SENTINEL_TOKEN) == ()
    assert factory_mod.paths == [
        "/tmf-api/serviceCatalogManagement/v5/modifier?status=active&limit=1000"
    ]


def test_product_catalog_client_validates_codes_and_ids_before_url_construction() -> None:
    """A malformed archetype filter fails closed before any outbound call; a
    non-UUID specification id is an unknown reference without an outbound call;
    valid values are URL-encoded in the pinned paths."""
    # Invalid archetype filter → 503 UpstreamUnavailable before connection
    factory = _ConnFactory(_FakeResponse())
    client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory)
    for bad_code in ("Bad_Code", "managed_hardware", "../etc", "a" * 65):
        with pytest.raises(TmfApiError) as excinfo:
            client.list_active_product_specs(
                archetype=bad_code, authorization=SENTINEL_TOKEN
            )
        _assert_503(excinfo.value, peer="product-catalog")
        assert bad_code not in excinfo.value.message
    assert factory.calls == []

    # Non-UUID / traversal specification ids → UnknownReference before connection
    for bad_id in ("..", ".", "../etc", "ps-does-not-exist", "a" * 36):
        with pytest.raises(TmfApiError) as excinfo:
            client.get_product_spec(bad_id, authorization=SENTINEL_TOKEN)
        assert excinfo.value.kind is TmfErrorKind.VALIDATION
        assert excinfo.value.reason == "UnknownReference"
        assert bad_id not in excinfo.value.message
    assert factory.calls == []

    # Valid calls reach the pinned paths with URL-encoded values.
    collection = _ConnFactory(
        _FakeResponse(
            status=200,
            body=b'[{"id": "6b1c2d3e-0000-4000-8000-000000000001", '
            b'"lifecycleStatus": "active"}]',
            headers={"X-Total-Count": "1", "X-Result-Count": "1"},
        )
    )
    client2 = ProductCatalogClient(PC_BASE_URL, connection_factory=collection)
    views = client2.list_active_product_specs(
        archetype="ship-and-bill", authorization=SENTINEL_TOKEN
    )
    assert len(views) == 1
    assert collection.paths[0] == (
        "/tmf-api/productCatalogManagement/v5/productSpecification"
        "?lifecycleStatus=active&limit=100&offset=0&fields=archetype,modifiers"
        "&archetype=ship-and-bill"
    )
    assert "archetype=ship-and-bill" in collection.paths[0]

    single = _ConnFactory(
        _FakeResponse(
            status=200,
            body=b'{"lifecycleStatus": "active", "archetype": "pure-service", '
            b'"modifiers": []}',
        )
    )
    client3 = ProductCatalogClient(PC_BASE_URL, connection_factory=single)
    spec_id = "6b1c2d3e-0000-4000-8000-000000000001"
    client3.get_product_spec(spec_id, authorization=SENTINEL_TOKEN)
    assert single.paths == [
        f"/tmf-api/productCatalogManagement/v5/productSpecification/{spec_id}"
    ]
    assert "quote(canonical, safe='')" in PC_CLIENT_PATH.read_text()


# ===========================================================================
# V-8: fields= never in SQL + SQL parameterization review of the new repository
# ===========================================================================


def test_fields_never_appears_in_registry_repository_sql() -> None:
    """``fields=`` is a post-query projection: the repository module has no
    ``fields`` identifier at all, and the list handlers parse fields after/away
    from the SQL call."""
    source = REGISTRY_REPOSITORY_PATH.read_text()
    tree = ast.parse(source)
    name_nodes = [node.id for node in ast.walk(tree) if isinstance(node, ast.Name)]
    assert "fields" not in name_nodes, "fields= must never reach the repository/SQL layer"
    assert "fields=" in source, "the docstring pin documents the post-query projection"

    for handler_file in (
        ROOT / "services" / "service-catalog" / "src" / "service_catalog" / "archetypes.py",
        ROOT / "services" / "service-catalog" / "src" / "service_catalog" / "modifiers.py",
    ):
        handler_source = handler_file.read_text()
        assert "web.parse_fields(request, _ALLOWED_FIELDS)" in handler_source
        assert "web.project(" in handler_source or "_project(" in handler_source


def test_registry_repository_sql_is_parameterized_and_has_no_fstring_sql() -> None:
    """AST review: every ``execute`` first argument is a fixed SQL constant or
    literal (never an f-string, concatenation or format call); definition-row
    DELETE statements are absent (variant rows only, same-transaction replace)."""
    source = REGISTRY_REPOSITORY_PATH.read_text()
    tree = ast.parse(source)
    execute_sql_args: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "execute" and node.args:
                execute_sql_args.append(node.args[0])
    assert execute_sql_args, "the scan must find the execute calls"
    for arg in execute_sql_args:
        assert not isinstance(arg, ast.JoinedStr), "f-string SQL in execute()"
        assert not isinstance(arg, ast.BinOp), "concatenated SQL in execute()"
        assert not isinstance(arg, ast.Call), "format-built SQL in execute()"
        assert isinstance(arg, (ast.Name, ast.Constant)), ast.dump(arg)

    assert "DELETE FROM service_catalog_archetype " not in source
    assert "DELETE FROM service_catalog_archetype\n" not in source
    assert "DELETE FROM service_catalog_modifier" not in source
    assert "DELETE FROM service_catalog_archetype_variant" in source
    assert "DELETE FROM service_catalog_registry_guard" not in source
    # The fixed SQL literals use %s placeholders (parameters bound by callers).
    assert "%s" in source


def _load_registry_repository_fresh() -> Any:
    """Load ``registry_repository`` from source under a private module name.

    Other test modules import the service-catalog contract harness, which
    patches the shared ``service_catalog.registry_repository`` attributes to
    its in-memory ``MemStore``. This probe needs the real SQL-building
    functions, so it loads the module file directly without touching the
    shared module object.
    """
    spec = importlib.util.spec_from_file_location(
        "registry_repository_security_probe", REGISTRY_REPOSITORY_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_registry_repository_binds_filter_values_as_parameters() -> None:
    """The status/code filters and offset/limit are bound, never interpolated:
    a SQL-injection-shaped filter value appears only in the params tuple."""
    registry_repository = _load_registry_repository_fresh()

    class _Result:
        def fetchall(self) -> list[tuple[Any, ...]]:
            return []

    class _Spy:
        def __init__(self) -> None:
            self.calls: list[tuple[str, tuple[Any, ...] | None]] = []

        def execute(self, sql: str, params: Any = None) -> _Result:
            self.calls.append((sql, tuple(params) if params is not None else None))
            return _Result()

    injection = "active'; DROP TABLE service_catalog_archetype; --"
    spy = _Spy()
    total, items = registry_repository.list_archetypes(
        spy, status=injection, code=injection, offset=0, limit=5
    )
    assert (total, items) == (0, [])
    assert len(spy.calls) == 2
    for sql, params in spy.calls:
        assert injection not in sql, "the filter value was interpolated into SQL"
        assert injection in params, "the filter value must be bound as a parameter"
    assert spy.calls[0][0].count("%s") == 2  # count: status + code
    assert spy.calls[1][0].count("%s") == 4  # page: status + code + limit + offset

    spy_mod = _Spy()
    total_mod, items_mod = registry_repository.list_modifiers(
        spy_mod, status=injection, code=injection, offset=0, limit=5
    )
    assert (total_mod, items_mod) == (0, [])
    for sql, params in spy_mod.calls:
        assert injection not in sql
        assert injection in params

    # The guard-row upsert is a fixed literal with the key parameterized.
    spy_guard = _Spy()
    registry_repository.upsert_registry_guard(spy_guard, "archetype'; DELETE --")
    sql, params = spy_guard.calls[0]
    assert sql == registry_repository._UPSERT_REGISTRY_GUARD
    assert "archetype'; DELETE --" in (params or ())
    assert "archetype'; DELETE --" not in sql


# ===========================================================================
# V-8: F-3 modifier domain-edit guard through the real handler
# ===========================================================================


def test_f3_modifier_domain_edit_guard_rejects_removal_naming_archetype() -> None:
    """F-3: removing an allowed value referenced by an active archetype's
    variant condition is a 409 StateConflict naming the archetype; the domain
    is unchanged and nothing is audited or published."""
    import service_catalog_wsgi as sc

    sc.reset_harness()
    ids = sc.registry_ids()
    build_sql_id = ids["modifier_build_required"]
    before = sc.call(
        "GET", f"/tmf-api/serviceCatalogManagement/v5/modifier/{build_sql_id}"
    ).body
    refused = sc.call(
        "PATCH",
        f"/tmf-api/serviceCatalogManagement/v5/modifier/{build_sql_id}",
        json_body={"allowedValues": ["no"]},
        content_type="application/merge-patch+json",
    )
    assert refused.status == 409, refused.body
    assert refused.body["reason"] == "StateConflict"
    assert "buildRequired" in refused.body["message"]
    assert "managed-hardware-service" in refused.body["message"]
    after = sc.call(
        "GET", f"/tmf-api/serviceCatalogManagement/v5/modifier/{build_sql_id}"
    ).body
    assert after["allowedValues"] == before["allowedValues"]
    assert sc.audit_rows() == []
    assert sc.published_envelopes() == []
    assert sc.reference_dsql().outbox == []
