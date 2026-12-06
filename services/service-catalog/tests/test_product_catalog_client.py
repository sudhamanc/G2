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
