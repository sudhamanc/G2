"""ProductCatalogClient (task 3.9): HTTP-level behavior and TM-SC-3 token redaction."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from service_catalog.product_catalog_client import ProductCatalogClient

SENTINEL = "SENTINEL-TOKEN-4f9a1c7e-do-not-leak"
AUTH = f"Bearer {SENTINEL}"
PSV = str(uuid.uuid4())
LINKED = str(uuid.uuid4())
GOOD: dict[str, Any] = {
    "id": PSV,
    "lifecycleStatus": "active",
    "characteristics": [{"name": "bandwidthMbps", "valueType": "integer"}],
    "serviceLinks": [
        {"id": "l1", "serviceSpecification": {"id": LINKED.upper()}, "role": "CFS"},
        {
            "id": "l2",
            "serviceSpecification": {"id": LINKED},
            "role": "CFS",
        },  # duplicate link
        {
            "id": "l3",
            "serviceSpecification": {"href": "http://x/y"},
            "role": "RFS",
        },  # href only
    ],
}
DECLARED: dict[str, Any] = {
    **GOOD,
    "archetype": "managed-hardware-service",
    "modifiers": [
        {"modifier": "siteBound", "value": "yes"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
    ],
}
PARTIAL_DECLARATION: dict[str, Any] = {
    **GOOD,
    "archetype": "",
    "modifiers": [
        {"modifier": "install"},
        {"unrecognized": "entry"},
        "junk",
        {"modifier": "seatCount", "value": 7, "minimum": "one"},
    ],
}


class _Handler(BaseHTTPRequestHandler):
    mode = "ok"
    requests: ClassVar[list[tuple[str, dict[str, str]]]] = []

    def do_GET(self) -> None:
        type(self).requests.append(
            (self.path, {k.lower(): v for k, v in self.headers.items()})
        )
        mode = type(self).mode
        if mode == "slow":
            time.sleep(1.0)
        if mode in ("404", "500", "401", "403", "302", "301"):
            self.send_response(int(mode))
            if mode in ("302", "301"):
                self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "huge":
            body = b'{"pad":"' + b"x" * (2 * 1024 * 1024) + b'"}'
        elif mode == "garbage":
            body = b"<html>not json"
        elif mode == "wrong-shape":
            body = json.dumps({"id": PSV}).encode()
        elif mode == "bad-state":
            body = json.dumps({**GOOD, "lifecycleStatus": "weird"}).encode()
        elif mode == "list":
            body = b"[]"
        elif mode == "bad-link":
            body = json.dumps({**GOOD, "serviceLinks": [{"role": "XXX"}]}).encode()
        elif mode == "declared":
            body = json.dumps(DECLARED).encode()
        elif mode == "partial-declaration":
            body = json.dumps(PARTIAL_DECLARATION).encode()
        else:
            body = json.dumps(GOOD).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # silence
        pass


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    _Handler.mode = "ok"
    _Handler.requests = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def client(server: ThreadingHTTPServer, **kw: Any) -> ProductCatalogClient:
    base = f"http://127.0.0.1:{server.server_address[1]}/tmf-api/productCatalogManagement/v5"
    return ProductCatalogClient(base, allow_http=True, **kw)


def get(c: ProductCatalogClient, spec_id: str = PSV, **kw: Any) -> Any:
    return c.get_product_spec(
        spec_id, authorization=AUTH, correlation_id="corr-1", **kw
    )


# -- success ----------------------------------------------------------------------------------


def test_success_parses_state_characteristics_and_links(
    server: ThreadingHTTPServer,
) -> None:
    view = get(client(server))
    assert view.id == PSV and view.lifecycle_status == "active"
    assert view.characteristics == {"bandwidthMbps": "integer"}
    assert view.service_links == (
        (LINKED, "CFS"),
    )  # normalized, de-duplicated, href-only dropped


def test_request_shape_and_forwarded_headers(server: ThreadingHTTPServer) -> None:
    get(client(server), traceparent="00-abc-def-01")
    ((path, headers),) = _Handler.requests
    assert path == f"/tmf-api/productCatalogManagement/v5/productSpecification/{PSV}"
    assert headers["authorization"] == AUTH and headers["x-correlation-id"] == "corr-1"
    assert (
        headers["traceparent"] == "00-abc-def-01"
        and headers["accept"] == "application/json"
    )


def test_optional_headers_are_omitted_when_absent(server: ThreadingHTTPServer) -> None:
    client(server).get_product_spec(PSV, authorization=AUTH)
    headers = _Handler.requests[0][1]
    assert "x-correlation-id" not in headers and "traceparent" not in headers


def test_id_is_normalized_to_a_canonical_lowercase_uuid(
    server: ThreadingHTTPServer,
) -> None:
    assert get(client(server), PSV.upper()).id == PSV
    assert _Handler.requests[0][0].endswith(PSV)


# -- id guard: no upstream call --------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "ps-does-not-exist",
        "..",
        ".",
        "%2e%2e",
        "a/b",
        PSV + "/x",
        "",
        PSV[:-1],
        PSV + "?x=1",
        " " + PSV,
    ],
)
def test_non_uuid_ids_are_unknown_reference_without_an_upstream_call(
    server: ThreadingHTTPServer, bad: str
) -> None:
    with pytest.raises(TmfApiError) as ei:
        get(client(server), bad)
    assert (ei.value.kind, ei.value.reason) == (
        TmfErrorKind.VALIDATION,
        "UnknownReference",
    )
    assert _Handler.requests == []


# -- upstream failures ------------------------------------------------------------------------------


def test_404_is_unknown_reference_naming_the_id(server: ThreadingHTTPServer) -> None:
    _Handler.mode = "404"
    with pytest.raises(TmfApiError) as ei:
        get(client(server))
    assert (ei.value.kind, ei.value.reason) == (
        TmfErrorKind.VALIDATION,
        "UnknownReference",
    )
    assert PSV in (ei.value.message or "")


FAILURE_MODES = [
    "500",
    "401",
    "403",
    "302",
    "301",
    "huge",
    "garbage",
    "wrong-shape",
    "bad-state",
    "list",
    "bad-link",
]


@pytest.mark.parametrize("mode", FAILURE_MODES)
def test_every_other_failure_is_503_and_never_leaks_the_token(
    server: ThreadingHTTPServer, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    _Handler.mode = mode
    caplog.set_level(logging.DEBUG)
    with pytest.raises(TmfApiError) as ei:
        get(client(server))
    exc = ei.value
    assert (exc.kind, exc.reason) == (
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        "UpstreamUnavailable",
    )
    assert len(_Handler.requests) == 1  # no retry, redirects are not followed
    _assert_no_token(exc, caplog)


def test_slow_response_times_out_without_leaking(
    server: ThreadingHTTPServer, caplog: pytest.LogCaptureFixture
) -> None:
    _Handler.mode = "slow"
    caplog.set_level(logging.DEBUG)
    started = time.monotonic()
    with pytest.raises(TmfApiError) as ei:
        get(client(server, total_timeout_s=0.3))
    assert time.monotonic() - started < 0.9
    assert ei.value.reason == "UpstreamUnavailable" and "timed out" in (
        ei.value.message or ""
    )
    _assert_no_token(ei.value, caplog)


def test_connection_refused_is_503_without_leaking(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    unused = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = unused.server_address[1]
    unused.server_close()
    c = ProductCatalogClient(f"http://127.0.0.1:{port}/api", allow_http=True)
    with pytest.raises(TmfApiError) as ei:
        get(c)
    assert ei.value.reason == "UpstreamUnavailable"
    _assert_no_token(ei.value, caplog)


@pytest.mark.parametrize(
    "header", ["Bearer x\r\nX-Evil: 1", "Bearer x\ny", "Bearer \x00"]
)
def test_header_injection_is_refused_without_echoing_the_value(
    server: ThreadingHTTPServer, header: str
) -> None:
    with pytest.raises(TmfApiError) as ei:
        client(server).get_product_spec(PSV, authorization=header)
    assert ei.value.reason == "UpstreamUnavailable" and "X-Evil" not in (
        ei.value.message or ""
    )
    assert _Handler.requests == []
    with pytest.raises(TmfApiError):
        client(server).get_product_spec(
            PSV, authorization=AUTH, correlation_id="a\r\nb"
        )


def test_transport_error_with_the_token_in_its_message_is_not_chained(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Boom:
        sock = None

        def connect(self) -> None:
            raise OSError(f"cannot talk using {AUTH}")

        def close(self) -> None:
            pass

    caplog.set_level(logging.DEBUG)
    c = ProductCatalogClient(
        "https://catalog.example/api",
        connection_factory=lambda h, p, t: cast(Any, Boom()),
    )
    with pytest.raises(TmfApiError) as ei:
        get(c)
    _assert_no_token(ei.value, caplog)


def _assert_no_token(exc: BaseException, caplog: pytest.LogCaptureFixture) -> None:
    chain: list[BaseException | None] = [exc]
    while chain[-1] is not None and (chain[-1].__cause__ or chain[-1].__context__):
        chain.append(chain[-1].__cause__ or chain[-1].__context__)
    for link in chain:
        assert link is not None
        assert SENTINEL not in str(link) and SENTINEL not in repr(link)
    if isinstance(exc, TmfApiError):
        _, body = tmf_error_response(exc)
        assert SENTINEL not in json.dumps(body)
    assert SENTINEL not in caplog.text
    for record in caplog.records:
        assert SENTINEL not in record.getMessage() and SENTINEL not in repr(
            record.__dict__
        )


# -- configuration -----------------------------------------------------------------------------------------


def test_base_url_validation() -> None:
    with pytest.raises(ValueError, match="https"):
        ProductCatalogClient("http://catalog.example/api")
    with pytest.raises(ValueError, match="absolute"):
        ProductCatalogClient("not-a-url")
    with pytest.raises(ValueError, match="absolute"):
        ProductCatalogClient("ftp://catalog.example")
    ProductCatalogClient("https://catalog.example/api/")  # trailing slash tolerated


# -- declaration views on single GET (task 4.1) ------------------------------------------------


def test_single_get_parses_archetype_and_modifier_declarations(
    server: ThreadingHTTPServer,
) -> None:
    from service_catalog.product_catalog_client import ModifierDeclarationView

    _Handler.mode = "declared"
    view = get(client(server))
    assert view.archetype == "managed-hardware-service"
    assert view.modifiers == (
        ModifierDeclarationView(modifier="siteBound", value="yes"),
        ModifierDeclarationView(modifier="quantitySeat", minimum=1, maximum=50),
    )


def test_single_get_legacy_row_without_declaration_yields_none_and_empty(
    server: ThreadingHTTPServer,
) -> None:
    view = get(client(server))
    assert view.archetype is None
    assert view.modifiers == ()


def test_single_get_parses_declaration_fields_defensively(
    server: ThreadingHTTPServer,
) -> None:
    from service_catalog.product_catalog_client import ModifierDeclarationView

    _Handler.mode = "partial-declaration"
    view = get(client(server))
    assert view.archetype is None
    assert view.modifiers == (
        ModifierDeclarationView(modifier="install"),
        ModifierDeclarationView(modifier="seatCount"),
    )


# -- list_active_product_specs (task 4.1) ------------------------------------------------------


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self._headers = {k.lower(): v for k, v in headers.items()}
        self._body = body
        self._pos = 0

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._headers.get(name.lower(), default)

    def read(self, amount: int = -1) -> bytes:
        if amount < 0:
            amount = len(self._body) - self._pos
        chunk = self._body[self._pos : self._pos + amount]
        self._pos += len(chunk)
        return chunk


class _FakeConnection:
    def __init__(
        self,
        entry: dict[str, Any] | BaseException,
        calls: list[tuple[str, dict[str, str]]],
    ) -> None:
        self._entry = entry
        self._calls = calls
        self._response: _FakeResponse | None = None
        self.sock: Any = None

    def connect(self) -> None:
        if isinstance(self._entry, dict):
            hook = self._entry.get("on_connect")
            if hook is not None:
                hook()

    def close(self) -> None:
        pass

    def request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body: Any = None,
        *,
        encode_chunked: bool = False,
    ) -> None:
        self._calls.append((path, dict(headers or {})))
        entry = self._entry
        if isinstance(entry, BaseException):
            raise entry
        self._response = _FakeResponse(
            int(entry["status"]),
            dict(entry.get("headers", {})),
            bytes(entry["body"]),
        )

    def getresponse(self) -> _FakeResponse:
        assert self._response is not None
        return self._response


class _Script:
    """Connection factory double scripting one response per outbound request."""

    def __init__(self, entries: list[dict[str, Any] | BaseException]) -> None:
        self._entries = list(entries)
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.connections = 0

    def factory(self, host: str, port: int, timeout: float) -> Any:
        self.connections += 1
        if not self._entries:
            raise AssertionError("unexpected extra upstream request")
        return _FakeConnection(self._entries.pop(0), self.calls)


def _spec_item(
    spec_id: str,
    *,
    state: str = "active",
    archetype: str | None = "managed-hardware-service",
    modifiers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"id": spec_id, "lifecycleStatus": state}
    if archetype is not None:
        item["archetype"] = archetype
    if modifiers is not None:
        item["modifiers"] = modifiers
    return item


def _ok_page(items: list[dict[str, Any]], *, total: int) -> dict[str, Any]:
    return {
        "status": 200,
        "headers": {
            "X-Total-Count": str(total),
            "X-Result-Count": str(len(items)),
        },
        "body": json.dumps(items).encode(),
    }


def _client(script: _Script, **kw: Any) -> ProductCatalogClient:
    return ProductCatalogClient(
        "https://catalog.example/api",
        connection_factory=script.factory,
        **kw,
    )


def _list(c: ProductCatalogClient, archetype: str | None = None) -> tuple[Any, ...]:
    return c.list_active_product_specs(
        archetype=archetype,
        authorization=AUTH,
        correlation_id="corr-1",
        traceparent="00-abc-def-01",
    )


def test_list_active_product_specs_returns_exhausted_two_page_collection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ids = [str(uuid.UUID(int=i + 1)) for i in range(150)]
    declarations = [
        {"modifier": "siteBound", "value": "yes"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
    ]
    first = [
        _spec_item(ids[0], modifiers=declarations),
        *[_spec_item(i, modifiers=[]) for i in ids[1:100]],
    ]
    second = [_spec_item(i, modifiers=[]) for i in ids[100:]]
    script = _Script([_ok_page(first, total=150), _ok_page(second, total=150)])
    caplog.set_level(logging.DEBUG)

    views = _list(_client(script))

    assert len(views) == 150
    assert [v.id for v in views] == ids
    assert views[0].archetype == "managed-hardware-service"
    assert [
        (m.modifier, m.value, m.minimum, m.maximum) for m in views[0].modifiers
    ] == [
        ("siteBound", "yes", None, None),
        ("quantitySeat", None, 1, 50),
    ]
    assert script.connections == 2
    assert [urlsplit(path).path for path, _ in script.calls] == [
        "/api/productSpecification",
        "/api/productSpecification",
    ]
    queries = [parse_qs(urlsplit(path).query) for path, _ in script.calls]
    assert queries[0] == {
        "lifecycleStatus": ["active"],
        "limit": ["100"],
        "offset": ["0"],
        "fields": ["archetype,modifiers"],
    }
    assert queries[1]["offset"] == ["100"]
    assert all("environment" not in query for query in queries)
    assert script.calls[0][1] == {
        "Authorization": AUTH,
        "Accept": "application/json",
        "X-Correlation-Id": "corr-1",
        "traceparent": "00-abc-def-01",
    }
    assert SENTINEL not in caplog.text


def test_list_active_product_specs_applies_archetype_filter_without_environment() -> (
    None
):
    item = _spec_item(
        str(uuid.UUID(int=1)),
        archetype="pure-service",
        modifiers=[{"modifier": "billingModel", "value": "flatRecurring"}],
    )
    script = _Script([_ok_page([item], total=1)])

    views = _list(_client(script), archetype="pure-service")

    assert len(views) == 1 and views[0].archetype == "pure-service"
    query = parse_qs(urlsplit(script.calls[0][0]).query)
    assert query["archetype"] == ["pure-service"]
    assert "environment" not in query


def test_list_active_product_specs_empty_collection_is_success() -> None:
    script = _Script([_ok_page([], total=0)])
    c = ProductCatalogClient(
        "https://catalog.example/api", connection_factory=script.factory
    )

    assert c.list_active_product_specs(archetype=None, authorization=AUTH) == ()

    assert script.connections == 1
    headers = script.calls[0][1]
    assert "X-Correlation-Id" not in headers and "traceparent" not in headers


def test_list_active_product_specs_empty_page_with_remaining_is_503() -> None:
    script = _Script([_ok_page([], total=5)])

    with pytest.raises(TmfApiError) as ei:
        _list(_client(script))

    assert (ei.value.kind, ei.value.reason) == (
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        "UpstreamUnavailable",
    )
    assert "product-catalog" in (ei.value.message or "")
    assert script.connections == 1


def test_list_active_product_specs_shared_deadline_expiry_mid_paging_is_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 100.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    first = [_spec_item(str(uuid.UUID(int=i + 1))) for i in range(100)]
    second = [_spec_item(str(uuid.UUID(int=200 + i))) for i in range(50)]

    def advance() -> None:
        clock["now"] = 104.0

    script = _Script(
        [
            _ok_page(first, total=150),
            {**_ok_page(second, total=150), "on_connect": advance},
        ]
    )

    with pytest.raises(TmfApiError) as ei:
        _list(_client(script))

    assert (ei.value.kind, ei.value.reason) == (
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        "UpstreamUnavailable",
    )
    assert "product-catalog" in (ei.value.message or "")
    assert "timed out" in (ei.value.message or "")
    assert script.connections == 2


def _failure_case(mode: str) -> tuple[_Script, dict[str, Any], int]:
    spec_id = str(uuid.UUID(int=1))
    item = _spec_item(spec_id)
    encoded = json.dumps([item]).encode()
    if mode == "timeout":
        return _Script([TimeoutError("slow peer")]), {}, 1
    if mode in ("500", "502", "401", "403", "301", "302"):
        headers = {"Location": "/elsewhere"} if mode in ("301", "302") else {}
        return _Script([{"status": int(mode), "headers": headers, "body": b""}]), {}, 1
    if mode == "garbage":
        return (
            _Script(
                [
                    {
                        "status": 200,
                        "headers": {"X-Total-Count": "1", "X-Result-Count": "1"},
                        "body": b"<html>not json",
                    }
                ]
            ),
            {},
            1,
        )
    if mode == "not-a-list":
        return (
            _Script(
                [
                    {
                        "status": 200,
                        "headers": {"X-Total-Count": "1", "X-Result-Count": "1"},
                        "body": json.dumps({"items": [item]}).encode(),
                    }
                ]
            ),
            {},
            1,
        )
    if mode == "malformed-item":
        return (
            _Script(
                [
                    {
                        "status": 200,
                        "headers": {"X-Total-Count": "1", "X-Result-Count": "1"},
                        "body": json.dumps(["not-an-object"]).encode(),
                    }
                ]
            ),
            {},
            1,
        )
    if mode == "bad-item-state":
        return _Script([_ok_page([_spec_item(spec_id, state="weird")], total=1)]), {}, 1
    if mode == "non-uuid-id":
        return _Script([_ok_page([_spec_item("ps-does-not-exist")], total=1)]), {}, 1
    if mode == "oversize":
        huge = _spec_item(
            spec_id, modifiers=[{"modifier": "install", "value": "x" * 500}]
        )
        return _Script([_ok_page([huge], total=1)]), {"max_bytes": 64}, 1
    if mode == "missing-total":
        return (
            _Script(
                [
                    {
                        "status": 200,
                        "headers": {"X-Result-Count": "1"},
                        "body": encoded,
                    }
                ]
            ),
            {},
            1,
        )
    if mode == "missing-result":
        return (
            _Script(
                [
                    {
                        "status": 200,
                        "headers": {"X-Total-Count": "1"},
                        "body": encoded,
                    }
                ]
            ),
            {},
            1,
        )
    header_cases = {
        "malformed-total": {"X-Total-Count": "many", "X-Result-Count": "1"},
        "negative-total": {"X-Total-Count": "-1", "X-Result-Count": "1"},
        "malformed-result": {"X-Total-Count": "1", "X-Result-Count": "1.5"},
        "inconsistent-result": {"X-Total-Count": "2", "X-Result-Count": "2"},
        "total-below-items": {"X-Total-Count": "0", "X-Result-Count": "1"},
    }
    if mode in header_cases:
        return (
            _Script([{"status": 200, "headers": header_cases[mode], "body": encoded}]),
            {},
            1,
        )
    if mode == "total-changes":
        first = [_spec_item(str(uuid.UUID(int=i + 1))) for i in range(100)]
        second = [_spec_item(str(uuid.UUID(int=200 + i))) for i in range(20)]
        return _Script([_ok_page(first, total=150), _ok_page(second, total=120)]), {}, 2
    if mode == "page-cap":
        pages = [
            _ok_page(
                [
                    _spec_item(str(uuid.UUID(int=page * 100 + i + 1)))
                    for i in range(100)
                ],
                total=2000,
            )
            for page in range(10)
        ]
        return _Script(pages), {}, 10
    raise AssertionError(mode)


FAILURE_MODES = [
    "timeout",
    "500",
    "502",
    "401",
    "403",
    "301",
    "302",
    "garbage",
    "not-a-list",
    "malformed-item",
    "bad-item-state",
    "non-uuid-id",
    "oversize",
    "missing-total",
    "missing-result",
    "malformed-total",
    "negative-total",
    "malformed-result",
    "inconsistent-result",
    "total-below-items",
    "total-changes",
    "page-cap",
]


@pytest.mark.parametrize("mode", FAILURE_MODES)
def test_list_active_product_specs_failure_is_503_naming_product_catalog(
    mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    script, kwargs, expected_connections = _failure_case(mode)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(TmfApiError) as ei:
        _list(_client(script, **kwargs))

    exc = ei.value
    assert (exc.kind, exc.reason) == (
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        "UpstreamUnavailable",
    )
    assert "product-catalog" in (exc.message or "")
    assert script.connections == expected_connections
    _assert_no_token(exc, caplog)


@pytest.mark.parametrize(
    "header", ["Bearer x\r\nX-Evil: 1", "Bearer x\ny", "Bearer \x00"]
)
def test_list_header_injection_is_refused_without_upstream_call(header: str) -> None:
    script = _Script([])

    with pytest.raises(TmfApiError) as ei:
        _client(script).list_active_product_specs(
            archetype=None,
            authorization=header,
            correlation_id="corr-1",
            traceparent=None,
        )

    assert ei.value.reason == "UpstreamUnavailable"
    assert "X-Evil" not in (ei.value.message or "")
    assert script.connections == 0


def test_list_correlation_header_injection_is_refused_without_upstream_call() -> None:
    script = _Script([])

    with pytest.raises(TmfApiError):
        _client(script).list_active_product_specs(
            archetype=None,
            authorization=AUTH,
            correlation_id="a\r\nb",
            traceparent=None,
        )

    assert script.connections == 0


@pytest.mark.parametrize(
    "code",
    [
        "Managed-Hardware-Service",
        "managed_hardware_service",
        "1managed",
        "a" * 65,
        "a\r\nX-Evil: 1",
        "../productSpecification",
        "managed?environment=prod",
        "",
    ],
)
def test_list_invalid_archetype_code_is_refused_before_url_construction(
    code: str,
) -> None:
    script = _Script([])

    with pytest.raises(TmfApiError) as ei:
        _list(_client(script), archetype=code)

    assert (ei.value.kind, ei.value.reason) == (
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        "UpstreamUnavailable",
    )
    assert "product-catalog" in (ei.value.message or "")
    assert script.connections == 0


def test_list_transport_error_carrying_the_token_is_not_chained(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Boom:
        sock = None

        def connect(self) -> None:
            raise OSError(f"cannot talk using {AUTH}")

        def close(self) -> None:
            pass

    caplog.set_level(logging.DEBUG)
    c = ProductCatalogClient(
        "https://catalog.example/api",
        connection_factory=lambda h, p, t: cast(Any, Boom()),
    )

    with pytest.raises(TmfApiError) as ei:
        _list(c)

    assert ei.value.reason == "UpstreamUnavailable"
    _assert_no_token(ei.value, caplog)
